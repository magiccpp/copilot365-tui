# Copilot 365 TUI (experimental)

An unofficial Linux terminal UI for **Microsoft 365 Copilot**, with **Microsoft device-code login** so the browser can be opened on another computer or phone. No browser, Entra app registration, or tenant-admin consent is needed on the Linux host. The client talks to Microsoft's Copilot ChatHub WebSocket directly and streams the reply into a Textual TUI.

> **Project status: work in progress / experimental, published as-is.**
> The device-code work-account login, the native streaming client, the command-line path, and — after fixing its locale/timezone derivation — a live turn from inside the TUI (plus a continuation second turn) were verified live on the test host. See [Current verification status](#current-verification-status). Personal-account device login through this bridge is implemented but **not yet verified end-to-end**.

## What works

- **Device-code login for work/school accounts** through Microsoft's first-party Office public client, then a FOCI refresh-token exchange to the Copilot web client.
- **Token storage** in `~/.local/state/copilot-tui/tokens.json` with mode `0600`; automatic refresh-token rotation on use.
- **Native ChatHub streaming client** (SignalR JSON over WebSocket). Verified on the test host against a live work account for plain answers and a Work-IQ/work-context answer.
- **`copilot-tui ask`** non-interactive command, verified live on the test host.
- **Textual TUI** with a scrolling Markdown transcript, status bar, multiline prompt input (Enter sends, Shift+Enter inserts a newline, Ctrl+J also inserts a newline), streaming callbacks, temporary-chat behavior, `/new`, `/status`, `/copy` (copies the last reply via OSC 52, works over SSH when the terminal allows it), `/help`, and `/quit`.
- **18 offline unit tests** covering the protocol frames, profile selection, token storage, refresh rotation (plain and broker), device-code flow, browser shell/PKCE flow, and the Textual browser-login pilot, with fake HTTP responses. All pass on the test host.

## Current verification status

Stopped at the user's request. This is the exact handoff state:

| Area | Status |
| --- | --- |
| Test host | Ubuntu 24.04, Python 3.12, Chrome 152 (reference environment). |
| Work-account device login | **Verified live.** Code approved in a browser on another computer; the host polled the token, exchanged the FOCI refresh token for a Copilot web token, and saved it with mode 0600. |
| Native ChatHub — plain answer | **Verified live.** Sent a prompt over `wss://substrate.office.com/m365Copilot/Chathub/...`; saw progress, streamed text, `isLastUpdate`, and a successful `type:2` final frame. |
| Native ChatHub — work context | **Verified live.** A work-context question returned the expected answer, confirming that the work/enterprise invocation settings (`agent=work`, `licenseType=Premium`, enterprise option sets) reach organization grounding. |
| `copilot-tui ask` CLI | **Verified live on the test host.** Streamed answer and JSON output worked. |
| Textual TUI launch & layout | **Verified on the test host via tmux.** Top bar, Markdown transcript, input, hint line rendered. |
| Textual TUI live turn | **Verified live on the test host (fix applied).** Previously a prompt from the TUI returned `type:2 value=InvalidRequest` while `copilot-tui ask` with the same token worked. Cause: the TUI was the only path deriving `locale` from `LANG` (`sv-se`) and `timeZone` from `time.tzname` (`CST`, not an IANA name); the verified path used `en-us` + `UTC`. Fix: CLI defaults to `en-us` plus the local IANA zone (via `/etc/localtime`, never the abbreviation), overridable with `COPILOT_TUI_LOCALE` / `COPILOT_TUI_TIME_ZONE`, and `protocol.build_chat_invocation` rejects any non-IANA zone with a `UTC`/0 fallback. Retested via tmux on the test host: TUI sent `Reply with exactly: HELLO FROM TUI` and streamed back `HELLO FROM TUI`. |
| Conversation continuation | **Verified live on the test host.** In the same TUI session, a follow-up question (`What did I just ask you to reply with?`) was answered correctly from the prior turn, confirming reuse of `conversationId`/`sessionId` with a fresh socket and `isStartOfSession=false`. |
| Personal Microsoft account | **Chat + refresh verified live on the test host (2026-12-19)** with a browser-captured session: `ask` streamed a reply on the consumer tier, and a forced-expiry refresh succeeded via the broker exchange (see below). The fresh shell-client browser login (`--browser`) that replaces the capture is implemented and unit-tested; its first live paste-through still needs a browser sign-in. Device-code login for personal accounts remains blocked at consent. See below. |
| Token refresh after real expiry | **Verified live (personal, broker path):** access token forced to expiry on the test host, `copilot-tui ask` transparently refreshed via the broker exchange and answered. Enterprise plain refresh remains fake-tested only. |
| Logout/status | Implemented; status verified on the test host; logout unit-tested. |

## Personal Microsoft accounts

The first attempt (`AADSTS500200: User account … is a personal Microsoft account. Personal Microsoft accounts are not supported for this application unless explicitly invited to an organization.`) used the work-only authority and Copilot scopes on the Office client.

Findings from testing on the test host with the personal Outlook account:

1. Copilot scopes on the Office client from the `organizations` authority are rejected for a personal account.
2. Using the `common` authority with the Office client and **only** `openid profile offline_access` let the personal account sign in, but Microsoft returned **no refresh token** (`granted scopes: openid profile`). That is not enough to mint a Copilot token.
3. A third attempt used the **Microsoft Azure CLI public client** with `common` + `https://graph.microsoft.com/User.Read`. Live result (2026-12-19, personal Outlook account): the browser consent step failed with `invalid_request` — “The application is a first party application, the user does not have consent, and users are not permitted to consent to first party applications… should obtain pre-authorization for the resource server.” Azure CLI ↔ Graph `User.Read` is not pre-authorized for personal accounts. Additionally, Microsoft removed Azure CLI and Azure PowerShell from the FOCI family in February 2026, so that bootstrap could no longer exchange for a Copilot token even if a refresh token were issued. The personal default is now the **Microsoft Office public client** (`office-graph` bootstrap: same client, `common` + Graph `User.Read`) with **Visual Studio Code** (`--bootstrap vscode`) as an alternative FOCI member; both issue device codes, but browser approval/consent for a personal account is still to be confirmed live.

Personal-account Copilot is the consumer surface: no organization Work IQ, no tenant data, and feature/licence availability is whatever the personal Microsoft account is entitled to. **Treat `--profile personal` as experimental until the third flow is confirmed.**

## Install

Requirements: Linux with Python 3.11+ and outbound HTTPS/WSS to Microsoft. The reference test host used Python 3.12 and `uv`.

```bash
cd ~/copilot365-tui
uv venv .venv
uv pip install --python .venv/bin/python -e .
# optionally:
ln -s "$PWD/.venv/bin/copilot-tui" ~/.local/bin/copilot-tui
```

Dependencies: `textual>=8,<9`, `websockets>=15,<18`, `requests>=2.31`. Reference testing used Textual 8.2.8 and websockets 17.4.

## Login for personal/family accounts: browser flow inside the TUI

Device-code login for personal accounts is blocked at Microsoft's browser
consent step for the first-party bootstrap apps tried so far
(`invalid_request`: not pre-authorized for personal accounts), and the
Copilot web client itself rejects personal accounts at its authorize step
("use your work or school account"). The working browser flow therefore
mimics https://m365.cloud.microsoft/chat exactly as captured: sign in
against the M365 **shell client** (which accepts personal accounts), then
redeem its refresh token at the Copilot client with MSAL broker
parameters (`brk_*`, SPA `Origin`, `client_info`, `X-AnchorMailbox`,
scope `https://substrate.office.com/sydney/v2/.default`). Personal
refreshes use that broker exchange; plain redemption is refused
(`invalid_grant` / AADSTS90023 without Origin).

```bash
copilot-tui run --browser --tier personal   # or: copilot-tui login --profile personal --browser
```

The TUI shows the authorize URL with three ways to use it: **Open in
browser** (same-machine sign-in, no copying — works over WSL via the
Windows default browser), **Copy URL** (OSC 52; silently dropped by some
terminals/tmux configurations), and a fallback copy saved to
`auth-url.txt` in the state directory (terminal mouse selection does not
work inside a Textual app). Sign in there with the family account, then
paste into the TUI's sign-in field any of: the `code` value from the
`landingv2` request's form data (DevTools → Network → click the request
→ **Payload** tab in the right-hand details pane — the code is in the
POST body, not the URL), the whole Copy-as-cURL text (right-click →
Copy → Copy as cURL (cmd)), or a full
callback URL. Personal Sydney tokens are opaque
JWE, so the stored account also keeps the consumer `chathub_tid` used in
the Chathub path (`oid@chathub_tid`). Choosing *Personal* in the
device-code prompt prints a notice pointing here instead.

**Session lifetime (personal).** The Sydney access token is valid ~8 hours
and is refreshed transparently (broker exchange, 5-minute lead). The
refresh token, however, is issued to an SPA client, and Microsoft caps
SPA refresh tokens at **24 hours** (refresh chains inherit the original
deadline — see Entra "Refresh tokens in the Microsoft identity
platform"). Expect an interactive re-login roughly once a day for a
personal session; work-account device-code refresh tokens are public
clients (90 days). Verified: a silent `prompt=none` authorize in the
browser profile that already holds the Microsoft SSO session yields a
fresh code with no user interaction, so re-login can be automated
without pasting while that browser profile stays signed in.

## Login (device code on another computer)

```bash
# Work/school Microsoft 365 Copilot account
copilot-tui login --profile work

# Personal Microsoft account (experimental)
copilot-tui login --profile personal
```

The terminal prints a URL and a short code:

```text
Open this URL in a browser on ANY computer or phone:
    https://login.microsoft.com/device

Enter this device code:
    XXXXXXXX
```

Complete Microsoft sign-in/MFA there, then return to the waiting terminal. On success the CLI prints the signed-in account, mode (work vs personal), and stores tokens privately. Never commit or share `tokens.json`.

`login` without `--profile` asks interactively which account type to use. For scripts, pass `--profile` and `--bootstrap office|office-graph|vscode|azure-cli` explicitly.

## Use

```bash
copilot-tui                 # launch the TUI (runs device login first if needed)
copilot-tui ask "Reply with exactly: HELLO"
copilot-tui ask --json "What is 2+2?"
copilot-tui run --resume <conversationId>   # reopen a chat stored on this computer
copilot-tui status
copilot-tui logout
copilot-tui chats list [--json] [--limit N]    # saved chats from the Copilot account
copilot-tui chats show <number|conversationId> [--json]
```

TUI keys and commands:

- Enter — send the prompt
- Shift+Enter (or Ctrl+J) — insert a newline in the prompt
- Esc — Vim normal mode in the prompt box (see below); `/vim` toggles Vim keys, `COPILOT_TUI_VIM=0` starts with them off
- Ctrl+N — start a new conversation
- Ctrl+Q — quit
- `/new` — clear current conversation and start fresh
- `/chats` — open an interactive picker of saved chats from the Copilot account; move with ↑/↓, Enter opens read-only, Esc cancels
- `/open <number|conversationId>` — load a saved account chat directly
- In a loaded saved chat (transcript focused): `j`/`k` or ↑/↓ scroll a line, `Ctrl+D`/`Ctrl+U` half a page, `PgUp`/`PgDn` (or `Space`/`b`) a page, `g`/`G` top/bottom; `i`, Enter, or Esc returns to the prompt (Esc in the prompt goes back to the transcript). Saved-chat replies stored as `adaptiveCards` (empty `text`) are extracted in full.
- `/status` — account, mode, token expiry, current conversation id
- `/copy` — copy the last Copilot reply to the clipboard (OSC 52)
- `/help` — commands
- `/quit` / `/exit` — leave

### Local chat store and `run --resume`

TUI chats stay temporary in the Copilot account (`disableMemory=1`), but each
one is kept on this computer as `<state>/chats/<conversationId>.jsonl`, where
`<state>` is `$COPILOT_TUI_HOME`, else `$XDG_STATE_HOME/copilot-tui`, else
`~/.local/state/copilot-tui` (folder mode `0700`, files `0600`). One JSON
object per line, appended as the chat goes on:

```json
{"type": "chat", "conversationId": "…", "sessionId": "…", "tier": "work", "created": "2026-12-19T10:00:00Z"}
{"type": "message", "role": "user", "text": "When is the board meeting?", "time": "2026-12-19T10:00:05Z"}
{"type": "message", "role": "assistant", "text": "On **Tuesday**.", "time": "2026-12-19T10:00:09Z"}
```

- Nothing is written until the first prompt is sent. The prompt is written when
  it is sent, the reply when it is complete (final markdown text).
- The file name and the `chat` line keep the id the chat started with. If the
  chat later runs under other ids, a `{"type": "wire", "conversationId", "sessionId", "turns"}`
  line records them for resuming. Readers should ignore line types they do not know.
- `/new` (Ctrl+N) starts another file with the next prompt. `copilot-tui ask` is not stored.
- Other tools may read these files (agentdeck lists them); delete a file to forget a chat.

`copilot-tui run --resume <conversationId>` shows the saved messages and
continues that chat with the same conversation and session ids
(`isStartOfSession=false`). Verified live on a personal account: after
quitting and resuming, Copilot still answered from the earlier turns. If
Copilot rejects the first resumed turn, the TUI says so and goes on as a new
chat in the same file (Copilot then does not remember the earlier messages).
How long Copilot keeps a temporary conversation is not known. An id with no
file is an error with exit status 1.

### Vim keys in the prompt box

The prompt box is a modal editor. It starts in insert mode; the hint line
shows the mode (`-- INSERT --`, `-- NORMAL --`, `-- VISUAL --`) and any
pending command. Enter sends the prompt from any mode.

- Modes: `Esc` normal, `i a I A o O` insert, `v` visual, `V` visual line
- Motions (with counts): `h j k l`, `0 ^ $`, `w b e W B E`, `gg G`, `f F t T` + char, `; ,`, `%`
- Operators: `d c y` + motion or text object, `dd cc yy`, `D C Y`, `x X s S`, `r`, `~`, `J`, `p P`
- Text objects: `iw aw iW aW`, `i" a" i' a'`, `i( a( ib`, `i[ a[`, `i{ a{ iB`, `i< a<`
- `u` undo, `Ctrl+R` redo, `.` repeat the last change
- While a saved chat is open, `Esc` in normal mode moves to the transcript (`j/k` scroll); `i` returns to the prompt in insert mode

Not implemented: named registers, macros, marks, `/` search, ex commands.

TUI replies are temporary in the account (`disableMemory=1` in the ChatHub URL), matching the community protocol implementation; prompts should not appear in Copilot's recent chat list (they are kept locally, see above). `copilot-tui ask` is also temporary and one-shot. Account saved chats (from the normal web/app client) are listed/read via `/chats`, `/open`, and `copilot-tui chats ...`:

- `GET https://substrate.office.com/m365Copilot/GetChats?request=<json>&variants=<flags>` paginated with `syncState`; `GET https://substrate.office.com/m365Copilot/GetConversation?request=<json>` for one chat's messages.
- Auth: the existing Sydney token in the `Authorization: Bearer` header plus account headers `x-anchormailbox: Oid:<oid>@<tid>`, `x-routingparameter-sessionkey: <oid>`, `x-clientrequestid`, `x-scenario`. The scenario must match the tier: personal `OfficeWebPaidConsumerCopilot` (verified live), work `officeweb` with `OfficeWebIncludedCopilot` fallback on 403. No extra login or scope is needed.
- Internal message types (`Suggestion`, `Internal*`, etc.) and `system`/non-user/bot authors are filtered out. `/open` is read-only: it does not continue the saved conversation and is cleared by `/new` or sending a new prompt.

## How authentication works

This is the unconventional part, and it relies on undocumented Microsoft token-family behavior (FOCI = Family of Client IDs):

1. `login --profile work` starts a normal OAuth 2.0 **device authorization grant** with Microsoft's first-party **Office** public client on the `common` authority, requesting the Copilot/Sydney scopes.
2. Microsoft's browser page asks the user to approve the code. The host polls the token endpoint.
3. The returned family refresh token is redeemed at the **Copilot web public client** for the Sydney chat scopes, yielding an access token with the same `appid` as the Copilot browser session. (The public-client IDs used here are identifiers for Microsoft's first-party apps, not secrets — public clients have no client secret; see `copilot_tui/auth.py`.)
4. The access token is sent only to `substrate.office.com` in the Chathub WebSocket URL. It is never printed or logged by this code. The refresh token is stored locally with mode 0600 and rotated on refresh.

For a personal account the first step uses the **Microsoft Office** public client (`office-graph`) with `common` + Microsoft Graph `User.Read`, then the same Copilot web exchange; the VS Code public client (`--bootstrap vscode`) is an alternative FOCI member for the same scope. The previous Azure CLI bootstrap is dead twice over: its Graph consent is not pre-authorized for personal accounts (live `invalid_request` above) and Microsoft removed Azure CLI from FOCI in February 2026. Still not confirmed live (see status above).

This is **not** the official Work IQ CLI/MCP server and does not require an app registration or tenant admin approval in the tested work tenant. It also is not a supported Microsoft API. Your organization's policies still apply.

## ChatHub protocol summary

The implementation is in `copilot_tui/protocol.py` and `copilot_tui/client.py`:

- Endpoint: `wss://substrate.office.com/m365Copilot/Chathub/<oid>@<tid>?...`
- Origin header: `https://m365.cloud.microsoft`
- SignalR JSON handshake, messages terminated by `\x1e`.
- After handshake, one type-4 `chat` invocation **plus the type-1 `Metrics` follow-up in the same socket write**.
- Reply text arrives in type-1 `update` frames: `arguments[0].messages[].text` snapshots, or incremental `writeAtCursor` fragments. Progress/tool/code frames are filtered out.
- The final type-2 frame reports `Success`/error and confirms `conversationId`; type-6 keepalives are answered.
- Enterprise/work and personal profiles use different URL parameters and option sets.

Protocol constants and shape are based on community Reverse Engineering, including OmniRoute issue #10718 and the `copilot_image_gen_mcp` notes; the implementation here was written for Python and independently tested against the live service.

## Tests

```bash
cd ~/copilot365-tui
python -m unittest discover -s tests -v
```

**49 tests pass** (`test_auth.py`, `test_protocol.py`, `test_browser_login_app.py`, `test_app_history.py`, `test_history.py`, `test_vim.py`, `test_composer_vim.py`, `test_chatstore.py`). These are offline tests with fake HTTP responses and frame fixtures; they do not contain real tokens.

## Repository layout

```text
copilot_tui/
  auth.py       device-code login, FOCI exchange, token storage/refresh
  protocol.py   Chathub URL/invocation/frame helpers and profile constants
  client.py     async websocket turn streaming and error sanitisation
  history.py    saved account chats (Substrate GetChats/GetConversation)
  app.py        Textual TUI
  vim.py        modal (Vim-style) editing engine for the prompt box
  chatstore.py  local chat files (chats/<conversationId>.jsonl) and run --resume
  cli.py        login/status/logout/ask/run/chats commands
  errors.py     safe user-facing exceptions
tests/
  test_auth.py
  test_protocol.py
  test_browser_login_app.py
  test_app_history.py
  test_history.py
pyproject.toml
```

## Security and privacy notes

- **Do not commit `tokens.json`.** It grants ongoing access to the signed-in account. Default path: `~/.local/state/copilot-tui/tokens.json`; override state directory with `COPILOT_TUI_HOME`.
- Tokens, device codes, and credential-bearing WebSocket URLs are not printed in CLI output. Transport exceptions are deliberately reduced to generic messages so a URL containing `access_token` cannot leak through an error string.
- `logout` removes the local token file; revoke the session from Microsoft if needed.
- `disableMemory=1` makes chats temporary on the backend path used here, but prompts and replies are stored in plain text in the local chat files, and terminal scrollback and shell history may still contain prompts.
- FOCI refresh-token portability is undocumented behavior and may be changed or restricted by Microsoft. This repository is a research/experimental tool, not production software.

## Known gaps / next steps if work resumes

1. ~~Fix the TUI live-turn `InvalidRequest`~~ — done and verified live on the test host (see status table). `COPILOT_TUI_LOCALE` / `COPILOT_TUI_TIME_ZONE` override the defaults.
2. ~~Confirm personal-account login~~ — device-code consent is refused for personal accounts (documented above); the shell-client browser flow + broker exchange is implemented, and consumer chat + broker refresh were verified live on the test host from a browser-captured session. Remaining: first live paste-through of the new `--browser` shell login itself (needs a browser sign-in), then retire the capture-derived `bootstrap=browser-capture` records.
3. ~~Live-test a second turn using the returned `Conversation` object~~ — done, verified live on the test host. Remaining: a naturally expired token refresh.
4. ~~Multiline composer and `/copy` (OSC 52)~~ — implemented and pilot-tested headlessly (not yet live-verified with a real account). UI allowances still not implemented: file/image attachments, model picker, feedback buttons.
