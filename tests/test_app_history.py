import asyncio
import unittest

try:
    from copilot_tui.app import Composer, CopilotTuiApp
    from copilot_tui.auth import AuthManager
except Exception as exc:
    raise unittest.SkipTest(f"textual unavailable: {exc}")


class FakeAuth(AuthManager):
    def __init__(self):
        pass

    def status(self):
        return {"account": "Test", "email": "t@example.com", "store": "/tmp/x", "expiresInSeconds": 3600}

    def get_access_token(self):
        return "tok", {"account": {"oid": "o", "tid": "t"}}


class HistoryCommandTests(unittest.TestCase):
    def test_slash_history_lists_turns_and_empty_state(self):
        async def run():
            app = CopilotTuiApp(FakeAuth(), "personal")
            async with app.run_test() as pilot:
                await pilot.pause()
                app.turns = [
                    {"user": "What is 2+2?", "answer": "4", "status": ""},
                    {"user": "And times 10?", "answer": "40", "status": ""},
                ]
                box = app.query_one("#prompt", Composer)
                box.focus()
                box.text = "/history"
                await pilot.press("enter")
                await pilot.pause(0.3)
                msg = app.system_messages[-1]
                self.assertIn("History", msg)
                self.assertIn("What is 2+2?", msg)
                self.assertIn("Copilot: 40", msg)
                app.turns = []
                box.focus()
                box.text = "/history"
                await pilot.press("enter")
                await pilot.pause(0.3)
                self.assertIn("No history", app.system_messages[-1])

        asyncio.run(run())

    def test_chats_and_open_commands_load_account_history(self):
        import copilot_tui.app as app_module

        async def run():
            calls = []
            orig_list = app_module.account_history.list_chats
            orig_fetch = app_module.account_history.fetch_conversation
            app_module.account_history.list_chats = lambda token, oid, tid, tier: calls.append(("list", token, oid, tid, tier)) or [
                {"conversationId": "conv-1", "chatName": "Saved one", "createTimeUtc": 1797671291070},
                {"conversationId": "conv-2", "chatName": "Saved two"},
            ]
            app_module.account_history.fetch_conversation = lambda token, oid, tid, cid, tier: calls.append(("show", cid)) or {
                "conversationId": cid,
                "chatName": "Saved one",
                "messages": [
                    {"author": "user", "text": "old question"},
                    {"author": "bot", "text": "old answer"},
                ],
            }
            try:
                app = CopilotTuiApp(FakeAuth(), "personal")
                async with app.run_test() as pilot:
                    await pilot.pause()
                    box = app.query_one("#prompt", Composer)
                    box.focus()
                    box.text = "/chats"
                    await pilot.press("enter")
                    await pilot.pause(0.4)
                    self.assertIn("Saved chats", app.system_messages[-1])
                    self.assertIn("Saved one", app.system_messages[-1])
                    self.assertEqual(app.account_chats[0]["conversationId"], "conv-1")
                    box.focus()
                    box.text = "/open 1"
                    await pilot.press("enter")
                    await pilot.pause(0.4)
                    self.assertEqual(app.viewed_chat["conversationId"], "conv-1")
                    rendered = app._render_transcript()
                    self.assertIn("Saved chat: Saved one", rendered)
                    self.assertIn("old answer", rendered)
                    self.assertEqual(calls[0][0], "list")
                    self.assertEqual(calls[1], ("show", "conv-1"))
                    self.assertEqual(calls[0][1:], ("tok", "o", "t", "personal"))
            finally:
                app_module.account_history.list_chats = orig_list
                app_module.account_history.fetch_conversation = orig_fetch

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
