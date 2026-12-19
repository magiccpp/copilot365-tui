"""Async Copilot ChatHub client for one streamed turn."""
from __future__ import annotations

import asyncio
import inspect
import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from .errors import AuthExpiredError, CopilotConnectionError, CopilotError
from .protocol import (
    Conversation,
    ORIGIN,
    accumulate_answer,
    build_chat_invocation,
    build_ws_url,
    encode_frame,
    extract_progress_text,
    handshake_frame,
    is_tool_progress_frame,
    keepalive_frame,
    metrics_frame,
    parse_json_frame,
    result_error,
    split_frames,
)

UpdateCallback = Callable[[str], Awaitable[None] | None]


@dataclass
class TurnResult:
    text: str
    conversation: Conversation


async def _emit(callback: UpdateCallback | None, value: str) -> None:
    if callback is None:
        return
    result = callback(value)
    if inspect.isawaitable(result):
        await result


def _status_code_from_invalid_status(exc: Exception) -> int:
    try:
        return int(getattr(getattr(exc, "response", None), "status_code", 0) or 0)
    except Exception:
        return 0


def _type2_item(frame: dict[str, Any]) -> dict[str, Any]:
    item = frame.get("item")
    if isinstance(item, list):
        item = item[0] if item else {}
    return item if isinstance(item, dict) else {}


def _text_from_message_list(messages: Any) -> str:
    if not isinstance(messages, list):
        return ""
    for message in reversed(messages):
        if not isinstance(message, dict):
            continue
        if message.get("author") in ("bot", None) and isinstance(message.get("text"), str) and message["text"]:
            return message["text"]
    return ""


async def stream_turn(
    access_token: str,
    text: str,
    tier: str = "work",
    conversation: Conversation | None = None,
    *,
    on_update: UpdateCallback | None = None,
    on_progress: UpdateCallback | None = None,
    timeout_seconds: float = 240.0,
    idle_timeout_seconds: float = 120.0,
    locale: str = "en-us",
    time_zone: str = "UTC",
    time_zone_offset: int = 0,
    oid: str | None = None,
    tid: str | None = None,
) -> TurnResult:
    """Stream one Copilot turn and return the complete answer.

    A new conversation uses a fresh ``Conversation``; pass the returned object
    to the next call to continue the same temporary (disableMemory) thread.
    """
    clean = str(text or "").replace("\r\n", "\n").strip()
    if not clean:
        raise CopilotError("The prompt is empty.")
    if tier not in ("work", "personal"):
        raise CopilotError(f"Unsupported Copilot account tier: {tier}")

    if conversation is None:
        conv = Conversation(conversation_id=str(uuid.uuid4()), session_id=str(uuid.uuid4()), turns=0)
        is_start = True
    else:
        conv = conversation
        is_start = conv.turns == 0

    session_key = uuid.uuid4().hex
    trace_id = str(uuid.uuid4())
    try:
        url = build_ws_url(access_token, tier, conv.conversation_id, conv.session_id, session_key, oid=oid, tid=tid)
        invocation = build_chat_invocation(
            clean, tier, conv.conversation_id, conv.session_id, session_key, trace_id,
            is_start_of_session=is_start, locale=locale, time_zone=time_zone, time_zone_offset=time_zone_offset,
        )
    except Exception as exc:
        raise CopilotError("The saved Copilot session is missing routing information. Run 'copilot-tui login' again.") from exc

    headers = {
        "X-RoutingParameter-SessionKey": conv.conversation_id,
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36",
    }
    started = time.monotonic()
    deadline = started + max(1.0, float(timeout_seconds))
    last_activity = started
    idle_limit = max(1.0, float(idle_timeout_seconds))
    answer = ""
    buffer = ""
    handshake_done = False
    final_conversation_id = conv.conversation_id
    last_progress = ""

    try:
        async with websockets.connect(
            url,
            origin=ORIGIN,
            additional_headers=headers,
            max_size=16 * 1024 * 1024,
            open_timeout=40,
            close_timeout=3,
            proxy=None,
        ) as ws:
            await ws.send(handshake_frame())
            while True:
                remaining = min(idle_limit - (time.monotonic() - last_activity), deadline - time.monotonic())
                if remaining <= 0:
                    if time.monotonic() >= deadline:
                        raise CopilotError(f"Copilot did not finish within {int(timeout_seconds)} seconds.")
                    raise CopilotConnectionError("Copilot stopped responding. Try again.")
                try:
                    message = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except asyncio.TimeoutError:
                    if time.monotonic() >= deadline:
                        raise CopilotError(f"Copilot did not finish within {int(timeout_seconds)} seconds.")
                    raise CopilotConnectionError("Copilot stopped responding. Try again.")
                last_activity = time.monotonic()
                if isinstance(message, bytes):
                    message = message.decode("utf-8", errors="replace")
                buffer += message

                # SignalR normally uses \x1e-delimited frames; accept a single
                # complete standalone JSON object for resilience.
                raw_frames: list[str] = []
                if "\x1e" in buffer:
                    raw_frames, buffer = split_frames(buffer)
                else:
                    try:
                        probe = json.loads(buffer)
                    except Exception:
                        probe = None
                    if isinstance(probe, dict):
                        raw_frames = [buffer]
                        buffer = ""

                for raw in raw_frames:
                    frame = parse_json_frame(raw)
                    if frame is None:
                        continue
                    if not handshake_done:
                        if frame == {}:
                            handshake_done = True
                            await ws.send(encode_frame(invocation) + metrics_frame())
                            continue
                        raise CopilotConnectionError("Microsoft Copilot rejected the WebSocket handshake.")

                    frame_type = frame.get("type")
                    if frame_type == 6:
                        await ws.send(keepalive_frame())
                        continue
                    if frame_type == 1 and frame.get("target") == "Metrics":
                        continue
                    if frame_type == 1 and frame.get("target") == "update":
                        if is_tool_progress_frame(frame):
                            progress = extract_progress_text(frame)
                            if progress and progress != last_progress:
                                last_progress = progress
                                await _emit(on_progress, progress)
                            continue
                        new_answer = accumulate_answer(answer, frame)
                        if new_answer != answer:
                            answer = new_answer
                            await _emit(on_update, answer)
                        continue
                    if frame_type == 2:
                        error = result_error(frame)
                        if error:
                            raise CopilotError(error)
                        item = _type2_item(frame)
                        if item.get("conversationId"):
                            final_conversation_id = str(item["conversationId"])
                        if not answer:
                            result = item.get("result") if isinstance(item.get("result"), dict) else {}
                            fallback = result.get("message") if isinstance(result, dict) else None
                            if not isinstance(fallback, str) or not fallback:
                                fallback = _text_from_message_list(item.get("messages"))
                            if fallback:
                                answer = fallback
                                await _emit(on_update, answer)
                        if not answer:
                            raise CopilotError("Copilot returned an empty reply.")
                        return TurnResult(
                            text=answer,
                            conversation=Conversation(final_conversation_id, conv.session_id, conv.turns + 1),
                        )
                    if frame_type == 3:
                        err = frame.get("error")
                        if err:
                            if isinstance(err, dict):
                                message_text = str(err.get("message") or "").strip()
                            else:
                                message_text = str(err).strip()
                            raise CopilotError(f"Copilot reported an error{': ' + message_text[:300] if message_text else ''}.")
                        if answer:
                            return TurnResult(
                                text=answer,
                                conversation=Conversation(final_conversation_id, conv.session_id, conv.turns + 1),
                            )
                        continue
                    if frame_type == 7:
                        raise CopilotConnectionError("Copilot reported a protocol error. Try again.")
                    if frame.get("error"):
                        raise CopilotConnectionError("Copilot reported an error while processing the turn.")
    except (AuthExpiredError, CopilotError):
        raise
    except InvalidStatus as exc:
        status = _status_code_from_invalid_status(exc)
        if status in (401, 403):
            raise AuthExpiredError("Copilot rejected the sign-in. Run 'copilot-tui login' again.") from exc
        if status == 429:
            raise CopilotError("Copilot rate-limited this connection. Try again shortly.") from exc
        raise CopilotConnectionError(f"Copilot refused the connection (HTTP {status or 'unknown'}).") from exc
    except ConnectionClosed as exc:
        raise CopilotConnectionError("Copilot closed the connection before completing the reply. Try again.") from exc
    except (OSError, asyncio.TimeoutError) as exc:
        raise CopilotConnectionError("Could not reach Copilot (network error or timeout). Check the test host's network and retry.") from exc
    except WebSocketException as exc:
        raise CopilotConnectionError(f"Copilot WebSocket error ({type(exc).__name__}). Try again.") from exc
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Never stringify transport exceptions: some carry the credential-bearing URL.
        raise CopilotConnectionError(f"Copilot connection failed ({type(exc).__name__}).") from exc
