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
import re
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
# M365 shell client (m365.cloud.microsoft). Personal/family sign-in happens
# against this client; its refresh token is then redeemed at the Copilot
# client through MSAL's broker parameters (observed in the web app).
SHELL_CLIENT_ID = "4765445b-32c6-49b0-83e6-1d93765276ca"
BROKER_SCOPE = "https://substrate.office.com/sydney/v2/.default openid profile offline_access"
BROKER_REDIRECT_URI = "brk-multihub://outlook.office.com"
BROKER_CLIENT_REDIRECT_URI = "https://copilot.cloud.microsoft/spalanding"
BROKER_ORIGIN = "https://copilot.cloud.microsoft"
SHELL_REDIRECT_URI = "https://copilot.cloud.microsoft/landingv2"
SHELL_SCOPE = "openid profile offline_access https://www.office.com/v2/OfficeHome.All"
# Synthetic consumer tenant in the Chathub path for personal accounts
# (observed in a live m365.cloud.microsoft browser capture; the AAD tenant
# claim instead reports the consumer tenant 9188040d-…).
CONSUMER_CHATHUB_TID = "84df9e7f-e9f6-40af-b435-aaaaaaaaaaaa"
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


def _post_json(session: requests.Session, url: str, data: dict[str, str], timeout: int = 45, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    merged = {"Accept": "application/json", **(headers or {})}
    response = session.post(url, data=data, timeout=timeout, headers=merged)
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
        raise AuthError(f"Could not reach Microsoft sign-in ({type(exc).__name__}). Check the network and retry.") from exc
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
    """State for one browser auth-code login attempt."""

    url: str
    verifier: str
    state: str
    client_id: str = COPILOT_CLIENT_ID
    redirect_uri: str = BROWSER_REDIRECT_URI
    scope: str = M365_SCOPES


def begin_browser_login(profile: str = "work") -> BrowserLoginAttempt:
    """Build the authorize URL a real browser uses for Copilot sign-in.

    Work/school: auth code + PKCE against the Copilot web client
    (``c0ab8ce9-…``, nativeclient redirect). Personal/family: the same
    client rejects personal accounts at the username step, so sign in
    against the M365 shell client (``4765445b-…``, landingv2 redirect,
    as https://m365.cloud.microsoft/chat does) and redeem its refresh
    token at the Copilot client through the broker exchange (see
    :func:`_broker_exchange`). The user opens ``url`` in any browser,
    signs in, and pastes back the callback URL.
    """
    state = secrets.token_urlsafe(24)
    if profile == "personal":
        query = urlencode({
            "client_id": SHELL_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": SHELL_REDIRECT_URI,
            "scope": SHELL_SCOPE,
            "response_mode": "query",
            "prompt": "select_account",
            "state": state,
            "nonce": secrets.token_urlsafe(24),
        })
        return BrowserLoginAttempt(
            url=f"{AUTHORIZE_URL}?{query}", verifier="", state=state,
            client_id=SHELL_CLIENT_ID, redirect_uri=SHELL_REDIRECT_URI, scope=SHELL_SCOPE,
        )
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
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


def _broker_exchange(
    session: requests.Session, refresh_token: str, oid: str, tenant: str
) -> tuple[int, dict[str, Any]]:
    """Redeem a shell refresh token at the Copilot client (browser replica).

    Broker parameters ride in both the query string and the body, the
    SPA Origin header is required (AADSTS90023 otherwise), and
    ``client_info``/``X-AnchorMailbox`` tie the grant to the account.
    """
    client_info = base64.urlsafe_b64encode(
        json.dumps({"uid": oid, "utid": tenant}).encode()
    ).rstrip(b"=").decode("ascii")
    query = urlencode({
        "brk_client_id": SHELL_CLIENT_ID,
        "brk_redirect_uri": BROKER_CLIENT_REDIRECT_URI,
        "client_id": COPILOT_CLIENT_ID,
    })
    url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token?{query}"
    return _post_json(
        session,
        url,
        {
            "client_id": COPILOT_CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "redirect_uri": BROKER_REDIRECT_URI,
            "brk_client_id": SHELL_CLIENT_ID,
            "brk_redirect_uri": BROKER_CLIENT_REDIRECT_URI,
            "scope": BROKER_SCOPE,
            "client_info": client_info,
            "x-client-SKU": "msal.js.browser",
            "x-client-VER": "5.9.1",
            "x-ms-lib-capability": "retry-after, h429",
        },
        headers={
            "Origin": BROKER_ORIGIN,
            "Referer": f"{BROKER_ORIGIN}/",
            "X-AnchorMailbox": f"Oid:{oid}@{tenant}",
        },
    )


def parse_callback_url(callback_url: str, expected_state: str | None = None) -> str:
    """Extract the auth code from whatever the user pastes.

    Accepted forms: a callback URL (``?code=…&state=…``), the landingv2
    form body (``id_token=…&code=…&state=…`` — the code is in the POST
    body, not the URL), a whole ``curl`` command copied from DevTools
    (``--data-raw "…code=…"``), or the bare ``code`` value alone.
    """
    from urllib.parse import unquote_plus

    text = str(callback_url or "").strip()
    params = parse_qs(urlparse(text).query) if "://" in text else {}
    if not params.get("code"):
        # Form body / curl text: find code=… (and state=…) anywhere in it.
        m = re.search(r"[?&]code=([^&\s\"']+)", text) or re.search(r"(?:^|&)code=([^&\s\"']+)", text)
        if m:
            params = {"code": [unquote_plus(m.group(1).rstrip('^"'))]}
            sm = re.search(r"[?&]state=([^&\s\"']+)", text) or re.search(r"(?:^|&)state=([^&\s\"']+)", text)
            if sm:
                params["state"] = [unquote_plus(sm.group(1).rstrip('^"'))]
    error = _clean_text((params.get("error") or [""])[0])
    if error:
        desc = _clean_text((params.get("error_description") or [""])[0]).split(" Trace ID:")[0]
        raise AuthError(f"Microsoft sign-in failed ({error}{': ' + desc[:240] if desc else ''}).")
    state = (params.get("state") or [""])[0]
    if expected_state and state and state != expected_state:
        raise AuthError("The pasted callback does not match this login attempt (state mismatch). Start 'copilot-tui login --browser' again.")
    code = _clean_text((params.get("code") or [""])[0])
    if code:
        return code
    # Bare code value pasted on its own (single token, no separators).
    bare = text.strip('^"\'` ')
    if bare and " " not in bare and "\n" not in bare and "=" not in bare and "://" not in bare and "/" not in bare and len(bare) >= 30:
        return unquote_plus(bare)
    raise AuthError(
        "No auth code found. For nativeclient paste the full callback URL; for "
        "landingv2 the code is in the POST form data — copy the 'code' value "
        "(DevTools -> Network -> landingv2 request -> Payload) or paste the "
        "whole Copy-as-cURL text into this field."
    )


def _complete_shell_browser_login(
    code: str,
    attempt: BrowserLoginAttempt,
    profile: str,
    s: requests.Session,
    home: Path | str | None,
) -> dict[str, Any]:
    """Shell-client code exchange, then broker redemption for a Sydney token."""
    # SPA client-type: the /common endpoint demands a client_secret
    # (AADSTS70002) even with Origin; the tenant endpoint with an Origin
    # header is the request MSAL.js makes. redirect_uri is omitted, as
    # MSAL.js omits it. (Live-verified via browser capture; note the
    # landing page also exchanges the code itself, so a manually pasted
    # code races it — capture-based provisioning avoids the race.)
    tenant_url = f"https://login.microsoftonline.com/{CONSUMER_TENANT}/oauth2/v2.0/token"
    try:
        status, body = _post_json(s, tenant_url, {
            "client_id": SHELL_CLIENT_ID,
            "grant_type": "authorization_code",
            "code": code,
            "scope": attempt.scope,
        }, headers={"Origin": "https://m365.cloud.microsoft", "Referer": "https://m365.cloud.microsoft/"})
    except requests.RequestException as exc:
        raise AuthError(f"Could not reach Microsoft sign-in ({type(exc).__name__}). Check the network and retry.") from exc
    shell_rt = str(body.get("refresh_token") or "")
    if status != 200 or not shell_rt:
        raise AuthError(_oauth_error(body, "Microsoft shell sign-in was refused"))
    shell_id_claims = decode_jwt_unverified(str(body.get("id_token") or ""))
    shell_account = account_from_claims(shell_id_claims)
    oid = shell_account.get("oid") or ""
    tenant = shell_account.get("tid") or CONSUMER_TENANT
    try:
        status, broker_body = _broker_exchange(s, shell_rt, oid, tenant)
    except requests.RequestException as exc:
        raise AuthError(f"Signed in, but could not contact Copilot to exchange the token ({type(exc).__name__}).") from exc
    access_token = str(broker_body.get("access_token") or "")
    if status != 200 or not access_token:
        raise AuthError(_oauth_error(broker_body, "Copilot token exchange was refused"))
    refresh_token = str(broker_body.get("refresh_token") or shell_rt)
    access_claims = decode_jwt_unverified(access_token)
    broker_id_claims = decode_jwt_unverified(str(broker_body.get("id_token") or ""))
    merged = _dedupe_claims(shell_id_claims, broker_id_claims, access_claims)
    account = account_from_claims(merged)
    if not account.get("oid"):
        account["oid"] = oid
    if not account.get("tid"):
        account["tid"] = tenant
    account["chathub_tid"] = CONSUMER_CHATHUB_TID
    expires_in = int(broker_body.get("expires_in") or 3600)
    record = {
        "version": 1,
        "profile": detect_profile(access_claims or merged, profile),
        "requested_profile": profile,
        "bootstrap": "browser-shell",
        "refresh_mode": "broker",
        "account": account,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": int(access_claims.get("exp") or (time.time() + expires_in)),
        "saved_at": int(time.time()),
    }
    save_tokens(record, home)
    return record


def complete_browser_login(
    callback_url: str,
    attempt: BrowserLoginAttempt,
    profile: str = "personal",
    *,
    home: Path | str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Exchange a pasted browser callback code for Copilot tokens and store them.

    Personal attempts (shell client) first exchange the code for a shell
    refresh token, then redeem it at the Copilot client via the broker
    exchange — the exact chain the web app performs.
    """
    if profile not in PROFILES:
        raise AuthError("Account profile must be 'work' or 'personal'.")
    code = parse_callback_url(callback_url, attempt.state)
    s = session or requests.Session()
    if attempt.client_id == SHELL_CLIENT_ID:
        return _complete_shell_browser_login(code, attempt, profile, s, home)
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


def save_auth_url(url: str) -> Path:
    """Persist the authorize URL so it can be retrieved without terminal
    selection (which Textual apps block by owning the mouse)."""
    state_dir = get_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = state_dir / "auth-url.txt"
    path.write_text(str(url) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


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

    def _store_refreshed(self, record: dict[str, Any], body: dict[str, Any], access_token: str) -> tuple[str, dict[str, Any]]:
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
        for key in ("name", "email", "oid", "tid", "chathub_tid"):
            if not new_account.get(key) and old_account.get(key):
                new_account[key] = old_account[key]
        record["account"] = new_account
        save_tokens(record, self.home)
        return access_token, record

    def _refresh_broker(self, record: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Refresh a personal/family session the way the web app does.

        The shell client's refresh token is redeemed at the Copilot client
        with MSAL broker parameters (brk_* in the query and body, SPA
        Origin header, client_info, X-AnchorMailbox). Verified live against
        the consumer tenant: plain redemption is refused (invalid_grant /
        AADSTS90023 without Origin), the broker replica returns a fresh
        JWE Sydney token plus a rotated refresh token.
        """
        account = record.get("account") if isinstance(record.get("account"), dict) else {}
        oid = str(account.get("oid") or "")
        tenant = str(account.get("tid") or CONSUMER_TENANT)
        try:
            status, body = _broker_exchange(
                self.session, str(record.get("refresh_token") or ""), oid, tenant
            )
        except requests.RequestException as exc:
            raise AuthError(f"Could not refresh the Copilot session ({type(exc).__name__}). Check the network and retry.") from exc
        access_token = str(body.get("access_token") or "")
        if status != 200 or not access_token:
            error = str(body.get("error") or "")
            if error in ("invalid_grant", "interaction_required", "invalid_client", "unauthorized_client"):
                raise AuthExpiredError("Your Copilot session has expired. Run 'copilot-tui login' again.")
            raise AuthError(_oauth_error(body, "Could not refresh the Copilot session"))
        return self._store_refreshed(record, body, access_token)

    def _refresh(self, record: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        refresh_token = str(record.get("refresh_token") or "")
        if not refresh_token:
            raise AuthExpiredError("Your Copilot session has expired. Run 'copilot-tui login' again.")
        account = record.get("account") if isinstance(record.get("account"), dict) else {}
        if record.get("refresh_mode") == "broker" or (
            record.get("profile") == "personal" and account.get("chathub_tid")
        ):
            return self._refresh_broker(record)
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
        return self._store_refreshed(record, body, access_token)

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
