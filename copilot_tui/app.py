"""Textual TUI for Microsoft 365 Copilot."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import Button, Input, Markdown, OptionList, Static, TextArea
from textual.widgets.option_list import Option
from textual.widgets.text_area import Selection

from .auth import AuthManager, begin_browser_login, complete_browser_login, save_auth_url
from .client import stream_turn
from . import chatstore
from . import history as account_history
from .errors import AuthError, CopilotConnectionError, CopilotError
from .protocol import Conversation
from . import vim as vim_modes
from .vim import VimEngine

CSS = """
Screen {
    background: #0b1220;
    color: #e2e8f0;
}
#topbar {
    height: 1;
    padding: 0 1;
    background: #1e293b;
    color: #93c5fd;
}
#transcript {
    height: 1fr;
    padding: 0 2;
    background: #0b1220;
    scrollbar-size: 1 1;
    overflow-y: auto;
    overflow-x: auto;
}
#composer {
    height: 3;
    padding: 0 1;
    background: #0f172a;
}
#prompt {
    width: 1fr;
    height: 3;
    border: none;
    padding: 0 1;
}
#send {
    width: 10;
    margin-left: 1;
}
#chat-picker {
    display: none;
    height: 12;
    margin: 0 1;
    border: solid #334155;
    background: #0f172a;
    color: #e2e8f0;
}
#hint {
    height: 1;
    padding: 0 1;
    background: #0f172a;
    color: #94a3b8;
}
"""

HELP_TEXT = (
    "Commands: /new starts a fresh chat; "
    "/chats opens a picker of saved chats from your Copilot account — move with ↑/↓, Enter opens read-only, Esc cancels; "
    "/open <number|id> loads a saved chat directly; "
    "/status shows the signed-in account, "
    "session expiry, and current chat id; /copy copies the last Copilot reply to the clipboard "
    "(OSC 52, works over SSH when the terminal allows it); /help shows this help; "
    "/quit or /exit leaves. "
    "/vim toggles Vim keys in the prompt box (on by default; COPILOT_TUI_VIM=0 disables). "
    "Ctrl+N = new chat, Ctrl+Q = quit. Enter sends a message; Shift+Enter inserts a newline. "
    "Prompt box Vim keys: Esc = normal mode, i/a/I/A/o/O = insert, h/j/k/l w/b/e 0/^/$ gg/G f/t/;/, % motions, "
    "d/c/y + motion or text object (iw, i\", i(, …), dd/cc/yy, x, r, ~, J, p/P, u, Ctrl+R, . repeat, v/V visual."
)


DEFAULT_HINT = "Enter send  ·  Shift+Enter new line  ·  Esc/i vim normal/insert  ·  Ctrl+N new chat  ·  Ctrl+Q quit  ·  /help"
SAVED_CHAT_HINT = "Saved chat — j/k scroll · Ctrl+D/U half-page · g/G top/bottom · i/Enter to prompt · Esc in normal mode back here"


class TranscriptView(Markdown):
    """Scrollable transcript with Vim-like navigation while focused."""

    can_focus = True
    BINDINGS = [
        Binding("j", "line_down", show=False),
        Binding("down", "line_down", show=False),
        Binding("k", "line_up", show=False),
        Binding("up", "line_up", show=False),
        Binding("pagedown", "page_down_view", show=False),
        Binding("space", "page_down_view", show=False),
        Binding("pageup", "page_up_view", show=False),
        Binding("b", "page_up_view", show=False),
        Binding("ctrl+d", "half_down", show=False),
        Binding("ctrl+u", "half_up", show=False),
        Binding("g", "top_view", show=False),
        Binding("G", "bottom_view", show=False),
        Binding("i", "insert_prompt", show=False),
        Binding("enter", "focus_prompt", show=False),
        Binding("escape", "focus_prompt", show=False),
    ]

    def action_line_down(self) -> None:
        self.scroll_down(animate=False)

    def action_line_up(self) -> None:
        self.scroll_up(animate=False)

    def action_page_down_view(self) -> None:
        self.scroll_page_down(animate=False)

    def action_page_up_view(self) -> None:
        self.scroll_page_up(animate=False)

    def action_half_down(self) -> None:
        self.scroll_relative(y=max(1, self.size.height // 2), animate=False)

    def action_half_up(self) -> None:
        self.scroll_relative(y=-max(1, self.size.height // 2), animate=False)

    def action_top_view(self) -> None:
        self.scroll_home(animate=False, y_axis=True)

    def action_bottom_view(self) -> None:
        self.scroll_end(animate=False, y_axis=True)

    def action_focus_prompt(self) -> None:
        self.app.query_one("#prompt", Composer).focus()

    def action_insert_prompt(self) -> None:
        prompt = self.app.query_one("#prompt", Composer)
        prompt.focus()
        prompt.start_insert()


def vim_enabled_by_default() -> bool:
    """Vim keys are on unless COPILOT_TUI_VIM is set to 0/off/false/no."""
    return os.environ.get("COPILOT_TUI_VIM", "1").strip().lower() not in ("0", "off", "false", "no")


class Composer(TextArea):
    """Multiline prompt with Vim-style modal editing.

    Insert mode: Enter submits, Shift+Enter (or Ctrl+J) inserts a newline,
    Esc switches to normal mode. Normal/visual mode keys are handled by
    :class:`copilot_tui.vim.VimEngine`; Enter still submits. With vim keys
    off the box behaves like a plain editor.
    """

    class Submitted(events.Event):
        """Posted when the user presses Enter to send the prompt."""

        ALLOW_SELECTOR_MATCH = {"control"}

        def __init__(self, control: Composer) -> None:
            super().__init__()
            self._control = control

        @property
        def control(self) -> Composer:
            return self._control

    class ModeChanged(events.Event):
        """Posted when the vim mode (or pending command) changes."""

    def __init__(self, *args: Any, vim: bool | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.vim_enabled = vim_enabled_by_default() if vim is None else vim
        self.vim = VimEngine()
        self._mode_shown = ""

    @property
    def mode_label(self) -> str:
        if not self.vim_enabled:
            return ""
        label = f"-- {self.vim.mode.upper()} --"
        return f"{label} {self.vim.pending}" if self.vim.pending else label

    def set_vim(self, enabled: bool) -> None:
        self.vim_enabled = enabled
        self.vim.reset()
        self.vim.load(self.text, self.cursor_location)
        self._mode_shown = self.mode_label
        self.post_message(self.ModeChanged())

    def start_insert(self) -> None:
        """Switch to insert mode at the cursor (like pressing ``i``)."""
        if self.vim_enabled and self.vim.mode != vim_modes.INSERT:
            self._pull()
            if self.vim.mode != vim_modes.NORMAL:
                self.vim.feed("escape")
            self.vim.feed("i")
            self._push()
            self._announce_mode()

    def clear(self) -> Any:
        self.vim.reset()
        self._announce_mode()
        return super().clear()

    def _announce_mode(self) -> None:
        if self.mode_label != self._mode_shown:
            self._mode_shown = self.mode_label
            self.post_message(self.ModeChanged())

    def _pull(self) -> None:
        """Bring the engine up to date with edits the widget made itself."""
        if self.text != self.vim.text:
            self.vim.load(self.text, self.cursor_location)
        elif self.vim.mode in (vim_modes.INSERT, vim_modes.NORMAL):
            self.vim.set_cursor(self.cursor_location)

    def _push(self) -> None:
        """Show the engine's buffer, cursor and selection in the widget."""
        if self.text != self.vim.text:
            self.load_text(self.vim.text)
        span = self.vim.selection()
        if span is None:
            self.cursor_location = self.vim.cursor
        elif self.vim.anchor is not None and self.vim.anchor > self.vim.cursor:
            self.selection = Selection(span[1], span[0])
        else:
            self.selection = Selection(span[0], span[1])
        self.scroll_cursor_visible()

    async def on_key(self, event: events.Key) -> None:
        token = event.character if event.is_printable and event.character else event.key
        insert = not self.vim_enabled or self.vim.mode == vim_modes.INSERT
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            self.post_message(self.Submitted(self))
            return
        if insert and event.key in ("shift+enter", "ctrl+j"):
            event.stop()
            event.prevent_default()
            self.insert("\n")
            self.vim.record_insert("ctrl+j")
            return
        if not self.vim_enabled:
            return
        if insert:
            if event.key == "escape":
                event.stop()
                event.prevent_default()
                self._pull()
                self.vim.leave_insert()
                self._push()
                self._announce_mode()
            else:
                self.vim.record_insert(token)
            return
        self._pull()
        handled = self.vim.feed(token)
        if handled or event.is_printable:
            event.stop()
            event.prevent_default()
        if handled:
            self._push()
            self._announce_mode()


class CopilotTuiApp(App[None]):
    TITLE = "Copilot 365 TUI"
    SUB_TITLE = "Microsoft 365 Copilot in your terminal"
    CSS = CSS
    BINDINGS = [
        Binding("ctrl+n", "new_chat", "New chat"),
        Binding("ctrl+q", "quit_app", "Quit"),
        Binding("escape", "close_chat_picker", "Close picker", show=False),
    ]

    def __init__(
        self,
        auth: AuthManager,
        tier: str,
        locale: str = "en-us",
        time_zone: str = "UTC",
        time_zone_offset: int = 0,
        resume: chatstore.ChatLog | None = None,
    ):
        super().__init__()
        self.auth = auth
        self.tier = tier
        self.locale = locale
        self.time_zone = time_zone
        self.time_zone_offset = time_zone_offset
        self._hint_base = DEFAULT_HINT
        self.conversation: Conversation | None = None
        self.turns: list[dict[str, Any]] = []
        self.system_messages: list[str] = []
        # Local chat file (see chatstore); None until the first prompt of a chat.
        self.chat_log: chatstore.ChatLog | None = None
        self._resume_unconfirmed = False
        if resume is not None:
            self.chat_log = resume
            self.conversation = resume.conversation()
            self.turns = chatstore.turns_from_messages(resume.messages)
            self._resume_unconfirmed = self.conversation.turns > 0
            self.system_messages.append(
                f"Resumed chat `{resume.conversation_id}` — {len(resume.messages)} saved messages."
            )
        self.account_chats: list[dict[str, Any]] = []
        self.viewed_chat: dict[str, Any] | None = None
        self._busy = False
        self._last_render = 0.0

    # ---------- layout ----------
    def _tier_label(self) -> str:
        return "Work / school · Work IQ" if self.tier == "work" else "Personal Microsoft account"

    def _welcome_markdown(self) -> str:
        status = self.auth.status()
        name = status.get("account") or "Microsoft account"
        email = status.get("email") or ""
        who = f"**{name}**" + (f" · {email}" if email else "")
        return (
            "# Microsoft 365 Copilot\n\n"
            f"{who}  \n{self._tier_label()}\n\n"
            "Type a message below and press **Enter** to send (**Shift+Enter** for a new line).  \n"
            "Chats are temporary in your Copilot account (`disableMemory`: not in its recent chats) and are kept on this computer.\n\n"
            "`/help` shows commands.  `/chats` picks a saved account chat (↑/↓ + Enter).  `/new` starts a new chat.  `/status` shows session details.  `/quit` exits."
        )

    def compose(self) -> ComposeResult:
        yield Static(Text(""), id="topbar")
        # _render_transcript, not just the welcome text: a resumed chat must
        # show its saved messages before anything is sent.
        yield TranscriptView(self._render_transcript(), id="transcript")
        yield OptionList(id="chat-picker")
        with Horizontal(id="composer"):
            yield Composer(placeholder="Ask Copilot…  (Shift+Enter = new line)", id="prompt")
            yield Button("Send", id="send", variant="primary")
        yield Static(Text(DEFAULT_HINT), id="hint")

    def on_mount(self) -> None:
        self.query_one("#chat-picker", OptionList).display = False
        self._set_hint()
        self._update_topbar()
        if self.turns:
            self.call_after_refresh(self.query_one("#transcript", TranscriptView).scroll_end, animate=False)
        self.query_one("#prompt", Composer).focus()

    # ---------- rendering ----------
    def _update_topbar(self) -> None:
        status = self.auth.status()
        account = status.get("account") or "Microsoft account"
        conv = self.conversation.conversation_id[:8] if self.conversation else "new"
        activity = "thinking…" if self._busy else "ready"
        text = f" Copilot 365  ·  {account}  ·  {self._tier_label()}  ·  chat {conv}  ·  {activity}"
        self.query_one("#topbar", Static).update(Text(text, style="bold #93c5fd"))

    def _render_transcript(self) -> str:
        chunks: list[str] = [self._welcome_markdown()]
        if self.system_messages:
            chunks.append("---")
            for message in self.system_messages:
                quoted = "\n".join(f"> {line}" for line in message.splitlines()) if message else ">"
                chunks.append(quoted)
        if self.viewed_chat:
            chunks.append("---")
            conv = self.viewed_chat
            title = account_history.chat_title(conv, limit=200)
            when = account_history.format_time(conv.get("createTimeUtc"))
            chunks.append(f"## Saved chat: {title}")
            cid = str(conv.get("conversationId") or "")
            meta = "_Read-only view" + (f" · {when}" if when else "") + (f" · `{cid}`" if cid else "") + "_"
            chunks.append(meta)
            messages = account_history.conversation_messages(conv)
            if not messages:
                chunks.append("_(no visible messages in this saved chat)_")
            for message in messages:
                text = account_history.message_text(message).strip()
                if message.get("author") == "user":
                    chunks.append("### You\n\n" + text.replace("\n", "  \n"))
                else:
                    chunks.append("### Copilot\n\n" + text)
        for turn in self.turns:
            chunks.append("---")
            user = str(turn.get("user") or "").strip()
            if user:
                chunks.append("### You\n\n" + user.replace("\n", "  \n"))
            answer = str(turn.get("answer") or "")
            status = str(turn.get("status") or "")
            if answer:
                chunks.append("### Copilot\n\n" + answer)
            if status:
                status_lines = "\n".join(f"> {line}" for line in status.splitlines()) if status else ">"
                chunks.append(status_lines)
        return "\n\n".join(chunks)

    async def _refresh_transcript(self, *, force: bool = False, scroll_end: bool = True) -> None:
        now = time.monotonic()
        if not force and now - self._last_render < 0.08:
            return
        self._last_render = now
        widget = self.query_one("#transcript", TranscriptView)
        try:
            await widget.update(self._render_transcript())
        except Exception:
            # A rendering error must never crash the current network worker.
            return
        if scroll_end:
            try:
                widget.scroll_end(animate=False)
            except Exception:
                pass

    def _set_hint(self, text: str | None = None) -> None:
        if text is not None:
            self._hint_base = text
        try:
            mode = self.query_one("#prompt", Composer).mode_label
            line = f"{mode}  ·  {self._hint_base}" if mode else self._hint_base
            self.query_one("#hint", Static).update(Text(line, no_wrap=True, overflow="ellipsis"))
        except Exception:
            pass

    @on(Composer.ModeChanged)
    def _vim_mode_changed(self, event: Composer.ModeChanged) -> None:
        event.stop()
        self._set_hint()

    def _store(self, write: Any) -> None:
        """Write to the local chat file; a full disk must not break the chat."""
        if self.chat_log is None:
            return
        try:
            write(self.chat_log)
        except Exception as exc:
            if not getattr(self, "_store_warned", False):
                self._store_warned = True
                self._add_system(f"Could not save this chat on this computer ({type(exc).__name__}: {exc}).")

    def _add_system(self, message: str) -> None:
        self.system_messages.append(message)

    # ---------- input ----------
    @on(Composer.Submitted, "#prompt")
    async def _input_submitted(self, event: Composer.Submitted) -> None:
        event.stop()
        await self._consume_input()

    @on(Button.Pressed, "#send")
    async def _send_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        await self._consume_input()

    async def _consume_input(self) -> None:
        input_widget = self.query_one("#prompt", Composer)
        value = input_widget.text.strip()
        if not value or self._busy:
            return
        input_widget.clear()
        if value.startswith("/"):
            await self._handle_command(value)
            return
        await self._begin_turn(value)

    async def _handle_command(self, raw: str) -> None:
        parts = raw[1:].split(maxsplit=1)
        command = parts[0].lower() if parts else ""
        if command in ("quit", "exit"):
            self.exit()
            return
        if command == "vim":
            prompt = self.query_one("#prompt", Composer)
            prompt.set_vim(not prompt.vim_enabled)
            self._add_system("Vim keys in the prompt box: " + ("on (Esc = normal mode, i = insert)." if prompt.vim_enabled else "off."))
            await self._refresh_transcript(force=True)
            return
        if command == "new":
            self._reset_conversation()
            self._add_system("Started a new conversation.")
            await self._refresh_transcript(force=True)
            self._update_topbar()
            return
        if command == "help":
            self._add_system(HELP_TEXT)
            await self._refresh_transcript(force=True)
            return
        if command == "chats":
            await self._load_account_chats()
            return
        if command == "open":
            await self._open_account_chat(parts[1] if len(parts) > 1 else "")
            return
        if command == "status":
            status = self.auth.status()
            remaining = int(status.get("expiresInSeconds") or 0)
            minutes = max(0, remaining // 60)
            conv = self.conversation.conversation_id if self.conversation else "none yet"
            self._add_system(
                f"Account: {status.get('account') or 'unknown'} <{status.get('email') or 'unknown'}>  \n"
                f"Type: {self._tier_label()}  \n"
                f"Session token: expires in {minutes} min (auto-refresh on use)  \n"
                f"Token store: {status.get('store')}  \n"
                f"Conversation: {conv}  \n"
                f"Local chat file: {self.chat_log.path if self.chat_log and self.chat_log.messages else 'none yet'}  \n"
                f"History: temporary in the account (disableMemory), kept on this computer (account saved chats: /chats)"
            )
            await self._refresh_transcript(force=True)
            return
        if command == "copy":
            answer = next(
                (str(turn.get("answer") or "").strip() for turn in reversed(self.turns) if str(turn.get("answer") or "").strip()),
                "",
            )
            if not answer:
                self._add_system("Nothing to copy yet — ask Copilot something first.")
            else:
                try:
                    self.copy_to_clipboard(answer)
                    self._add_system("Copied the last Copilot reply to the clipboard.")
                except Exception:
                    self._add_system("Clipboard copy failed (your terminal may not support OSC 52).")
            await self._refresh_transcript(force=True)
            return
        if command in ("login", "logout"):
            self._add_system(f"Use `copilot-tui {'login' if command == 'login' else 'logout'}` from your shell after quitting the TUI with Ctrl+Q.")
            await self._refresh_transcript(force=True)
            return
        self.notify(f"Unknown command /{command}. Type /help.", title="Copilot 365", severity="warning")
        self.query_one("#prompt", Composer).focus()

    def _history_identity_sync(self) -> tuple[str, str, str, str]:
        token, record = self.auth.get_access_token()
        account = record.get("account") or {}
        oid = str(account.get("oid") or "")
        tid = str(account.get("tid") or "")
        if not oid or not tid:
            raise AuthError("Saved Copilot session is missing account routing information. Run 'copilot-tui login' again.")
        tier = self.tier or record.get("profile") or "work"
        return token, oid, tid, tier

    def _show_chat_picker(self) -> None:
        picker = self.query_one("#chat-picker", OptionList)
        picker.clear_options()
        for index, chat in enumerate(self.account_chats, start=1):
            when = account_history.format_time(chat.get("updateTimeUtc") or chat.get("createTimeUtc"))
            title = account_history.chat_title(chat)
            picker.add_option(Option(f"{index}. {when}  {title}".strip(), id=str(chat.get("conversationId") or "")))
        picker.border_title = "Saved chats — ↑/↓ move · Enter open · Esc cancel"
        if self.account_chats:
            picker.highlighted = 0
        picker.display = True
        picker.focus()

    def _hide_chat_picker(self, *, focus_prompt: bool = True) -> None:
        picker = self.query_one("#chat-picker", OptionList)
        if picker.display:
            picker.display = False
        if focus_prompt and not self._busy:
            self.query_one("#prompt", Composer).focus()

    def action_close_chat_picker(self) -> None:
        picker = self.query_one("#chat-picker", OptionList)
        if picker.display:
            self._hide_chat_picker()
            return
        if self.viewed_chat is not None:
            prompt = self.query_one("#prompt", Composer)
            transcript = self.query_one("#transcript", TranscriptView)
            if self.focused is prompt:
                transcript.focus()
            else:
                prompt.focus()
            return
        self._hide_chat_picker()

    @on(OptionList.OptionSelected, "#chat-picker")
    async def _chat_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        cid = str(event.option.id or "")
        self._hide_chat_picker(focus_prompt=False)
        if cid:
            await self._open_conversation(cid)
        else:
            self._hide_chat_picker()

    async def _load_account_chats(self, announce: bool = True) -> bool:
        try:
            token, oid, tid, tier = await asyncio.to_thread(self._history_identity_sync)
            chats = await asyncio.to_thread(account_history.list_chats, token, oid, tid, tier)
        except (AuthError, CopilotError) as exc:
            self._add_system(f"Could not load saved chats: {exc}")
            await self._refresh_transcript(force=True)
            return False
        self.account_chats = chats
        if not chats:
            self._hide_chat_picker()
            self._add_system("No saved chats found in your Copilot account. (TUI chats are kept on this computer, not in the account.)")
        elif announce:
            self._show_chat_picker()
            return True
        await self._refresh_transcript(force=True)
        return True

    async def _open_conversation(self, cid: str) -> None:
        try:
            token, oid, tid, tier = await asyncio.to_thread(self._history_identity_sync)
            conversation = await asyncio.to_thread(account_history.fetch_conversation, token, oid, tid, cid, tier)
        except (AuthError, CopilotError) as exc:
            self._add_system(f"Could not load saved chat: {exc}")
            await self._refresh_transcript(force=True)
            self._hide_chat_picker()
            return
        self.viewed_chat = conversation
        self._hide_chat_picker(focus_prompt=False)
        await self._refresh_transcript(force=True, scroll_end=False)
        transcript = self.query_one("#transcript", TranscriptView)
        transcript.scroll_home(animate=False, y_axis=True)
        transcript.focus()
        self._set_hint(SAVED_CHAT_HINT)

    async def _open_account_chat(self, target: str) -> None:
        target = target.strip()
        if not target:
            self._add_system("Usage: `/open <number|conversationId>` — run `/chats` first to pick a saved chat.")
            await self._refresh_transcript(force=True)
            return
        cid = target
        if target.isdigit():
            if not self.account_chats:
                if not await self._load_account_chats(announce=False):
                    return
            index = int(target)
            if not 1 <= index <= len(self.account_chats):
                self._add_system(f"No saved chat number {index}. Run `/chats` to pick a saved chat.")
                await self._refresh_transcript(force=True)
                return
            cid = str(self.account_chats[index - 1].get("conversationId") or "")
        await self._open_conversation(cid)

    def _reset_conversation(self) -> None:
        self.conversation = None
        self.chat_log = None
        self._resume_unconfirmed = False
        self.turns = []
        self.system_messages = []
        self.viewed_chat = None
        self._set_hint(DEFAULT_HINT)
        try:
            self._hide_chat_picker()
        except Exception:
            pass

    def action_new_chat(self) -> None:
        if self._busy:
            self.notify("Wait for the current reply to finish before starting a new chat.", title="Copilot 365")
            return
        self._reset_conversation()
        self._add_system("Started a new conversation.")
        self.run_worker(self._refresh_after_reset(), group="ui", exclusive=False)
        self._update_topbar()
        self.query_one("#prompt", Composer).focus()

    async def _refresh_after_reset(self) -> None:
        await self._refresh_transcript(force=True)

    def action_quit_app(self) -> None:
        self.exit()

    # ---------- turn ----------
    async def _begin_turn(self, text: str) -> None:
        if self._busy:
            return
        self._busy = True
        self.viewed_chat = None
        self._set_hint(DEFAULT_HINT)
        turn: dict[str, Any] = {"user": text, "answer": "", "status": "Thinking…"}
        self.turns.append(turn)
        if self.conversation is None:
            self.conversation = Conversation(str(uuid.uuid4()), str(uuid.uuid4()), 0)
        if self.chat_log is None:
            self.chat_log = chatstore.ChatLog.new(self.conversation, self.tier)
        self._store(lambda log: log.add_prompt(text))
        input_widget = self.query_one("#prompt", Composer)
        button = self.query_one("#send", Button)
        input_widget.disabled = True
        button.disabled = True
        self._update_topbar()
        await self._refresh_transcript(force=True)
        self.run_worker(self._run_turn(turn), group="turn", exclusive=True)

    async def _run_turn(self, turn: dict[str, Any]) -> None:
        async def on_update(answer: str) -> None:
            turn["answer"] = answer
            if answer:
                turn["status"] = ""
            await self._refresh_transcript()

        async def on_progress(progress: str) -> None:
            if not turn.get("answer"):
                turn["status"] = progress
                await self._refresh_transcript()

        async def send() -> Any:
            access_token, record = self.auth.get_access_token()
            account = record.get("account") or {}
            return await stream_turn(
                access_token,
                str(turn["user"]),
                self.tier,
                self.conversation,
                on_update=on_update,
                on_progress=on_progress,
                locale=self.locale,
                time_zone=self.time_zone,
                time_zone_offset=self.time_zone_offset,
                oid=account.get("oid") or None,
                tid=account.get("chathub_tid") or account.get("tid") or None,
            )

        try:
            try:
                result = await send()
            except CopilotConnectionError:
                raise
            except CopilotError as exc:
                if not self._resume_unconfirmed:
                    raise
                # Copilot no longer knows the resumed conversation: say so and
                # go on as a new chat in the same file.
                self._add_system(
                    f"Copilot no longer knows this conversation ({exc}) — continuing as a new chat. "
                    "The earlier messages above stay on this computer, but Copilot does not remember them."
                )
                self.conversation = Conversation(str(uuid.uuid4()), str(uuid.uuid4()), 0)
                turn["answer"] = ""
                turn["status"] = "Thinking…"
                result = await send()
            self._resume_unconfirmed = False
            self.conversation = result.conversation
            turn["answer"] = result.text
            turn["status"] = ""
            self._store(lambda log: log.add_reply(result.text, result.conversation))
        except AuthError as exc:
            turn["status"] = f"Sign-in error: {exc} Run `copilot-tui login` in your terminal, then restart the TUI."
        except CopilotError as exc:
            turn["status"] = f"Error: {exc}"
        except Exception as exc:
            # Keep raw transport details (which can contain credential-bearing URLs) out of the UI.
            turn["status"] = f"Unexpected error ({type(exc).__name__}). Check the terminal or retry."
        finally:
            self._busy = False
            input_widget = self.query_one("#prompt", Composer)
            button = self.query_one("#send", Button)
            input_widget.disabled = False
            button.disabled = False
            input_widget.focus()
            self._update_topbar()
            await self._refresh_transcript(force=True)


BROWSER_LOGIN_CSS = """
Screen {
    background: #0b1220;
    color: #e2e8f0;
}
#login-title {
    height: 1;
    padding: 0 1;
    background: #1e293b;
    color: #93c5fd;
}
#login-help {
    height: 1fr;
    padding: 1 2;
}
#callback {
    height: 3;
    margin: 0 1;
}
#login-send {
    width: 14;
    margin: 0 1 1 1;
}
#login-copy {
    width: 14;
    margin: 0 1 1 1;
}
#login-open {
    width: 18;
    margin: 0 1 1 1;
}
#login-status {
    height: 3;
    padding: 0 1;
    color: #fca5a5;
}
"""


def _is_wsl() -> bool:
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8").lower()
    except OSError:
        return False


def open_authorize_url(url: str) -> str:
    """Open the authorize URL in the user's default browser. Returns how."""
    if sys.platform == "win32":
        os.startfile(url)  # type: ignore[attr-defined]
        return "the Windows default browser"
    if _is_wsl():
        subprocess.Popen(
            ["rundll32.exe", "url.dll,FileProtocolHandler", url],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return "the Windows default browser (via WSL)"
    if sys.platform == "darwin":
        subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "the macOS default browser"
    if shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "xdg-open"
    raise RuntimeError("no browser opener (xdg-open/open/start) found on this host")


class BrowserLoginApp(App[bool]):
    """Browser sign-in inside the TUI, mimicking m365.cloud.microsoft/chat.

    Shows the Copilot web client's authorize URL (auth-code + PKCE). The
    user opens it in any browser where they are signed in, then pastes the
    transient ``nativeclient`` callback URL (DevTools -> Network ->
    Preserve log -> Copy Request URL) into the input. On success the app
    exits with ``True`` and tokens are stored by ``complete_browser_login``.
    This is the reliable path for personal/family accounts, whose
    device-code consent Microsoft refuses for first-party bootstraps.
    """

    TITLE = "Copilot 365 — browser sign-in"
    CSS = BROWSER_LOGIN_CSS
    BINDINGS = [Binding("ctrl+q", "quit_login", "Quit")]

    def __init__(self, profile: str = "personal"):
        super().__init__()
        self.profile = profile
        self.attempt = begin_browser_login(profile)
        self._busy = False
        try:
            self._url_file: Path | None = save_auth_url(self.attempt.url)
        except OSError:
            self._url_file = None

    def compose(self) -> ComposeResult:
        yield Static(Text(" Copilot 365 — browser sign-in", style="bold #93c5fd"), id="login-title")
        yield Markdown(
            "1. Open this URL in Chrome — press **Open in browser** below if this is the same machine "
            "(no copying needed), or **Copy URL** and paste it into any browser where you are signed in:\n\n"
            f"{self.attempt.url}\n\n"
            "2. Sign in there. The browser will bounce to a `wrongplace` page — expected.\n\n"
            "3. In that tab: **F12 → Network → Preserve log**, find and **click** the request to "
            f"`{self.attempt.redirect_uri}`. In the details pane on the right, open the **Payload** tab — "
            "the `code` field is in the form data (the URL alone has nothing). Copy that value. "
            "(Or right-click the request → **Copy → Copy as cURL (cmd)** and paste the whole text below.)\n\n"
            "4. Paste the code (or the full callback URL / curl text) below and press **Sign in**.\n\n"
            "Ctrl+Q cancels.",
            id="login-help",
        )
        yield Static(Text(""), id="login-status")
        yield Input(placeholder="Paste callback URL (nativeclient/landingv2)…", id="callback")
        with Horizontal():
            yield Button("Open in browser", id="login-open", variant="primary")
            yield Button("Copy URL", id="login-copy")
            yield Button("Sign in", id="login-send", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#callback", Input).focus()

    def action_quit_login(self) -> None:
        self.exit(False)

    @on(Input.Submitted, "#callback")
    async def _callback_submitted(self, event: events.Input.Submitted) -> None:
        event.stop()
        await self._submit()

    @on(Button.Pressed, "#login-send")
    async def _send_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        await self._submit()

    @on(Button.Pressed, "#login-open")
    async def _open_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        status = self.query_one("#login-status", Static)
        try:
            how = await asyncio.to_thread(open_authorize_url, self.attempt.url)
        except Exception as exc:
            where = f" The URL is saved at {self._url_file}." if self._url_file else ""
            status.update(Text(f"Could not open a browser ({type(exc).__name__}).{where} Use Copy URL, or select the URL text and press Ctrl+Shift+C (Windows Terminal)."))
            return
        status.update(Text(f"Opened in {how}. Sign in there; if no window appeared, use Copy URL instead."))

    @on(Button.Pressed, "#login-copy")
    async def _copy_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        # Terminal mouse selection does not work while a Textual app owns
        # the mouse, and OSC 52 is silently dropped by some terminals
        # (Windows Terminal) and by tmux without set-clipboard. The URL is
        # also saved to a file, and Open in browser avoids copying entirely.
        self.copy_to_clipboard(self.attempt.url)
        status = self.query_one("#login-status", Static)
        where = f" Fallback: saved at {self._url_file}." if self._url_file else ""
        status.update(Text("Authorize URL sent to the clipboard (OSC 52) — paste into Chrome with Ctrl+V. If nothing copied, your terminal/tmux dropped OSC 52: use Open in browser instead, or Ctrl+Shift+C to copy a selection in Windows Terminal." + where))

    async def _submit(self) -> None:
        if self._busy:
            return
        callback = self.query_one("#callback", Input).value.strip()
        status = self.query_one("#login-status", Static)
        if not callback:
            status.update(Text("Paste the callback URL first."))
            return
        self._busy = True
        status.update(Text("Signing in…"))
        self.run_worker(self._exchange(callback), group="login", exclusive=True)

    async def _exchange(self, callback: str) -> None:
        status = self.query_one("#login-status", Static)
        try:
            await asyncio.to_thread(complete_browser_login, callback, self.attempt, self.profile)
        except AuthError as exc:
            self._busy = False
            status.update(Text(f"Sign-in failed: {exc}"))
            return
        except Exception as exc:
            self._busy = False
            status.update(Text(f"Unexpected error ({type(exc).__name__}). Check the callback URL and retry."))
            return
        self.exit(True)
