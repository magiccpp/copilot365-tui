"""Local chat store: one JSON-lines file per chat on this computer.

``<state>/chats/<conversationId>.jsonl`` (folder 0700, files 0600), appended
as the chat goes on::

    {"type": "chat", "conversationId": "…", "sessionId": "…", "tier": "work", "created": "…Z"}
    {"type": "message", "role": "user", "text": "…", "time": "…Z"}
    {"type": "message", "role": "assistant", "text": "…", "time": "…Z"}

Other programs (agentdeck) read these files, so the ``chat`` and ``message``
lines are a contract. The file name and the ``chat`` line keep the id the chat
was first written with; when the conversation later runs under other ids
(Copilot answered with a different one, or the chat was restarted because
Copilot no longer knew it) a ``wire`` line records them for ``run --resume``.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .auth import get_state_dir
from .errors import CopilotTuiError
from .protocol import Conversation

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class ChatStoreError(CopilotTuiError):
    pass


def chats_dir(home: Path | str | None = None) -> Path:
    return (Path(home) if home is not None else get_state_dir()) / "chats"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _chat_path(conversation_id: str, home: Path | str | None) -> Path:
    cid = str(conversation_id or "").strip()
    if not _ID_RE.match(cid):
        raise ChatStoreError(f"Not a valid conversation id: {cid!r}")
    return chats_dir(home) / f"{cid}.jsonl"


@dataclass
class ChatLog:
    """One chat file. Created lazily: nothing is written before the first prompt."""

    conversation_id: str
    session_id: str
    tier: str
    home: Path | str | None = None
    created: str = ""
    title: str = ""
    messages: list[dict[str, str]] = field(default_factory=list)
    wire_conversation_id: str = ""
    wire_session_id: str = ""
    wire_turns: int = 0
    _started: bool = False

    @property
    def path(self) -> Path:
        return _chat_path(self.conversation_id, self.home)

    @classmethod
    def new(cls, conversation: Conversation, tier: str, home: Path | str | None = None) -> ChatLog:
        return cls(
            conversation.conversation_id, conversation.session_id, tier, home,
            wire_conversation_id=conversation.conversation_id, wire_session_id=conversation.session_id,
        )

    def conversation(self) -> Conversation:
        """The ids to talk to Copilot with, and how many turns they have seen."""
        return Conversation(self.wire_conversation_id, self.wire_session_id, self.wire_turns)

    def _append(self, record: dict[str, Any]) -> None:
        folder = self.path.parent
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(folder, 0o700)
        except OSError:
            pass
        line = json.dumps(record, ensure_ascii=False) + "\n"
        fd = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a+b") as handle:
            size = handle.seek(0, os.SEEK_END)
            if size:
                handle.seek(size - 1)
                if handle.read(1) != b"\n":  # a torn last line: do not write onto it
                    line = "\n" + line
            handle.write(line.encode("utf-8"))

    def _message(self, role: str, text: str) -> None:
        if not self._started:
            self.created = self.created or _now()
            self._append({
                "type": "chat", "conversationId": self.conversation_id, "sessionId": self.session_id,
                "tier": self.tier, "created": self.created,
            })
            self._started = True
        self._append({"type": "message", "role": role, "text": text, "time": _now()})
        self.messages.append({"role": role, "text": text})

    def add_prompt(self, text: str) -> None:
        self._message("user", text)

    def add_reply(self, text: str, conversation: Conversation) -> None:
        self._message("assistant", text)
        self.set_wire(conversation)

    def set_wire(self, conversation: Conversation) -> None:
        """Remember the ids Copilot now uses for this chat."""
        changed = (conversation.conversation_id, conversation.session_id) != (
            self.wire_conversation_id, self.wire_session_id)
        self.wire_conversation_id = conversation.conversation_id
        self.wire_session_id = conversation.session_id
        self.wire_turns = conversation.turns
        if changed and self._started:
            self._append({
                "type": "wire", "conversationId": conversation.conversation_id,
                "sessionId": conversation.session_id, "turns": conversation.turns, "time": _now(),
            })


def load_chat(conversation_id: str, home: Path | str | None = None) -> ChatLog:
    """Read a stored chat for ``run --resume``. Unknown ids raise ChatStoreError."""
    path = _chat_path(conversation_id, home)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ChatStoreError(
            f"No chat {str(conversation_id).strip()!r} is stored on this computer ({path.parent})."
        ) from None
    except OSError as exc:
        raise ChatStoreError(f"Cannot read chat file {path}: {exc.strerror or exc}") from None
    log = ChatLog(str(conversation_id).strip(), "", "", home, _started=True)
    for line in raw.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue  # a torn last line must not lose the chat
        if not isinstance(record, dict):
            continue
        kind = record.get("type")
        if record.get("title"):
            log.title = str(record["title"])
        if kind == "chat":
            log.session_id = str(record.get("sessionId") or "")
            log.tier = str(record.get("tier") or "")
            log.created = str(record.get("created") or "")
            log.wire_conversation_id = str(record.get("conversationId") or log.conversation_id)
            log.wire_session_id = log.session_id
            log.wire_turns = 0
        elif kind == "wire":
            log.wire_conversation_id = str(record.get("conversationId") or log.wire_conversation_id)
            log.wire_session_id = str(record.get("sessionId") or log.wire_session_id)
            turns = record.get("turns")
            log.wire_turns = turns if isinstance(turns, int) and turns >= 0 else 0
        elif kind == "message" and record.get("role") in ("user", "assistant"):
            log.messages.append({"role": record["role"], "text": str(record.get("text") or "")})
            if record["role"] == "assistant":
                log.wire_turns += 1
    log.wire_conversation_id = log.wire_conversation_id or log.conversation_id
    return log


def turns_from_messages(messages: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Pair stored messages into the TUI's turn records."""
    turns: list[dict[str, Any]] = []
    for message in messages:
        if message["role"] == "user":
            turns.append({"user": message["text"], "answer": "", "status": ""})
        elif turns and not turns[-1]["answer"]:
            turns[-1]["answer"] = message["text"]
        else:
            turns.append({"user": "", "answer": message["text"], "status": ""})
    for turn in turns:
        if not turn["answer"]:
            turn["status"] = "(no reply was saved for this prompt)"
    return turns
