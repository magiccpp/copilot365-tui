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


if __name__ == "__main__":
    unittest.main()
