import asyncio
import unittest

try:
    from textual.widgets import Static

    from copilot_tui.app import Composer, CopilotTuiApp
    from copilot_tui.auth import AuthManager
except Exception as exc:
    raise unittest.SkipTest(f"textual unavailable: {exc}")


class FakeAuth(AuthManager):
    def __init__(self):
        pass

    def status(self):
        return {"account": "Test", "email": "t@example.com", "store": "/x", "expiresInSeconds": 3600}


def piloted(test, vim=None):
    async def main():
        app = CopilotTuiApp(FakeAuth(), "work")
        async with app.run_test(size=(120, 30)) as pilot:
            prompt = app.query_one("#prompt", Composer)
            if vim is not None:
                prompt.set_vim(vim)
            await pilot.pause()
            await test(app, pilot, prompt)

    asyncio.run(main())


class ComposerVimTests(unittest.TestCase):
    def test_modal_editing_in_the_prompt_box(self):
        async def test(app, pilot, prompt):
            hint = lambda: str(app.query_one("#hint", Static).render())  # noqa: E731
            self.assertIn("-- INSERT --", hint())
            await pilot.press(*"hello brave world")
            self.assertEqual(prompt.text, "hello brave world")
            await pilot.press("escape")
            await pilot.pause()
            self.assertIn("-- NORMAL --", hint())
            self.assertEqual(prompt.cursor_location, (0, 16))
            # normal-mode letters are commands, never text
            await pilot.press("0", "w")
            self.assertEqual(prompt.cursor_location, (0, 6))
            await pilot.press("d")
            await pilot.pause()
            self.assertIn("-- NORMAL -- d", hint())
            await pilot.press("w")
            self.assertEqual(prompt.text, "hello world")
            await pilot.press("u")
            self.assertEqual(prompt.text, "hello brave world")
            await pilot.press("ctrl+r")
            self.assertEqual(prompt.text, "hello world")
            # change word, typed text goes through the widget, then repeat
            await pilot.press("0", "c", "w", *"bye", "escape", "w", ".")
            self.assertEqual(prompt.text, "bye bye")
            # open a line below and type; A appends
            await pilot.press("o", *"two", "escape", "g", "g", "A", "!", "escape")
            self.assertEqual(prompt.text, "bye bye!\ntwo")
            # visual selection is shown in the widget and can be deleted
            await pilot.press("0", "v", "e")
            await pilot.pause()
            self.assertIn("-- VISUAL --", hint())
            self.assertEqual(prompt.selected_text, "bye")
            await pilot.press("d")
            self.assertEqual(prompt.text, " bye!\ntwo")
            await pilot.press("j", "d", "d", "y", "y", "p")
            self.assertEqual(prompt.text, " bye!\n bye!")

        piloted(test)

    def test_enter_sends_from_normal_mode_and_resets_to_insert(self):
        async def test(app, pilot, prompt):
            sent = []

            async def fake_begin(text):
                sent.append(text)

            app._begin_turn = fake_begin
            await pilot.press(*"hi there", "escape", "x", "enter")
            await pilot.pause()
            self.assertEqual(sent, ["hi ther"])
            self.assertEqual(prompt.text, "")
            self.assertEqual(prompt.vim.mode, "insert")
            await pilot.press(*"/vim", "enter")
            await pilot.pause()
            self.assertFalse(prompt.vim_enabled)
            await pilot.press(*"jk", "escape", *"dd")
            self.assertEqual(prompt.text, "jkdd")

        piloted(test)

    def test_plain_mode_and_newlines(self):
        async def test(app, pilot, prompt):
            await pilot.press(*"ab", "escape", *"dd", "ctrl+j", "x")
            self.assertEqual(prompt.text, "abdd\nx")
            self.assertNotIn("--", str(app.query_one("#hint", Static).render()))

        piloted(test, vim=False)

        async def test_vim(app, pilot, prompt):
            await pilot.press("a", "ctrl+j", "b", "escape", "k", "J")
            self.assertEqual(prompt.text, "a b")

        piloted(test_vim)


if __name__ == "__main__":
    unittest.main()
