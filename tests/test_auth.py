import base64
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path

from copilot_tui.auth import (
    AuthManager,
    CONSUMER_TENANT,
    account_from_claims,
    begin_browser_login,
    complete_browser_login,
    decode_jwt_unverified,
    detect_profile,
    device_login,
    load_tokens,
    parse_callback_url,
    save_tokens,
    token_store_path,
)
from copilot_tui.errors import AuthError, AuthExpiredError

OID = "11111111-1111-1111-1111-111111111111"
TID = "22222222-2222-4222-8222-222222222222"


def jwt(claims):
    def enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def post(self, url, data=None, timeout=None, headers=None):
        self.requests.append((url, dict(data or {})))
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        return self.responses.pop(0)


class AuthTests(unittest.TestCase):
    def test_jwt_and_identity(self):
        work_token = jwt({"oid": OID, "tid": TID, "preferred_username": "a@example.com", "name": "A Person"})
        claims = decode_jwt_unverified(work_token)
        self.assertEqual(detect_profile(claims), "work")
        ident = account_from_claims(claims)
        self.assertEqual(ident["email"], "a@example.com")
        self.assertEqual(ident["name"], "A Person")
        self.assertEqual(detect_profile({"tid": CONSUMER_TENANT}), "personal")
        self.assertEqual(detect_profile({}, "personal"), "personal")
        self.assertEqual(decode_jwt_unverified("opaque"), {})
        msa = account_from_claims({"name": "Person", "unique_name": "live.com#person@example.com"})
        self.assertEqual(msa["email"], "person@example.com")

    def test_token_store_roundtrip_and_permissions(self):
        with tempfile.TemporaryDirectory() as td:
            record = {"refresh_token": "r", "access_token": "a", "expires_at": int(time.time()) + 5000, "profile": "work", "account": {"name": "Test"}}
            path = save_tokens(record, td)
            self.assertEqual(load_tokens(td), record)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(Path(td).stat().st_mode), 0o700)

    def test_device_login_work_flow(self):
        focus_access = jwt({"oid": OID, "tid": TID, "name": "Test User", "upn": "test@example.com"})
        focus_id = jwt({"name": "Test User", "preferred_username": "test@example.com", "tid": TID})
        copilot_access = jwt({"oid": OID, "tid": TID, "name": "Test User", "preferred_username": "test@example.com", "exp": int(time.time()) + 4000})
        session = FakeSession([
            FakeResponse(200, {"device_code": "device-secret-1", "user_code": "ABCD-1234", "verification_uri": "https://login.microsoft.com/device", "expires_in": 900, "interval": 1}),
            FakeResponse(400, {"error": "authorization_pending"}),
            FakeResponse(200, {"access_token": focus_access, "refresh_token": "foci-rt", "id_token": focus_id, "expires_in": 4000, "scope": "openid profile"}),
            FakeResponse(200, {"access_token": copilot_access, "refresh_token": "copilot-rt", "expires_in": 4000}),
        ])
        seen = {}
        with tempfile.TemporaryDirectory() as td:
            record = device_login(
                "work", home=td, session=session, sleep=lambda _s: None,
                on_code=lambda info, boot: seen.update(info=info, boot=boot.key),
            )
            self.assertEqual(seen["info"]["user_code"], "ABCD-1234")
            self.assertEqual(seen["boot"], "office")
            self.assertEqual(record["profile"], "work")
            self.assertEqual(record["refresh_token"], "copilot-rt")
            self.assertEqual(record["account"]["email"], "test@example.com")
            self.assertEqual(record["bootstrap"], "office")
            self.assertEqual(load_tokens(td)["refresh_token"], "copilot-rt")
        self.assertEqual(len(session.requests), 4)
        # The Copilot redemption must use the web client and the Sydney scopes.
        url, data = session.requests[-1]
        self.assertIn("oauth2/v2.0/token", url)
        self.assertEqual(data["client_id"], "c0ab8ce9-e9a0-42e7-b064-33d422df41f1")
        self.assertEqual(data["grant_type"], "refresh_token")
        self.assertEqual(data["refresh_token"], "foci-rt")
        self.assertIn("substrate.office.com/sydney/M365Chat.Read", data["scope"])

    def test_device_login_personal_uses_office_graph_bootstrap(self):
        focus_id = jwt({"name": "Personal User", "preferred_username": "person@example.com", "tid": CONSUMER_TENANT})
        copilot_access = jwt({"oid": OID, "tid": CONSUMER_TENANT, "name": "Personal User", "preferred_username": "person@example.com"})
        session = FakeSession([
            FakeResponse(200, {"device_code": "device-secret-2", "user_code": "PERSONAL", "verification_uri": "https://login.microsoft.com/device", "expires_in": 900, "interval": 1}),
            FakeResponse(200, {"access_token": jwt({"tid": CONSUMER_TENANT}), "refresh_token": "foci-personal-rt", "id_token": focus_id, "expires_in": 3600}),
            FakeResponse(200, {"access_token": copilot_access, "refresh_token": "copilot-personal-rt", "expires_in": 3600}),
        ])
        with tempfile.TemporaryDirectory() as td:
            record = device_login("personal", home=td, session=session, sleep=lambda _s: None)
            self.assertEqual(record["profile"], "personal")
            self.assertEqual(record["bootstrap"], "office-graph")
            self.assertEqual(record["account"]["email"], "person@example.com")
        self.assertEqual(session.requests[0][1]["client_id"], "d3590ed6-52b3-4102-aeff-aad2292ab01c")
        self.assertIn("graph.microsoft.com/User.Read", session.requests[0][1]["scope"])
        self.assertEqual(session.requests[1][1]["client_id"], "d3590ed6-52b3-4102-aeff-aad2292ab01c")

    def test_browser_login_personal_shell_flow(self):
        attempt = begin_browser_login("personal")
        self.assertIn("client_id=4765445b-32c6-49b0-83e6-1d93765276ca", attempt.url)
        self.assertIn("landingv2", attempt.url)
        self.assertEqual(attempt.verifier, "")
        access = "opaque.jwe.parts.here.x"
        id_token = jwt({"oid": OID, "tid": CONSUMER_TENANT, "name": "Family User", "preferred_username": "person@example.com"})
        callback = f"https://copilot.cloud.microsoft/landingv2?code=auth-code-1&state={attempt.state}"
        self.assertEqual(parse_callback_url(callback, attempt.state), "auth-code-1")
        with self.assertRaises(AuthError):
            parse_callback_url(callback, "wrong-state")
        session = FakeSession([
            FakeResponse(200, {"access_token": jwt({"oid": OID, "tid": CONSUMER_TENANT}), "refresh_token": "shell-rt", "id_token": id_token, "expires_in": 3600}),
            FakeResponse(200, {"access_token": access, "refresh_token": "broker-rt", "expires_in": 28799}),
        ])
        with tempfile.TemporaryDirectory() as td:
            record = complete_browser_login(callback, attempt, "personal", home=td, session=session)
            self.assertEqual(record["profile"], "personal")
            self.assertEqual(record["bootstrap"], "browser-shell")
            self.assertEqual(record["refresh_mode"], "broker")
            self.assertEqual(record["account"]["email"], "person@example.com")
            self.assertEqual(record["account"]["oid"], OID)
            self.assertEqual(record["account"]["chathub_tid"], "84df9e7f-e9f6-40af-b435-aaaaaaaaaaaa")
            self.assertEqual(load_tokens(td)["refresh_token"], "broker-rt")
        first_url, first_data = session.requests[0]
        self.assertEqual(first_data["client_id"], "4765445b-32c6-49b0-83e6-1d93765276ca")
        self.assertEqual(first_data["grant_type"], "authorization_code")
        self.assertEqual(first_data["code"], "auth-code-1")
        self.assertIn(CONSUMER_TENANT, first_url)
        self.assertNotIn("redirect_uri", first_data)
        url, data = session.requests[-1]
        self.assertIn("brk_client_id=4765445b-32c6-49b0-83e6-1d93765276ca", url)
        self.assertEqual(data["client_id"], "c0ab8ce9-e9a0-42e7-b064-33d422df41f1")
        self.assertEqual(data["refresh_token"], "shell-rt")
        self.assertIn("sydney/v2/.default", data["scope"])

    def test_parse_callback_accepts_form_body_curl_and_bare_code(self):
        # landingv2 form body: code is in the POST data, not the URL
        body = "id_token=eyJ.fake.sig&code=M.C508_fake_long_code_value%5Ewith%21symbols-xyz&state=st-1"
        self.assertEqual(parse_callback_url(body, "st-1"), "M.C508_fake_long_code_value^with!symbols-xyz")
        # Whole curl command as copied from DevTools on Windows (^ escapes)
        curl = 'curl --url ^"https://copilot.cloud.microsoft/landingv2^" ^\n  --data-raw ^"id_token=eyJ.fake.sig&code=M.C508_fake_long_code_value%5Ewith%21symbols-xyz&state=st-1^" ^\n  -H ^"content-type: application/x-www-form-urlencoded^"'
        self.assertEqual(parse_callback_url(curl, "st-1"), "M.C508_fake_long_code_value^with!symbols-xyz")
        # Bare code value alone
        self.assertEqual(parse_callback_url("M.C508_fake_long_code_value%5Ewith%21symbols-xyz"), "M.C508_fake_long_code_value^with!symbols-xyz")
        with self.assertRaises(AuthError):
            parse_callback_url(body, "wrong-state")
        with self.assertRaises(AuthError):
            parse_callback_url("https://copilot.cloud.microsoft/landingv2")

    def test_browser_login_work_pkce_attempt(self):
        attempt = begin_browser_login("work")
        self.assertIn("client_id=c0ab8ce9-e9a0-42e7-b064-33d422df41f1", attempt.url)
        self.assertIn("code_challenge=", attempt.url)
        self.assertIn("nativeclient", attempt.url)
        self.assertTrue(attempt.verifier)

    def test_missing_refresh_token_reports_clear_error(self):
        session = FakeSession([
            FakeResponse(200, {"device_code": "device-secret-3", "user_code": "X", "verification_uri": "u", "expires_in": 900, "interval": 1}),
            FakeResponse(200, {"access_token": "opaque", "id_token": "id", "scope": "openid profile"}),
        ])
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(AuthError) as caught:
                device_login("personal", home=td, session=session, sleep=lambda _s: None)
            self.assertIn("did not return a refresh token", str(caught.exception))

    def test_refresh_rotates_and_persists(self):
        with tempfile.TemporaryDirectory() as td:
            old = {"refresh_token": "old", "access_token": "old-access", "expires_at": int(time.time()) - 10, "profile": "work", "account": {"name": "T", "email": "t@example.com"}}
            save_tokens(old, td)
            new_access = jwt({"oid": OID, "tid": TID, "exp": int(time.time()) + 3600})
            session = FakeSession([FakeResponse(200, {"access_token": new_access, "refresh_token": "rotated", "expires_in": 3600})])
            manager = AuthManager(home=td, session=session)
            token, record = manager.get_access_token()
            self.assertEqual(token, new_access)
            self.assertEqual(record["refresh_token"], "rotated")
            self.assertEqual(load_tokens(td)["refresh_token"], "rotated")
            self.assertEqual(manager.status()["profile"], "work")

    def test_personal_broker_refresh(self):
        with tempfile.TemporaryDirectory() as td:
            old = {
                "refresh_token": "shell-rt", "access_token": "old-jwe", "expires_at": int(time.time()) - 10,
                "profile": "personal", "bootstrap": "browser-capture", "refresh_mode": "broker",
                "account": {"name": "Family User", "email": "person@example.com", "oid": OID, "tid": CONSUMER_TENANT, "chathub_tid": "84df9e7f-e9f6-40af-b435-aaaaaaaaaaaa"},
            }
            save_tokens(old, td)
            new_access = jwt({"exp": int(time.time()) + 28799})
            session = FakeSession([FakeResponse(200, {"access_token": new_access, "refresh_token": "rotated-broker-rt", "expires_in": 28799})])
            manager = AuthManager(home=td, session=session)
            token, record = manager.get_access_token()
            self.assertEqual(token, new_access)
            self.assertEqual(record["refresh_token"], "rotated-broker-rt")
            self.assertEqual(record["account"]["chathub_tid"], "84df9e7f-e9f6-40af-b435-aaaaaaaaaaaa")
            self.assertEqual(record["profile"], "personal")
        url, data = session.requests[-1]
        self.assertIn(CONSUMER_TENANT, url)
        self.assertIn("brk_client_id=4765445b-32c6-49b0-83e6-1d93765276ca", url)
        self.assertEqual(data["redirect_uri"], "brk-multihub://outlook.office.com")
        self.assertIn("sydney/v2/.default", data["scope"])
        self.assertEqual(data["refresh_token"], "shell-rt")

    def test_invalid_grant_becomes_expired_error(self):
        with tempfile.TemporaryDirectory() as td:
            save_tokens({"refresh_token": "dead", "access_token": "x", "expires_at": 0, "profile": "work", "account": {}}, td)
            manager = AuthManager(home=td, session=FakeSession([FakeResponse(400, {"error": "invalid_grant"})]))
            with self.assertRaises(AuthExpiredError):
                manager.get_access_token()
            self.assertTrue(manager.logout())
            self.assertFalse(token_store_path(td).exists())


if __name__ == "__main__":
    unittest.main()
