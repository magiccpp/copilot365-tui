import json
import unittest
from urllib.parse import parse_qs, urlparse

from copilot_tui.errors import AuthExpiredError, CopilotConnectionError, CopilotError
from copilot_tui.history import (
    chat_title,
    conversation_messages,
    fetch_conversation,
    format_time,
    is_visible_message,
    list_chats,
)

OID = "11111111-1111-1111-1111-111111111111"
TID = "22222222-2222-4222-8222-222222222222"
TOKEN = "opaque.jwe.token.value"


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


class FakeGetSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def get(self, url, headers=None, timeout=None):
        self.requests.append((url, dict(headers or {})))
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class HistoryTests(unittest.TestCase):
    def test_list_chats_paginates_and_sends_account_headers(self):
        session = FakeGetSession([
            FakeResponse(200, {"chats": [
                {"conversationId": "c1", "chatName": "First", "createTimeUtc": 1797671291070},
                {"conversationId": "c2", "chatName": "Second"},
            ], "syncState": "state-1"}),
            FakeResponse(200, {"chats": [
                {"conversationId": "c2", "chatName": "Second"},
                {"conversationId": "c3", "chatName": "Third"},
            ], "syncState": "state-1"}),  # no progress -> loop stops
        ])
        chats = list_chats(TOKEN, OID, TID, "personal", session=session)
        self.assertEqual([c["conversationId"] for c in chats], ["c1", "c2", "c3"])
        self.assertEqual(len(session.requests), 2)
        url1, headers1 = session.requests[0]
        url2, _ = session.requests[1]
        self.assertIn("/m365Copilot/GetChats?request=", url1)
        self.assertIn("variants=", url1)
        self.assertNotIn(TOKEN, url1)
        self.assertEqual(headers1["authorization"], f"Bearer {TOKEN}")
        self.assertEqual(headers1["x-scenario"], "OfficeWebPaidConsumerCopilot")
        self.assertEqual(headers1["x-anchormailbox"], f"Oid:{OID}@{TID}")
        self.assertEqual(headers1["x-routingparameter-sessionkey"], OID)
        q1 = parse_qs(urlparse(url1).query)
        req1 = json.loads(q1["request"][0])
        self.assertEqual(req1["source"], "officeweb")
        self.assertEqual(req1["threadType"], "bizchat")
        self.assertEqual(req1["MaxReturnedChatsCount"], 50)
        self.assertNotIn("syncState", req1)
        q2 = parse_qs(urlparse(url2).query)
        req2 = json.loads(q2["request"][0])
        self.assertEqual(req2["syncState"], "state-1")

    def test_work_tier_uses_work_scenario_and_limit(self):
        session = FakeGetSession([FakeResponse(200, {"chats": [
            {"conversationId": str(i), "chatName": f"C{i}"} for i in range(5)
        ]})])
        chats = list_chats(TOKEN, OID, TID, "work", session=session, max_chats=2)
        self.assertEqual(len(chats), 2)
        self.assertEqual(session.requests[0][1]["x-scenario"], "officeweb")

    def test_work_scenario_falls_back_on_403(self):
        session = FakeGetSession([
            FakeResponse(403, {}),
            FakeResponse(200, {"chats": [{"conversationId": "w1", "chatName": "Work chat"}]}),
        ])
        chats = list_chats(TOKEN, OID, TID, "work", session=session)
        self.assertEqual(chats[0]["conversationId"], "w1")
        self.assertEqual(session.requests[0][1]["x-scenario"], "officeweb")
        self.assertEqual(session.requests[1][1]["x-scenario"], "OfficeWebIncludedCopilot")

    def test_fetch_conversation_and_message_filtering(self):
        session = FakeGetSession([FakeResponse(200, {
            "conversationId": "c1",
            "chatName": "Chat title",
            "messages": [
                {"author": "user", "text": "hello", "messageType": "Chat"},
                {"author": "system", "text": "hidden"},
                {"author": "bot", "messageType": "Suggestion", "text": "suggested"},
                {"author": "bot", "messageType": "Internal", "text": "internal"},
                {"author": "bot", "text": "  "},
                {"author": "api_tool", "messageType": "Context", "text": "tool ctx"},
                {"author": "bot", "text": "answer"},
            ],
        })])
        conv = fetch_conversation(TOKEN, OID, TID, "c1", "personal", session=session)
        msgs = conversation_messages(conv)
        self.assertEqual([(m["author"], m["text"]) for m in msgs], [("user", "hello"), ("bot", "answer")])
        url, headers = session.requests[0]
        self.assertIn("/m365Copilot/GetConversation?request=", url)
        req = json.loads(parse_qs(urlparse(url).query)["request"][0])
        self.assertEqual(req["conversationId"], "c1")
        self.assertEqual(req["source"], "officeweb")
        self.assertEqual(headers["authorization"], f"Bearer {TOKEN}")
        self.assertFalse(is_visible_message({"author": "system", "text": "x"}))
        self.assertFalse(is_visible_message({"author": "bot", "adaptiveCards": [{}]}))
        card_msg = {"author": "bot", "text": "", "adaptiveCards": [{"type": "AdaptiveCard", "body": [{"type": "TextBlock", "text": "Card answer"}]}]}
        self.assertTrue(is_visible_message(card_msg))
        from copilot_tui.history import message_text
        self.assertEqual(message_text(card_msg), "Card answer")
        self.assertEqual(message_text({"author": "user", "text": "  plain  "}), "plain")

    def test_errors_are_safe_and_typed(self):
        session = FakeGetSession([FakeResponse(401, {}), FakeResponse(403, {}), FakeResponse(500, {})])
        with self.assertRaises(AuthExpiredError):
            list_chats(TOKEN, OID, TID, "personal", session=session)
        with self.assertRaises(CopilotError):
            list_chats(TOKEN, OID, TID, "personal", session=session)
        with self.assertRaises(CopilotError):
            list_chats(TOKEN, OID, TID, "personal", session=session)
        import requests
        session = FakeGetSession([requests.ConnectionError("boom secret-token-url")])
        with self.assertRaises(CopilotConnectionError) as caught:
            list_chats(TOKEN, OID, TID, "personal", session=session)
        self.assertNotIn("secret-token-url", str(caught.exception))

    def test_title_and_time_helpers(self):
        self.assertEqual(chat_title({"chatName": "  My chat "}), "My chat")
        self.assertEqual(chat_title({"preview": "preview text"}), "preview text")
        self.assertEqual(chat_title({}), "(untitled chat)")
        self.assertTrue(format_time(1797671291070).startswith("20"))
        self.assertTrue(format_time("2026-12-19T10:00:00Z"))
        self.assertEqual(format_time(None), "")


if __name__ == "__main__":
    unittest.main()
