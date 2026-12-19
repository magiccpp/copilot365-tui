"""Read saved Copilot chats from the account (Substrate GetChats/GetConversation).

These are the same endpoints the m365.cloud.microsoft/chat web UI uses. The
token is sent in the Authorization header (never in a URL), and the account
routing identity (oid/tid) is needed for the anchor/scenario headers.
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime
from typing import Any
from urllib.parse import quote

import requests

from .errors import AuthExpiredError, CopilotConnectionError, CopilotError

BASE_URL = "https://substrate.office.com/m365Copilot"
DEFAULT_VARIANTS = (
    "feature.EnableLastMessageForGetChats,feature.EnableMRUAgents,"
    "feature.EnableHasLoopPages,feature.EnableIsInputControlInGptItem"
)
MAX_PAGES = 40  # ~2000 chats at 50/page; server caps around 500 anyway

# Message types that are internal/UI plumbing, not visible chat content.
SKIP_MESSAGE_TYPES = {
    "CrossPluginGroundingData",
    "Internal",
    "InternalSuggestions",
    "InternalLoaderMessage",
    "InternalSearchResult",
    "InternalSearchQuery",
    "Suggestion",
    "RenderCardRequest",
    "GenerateContentQuery",
    "AdsQuery",
}


def scenario_for_tier(tier: str) -> str:
    """Scenario value for the x-scenario header (must match the account tier)."""
    return "officeweb" if tier == "work" else "OfficeWebPaidConsumerCopilot"


def scenario_candidates(tier: str) -> list[str]:
    """Ordered x-scenario values to try for a tier (403 falls through).

    Primary values follow the live-verified chat scenarios: work =
    ``officeweb``, personal = ``OfficeWebPaidConsumerCopilot``. The
    community exporter used ``OfficeWebIncludedCopilot`` (edu/included
    licences), so include it as an enterprise fallback.
    """
    if tier == "work":
        return ["officeweb", "OfficeWebIncludedCopilot"]
    return ["OfficeWebPaidConsumerCopilot"]


class _ScenarioForbidden(CopilotError):
    """Internal marker: HTTP 403 for the current x-scenario value."""


def _headers(access_token: str, oid: str, tid: str, scenario: str) -> dict[str, str]:
    return {
        "authorization": f"Bearer {access_token}",
        "content-type": "application/json",
        "x-anchormailbox": f"Oid:{oid}@{tid}",
        "x-clientrequestid": uuid.uuid4().hex,
        "x-routingparameter-sessionkey": oid,
        "x-scenario": scenario,
        "origin": "https://m365.cloud.microsoft",
        "referer": "https://m365.cloud.microsoft/",
        "user-agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36",
    }


def _get_json(
    session: requests.Session,
    endpoint: str,
    request: dict[str, Any],
    *,
    access_token: str,
    oid: str,
    tid: str,
    scenario: str,
    variants: str | None,
    timeout: float,
) -> dict[str, Any]:
    url = f"{BASE_URL}/{endpoint}?request={quote(json.dumps(request, separators=(',', ':')), safe='')}"
    if variants:
        url += "&variants=" + quote(variants, safe='')
    try:
        response = session.get(url, headers=_headers(access_token, oid, tid, scenario), timeout=timeout)
    except requests.RequestException as exc:
        raise CopilotConnectionError(f"Could not reach Copilot saved chats ({type(exc).__name__}). Check the network and retry.") from exc
    status = response.status_code
    if status == 401:
        raise AuthExpiredError("Copilot rejected the sign-in while loading saved chats. Run 'copilot-tui login' again.")
    if status == 403:
        raise _ScenarioForbidden(f"Copilot refused access to saved chats with scenario {scenario} (HTTP 403).")
    if status >= 400:
        raise CopilotError(f"Copilot saved-chats request failed (HTTP {status}).")
    try:
        body = response.json()
    except Exception as exc:
        raise CopilotError("Copilot returned an unreadable saved-chats response.") from exc
    if not isinstance(body, dict):
        raise CopilotError("Copilot returned an unexpected saved-chats response.")
    result = body.get("result")
    if isinstance(result, dict) and result.get("error"):
        raise CopilotError("Copilot reported an error while loading saved chats.")
    return body


def _get_with_scenario_fallback(
    session: requests.Session,
    endpoint: str,
    request: dict[str, Any],
    *,
    access_token: str,
    oid: str,
    tid: str,
    tier: str,
    variants: str | None,
    timeout: float,
) -> tuple[dict[str, Any], str]:
    last: Exception | None = None
    for scenario in scenario_candidates(tier):
        try:
            body = _get_json(
                session, endpoint, request,
                access_token=access_token, oid=oid, tid=tid, scenario=scenario,
                variants=variants, timeout=timeout,
            )
            return body, scenario
        except _ScenarioForbidden as exc:
            last = exc
            continue
    raise CopilotError(
        "Copilot refused access to saved chats (HTTP 403). The session may lack history permission or the account mode may not match; try --tier."
    ) from last


def list_chats(
    access_token: str,
    oid: str,
    tid: str,
    tier: str = "personal",
    *,
    session: requests.Session | None = None,
    max_chats: int | None = None,
    timeout: float = 30.0,
) -> list[dict[str, Any]]:
    """Return saved chats from the account, newest first (server order)."""
    if not oid or not tid:
        raise CopilotError("Saved Copilot session is missing account routing information (oid/tid). Re-run 'copilot-tui login'.")
    s = session or requests.Session()
    chats: list[dict[str, Any]] = []
    seen: set[str] = set()
    sync_state: str | None = None
    chosen_scenario: str | None = None
    for _page in range(MAX_PAGES):
        request: dict[str, Any] = {
            "source": "officeweb",
            "traceId": str(uuid.uuid4()),
            "threadType": "bizchat",
            "MaxReturnedChatsCount": 50,
            "mergeWorkWebChats": True,
            "includeChatsWithHarmfulContentProtectionDisabled": True,
        }
        if sync_state:
            request["syncState"] = sync_state
        if chosen_scenario is None:
            body, chosen_scenario = _get_with_scenario_fallback(
                s, "GetChats", request,
                access_token=access_token, oid=oid, tid=tid, tier=tier,
                variants=DEFAULT_VARIANTS, timeout=timeout,
            )
        else:
            try:
                body = _get_json(
                    s, "GetChats", request,
                    access_token=access_token, oid=oid, tid=tid, scenario=chosen_scenario,
                    variants=DEFAULT_VARIANTS, timeout=timeout,
                )
            except _ScenarioForbidden as exc:
                raise CopilotError("Copilot refused access to saved chats (HTTP 403).") from exc
        batch = body.get("chats")
        if not isinstance(batch, list):
            batch = []
        for chat in batch:
            if not isinstance(chat, dict):
                continue
            cid = str(chat.get("conversationId") or "")
            if not cid or cid in seen:
                continue
            seen.add(cid)
            chats.append(chat)
            if max_chats and len(chats) >= max_chats:
                return chats
        next_state = body.get("syncState")
        if not batch or not isinstance(next_state, str) or not next_state or next_state == sync_state:
            break
        sync_state = next_state
    return chats


def fetch_conversation(
    access_token: str,
    oid: str,
    tid: str,
    conversation_id: str,
    tier: str = "personal",
    *,
    session: requests.Session | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Fetch one saved conversation with its messages."""
    if not oid or not tid:
        raise CopilotError("Saved Copilot session is missing account routing information (oid/tid). Re-run 'copilot-tui login'.")
    cid = str(conversation_id or "").strip()
    if not cid:
        raise CopilotError("No conversation id was provided.")
    s = session or requests.Session()
    body, _scenario = _get_with_scenario_fallback(
        s, "GetConversation",
        {"conversationId": cid, "source": "officeweb", "traceId": uuid.uuid4().hex},
        access_token=access_token, oid=oid, tid=tid, tier=tier,
        variants=None, timeout=timeout,
    )
    return body


def _collect_adaptive_card_text(node: Any, parts: list[str]) -> None:
    if isinstance(node, str):
        stripped = node.strip()
        if stripped and "{" not in stripped[:1]:
            parts.append(stripped)
        return
    if isinstance(node, list):
        for child in node:
            _collect_adaptive_card_text(child, parts)
        return
    if not isinstance(node, dict):
        return
    text = node.get("text")
    if isinstance(text, str) and text.strip():
        parts.append(text.strip())
    facts = node.get("facts")
    if isinstance(facts, list):
        for fact in facts:
            if isinstance(fact, dict):
                title = str(fact.get("title") or "").strip()
                value = str(fact.get("value") or "").strip()
                if title or value:
                    parts.append(f"{title}: {value}".strip(": ") if title and value else (title or value))
    # Only content-bearing containers; actions/buttons are UI chrome.
    for key in ("body", "inlines", "columns", "items", "entries"):
        child = node.get(key)
        if isinstance(child, (list, dict, str)):
            _collect_adaptive_card_text(child, parts)


def message_text(message: dict[str, Any]) -> str:
    """Full visible text of a saved message.

    Copilot replies are often stored with an empty ``text`` and the answer
    inside ``adaptiveCards`` (TextBlock bodies). Fall back to extracting
    every text-bearing element of the card so the whole answer is shown.
    """
    text = message.get("text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    cards = message.get("adaptiveCards")
    if not cards:
        return ""
    parts: list[str] = []
    _collect_adaptive_card_text(cards, parts)
    return "\n\n".join(part for part in parts if part).strip()


def is_visible_message(message: Any) -> bool:
    if not isinstance(message, dict):
        return False
    if message.get("author") == "system":
        return False
    if message.get("messageType") in SKIP_MESSAGE_TYPES:
        return False
    return bool(message_text(message))


def conversation_messages(conversation: dict[str, Any]) -> list[dict[str, Any]]:
    """Visible user/Copilot messages of a saved conversation, in order."""
    messages = conversation.get("messages")
    if not isinstance(messages, list):
        return []
    return [
        m for m in messages
        if is_visible_message(m) and m.get("author") in ("user", "bot")
    ]


def chat_title(chat: dict[str, Any], limit: int = 90) -> str:
    title = " ".join(str(chat.get("chatName") or "").split())
    if not title:
        title = " ".join(str(chat.get("preview") or "").split())
    if not title:
        title = "(untitled chat)"
    return title if len(title) <= limit else title[: limit - 1] + "…"


def format_time(value: Any) -> str:
    """Format a server timestamp (ms number, seconds, or ISO string) locally."""
    if value in (None, ""):
        return ""
    try:
        if isinstance(value, (int, float)):
            seconds = float(value)
            if seconds > 1e12:
                seconds /= 1000.0
            dt = datetime.fromtimestamp(seconds)
        elif isinstance(value, str):
            text = value.strip()
            if text.isdigit():
                seconds = float(text)
                if seconds > 1e12:
                    seconds /= 1000.0
                dt = datetime.fromtimestamp(seconds)
            else:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone()
        else:
            return ""
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(value)[:24]
