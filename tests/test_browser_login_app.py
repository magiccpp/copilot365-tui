import unittest

try:
    import copilot_tui.app as app_module
    from copilot_tui.app import BrowserLoginApp
    from textual.widgets import Button, Input, Static
except Exception as exc:  # textual not installed in some offline envs
    app_module = None
    raise unittest.SkipTest(f"textual unavailable: {exc}")


class BrowserLoginAppTests(unittest.TestCase):
    def test_open_authorize_url_wsl_branch(self):
        calls = []
        orig_wsl = app_module._is_wsl
        orig_popen = app_module.subprocess.Popen
        orig_platform = app_module.sys.platform
        try:
            app_module._is_wsl = lambda: True
            app_module.sys.platform = "linux"
            app_module.subprocess.Popen = lambda args, **kw: calls.append(args)
            how = app_module.open_authorize_url("https://login.microsoftonline.com/common/oauth2/v2.0/authorize?x=1")
            self.assertIn("WSL", how)
            self.assertEqual(calls[0][0], "rundll32.exe")
            self.assertIn("url.dll,FileProtocolHandler", calls[0][1])
        finally:
            app_module._is_wsl = orig_wsl
            app_module.subprocess.Popen = orig_popen
            app_module.sys.platform = orig_platform


    def test_pilot_submit_empty_then_fake_exchange(self):
        import asyncio

        async def run():
            calls = []
            original = app_module.complete_browser_login
            app_module.complete_browser_login = lambda cb, attempt, profile: calls.append((cb, profile)) or {}
            try:
                app = BrowserLoginApp("personal")
                async with app.run_test() as pilot:
                    await pilot.pause()
                    self.assertIsNotNone(app.query_one("#callback", Input))
                    self.assertIsNotNone(app.query_one("#login-send", Button))
                    self.assertIsNotNone(app.query_one("#login-open", Button))
                    self.assertIsNotNone(app.query_one("#login-copy", Button))
                    # Empty submit: guidance, no exchange attempt.
                    await pilot.click("#login-send")
                    await pilot.pause()
                    status = app.query_one("#login-status", Static)
                    self.assertIn("Paste", str(status.render()))
                    self.assertEqual(calls, [])
                    # Filled submit (Enter in the input): exchanges once (fake) and exits.
                    inp = app.query_one("#callback", Input)
                    inp.focus()
                    inp.value = "https://login.microsoftonline.com/common/oauth2/nativeclient?code=x&state=y"
                    await pilot.press("enter")
                    await pilot.pause(0.6)
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0][1], "personal")
                    self.assertFalse(app.is_running)
            finally:
                app_module.complete_browser_login = original

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
