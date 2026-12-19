import base64
import json
import unittest
from urllib.parse import parse_qs, urlparse

from copilot_tui.protocol import (
    Conversation,
    ENTERPRISE_OPTION_SETS,
    CONSUMER_OPTION_SETS,
    accumulate_answer,
    build_chat_invocation,
    build_ws_url,
    encode_frame,
    extract_progress_text,
    is_tool_progress_frame,
    parse_json_frame,
    result_error,
    split_frames,
)

OID = "11111111-1111-1111-1111-111111111111"
TID = "22222222-2222-4222-8222-222222222222"


def jwt(claims):
    def enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


TOKEN = jwt({"oid": OID, "tid": TID, "exp": 4102444800, "scp": "M365Chat.Read sydney.readwrite"})


def update_frame(text):
    return {"type": 1, "target": "update", "arguments": [{"messages": [{"author": "bot", "text": text}]}]}


class ProtocolTests(unittest.TestCase):
    def test_ws_url_work_and_personal_profiles(self):
        work = urlparse(build_ws_url(TOKEN, "work", "conv", "sess", "key"))
        self.assertEqual(work.scheme, "wss")
        self.assertEqual(work.netloc, "substrate.office.com")
        self.assertEqual(work.path, f"/m365Copilot/Chathub/{OID}@{TID}")
        q = parse_qs(work.query)
        self.assertEqual(q["agent"], ["work"])
        self.assertEqual(q["licenseType"], ["Premium"])
        self.assertEqual(q["scenario"], ["officeweb"])
        self.assertEqual(q["disableMemory"], ["1"])
        self.assertEqual(q["access_token"], [TOKEN])
        self.assertEqual(q["ConversationId"], ["conv"])
        self.assertEqual(q["X-SessionId"], ["sess"])
        personal = parse_qs(urlparse(build_ws_url(TOKEN, "personal", "c", "s", "k")).query)
        self.assertEqual(personal["agent"], ["web"])
        self.assertEqual(personal["licenseType"], ["Starter"])
        self.assertEqual(personal["scenario"], ["OfficeWebPaidConsumerCopilot"])

    def test_ws_url_opaque_token_uses_supplied_oid_tid(self):
        # Personal/consumer access tokens can be opaque JWE blobs.
        url = urlparse(build_ws_url("opaque.jwe.parts.here.x", "personal", "c", "s", "k", oid=OID, tid=TID))
        self.assertEqual(url.path, f"/m365Copilot/Chathub/{OID}@{TID}")
        with self.assertRaises(ValueError):
            build_ws_url("opaque.jwe.parts.here.x", "personal", "c", "s", "k")

    def test_invocation_profiles_and_message(self):
        work = build_chat_invocation("hello", "work", "c", "s", "k", "t", is_start_of_session=True)
        arg = work["arguments"][0]
        self.assertEqual(work["type"], 4)
        self.assertEqual(work["target"], "chat")
        self.assertEqual(arg["optionsSets"], ENTERPRISE_OPTION_SETS)
        self.assertIn("ReferencesListComplete", arg["allowedMessageTypes"])
        self.assertEqual(arg["message"]["text"], "hello")
        self.assertEqual(arg["message"]["requestId"], "k")
        self.assertEqual(arg["clientInfo"]["clientPlatform"], "mcmcopilot-web")
        self.assertTrue(arg["isStartOfSession"])
        self.assertEqual(arg["tone"], "Magic")
        self.assertEqual(arg["disconnectBehavior"], "continue")
        personal = build_chat_invocation("hi", "personal", "c", "s", "k", "t", is_start_of_session=False)
        parg = personal["arguments"][0]
        self.assertEqual(parg["optionsSets"], CONSUMER_OPTION_SETS)
        self.assertNotIn("find my files", parg["allowedMessageTypes"])
        self.assertFalse(parg["isStartOfSession"])

    def test_frames_and_snapshots(self):
        self.assertEqual(encode_frame({"type": 6}), '{"type":6}\x1e')
        frames, rest = split_frames('a\x1eb\x1epart')
        self.assertEqual(frames, ["a", "b"])
        self.assertEqual(rest, "part")
        self.assertEqual(parse_json_frame('{"x":1}'), {"x": 1})
        self.assertIsNone(parse_json_frame("not json"))
        self.assertEqual(accumulate_answer("", None), "")
        self.assertEqual(accumulate_answer("", update_frame("Hel")), "Hel")
        self.assertEqual(accumulate_answer("Hel", update_frame("Hello")), "Hello")
        self.assertEqual(accumulate_answer("Hello", update_frame("Hello")), "Hello")
        self.assertEqual(
            accumulate_answer("", {"type": 1, "target": "update", "arguments": [{"writeAtCursor": "A"}]}),
            "A",
        )
        self.assertEqual(
            accumulate_answer("A", {"type": 1, "target": "update", "arguments": [{"writeAtCursor": "B"}]}),
            "AB",
        )

    def test_progress_is_not_answer(self):
        progress = {"type": 1, "target": "update", "arguments": [{"writeAtCursor": "searching", "messages": [{"author": "bot", "messageType": "Progress", "text": "Searching…"}]}]}
        self.assertTrue(is_tool_progress_frame(progress))
        self.assertEqual(extract_progress_text(progress), "Searching…")
        self.assertEqual(accumulate_answer("answer", progress), "answer")
        self.assertFalse(is_tool_progress_frame(update_frame("done")))

    def test_result_errors(self):
        def final(value, error=None):
            return {"type": 2, "item": {"result": {"value": value, "error": error}}}
        self.assertIsNone(result_error(final("Success")))
        self.assertIn("rate-limit", result_error(final("Throttled")))
        self.assertIn("credits", result_error(final("OutOfCredits")))
        self.assertIn("licence", result_error(final("InvalidCopilotLicense")))
        self.assertIn("declined", result_error(final("Disengaged")))
        self.assertIsNone(result_error(update_frame("x")))

    def test_conversation_dataclass(self):
        c = Conversation("conv", "sess")
        self.assertEqual(c.turns, 0)
        self.assertEqual((c.conversation_id, c.session_id), ("conv", "sess"))


if __name__ == "__main__":
    unittest.main()
