"""Device-code login and token storage for Copilot 365 TUI.

Authentication uses only public, first-party Microsoft OAuth clients:

* Work/school: the Microsoft Office public client can start a device-code flow
  for the Copilot (Sydney) resource and returns a FOCI refresh token.
* Personal Microsoft accounts: the Office FOCI client refuses the Copilot
  scopes on MSA, and a bare sign-in returns no refresh token. The personal
  bootstrap therefore uses the Office client (still a FOCI member) with
  Microsoft Graph User.Read to obtain a family refresh token; Visual Studio
  Code is an alternative FOCI member requesting the same scope. The Azure
  CLI client was removed from the FOCI family by Microsoft in February
  2026, and Azure CLI -> Graph User.Read is not pre-authorized for personal
  accounts (browser consent fails with invalid_request), so the old
  azure-cli bootstrap is kept only for explicit experimentation.

That refresh token is then redeemed by the Copilot web public client for the
Copilot chat scopes. The resulting access token carries the same first-party
appid as the browser's Copilot web session.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse

import requests

from .errors import AuthError, AuthExpiredError, NotLoggedInError

AUTHORITY = "https://login.microsoftonline.com/common"
DEVICE_CODE_URL = f"{AUTHORITY}/oauth2/v2.0/devicecode"
TOKEN_URL = f"{AUTHORITY}/oauth2/v2.0/token"
AUTHORIZE_URL = f"{AUTHORITY}/oauth2/v2.0/authorize"
# Redirect registered for the Copilot web client. A real browser bounces
# from here to /common/wrongplace, so the code must be read from the
# transient nativeclient navigation request (DevTools -> Network).
BROWSER_REDIRECT_URI = "https://login.microsoftonline.com/common/oauth2/nativeclient"

# Public-client IDs of Microsoft's first-party apps. These are identifiers,
# not credentials: public clients authenticate with PKCE/device grants and
# have no client secret, so publishing the IDs does not grant access.
COPILOT_CLIENT_ID = "c0ab8ce9-e9a0-42e7-b064-33d422df41f1"
M365_SCOPES = (
    "openid profile offline_access "
    "https://substrate.office.com/sydney/M365Chat.Read "
    "https://substrate.office.com/sydney/sydney.readwrite"
)
CONSUMER_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"

DEVICE_LOGIN_REDIRECT_URI = ""


@dataclass(frozen=True)
class Bootstrap:
    key: str
    client_id: str
    scope: str
    label: str


BOOTSTRAPS: dict[str, Bootstrap] = {
    "office": Bootstrap(
        key="office",
        client_id="d3590ed6-52b3-4102-aeff-aad2292ab01c",
        scope=M365_SCOPES,
        label="Microsoft Office",
    ),
    "office-graph": Bootstrap(
        key="office-graph",
        client_id="d3590ed6-52b3-4102-aeff-aad2292ab01c",
        scope="openid profile offline_access https://graph.microsoft.com/User.Read",
        label="Microsoft Office",
    ),
    "vscode": Bootstrap(
        key="vscode",
        client_id="aebc6443-996d-45c2-90f0-388ff96faa56",
        scope="openid profile offline_access https://graph.microsoft.com/User.Read",
        label="Visual Studio Code",
    ),
    "onedrive-sync": Bootstrap(
        key="onedrive-sync",
        client_id="ab9b8c07-8f02-4f72-87fa-80105867a763",
        scope="openid profile offline_access https://graph.microsoft.com/.default",
        label="Microsoft OneDrive SyncEngine",
    ),
    "outlook-mobile": Bootstrap(
        key="outlook-mobile",
        client_id="27922004-5251-4030-b22d-91ecd9a37ea4",
        scope="openid profile offline_access https://graph.microsoft.com/User.Read",
        label="Outlook Mobile",
    ),
    "teams": Bootstrap(
        key="teams",
        client_id="1fec8e78-bce4-4aaf-ab1b-5451cc387264",
        scope="openid profile offline_access https://graph.microsoft.com/User.Read",
        label="Microsoft Teams",
    ),
    "bing": Bootstrap(
        key="bing",
        client_id="cf36b471-5b44-428c-9ce7-313bf84528de",
        scope="openid profile offline_access https://graph.microsoft.com/User.Read",
        label="Microsoft Bing Search",
    ),
    "azure-cli": Bootstrap(
        key="azure-cli",
        client_id="04b07795-8ddb-461a-bbee-02f9e1bf7b46",
        scope="openid profile offline_access https://graph.microsoft.com/User.Read",
        label="Microsoft Azure CLI (no longer FOCI)",
    ),
}

PROFILES = ("work", "personal")
REFRESH_LEAD_SECONDS = 300


def bootstrap_for(profile: str, override: str | None = None) -> Bootstrap:
    if override:
        if override not in BOOTSTRAPS:
            raise AuthError(f"Unknown bootstrap '{override}'. Choose: {', '.join(BOOTSTRAPS)}.")
        return BOOTSTRAPS[override]
    if profile == "personal":
        return BOOTSTRAPS["office-graph"]
    if profile == "work":
        return BOOTSTRAPS["office"]
    raise AuthError("Account profile must be 'work' or 'personal'.")


def get_state_dir() -> Path:
    override = os.environ.get("COPILOT_TUI_HOME")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "copilot-tui"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "copilot-tui"


def _b64url_decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def decode_jwt_unverified(token: str | None) -> dict[str, Any]:
    """Decode JWT claims for display/routing only. Signature is checked by Microsoft's servers."""
    if not token or token.count(".") != 2:
        return {}
    try:
        value = json.loads(_b64url_decode(token.split(".")[1]))
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _clean_text(value: Any) -> str:
    return str(value or "").replace("\r", " ").replace("\n", " ").strip()


def _oauth_error(data: dict[str, Any], fallback: str) -> str:
    code = _clean_text(data.get("error"))
    desc = _clean_text(data.get("error_description"))
    # First line only; do not echo any request parameters or tokens.
    desc = desc.split(" Trace ID:")[0]
    if code and desc:
        return f"{fallback} ({code}: {desc[:240]})"
    if code:
        return f"{fallback} ({code})"
    return fallback


def _dedupe_claims(*claim_sets: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for claims in reversed(claim_sets):
        if isinstance(claims, dict):
            merged.update({k: v for k, v in claims.items() if v is not None})
    return merged


def detect_profile(claims: dict[str, Any], requested: str | None = None) -> str:
    """Classify Microsoft accounts by their home tenant claim."""
    tid = str(claims.get("tid") or "")
    if tid.lower() == CONSUMER_TENANT:
        return "personal"
    if tid:
        return "work"
    if requested in PROFILES:
        return requested
    return "work"


def account_from_claims(claims: dict[str, Any]) -> dict[str, Any]:
    given = _clean_text(claims.get("given_name"))
    family = _clean_text(claims.get("family_name"))
    name = _clean_text(claims.get("name")) or " ".join(x for x in (given, family) if x)
    email = ""
    for key in ("preferred_username", "upn", "unique_name", "email", "signInName"):
        value = _clean_text(claims.get(key))
        if "@" in value and not value.lower().startswith("live.com#"):
            email = value
            break
    # MSA ID tokens often put the Outlook address in email; unique_name can be a live.com# alias.
    if not email:
        value = _clean_text(claims.get("unique_name"))
        if value.lower().startswith("live.com#"):
            email = value.split("#", 1)[1]
    return {
        "name": name or "Microsoft account",
        "email": email,
        "oid": _clean_text(claims.get("oid")),
        "tid": _clean_text(claims.get("tid")),
    }


def token_store_path(home: Path | str | None = None) -> Path:
    return (Path(home).expanduser() if home else get_state_dir()) / "tokens.json"


def load_tokens(home: Path | str | None = None) -> dict[str, Any] | None:
    path = token_store_path(home)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise AuthError(f"Saved Copilot token file is unreadable: {path}") from exc
    if not isinstance(data, dict) or not data.get("refresh_token"):
        raise AuthError(f"Saved Copilot token file is incomplete: {path}. Run 'copilot-tui login' again.")
    return data


def save_tokens(data: dict[str, Any], home: Path | str | None = None) -> Path:
    path = token_store_path(home)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    temp = path.with_name(f".tokens.{os.getpid()}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            temp.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    return path


def _post_json(session: requests.Session, url: str, data: dict[str, str], timeout: int = 45) -> tuple[int, dict[str, Any]]:
    response = session.post(url, data=data, timeout=timeout, headers={"Accept": "application/json"})
    try:
        body = response.json()
    except Exception:
        body = {"error": "non_json_response", "error_description": _clean_text(response.text)[:200]}
    return response.status_code, body if isinstance(body, dict) else {}


def _public_device_info(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "user_code": str(body.get("user_code") or ""),
        "verification_uri": str(body.get("verification_uri") or body.get("verification_uri_complete") or "https://login.microsoft.com/device"),
        "verification_uri_complete": body.get("verification_uri_complete"),
        "message": str(body.get("message") or ""),
        "expires_in": int(body.get("expires_in") or 900),
        "interval": int(body.get("interval") or 5),
    }


def device_login(
    profile: str,
    *,
    bootstrap: str | None = None,
    on_code: Callable[[dict[str, Any], Bootstrap], None] | None = None,
    on_status: Callable[[str], None] | None = None,
    home: Path | str | None = None,
    session: requests.Session | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run a Microsoft OAuth device flow and store Copilot tokens.

    Blocking by design: call from the CLI before starting the full-screen TUI.
    The device code is printed by ``on_code``; tokens and device codes are never
    written to logs.
    """
    if profile not in PROFILES:
        raise AuthError("Account profile must be 'work' or 'personal'.")
    boot = bootstrap_for(profile, bootstrap)
    s = session or requests.Session()

    try:
        status, data = _post_json(s, DEVICE_CODE_URL, {"client_id": boot.client_id, "scope": boot.scope})
    except requests.RequestException as exc:
        raise AuthError(f"Could not reach Microsoft sign-in ({type(exc).__name__}). Check the test host's network and retry.") from exc
    if status != 200 or not data.get("device_code"):
        raise AuthError(_oauth_error(data, "Microsoft could not start device login"))
    info = _public_device_info(data)
    if on_code:
        on_code(info, boot)

    interval = max(1, info["interval"])
    deadline = time.monotonic() + max(60, info["expires_in"])
    received: dict[str, Any] | None = None
    network_failures = 0
    while time.monotonic() < deadline:
        sleep(interval)
        try:
            code_status, token_body = _post_json(
                s,
                TOKEN_URL,
                {
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "client_id": boot.client_id,
                    "device_code": data["device_code"],
                    "scope": boot.scope,
                },
            )
            network_failures = 0
        except requests.RequestException as exc:
            network_failures += 1
            if on_status:
                on_status(f"Network issue while waiting ({type(exc).__name__}); retrying…")
            if network_failures >= 5:
                raise AuthError("Lost contact with Microsoft sign-in while waiting for device approval.") from exc
            continue

        if code_status == 200 and token_body.get("access_token"):
            received = token_body
            break
        error = str(token_body.get("error") or "")
        if error in ("authorization_pending", "slow_down"):
            if error == "slow_down":
                interval += 5
            continue
        if error == "expired_token":
            raise AuthError("The device code expired before it was approved. Run 'copilot-tui login' again.")
        if error == "authorization_declined":
            raise AuthError("The Microsoft sign-in request was declined on the browser.")
        raise AuthError(_oauth_error(token_body, "Microsoft device login failed"))

    if received is None:
        raise AuthError("Timed out waiting for Microsoft device approval. Run 'copilot-tui login' again.")
    if not received.get("refresh_token"):
        granted = _clean_text(received.get("scope") or "")
        raise AuthError(
            "Microsoft approved the sign-in but did not return a refresh token"
            + (f" (granted scopes: {granted})" if granted else "")
            + ". For a work/school account try --bootstrap office; for a personal account try --bootstrap vscode."
        )

    if on_status:
        on_status("Approved. Exchanging the Microsoft sign-in for a Copilot session…")
    focus_rt = str(received["refresh_token"])
    try:
        code_status, copilot_body = _post_json(
            s,
            TOKEN_URL,
            {
                "client_id": COPILOT_CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": focus_rt,
                "scope": M365_SCOPES,
            },
        )
    except requests.RequestException as exc:
        raise AuthError(f"Signed in, but could not contact Copilot to exchange the token ({type(exc).__name__}).") from exc
    access_token = str(copilot_body.get("access_token") or "")
    if code_status != 200 or not access_token:
        detail = _oauth_error(copilot_body, "Copilot token exchange was refused")
        raise AuthError(
            f"{detail}. The account signed in, but its FOCI refresh token was not accepted for the Copilot web client. "
            "Check that the account has a Microsoft 365 Copilot licence, or retry the other bootstrap."
        )

    refresh_token = str(copilot_body.get("refresh_token") or focus_rt)
    access_claims = decode_jwt_unverified(access_token)
    focus_claims = decode_jwt_unverified(str(received.get("access_token") or ""))
    id_claims = decode_jwt_unverified(str(received.get("id_token") or ""))
    copilot_id_claims = decode_jwt_unverified(str(copilot_body.get("id_token") or ""))
    merged = _dedupe_claims(focus_claims, id_claims, copilot_id_claims, access_claims)
    actual_profile = detect_profile(access_claims or merged, profile)
    account = account_from_claims(merged)
    expires_in = int(copilot_body.get("expires_in") or 3600)
    expires_at = int(access_claims.get("exp") or (time.time() + expires_in))
    record = {
        "version": 1,
        "profile": actual_profile,
        "requested_profile": profile,
        "bootstrap": boot.key,
        "account": account,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": expires_at,
        "saved_at": int(time.time()),
    }
    save_tokens(record, home)
    return record


@dataclass(frozen=True)
class BrowserLoginAttempt:
    """State for one browser auth-code (PKCE) login attempt."""

    url: str
    verifier: str
    state: str


def begin_browser_login() -> BrowserLoginAttempt:
    """Build the authorize URL a real browser uses for the Copilot web client.

    This is the same flow https://m365.cloud.microsoft/chat uses (auth code
    + PKCE against client ``c0ab8ce9-…``), so it works for account types
    whose consent the device-code/FOCI bootstraps cannot obtain (notably
    personal/family Microsoft accounts). The user opens ``url`` in any
    browser, signs in, and pastes back the transient ``nativeclient``
    callback URL.
    """
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(24)
    query = urlencode({
        "client_id": COPILOT_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": BROWSER_REDIRECT_URI,
        "scope": M365_SCOPES,
        "response_mode": "query",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
        "state": state,
    })
    return BrowserLoginAttempt(url=f"{AUTHORIZE_URL}?{query}", verifier=verifier, state=state)


def parse_callback_url(callback_url: str, expected_state: str | None = None) -> str:
    """Extract the auth code from a pasted nativeclient callback URL."""
    params = parse_qs(urlparse(str(callback_url or "").strip()).query)
    error = _clean_text((params.get("error") or [""])[0])
    if error:
        desc = _clean_text((params.get("error_description") or [""])[0]).split(" Trace ID:")[0]
        raise AuthError(f"Microsoft sign-in failed ({error}{': ' + desc[:240] if desc else ''}).")
    if expected_state and (params.get("state") or [""])[0] != expected_state:
        raise AuthError("The pasted callback URL does not match this login attempt (state mismatch). Start 'copilot-tui login --browser' again.")
    code = _clean_text((params.get("code") or [""])[0])
    if not code:
        raise AuthError(
            "No auth code found in that URL. Paste the full 'nativeclient' request URL "
            "from DevTools -> Network (Preserve log), not the final wrongplace address."
        )
    return code


def complete_browser_login(
    callback_url: str,
    attempt: BrowserLoginAttempt,
    profile: str = "personal",
    *,
    home: Path | str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Exchange a pasted browser callback code for Copilot tokens and store them."""
    if profile not in PROFILES:
        raise AuthError("Account profile must be 'work' or 'personal'.")
    code = parse_callback_url(callback_url, attempt.state)
    s = session or requests.Session()
    try:
        status, body = _post_json(s, TOKEN_URL, {
            "client_id": COPILOT_CLIENT_ID,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": BROWSER_REDIRECT_URI,
            "code_verifier": attempt.verifier,
            "scope": M365_SCOPES,
        })
    except requests.RequestException as exc:
        raise AuthError(f"Could not reach Microsoft sign-in ({type(exc).__name__}). Check the network and retry.") from exc
    access_token = str(body.get("access_token") or "")
    if status != 200 or not access_token:
        raise AuthError(_oauth_error(body, "Copilot token exchange was refused"))
    refresh_token = str(body.get("refresh_token") or "")
    if not refresh_token:
        raise AuthError(
            "Microsoft approved the sign-in but did not return a refresh token "
            f"(granted scopes: {_clean_text(body.get('scope') or '')}). Without one the session cannot be renewed."
        )
    access_claims = decode_jwt_unverified(access_token)
    id_claims = decode_jwt_unverified(str(body.get("id_token") or ""))
    merged = _dedupe_claims(id_claims, access_claims)
    actual_profile = detect_profile(access_claims or merged, profile)
    expires_in = int(body.get("expires_in") or 3600)
    record = {
        "version": 1,
        "profile": actual_profile,
        "requested_profile": profile,
        "bootstrap": "browser-pkce",
        "account": account_from_claims(merged),
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": int(access_claims.get("exp") or (time.time() + expires_in)),
        "saved_at": int(time.time()),
    }
    save_tokens(record, home)
    return record


def _needs_refresh(record: dict[str, Any], lead_seconds: int = REFRESH_LEAD_SECONDS) -> bool:
    try:
        expires_at = float(record.get("expires_at") or 0)
    except Exception:
        return True
    return expires_at <= time.time() + lead_seconds


class AuthManager:
    """Loads, refreshes, and persists the signed-in Copilot session."""

    def __init__(self, home: Path | str | None = None, session: requests.Session | None = None):
        self.home = Path(home).expanduser() if home else None
        self.session = session or requests.Session()

    @property
    def path(self) -> Path:
        return token_store_path(self.home)

    def load(self) -> dict[str, Any] | None:
        return load_tokens(self.home)

    def get_access_token(self) -> tuple[str, dict[str, Any]]:
        record = self.load()
        if not record:
            raise NotLoggedInError("Not signed in. Run 'copilot-tui login' first.")
        if not _needs_refresh(record):
            return str(record["access_token"]), record
        return self._refresh(record)

    def _refresh(self, record: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        refresh_token = str(record.get("refresh_token") or "")
        if not refresh_token:
            raise AuthExpiredError("Your Copilot session has expired. Run 'copilot-tui login' again.")
        try:
            status, body = _post_json(
                self.session,
                TOKEN_URL,
                {
                    "client_id": COPILOT_CLIENT_ID,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "scope": M365_SCOPES,
                },
            )
        except requests.RequestException as exc:
            raise AuthError(f"Could not refresh the Copilot session ({type(exc).__name__}). Check the network and retry.") from exc
        access_token = str(body.get("access_token") or "")
        if status != 200 or not access_token:
            error = str(body.get("error") or "")
            if error in ("invalid_grant", "interaction_required", "invalid_client", "unauthorized_client"):
                raise AuthExpiredError("Your Copilot session has expired. Run 'copilot-tui login' again.")
            raise AuthError(_oauth_error(body, "Could not refresh the Copilot session"))
        # Refresh tokens rotate. Persist the replacement immediately so the
        # token family is not lost after the first refresh.
        record["access_token"] = access_token
        if body.get("refresh_token"):
            record["refresh_token"] = str(body["refresh_token"])
        claims = decode_jwt_unverified(access_token)
        record["expires_at"] = int(claims.get("exp") or (time.time() + int(body.get("expires_in") or 3600)))
        record["profile"] = detect_profile(claims or record.get("account", {}), record.get("profile"))
        record["saved_at"] = int(time.time())
        merged = _dedupe_claims(record.get("account", {}), decode_jwt_unverified(str(body.get("id_token") or "")), claims)
        old_account = record.get("account") if isinstance(record.get("account"), dict) else {}
        new_account = account_from_claims(merged)
        for key in ("name", "email", "oid", "tid"):
            if not new_account.get(key) and old_account.get(key):
                new_account[key] = old_account[key]
        record["account"] = new_account
        save_tokens(record, self.home)
        return access_token, record

    def status(self) -> dict[str, Any]:
        record = self.load()
        if not record:
            return {"loggedIn": False, "store": str(self.path)}
        account = record.get("account") or {}
        expires_at = int(record.get("expires_at") or 0)
        return {
            "loggedIn": True,
            "account": account.get("name") or "",
            "email": account.get("email") or "",
            "profile": record.get("profile") or "work",
            "bootstrap": record.get("bootstrap") or "",
            "expiresAt": expires_at,
            "expiresInSeconds": max(0, expires_at - int(time.time())),
            "expired": _needs_refresh(record, lead_seconds=0),
            "store": str(self.path),
        }

    def logout(self) -> bool:
        path = token_store_path(self.home)
        existed = path.exists()
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise AuthError(f"Could not remove {path}: {exc}") from exc
        return existed


def default_login_profile() -> str:
    return "work"
