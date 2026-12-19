import asyncio
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from copilot_tui import chatstore
from copilot_tui.cli import main
from copilot_tui.errors import CopilotConnectionError, CopilotError
from copilot_tui.protocol import Conversation

try:
    import copilot_tui.app as app_module
    from copilot_tui.app import CopilotTuiApp
    from copilot_tui.auth import AuthManager
    from copilot_tui.client import TurnResult
except Exception:  # textual missing: the store tests still run
    app_module = None


def read_lines(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]


class ChatStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "state"
        self._old = os.environ.get("COPILOT_TUI_HOME")
        os.environ["COPILOT_TUI_HOME"] = str(self.home)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("COPILOT_TUI_HOME", None)
        else:
            os.environ["COPILOT_TUI_HOME"] = self._old
        self._tmp.cleanup()

    def test_nothing_written_before_first_prompt_then_contract_lines(self):
        conv = Conversation("conv-1", "sess-1", 0)
        log = chatstore.ChatLog.new(conv, "work")
        self.assertFalse((self.home / "chats").exists())
        log.add_prompt("When is the board meeting?")
        log.add_reply("On **Tuesday**.", Conversation("conv-1", "sess-1", 1))
        path = self.home / "chats" / "conv-1.jsonl"
        self.assertEqual(log.path, path)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        chat, prompt, reply = read_lines(path)
        self.assertEqual({k: chat[k] for k in ("type", "conversationId", "sessionId", "tier")},
                         {"type": "chat", "conversationId": "conv-1", "sessionId": "sess-1", "tier": "work"})
        self.assertRegex(chat["created"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual((prompt["type"], prompt["role"], prompt["text"]), ("message", "user", "When is the board meeting?"))
        self.assertEqual((reply["type"], reply["role"], reply["text"]), ("message", "assistant", "On **Tuesday**."))
        self.assertRegex(reply["time"], r"Z$")

    def test_load_round_trip_and_changed_wire_id_keeps_file_name(self):
        log = chatstore.ChatLog.new(Conversation("conv-1", "sess-1", 0), "personal")
        log.add_prompt("häj ☃")
        log.add_reply("one", Conversation("server-id", "sess-1", 1))  # Copilot answered with another id
        log.add_prompt("two?")
        log.add_reply("two", Conversation("server-id", "sess-1", 2))
        log.add_prompt("unanswered")
        self.assertEqual([p.name for p in (self.home / "chats").iterdir()], ["conv-1.jsonl"])
        lines = read_lines(log.path)
        self.assertEqual(lines[0]["conversationId"], "conv-1")
        self.assertEqual([l["type"] for l in lines], ["chat", "message", "message", "wire", "message", "message", "message"])
        with open(log.path, "a", encoding="utf-8") as fh:
            fh.write('{"type": "title", "title": "Snow"}\n{"type": "future"}\n{"torn')
        loaded = chatstore.load_chat("conv-1")
        self.assertEqual((loaded.conversation_id, loaded.tier, loaded.title), ("conv-1", "personal", "Snow"))
        self.assertEqual(loaded.conversation(), Conversation("server-id", "sess-1", 2))
        self.assertEqual([m["text"] for m in loaded.messages], ["häj ☃", "one", "two?", "two", "unanswered"])
        turns = chatstore.turns_from_messages(loaded.messages)
        self.assertEqual([(t["user"], t["answer"]) for t in turns], [("häj ☃", "one"), ("two?", "two"), ("unanswered", "")])
        loaded.add_prompt("three?")  # appends, no second chat line
        raw = log.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(sum('"type": "chat"' in line for line in raw), 1)
        self.assertEqual(raw[-2], '{"torn')  # the torn line is left alone
        self.assertEqual(json.loads(raw[-1])["text"], "three?")
        self.assertEqual(chatstore.load_chat("conv-1").messages[-1]["text"], "three?")

    def test_unknown_or_unsafe_id_is_an_error(self):
        for bad in ("nope", "../tokens", "a/b", "", ".hidden"):
            with self.assertRaises(chatstore.ChatStoreError):
                chatstore.load_chat(bad)
        self.assertEqual(main(["run", "--resume", "nope"]), 1)


@unittest.skipIf(app_module is None, "textual unavailable")
class ResumeAppTests(ChatStoreTests):
    def _app(self, resume=None):
        class FakeAuth(AuthManager):
            def __init__(self):
                pass

            def status(self):
                return {"account": "Test", "store": "/x", "expiresInSeconds": 3600}

            def get_access_token(self):
                return "tok", {"account": {"oid": "o", "tid": "t"}}

        return CopilotTuiApp(FakeAuth(), "work", resume=resume)

    def _drive(self, app, prompts, fake_stream):
        async def main():
            orig = app_module.stream_turn
            app_module.stream_turn = fake_stream
            try:
                async with app.run_test(size=(100, 30)) as pilot:
                    await pilot.pause()
                    self.shown_at_start = app.query_one("#transcript").source
                    for prompt in prompts:
                        await pilot.press(*prompt, "enter")
                        await app.workers.wait_for_complete()
                        await pilot.pause()
                    return app._render_transcript()
            finally:
                app_module.stream_turn = orig

        return asyncio.run(main())

    def test_tui_writes_chat_file_and_new_chat_starts_another(self):
        seen = []

        async def fake_stream(token, text, tier, conversation, **kwargs):
            seen.append((text, conversation))
            return TurnResult(text=f"re: {text}", conversation=Conversation(
                conversation.conversation_id, conversation.session_id, conversation.turns + 1))

        app = self._app()
        self._drive(app, ["one", "two", "/new", "three"], fake_stream)
        files = sorted((self.home / "chats").glob("*.jsonl"), key=lambda p: len(read_lines(p)))
        self.assertEqual(len(files), 2)
        short, full = (read_lines(p) for p in files)
        self.assertEqual([(l.get("role"), l.get("text")) for l in full[1:]],
                         [("user", "one"), ("assistant", "re: one"), ("user", "two"), ("assistant", "re: two")])
        self.assertEqual(full[0]["conversationId"], files[1].stem)
        self.assertEqual(full[0]["conversationId"], seen[0][1].conversation_id)
        self.assertEqual([c.turns for _, c in seen], [0, 1, 0])
        self.assertEqual([l.get("text") for l in short[1:]], ["three", "re: three"])

    def _stored(self):
        log = chatstore.ChatLog.new(Conversation("conv-9", "sess-9", 0), "work")
        log.add_prompt("old question")
        log.add_reply("old answer", Conversation("conv-9", "sess-9", 1))
        return chatstore.load_chat("conv-9")

    def test_resume_shows_messages_and_continues_same_ids(self):
        seen = []

        async def fake_stream(token, text, tier, conversation, **kwargs):
            seen.append(conversation)
            return TurnResult(text="new answer", conversation=Conversation(
                conversation.conversation_id, conversation.session_id, conversation.turns + 1))

        rendered = self._drive(self._app(self._stored()), ["next"], fake_stream)
        # the saved messages are on screen as soon as the window opens
        self.assertIn("old question", self.shown_at_start)
        self.assertIn("old answer", self.shown_at_start)
        self.assertIn("old question", rendered)
        self.assertIn("old answer", rendered)
        self.assertIn("new answer", rendered)
        self.assertEqual(seen, [Conversation("conv-9", "sess-9", 1)])  # turns > 0: isStartOfSession=false
        lines = read_lines(self.home / "chats" / "conv-9.jsonl")
        self.assertEqual([l.get("text") for l in lines[1:]], ["old question", "old answer", "next", "new answer"])
        self.assertEqual(chatstore.load_chat("conv-9").conversation().turns, 2)

    def test_resume_of_forgotten_conversation_goes_on_as_new_chat_in_same_file(self):
        seen = []

        async def fake_stream(token, text, tier, conversation, **kwargs):
            seen.append(conversation)
            if conversation.conversation_id == "conv-9":
                raise CopilotError("InvalidRequest")
            return TurnResult(text="fresh answer", conversation=Conversation(
                conversation.conversation_id, conversation.session_id, 1))

        rendered = self._drive(self._app(self._stored()), ["next", "more"], fake_stream)
        self.assertIn("no longer knows this conversation", rendered)
        self.assertIn("old answer", rendered)
        self.assertIn("fresh answer", rendered)
        self.assertEqual(len(seen), 3)
        self.assertEqual(seen[1].turns, 0)
        self.assertNotEqual(seen[1].conversation_id, "conv-9")
        self.assertEqual(seen[2].conversation_id, seen[1].conversation_id)
        self.assertEqual([p.name for p in (self.home / "chats").iterdir()], ["conv-9.jsonl"])
        lines = read_lines(self.home / "chats" / "conv-9.jsonl")
        self.assertEqual(lines[0]["conversationId"], "conv-9")
        self.assertEqual([l["type"] for l in lines], ["chat", "message", "message", "message", "message", "wire", "message", "message"])
        again = chatstore.load_chat("conv-9")
        self.assertEqual(again.conversation(), Conversation(seen[1].conversation_id, seen[1].session_id, 2))

    def test_connection_error_on_resume_does_not_restart_the_chat(self):
        seen = []

        async def fake_stream(token, text, tier, conversation, **kwargs):
            seen.append(conversation)
            raise CopilotConnectionError("network down")

        rendered = self._drive(self._app(self._stored()), ["next"], fake_stream)
        self.assertEqual(len(seen), 1)
        self.assertIn("network down", rendered)
        self.assertNotIn("no longer knows", rendered)


if __name__ == "__main__":
    unittest.main()
