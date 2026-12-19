"""Command-line entry points for Copilot 365 TUI."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any

from .auth import BOOTSTRAPS, PROFILES, AuthManager, begin_browser_login, bootstrap_for, complete_browser_login, device_login, save_auth_url
from .errors import AuthError, CopilotTuiError
from .client import stream_turn
from .protocol import normalize_locale, normalize_time_zone
from . import history as account_history

VERSION = "0.1.0"


def _print(text: str = "", *, err: bool = False) -> None:
    print(text, file=sys.stderr if err else sys.stdout, flush=True)


def _choose_profile() -> str:
    if not sys.stdin.isatty():
        raise AuthError("Choose an account type explicitly: 'copilot-tui login --profile work' or '--profile personal'.")
    _print("Which Microsoft account do you want to use?")
    _print("  1) Work or school account  (Microsoft 365 Copilot for work, includes Work IQ)")
    _print("  2) Personal Microsoft account  (consumer Copilot; your Outlook/Hotmail account)")
    while True:
        try:
            choice = input("Selection [1]: ").strip() or "1"
        except EOFError as exc:
            raise AuthError("No selection was made.") from exc
        if choice in ("1", "work", "w"):
            return "work"
        if choice in ("2", "personal", "p"):
            return "personal"
        _print("Please enter 1 or 2.", err=True)


def _login_browser(args: argparse.Namespace, profile: str) -> int:
    attempt = begin_browser_login(profile)
    _print("")
    _print("Microsoft 365 Copilot — browser login (auth-code + PKCE)")
    _print("This is the same sign-in https://m365.cloud.microsoft/chat uses in a real browser.")
    _print("")
    _print("  STEP 1  Open this URL in Chrome (any computer/phone/browser):")
    _print(f"          {attempt.url}")
    try:
        _print(f"          (The URL is also saved at {save_auth_url(attempt.url)} — open/copy it from there if terminal selection is unavailable. Inside the TUI, use the Open in browser button instead.)")
    except OSError:
        pass
    _print("")
    _print("  STEP 2  Sign in there. The browser will bounce through a landing/nativeclient page — that is expected.")
    _print("  STEP 3  In that browser tab: F12 -> Network -> Preserve log, find and click the request")
    _print(f"          to '{attempt.redirect_uri}'. The code is in the POST form data, not the URL:")
    _print("          in the details pane on the right open the Payload tab and copy the 'code' value,")
    _print("          or right-click the request -> Copy -> Copy as cURL (cmd) and paste the whole text.")
    _print("  STEP 4  Paste the code value, the full callback URL, or the whole curl text below.")
    _print("")
    try:
        callback = input("Paste code / callback URL / curl text: ").strip()
    except EOFError as exc:
        raise AuthError("No callback URL was provided.") from exc
    if not callback:
        raise AuthError("No callback URL was provided.")
    record = complete_browser_login(callback, attempt, profile)
    account = record.get("account") or {}
    actual = record.get("profile") or profile
    _print("")
    _print(f"Signed in as {account.get('name') or 'Microsoft account'}" + (f" <{account.get('email')}>" if account.get("email") else "") + ".")
    _print(f"Copilot mode: {'Work / school (Work IQ)' if actual == 'work' else 'Personal Microsoft account (consumer Copilot)'}")
    _print("Tokens saved to the private local store. Start the TUI with: copilot-tui")
    return 0


def _login(args: argparse.Namespace) -> int:
    profile = args.profile or _choose_profile()
    if getattr(args, "browser", False):
        return _login_browser(args, profile)
    boot = bootstrap_for(profile, args.bootstrap)
    _print("")
    _print("Microsoft 365 Copilot — device login")
    _print("The browser is opened on another computer or phone. Nothing needs to run on this host except this CLI.")
    if profile == "personal":
        _print(f"Personal account path: {boot.label} (FOCI) -> Copilot web token.")
        _print("")
        _print("  Note for personal/family accounts: Microsoft usually refuses device-code")
        _print("  consent for these bootstrap apps (invalid_request). The supported path is")
        _print("  the browser flow — press Ctrl+C now and run:")
        _print("      copilot-tui run --browser --tier personal")
        _print("  (sign in inside the TUI with Open in browser; no URL copying needed.)")
        _print("  Continuing with device code anyway…")
    else:
        _print("Work/school path: Microsoft Office public client -> Copilot web token.")
    _print("")

    def on_code(info: dict[str, Any], bootstrap: Any) -> None:
        minutes = max(1, int(info.get("expires_in") or 900) // 60)
        _print("=" * 68)
        _print("  STEP 1  Open this URL in a browser on ANY computer or phone:")
        _print(f"          {info['verification_uri']}")
        _print("")
        _print("  STEP 2  Enter this device code:")
        _print(f"          {info['user_code']}")
        _print("")
        _print(f"  Sign-in app shown by Microsoft: {bootstrap.label} ({bootstrap.key})")
        _print(f"  Code expires in about {minutes} minutes. This terminal waits for approval.")
        complete = info.get("verification_uri_complete")
        if complete and complete != info["verification_uri"]:
            _print(f"  (Direct link with code: {complete})")
        _print("=" * 68)
        _print("", )

    def on_status(message: str) -> None:
        _print(f"… {message}")

    try:
        record = device_login(profile, bootstrap=args.bootstrap, on_code=on_code, on_status=on_status)
    except KeyboardInterrupt:
        _print("\nLogin cancelled. No tokens were saved.", err=True)
        return 130

    account = record.get("account") or {}
    actual = record.get("profile") or profile
    _print("")
    _print(f"Signed in as {account.get('name') or 'Microsoft account'}" + (f" <{account.get('email')}>" if account.get("email") else "") + ".")
    _print(f"Copilot mode: {'Work / school (Work IQ)' if actual == 'work' else 'Personal Microsoft account (consumer Copilot)'}")
    if actual != profile:
        _print(f"Note: requested profile was {profile}, but Microsoft's token identifies this as {actual}; using {actual}.", err=True)
    _print("Tokens saved to the private local store. Start the TUI with: copilot-tui")
    return 0


def _history_identity(args: argparse.Namespace) -> tuple[str, str, str, str]:
    manager = AuthManager()
    token, record = manager.get_access_token()
    account = record.get("account") or {}
    oid = str(account.get("oid") or "")
    tid = str(account.get("tid") or "")
    tier = getattr(args, "tier", "auto")
    if tier == "auto":
        tier = record.get("profile") or "work"
    if not oid or not tid:
        raise AuthError("Saved Copilot session is missing account routing information. Run 'copilot-tui login' again.")
    return token, oid, tid, tier


def _history_list(args: argparse.Namespace) -> int:
    token, oid, tid, tier = _history_identity(args)
    chats = account_history.list_chats(token, oid, tid, tier)
    limit = getattr(args, "limit", None)
    if limit:
        chats = chats[: max(0, int(limit))]
    if getattr(args, "json", False):
        payload = {
            "total": len(chats),
            "chats": [
                {
                    "conversationId": str(chat.get("conversationId") or ""),
                    "title": account_history.chat_title(chat, limit=500),
                    "createTimeUtc": chat.get("createTimeUtc"),
                    "updateTimeUtc": chat.get("updateTimeUtc"),
                    "preview": chat.get("preview"),
                }
                for chat in chats
            ],
        }
        _print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if not chats:
        _print("No saved chats found in your Copilot account. (TUI chats are kept on this computer, not in the account.)")
        return 0
    _print(f"Saved Copilot chats in your account ({len(chats)}):")
    for index, chat in enumerate(chats, start=1):
        when = account_history.format_time(chat.get("updateTimeUtc") or chat.get("createTimeUtc"))
        title = account_history.chat_title(chat)
        cid = str(chat.get("conversationId") or "")
        _print(f"  {index:>2}. {when}  {title}  [{cid}]")
    _print("")
    _print("Show one with: copilot-tui chats show <number|conversationId>")
    return 0


def _history_show(args: argparse.Namespace) -> int:
    token, oid, tid, tier = _history_identity(args)
    target = str(args.conversation or "").strip()
    if not target:
        raise CopilotTuiError("Provide a chat number or conversation id: copilot-tui chats show <number|id>.")
    if target.isdigit():
        chats = account_history.list_chats(token, oid, tid, tier)
        index = int(target)
        if not 1 <= index <= len(chats):
            raise CopilotTuiError(f"No saved chat number {index}. Run 'copilot-tui chats list' first.")
        target = str(chats[index - 1].get("conversationId") or "")
    conversation = account_history.fetch_conversation(token, oid, tid, target, tier)
    messages = account_history.conversation_messages(conversation)
    title = account_history.chat_title(conversation, limit=200)
    if getattr(args, "json", False):
        _print(json.dumps({
            "conversationId": str(conversation.get("conversationId") or target),
            "title": title,
            "createTimeUtc": conversation.get("createTimeUtc"),
            "updateTimeUtc": conversation.get("updateTimeUtc"),
            "messages": [
                {
                    "author": m.get("author"),
                    "text": account_history.message_text(m),
                    "createdAt": m.get("createdAt"),
                    "messageType": m.get("messageType"),
                    "contentOrigin": m.get("contentOrigin"),
                }
                for m in messages
            ],
        }, ensure_ascii=False, indent=2))
        return 0
    when = account_history.format_time(conversation.get("createTimeUtc"))
    _print(title)
    _print(f"Conversation: {conversation.get('conversationId') or target}" + (f"  ·  Created: {when}" if when else "") + f"  ·  {len(messages)} messages")
    for message in messages:
        role = "You" if message.get("author") == "user" else "Copilot"
        text = account_history.message_text(message).strip()
        _print("")
        _print(f"{role}:")
        _print(text)
    return 0


def _status(args: argparse.Namespace) -> int:
    manager = AuthManager()
    status = manager.status()
    if args.json:
        _print(json.dumps(status, indent=2, ensure_ascii=False))
        return 0 if status.get("loggedIn") else 3
    if not status.get("loggedIn"):
        _print("Not signed in. Run: copilot-tui login")
        return 3
    remaining = int(status.get("expiresInSeconds") or 0)
    profile_label = "Work / school (Work IQ)" if status.get("profile") == "work" else "Personal Microsoft account"
    _print(f"Account: {status.get('account')} <{status.get('email')}>")
    _print(f"Mode: {profile_label}")
    _print(f"Bootstrap used: {status.get('bootstrap')}")
    _print(f"Access token expires in: {remaining // 60} min (auto-refreshed on use)")
    _print(f"Token store: {status.get('store')} (mode 0600)")
    _print("Chat history: temporary in the account (disableMemory); TUI chats are kept on this computer under chats/ in the state folder")
    return 0


def _logout(args: argparse.Namespace) -> int:
    manager = AuthManager()
    existed = manager.logout()
    _print("Signed out locally. Saved Copilot tokens were removed." if existed else "Already signed out; no token file existed.")
    return 0


def _read_prompt(positionals: list[str]) -> str:
    wants_stdin = "-" in positionals
    words = [p for p in positionals if p != "-"]
    prompt = " ".join(words)
    if wants_stdin or (not prompt and not sys.stdin.isatty()):
        stdin_text = sys.stdin.read() if not sys.stdin.isatty() else ""
        prompt = "\n".join(x for x in (prompt.rstrip(), stdin_text.strip()) if x)
    prompt = prompt.replace("\r\n", "\n").strip()
    if not prompt:
        raise CopilotTuiError("No prompt provided. Pass it in quotes or pipe text to 'copilot-tui ask -'.")
    return prompt


async def _run_ask(args: argparse.Namespace, prompt: str) -> int:
    manager = AuthManager()
    token, record = manager.get_access_token()
    tier = args.tier if args.tier != "auto" else (record.get("profile") or "work")
    printed = ""
    state: dict[str, Any] = {"answer": ""}

    def on_update(answer: str) -> None:
        nonlocal printed
        state["answer"] = answer
        if args.json:
            return
        if answer.startswith(printed):
            sys.stdout.write(answer[len(printed):])
            sys.stdout.flush()
            printed = answer
        elif not printed.startswith(answer):
            # Rewrite/non-monotonic update: show the complete current answer.
            sys.stdout.write("\n" + answer)
            sys.stdout.flush()
            printed = answer

    tz_name, tz_offset = _local_time_zone()
    account = record.get("account") or {}
    result = await stream_turn(
        token, prompt, tier, None,
        on_update=on_update, timeout_seconds=args.timeout,
        locale=_locale_tag(), time_zone=tz_name, time_zone_offset=tz_offset,
        oid=account.get("oid") or None, tid=account.get("chathub_tid") or account.get("tid") or None,
    )
    if args.json:
        _print(json.dumps({
            "text": result.text,
            "conversationId": result.conversation.conversation_id,
            "tier": tier,
            "turns": result.conversation.turns,
        }, ensure_ascii=False, indent=2))
    else:
        if not printed:
            sys.stdout.write(result.text)
        elif result.text != printed:
            if result.text.startswith(printed):
                sys.stdout.write(result.text[len(printed):])
            else:
                sys.stdout.write("\n" + result.text)
        sys.stdout.write("\n")
        sys.stdout.flush()
    return 0


def _ask(args: argparse.Namespace) -> int:
    prompt = _read_prompt(args.prompt)
    return asyncio.run(_run_ask(args, prompt))


def _locale_tag() -> str:
    # System LANG is not trusted here: the verified live path used "en-us",
    # while deriving the locale from LANG (e.g. sv-SE) is one of the
    # two suspects for the TUI's InvalidRequest. Override with
    # COPILOT_TUI_LOCALE if you know ChatHub accepts your locale.
    return normalize_locale(os.environ.get("COPILOT_TUI_LOCALE") or "en-us")


def _iana_time_zone_name() -> str | None:
    """Best-effort local IANA name; ``time.tzname`` abbreviations are not IANA."""
    link = os.path.realpath("/etc/localtime")
    marker = "zoneinfo/"
    if marker in link:
        return link.split(marker, 1)[1] or None
    try:
        with open("/etc/timezone", encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        pass
    from datetime import datetime

    key = getattr(datetime.now().astimezone().tzinfo, "key", None)
    return key if isinstance(key, str) and key else None


def _local_time_zone() -> tuple[str, int]:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    name = os.environ.get("COPILOT_TUI_TIME_ZONE") or _iana_time_zone_name() or "UTC"
    # normalized first (with offset 0) so an abbreviation falls back to UTC/0
    name, _ = normalize_time_zone(name)
    if name == "UTC":
        return "UTC", 0
    try:
        offset = datetime.now(ZoneInfo(name)).utcoffset()
        return name, int(offset.total_seconds()) // 60 if offset is not None else 0
    except Exception:
        return "UTC", 0


def _run_tui(args: argparse.Namespace) -> int:
    resume = None
    if getattr(args, "resume", None):
        from . import chatstore

        resume = chatstore.load_chat(args.resume)  # unknown id: error before anything starts
    manager = AuthManager()
    browser = getattr(args, "browser", False)
    if browser or manager.load() is None:
        if not sys.stdin.isatty():
            raise AuthError("Not signed in. Run 'copilot-tui login --browser --profile personal' first.")
        from .app import BrowserLoginApp  # imported lazily so 'login' does not need Textual to start

        if browser:
            profile = args.tier if getattr(args, "tier", "auto") != "auto" else _choose_profile()
            if not BrowserLoginApp(profile).run():
                _print("Browser sign-in cancelled or failed. No tokens were saved.", err=True)
                return 130
        else:
            _print("No saved Copilot session. Starting device login first…", err=True)
            class _LoginArgs:
                profile = None
                bootstrap = None
                browser = False
            code = _login(_LoginArgs())  # type: ignore[arg-type]
            if code != 0:
                return code
    token, record = manager.get_access_token()
    tier = args.tier if args.tier != "auto" else (record.get("profile") or "work")
    if resume is not None and not resume.tier:
        resume.tier = tier
    from .app import CopilotTuiApp  # imported lazily so 'login' does not need Textual to start

    tz_name, tz_offset = _local_time_zone()
    app = CopilotTuiApp(manager, tier, locale=_locale_tag(), time_zone=tz_name, time_zone_offset=tz_offset, resume=resume)
    app.run()
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="copilot-tui",
        description="Unofficial Linux TUI for Microsoft 365 Copilot with Microsoft device-code login.",
        epilog="First run: copilot-tui login --profile work   (or --profile personal). Then run: copilot-tui",
    )
    parser.add_argument("--version", action="version", version=f"copilot-tui {VERSION}")
    sub = parser.add_subparsers(dest="command")

    login = sub.add_parser("login", help="Sign in using a Microsoft device code")
    login.add_argument("--profile", choices=PROFILES, help="work (Microsoft 365 Copilot for work) or personal (consumer Microsoft account)")
    login.add_argument("--bootstrap", choices=list(BOOTSTRAPS), help="Override the first-party OAuth bootstrap client")
    login.add_argument("--browser", action="store_true", help="Browser auth-code PKCE login: open the printed URL in Chrome and paste back the nativeclient callback URL (recommended for personal/family accounts, whose device-code consent Microsoft refuses)")
    login.set_defaults(func=_login)

    status = sub.add_parser("status", help="Show the signed-in account and token status")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=_status)

    logout = sub.add_parser("logout", help="Remove saved Copilot tokens")
    logout.set_defaults(func=_logout)

    chats = sub.add_parser("chats", help="Browse saved chats from your Copilot account")
    chats.set_defaults(func=_history_list, json=False, limit=None, tier="auto")
    csub = chats.add_subparsers(dest="chats_command")
    chats_list = csub.add_parser("list", help="List saved chats in your Copilot account (default)")
    chats_list.add_argument("--json", action="store_true")
    chats_list.add_argument("--limit", type=int, default=None, help="Show at most this many chats")
    chats_list.add_argument("--tier", choices=["auto", "work", "personal"], default="auto")
    chats_list.set_defaults(func=_history_list)
    chats_show = csub.add_parser("show", help="Show a saved chat by list number or conversation id")
    chats_show.add_argument("conversation", help="1-based list number from 'chats list', or a conversation id")
    chats_show.add_argument("--json", action="store_true")
    chats_show.add_argument("--tier", choices=["auto", "work", "personal"], default="auto")
    chats_show.set_defaults(func=_history_show)

    ask = sub.add_parser("ask", help="One-shot non-interactive prompt (streams the answer to stdout)")
    ask.add_argument("prompt", nargs="*")
    ask.add_argument("--timeout", type=float, default=240.0, help="Reply timeout in seconds (default: 240)")
    ask.add_argument("--tier", choices=["auto", "work", "personal"], default="auto", help="Override detected account mode")
    ask.add_argument("--json", action="store_true", help="Print final result as JSON instead of streaming text")
    ask.set_defaults(func=_ask)

    run = sub.add_parser("run", help="Launch the Textual TUI (same as no subcommand)")
    run.add_argument("--tier", choices=["auto", "work", "personal"], default="auto", help="Override detected account mode")
    run.add_argument("--browser", action="store_true", help="Sign in with the browser PKCE flow inside the TUI before launching (recommended for personal/family accounts); replaces any saved session")
    run.add_argument("--resume", metavar="CONVERSATION_ID", help="Reopen a chat stored on this computer (<state>/chats/<id>.jsonl) and continue it")
    run.set_defaults(func=_run_tui)

    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    parser = _build_parser()
    raw = list(sys.argv[1:]) if argv is None else list(argv)
    # No subcommand means `run` (the TUI): bare `copilot-tui --tier personal`
    # must reach the run parser, whose --tier the top level does not define.
    if not raw:
        raw = ["run"]
    elif raw[0].startswith("-") and raw[0] not in ("-h", "--help", "--version"):
        raw = ["run", *raw]
    args = parser.parse_args(raw)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        _print("\nCancelled.", err=True)
        return 130
    except CopilotTuiError as exc:
        _print(f"copilot-tui: {exc}", err=True)
        return int(getattr(exc, "exit_code", 1))
    except Exception as exc:
        _print(f"copilot-tui: unexpected error ({type(exc).__name__}).", err=True)
        if os.environ.get("COPILOT_TUI_DEBUG"):
            import traceback
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
