import asyncio
import unittest

try:
    from copilot_tui.app import Composer, CopilotTuiApp
    from copilot_tui.auth import AuthManager
    from textual.widgets import OptionList
except Exception as exc:
    raise unittest.SkipTest(f"textual unavailable: {exc}")


class FakeAuth(AuthManager):
    def __init__(self):
        pass

    def status(self):
        return {"account": "Test", "email": "t@example.com", "store": "/tmp/x", "expiresInSeconds": 3600}

    def get_access_token(self):
        return "tok", {"account": {"oid": "o", "tid": "t"}}


class ChatsPickerTests(unittest.TestCase):
    def test_chats_picker_cursor_select_opens_chat_and_escape_closes(self):
        import copilot_tui.app as app_module

        async def run():
            calls = []
            orig_list = app_module.account_history.list_chats
            orig_fetch = app_module.account_history.fetch_conversation
            app_module.account_history.list_chats = lambda token, oid, tid, tier: calls.append(("list", token, oid, tid, tier)) or [
                {"conversationId": "conv-1", "chatName": "Saved one", "createTimeUtc": 1797671291070},
                {"conversationId": "conv-2", "chatName": "Saved two"},
            ]

            def fake_fetch(token, oid, tid, cid, tier):
                calls.append(("show", cid))
                return {
                    "conversationId": cid,
                    "chatName": "Saved one" if cid == "conv-1" else "Saved two",
                    "messages": [
                        {"author": "user", "text": "old question"},
                        {"author": "bot", "text": "old answer " + cid},
                    ],
                }

            app_module.account_history.fetch_conversation = fake_fetch
            try:
                app = CopilotTuiApp(FakeAuth(), "personal")
                async with app.run_test() as pilot:
                    await pilot.pause()
                    box = app.query_one("#prompt", Composer)
                    picker = app.query_one("#chat-picker", OptionList)
                    box.focus()
                    box.text = "/chats"
                    await pilot.press("enter")
                    await pilot.pause(0.4)
                    self.assertTrue(picker.display)
                    self.assertEqual(picker.option_count, 2)
                    self.assertEqual(app.account_chats[0]["conversationId"], "conv-1")
                    # Move cursor down to the second chat and select it with Enter.
                    await pilot.press("down")
                    await pilot.pause(0.1)
                    await pilot.press("enter")
                    await pilot.pause(0.4)
                    self.assertFalse(picker.display)
                    self.assertEqual(app.viewed_chat["conversationId"], "conv-2")
                    rendered = app._render_transcript()
                    self.assertIn("Saved chat: Saved two", rendered)
                    self.assertIn("old answer conv-2", rendered)
                    composer = app.query_one("#composer")
                    self.assertLessEqual(composer.region.y + composer.region.height, app.size.height)
                    self.assertEqual(composer.region.height, 3)
                    self.assertEqual(calls[0][0], "list")
                    self.assertEqual(calls[1], ("show", "conv-2"))
                    self.assertEqual(calls[0][1:], ("tok", "o", "t", "personal"))
                    # Reopen picker and cancel with Escape; nothing loads.
                    box.focus()
                    box.text = "/chats"
                    await pilot.press("enter")
                    await pilot.pause(0.4)
                    self.assertTrue(picker.display)
                    await pilot.press("escape")
                    await pilot.pause(0.1)
                    self.assertFalse(picker.display)
                    self.assertEqual(len(calls), 3)  # list again, no new fetch
            finally:
                app_module.account_history.list_chats = orig_list
                app_module.account_history.fetch_conversation = orig_fetch

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
