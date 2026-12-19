"""Microsoft 365 Copilot ChatHub (SignalR-over-WebSocket) protocol helpers.

This is an unofficial, reverse-engineered browser protocol. It is deliberately
isolated from the transport and UI so the pure frame-building logic can be
tested without network access.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HOST = "substrate.office.com"
ORIGIN = "https://m365.cloud.microsoft"
RECORD_SEPARATOR = "\x1e"

ALLOWED_MESSAGE_TYPES = [
    "Chat", "Suggestion", "InternalSearchQuery", "Disengaged", "InternalLoaderMessage", "Progress",
    "GeneratedCode", "RenderCardRequest", "AdsQuery", "SemanticSerp", "GenerateContentQuery",
    "GenerateGraphicArt", "SearchQuery", "ConfirmationCard", "AuthError", "DeveloperLogs", "TriggerPlugin",
    "HintInvocation", "MemoryUpdate", "EndOfRequest", "TriggerConfirmation", "ResumeInvokeAction",
    "ResumeUserInputRequest", "TriggerUserInputRequest", "EscapeHatch", "TriggerPluginAuth", "ResumePluginAuth",
    "SideBySide", "ReferencesListComplete", "SwitchRespondingEndpoint",
]
ENTERPRISE_EXTRA_MESSAGE_TYPES = [
    "ReferencesListComplete", "EndOfRequest", "MemoryUpdate", "TriggerPlugin", "AuthError", "SwitchRespondingEndpoint",
]
ENTERPRISE_OPTION_SETS = [
    "enterprise_flux_image", "enterprise_flux_web", "enterprise_flux_work", "enterprise_toolbox_with_skdsstore",
    "enterprise_pagination_support", "enterprise_flux_work_code_interpreter",
    "enterprise_code_interpreter_citation_fix", "bizchat_enable_federated_connectors", "at_mention_plugins_enable",
]
CONSUMER_OPTION_SETS = [
    "search_result_progress_messages_with_search_queries", "update_textdoc_response_after_streaming",
    "deepleo_networking_timeout_10minutes_canmore", "cwc_flux_image", "cwc_code_interpreter",
    "cwc_code_interpreter_amsfix", "cwcfluxgptv", "flux_v3_gptv_enable_upload_multi_image_in_turn_wo_ch",
    "gptvnorm2048", "cwc_code_interpreter_citation_fix", "code_interpreter_interactive_charts",
    "cwc_code_interpreter_interactive_charts_inline_image", "code_interpreter_matplotlib_patching",
    "cwc_fileupload_odb", "update_memory_plugin", "add_custom_instructions", "cwc_flux_v3",
    "flux_v3_progress_messages", "enable_batch_token_processing", "enable_gg_gpt", "async_client_interaction",
    "flux_v3_references", "flux_v3_references_entities", "flux_v3_references_ci", "add_filestore_filetype",
    "cwc_code_interpreter_citation_sourceannotations", "cdxcwc_code_interpreter_hallucinated_url_filter",
    "flux_v3_image_gen_enable_dimensions", "flux_v3_image_gen_enable_non_watermarked_storage",
    "flux_v3_image_gen_enable_icon_dimensions", "flux_v3_image_gen_enable_system_text_with_params",
    "flux_v3_image_gen_enable_designer_dimensions_meta_prompting_in_system_prompts",
    "flux_v3_image_gen_enable_story", "rich_responses",
]
WEB_VARIANTS = [
    "EnableMcpServerWidgets", "feature.EnableMcpServerWidgets", "feature.EnableLuForChatCIQ", "feature.enableChatCIQPlugin",
    "EnableRequestPlugins", "feature.EnableSensitivityLabels", "EnableUnsupportedUrlDetector",
    "feature.IsCustomEngineCopilotEnabled", "feature.bizchatfluxv3", "feature.enablechatpages", "feature.enableCodeCanvas",
    "feature.turnOnDARecommendation", "feature.IsStreamingModeInChatRequestEnabled", "IncludeSourceAttributionsConcise",
    "SkipPublishEmptyMessage", "feature.EnableDeduplicatingSourceAttributions", "Enable3PActionProgressMessages",
    "feature.enableClientWebRtc", "feature.EnableMeetingRecapOfSeriesMeetingWithCiq", "feature.cwcfluxv3fe",
    "feature.cwcfluxv3fem", "feature.EnableReferencesListCompleteSignal", "feature.StorageMessageSplitDisabled",
    "feature.EnableCuaTakeControlApi", "SingletonEnvOn", "EnableComposeWidget", "feature.cwcallowedos",
    "feature.EnableMergingPureDeltas", "feature.disabledisallowedmsgs", "feature.enableCitationsForSynthesisData",
    "feature.EnableConversationShareApis", "feature.enableGenerateGraphicArtOptionsSet", "cdximagen",
    "feature.EnableUpdatedUXForConfirmationDialog", "feature.EnableContentApiandDocTypeHtmlInRichAnswers",
    "cdxgrounding_api_v2_rich_web_answers_reference_bottom_force", "cdxenablerenderforisocomp",
    "feature.EnableClientFileURLSupportForOfficeWebPaidCopilot", "feature.EnableDesignEditorImageGrounding",
    "feature.EnableDesignerEditor", "feature.EnableSkipRehydrationForSpeCIdImages", "feature.EnablePersonalizationForMSA",
    "agt_bizchat_enableRichResponses", "feature.EnableBase64DataInMessageAnnotations", "feature.EnableSkipEmittingMessageOnFlush",
    "feature.EnableRemoveEmptySourceAttributions", "feature.EnableRemoveStreamingMode",
]

ENTERPRISE_OPTION_SETS = ENTERPRISE_OPTION_SETS
CONSUMER_OPTION_SETS = CONSUMER_OPTION_SETS


@dataclass
class Conversation:
    """State needed to continue a temporary Copilot conversation."""
    conversation_id: str
    session_id: str
    turns: int = 0


_LOCALE_RE = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{2,8})*$")
_SIMPLE_TIME_ZONES = {"UTC", "GMT"}


def normalize_locale(value: str | None) -> str:
    """Return a ``ll-CC``-style locale, falling back to verified ``en-us``.

    ``C``/``POSIX`` locales and malformed values must never reach the wire:
    the only locale verified live against ChatHub is ``en-us``.
    """
    cleaned = str(value or "").strip().split(".")[0].replace("_", "-").lower()
    if not cleaned or cleaned in ("c", "posix"):
        return "en-us"
    return cleaned if _LOCALE_RE.match(cleaned) else "en-us"


def normalize_time_zone(value: str | None, offset_minutes: int = 0) -> tuple[str, int]:
    """Return ``(iana_name, offset_minutes)`` for ChatHub ``locationInfo``.

    ChatHub rejects non-IANA names: a ``time.tzname`` abbreviation such as
    ``CST``/``CEST`` (what the TUI used to send, live ``InvalidRequest``)
    is not a zone. Only ``Area/City`` names (or ``UTC``/``GMT``) that load in
    :mod:`zoneinfo` pass; anything else falls back to ``UTC``/0 so the name
    and offset stay mutually consistent.
    """
    name = str(value or "").strip()
    if name in _SIMPLE_TIME_ZONES:
        return name, int(offset_minutes)
    if "/" not in name:
        return "UTC", 0
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return "UTC", 0
    try:
        offset = int(offset_minutes)
    except (TypeError, ValueError):
        offset = 0
    return name, offset


def encode_frame(obj: Any) -> str:
    import json
    return json.dumps(obj, separators=(",", ":")) + RECORD_SEPARATOR


def handshake_frame() -> str:
    return encode_frame({"protocol": "json", "version": 1})


def keepalive_frame() -> str:
    return encode_frame({"type": 6})


METRICS_FRAME = {
    "arguments": [
        {"Timestamps": {"ConnectionEstablished": "", "ConnectionStart": "", "UserInputStart": "", "UserInputSubmit": ""}}
    ],
    "target": "Metrics",
    "type": 1,
}


def metrics_frame() -> str:
    return encode_frame(METRICS_FRAME)


def build_ws_url(
    access_token: str,
    tier: str,
    conversation_id: str,
    session_id: str,
    session_key: str,
    oid: str | None = None,
    tid: str | None = None,
) -> str:
    """Build the Chathub WebSocket URL. Never log this value: it contains a bearer token.

    ``oid``/``tid`` may be supplied by the caller (from the stored account
    record): personal/consumer access tokens can be opaque JWE blobs whose
    claims cannot be read, unlike enterprise JWTs.
    """
    import base64
    import json

    claims: dict = {}
    parts = str(access_token or "").split(".")
    if len(parts) == 3:
        try:
            payload = parts[1]
            payload += "=" * (-len(payload) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(payload))
            claims = decoded if isinstance(decoded, dict) else {}
        except Exception:
            claims = {}
    oid = oid or claims.get("oid")
    tid = tid or claims.get("tid")
    if not oid or not tid:
        raise ValueError("Copilot access token is missing oid/tid claims")
    work = tier == "work"
    query = {
        "chatsessionid": session_key,
        "XRoutingParameterSessionKey": session_key,
        "clientrequestid": session_key,
        "X-SessionId": session_id,
        "ConversationId": conversation_id,
        "access_token": access_token,
        "variants": ",".join(WEB_VARIANTS),
        "source": "officeweb",
        "product": "Office",
        "agentHost": "Bizchat.FullScreen",
        "licenseType": "Premium" if work else "Starter",
        "isEdu": "false",
        "agent": "work" if work else "web",
        "scenario": "officeweb" if work else "OfficeWebPaidConsumerCopilot",
        "disableMemory": "1",
    }
    return f"wss://{HOST}/m365Copilot/Chathub/{oid}@{tid}?{urlencode(query)}"


def build_chat_invocation(
    text: str,
    tier: str,
    conversation_id: str,
    session_id: str,
    session_key: str,
    trace_id: str,
    *,
    is_start_of_session: bool,
    locale: str = "en-us",
    time_zone: str = "UTC",
    time_zone_offset: int = 0,
) -> dict[str, Any]:
    locale = normalize_locale(locale)
    time_zone, time_zone_offset = normalize_time_zone(time_zone, time_zone_offset)
    work = tier == "work"
    client_info = {
        "clientAppName": "Office", "clientPlatform": "mcmcopilot-web", "clientEntrypoint": "mcmcopilot-officeweb",
        "clientSessionId": session_id, "ProductCategory": "Chat", "clientAppType": "Web",
        "productEntryPoint": "ChatPanel", "deviceOS": "Linux", "deviceType": "Desktop", "clientPlatformVersion": "10",
    }
    return {
        "type": 4, "target": "chat", "invocationId": "0",
        "arguments": [{
            "allowedMessageTypes": (ALLOWED_MESSAGE_TYPES + ENTERPRISE_EXTRA_MESSAGE_TYPES) if work else ALLOWED_MESSAGE_TYPES,
            "clientCorrelationId": trace_id,
            "clientInfo": client_info,
            "conversationId": conversation_id,
            "extraExtensionParameters": {},
            "isStartOfSession": is_start_of_session,
            "message": {
                "adaptiveCards": [], "attachments": None, "author": "user", "clientInfo": client_info,
                "clientPreferences": {}, "connectedFederatedConnections": ["dummyId"],
                "entityAnnotationTypes": ["People", "File", "Event", "Email", "TeamsMessage"],
                "experienceType": "Default", "inputMethod": "Keyboard", "locale": locale,
                "locationInfo": {"timeZone": time_zone, "timeZoneOffset": time_zone_offset},
                "messageType": "Chat", "requestId": session_key, "text": text,
            },
            "isSbsSupported": True, "options": {},
            "optionsSets": ENTERPRISE_OPTION_SETS if work else CONSUMER_OPTION_SETS,
            "plugins": [{"Id": "BingWebSearch", "Source": "BuiltIn"}],
            "productThreadType": "Office", "renderReferencesBehindEOS": True, "sessionId": session_id, "sliceIds": [],
            "source": "officeweb", "streamingMode": "ConciseWithPadding", "threadLevelGptId": {}, "tone": "Magic",
            "toolChoice": None, "traceId": trace_id, "disconnectBehavior": "continue",
        }],
    }


def split_frames(buffer: str) -> tuple[list[str], str]:
    """Split complete SignalR record-separated frames from a receive buffer."""
    parts = buffer.split(RECORD_SEPARATOR)
    rest = parts.pop() if parts else ""
    return [part for part in parts if part.strip()], rest


def parse_json_frame(raw: str) -> dict[str, Any] | None:
    import json
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else None
    except Exception:
        return None


def _is_tool_progress(message: dict[str, Any]) -> bool:
    return message.get("messageType") == "Progress" or message.get("contentType") in (
        "SearchResults", "Code", "ToolCall", "EarlyProgress"
    )


def is_tool_progress_frame(frame: dict[str, Any] | None) -> bool:
    if not frame or frame.get("type") != 1 or frame.get("target") != "update":
        return False
    args = frame.get("arguments")
    first = args[0] if isinstance(args, list) and args and isinstance(args[0], dict) else {}
    messages = first.get("messages")
    if not isinstance(messages, list):
        return False
    return any(isinstance(message, dict) and _is_tool_progress(message) for message in messages)


def extract_progress_text(frame: dict[str, Any] | None) -> str:
    if not frame or frame.get("type") != 1 or frame.get("target") != "update":
        return ""
    args = frame.get("arguments")
    first = args[0] if isinstance(args, list) and args and isinstance(args[0], dict) else {}
    messages = first.get("messages")
    if not isinstance(messages, list):
        return ""
    texts = [str(m.get("text", "")).strip() for m in messages if isinstance(m, dict) and m.get("text")]
    return " · ".join(dict.fromkeys(t for t in texts if t))


def accumulate_answer(previous: str, frame: dict[str, Any] | None) -> str:
    """Return the new accumulated answer for an update frame.

    Copilot sends bot text as a growing snapshot in ``messages[].text``; some
    surfaces instead send incremental ``writeAtCursor`` fragments. Progress
    frames are ignored so search/code progress never leaks into the answer.
    """
    if not frame or frame.get("type") != 1 or frame.get("target") != "update":
        return previous
    if is_tool_progress_frame(frame):
        return previous
    args = frame.get("arguments")
    first = args[0] if isinstance(args, list) and args and isinstance(args[0], dict) else {}
    messages = first.get("messages")
    snapshot: str | None = None
    if isinstance(messages, list):
        for message in reversed(messages):
            if not isinstance(message, dict):
                continue
            if _is_tool_progress(message):
                continue
            text = message.get("text")
            if message.get("author") in ("bot", None) and isinstance(text, str) and text:
                snapshot = text
                break
    if snapshot is not None:
        return snapshot
    write_at_cursor = first.get("writeAtCursor")
    if isinstance(write_at_cursor, str) and write_at_cursor:
        return previous + write_at_cursor
    return previous


def result_error(frame: dict[str, Any] | None) -> str | None:
    """Return a safe user-facing error if a type 2 frame reports failure."""
    if not frame or frame.get("type") != 2:
        return None
    item = frame.get("item")
    if isinstance(item, list):
        item = item[0] if item else {}
    result = item.get("result") if isinstance(item, dict) else None
    if not isinstance(result, dict):
        return None
    if result.get("error") or result.get("value") != "Success":
        value = str(result.get("value") or "")
        if value in ("Throttled", "PerUserThrottled"):
            return "Copilot is rate-limiting requests right now. Try again shortly."
        if value == "OutOfCredits":
            return "Copilot reports that this account has run out of credits for that request."
        if value in ("InvalidCopilotLicense", "ForbiddenRequest", "PremiumModelUnavailableForLicense"):
            return "Microsoft 365 Copilot is not available for this account/licence, or access was refused."
        if value == "Disengaged":
            return "Copilot declined to answer this request."
        if value == "InternalError":
            return "Copilot could not complete the request (internal error)."
        return f"Copilot returned an error ({value or 'unknown'})."
    return None
