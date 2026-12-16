# Freefall — Complete Source Reverse-Engineering

Reverse-engineered from `walidboulanouar/freefall` (commit at clone time, 2026-12). Every claim
below cites the file it came from. This document is the design input for the Windows 11 app in
`freefall-windows/`.

## 1. What Freefall is

An AI computer-use agent with a strict safety model:

- **Dry-run** (default): the model plans on your real screen, shows where it would act, clicks nothing.
- **Background**: acts inside one declared app without stealing focus; global shortcuts refused.
- **Drive**: moves your real pointer and keyboard; explicit consent + risk gate.
- **Guide**: explains and points, never acts.

The macOS app is the product. The brain is a separate Python process. They speak a versioned
WebSocket protocol (`protocol/freefall-protocol.v1.json`, 537 lines, JSON-Schema validated and
asserted by tests on both sides).

## 2. The three processes

```
┌────────────────────────────┐   ws://127.0.0.1:8765/v1/session   ┌─────────────────────┐
│ App client (Swift, macOS)  │ ◄────────────────────────────────► │ Brain (Python)      │
│  - screen capture          │   text: JSON envelopes              │  - planner + LLM    │
│  - input injection (Quartz)│   binary: media (frames/audio)      │  - safety gate      │
│  - Esc twice, takeover     │                                     │  - task store       │
│  - confirm dialogs, GUI    │   control channel (unix socket /    │  - MCP server       │
└────────────────────────────┘   Windows TCP+token, 1 line JSON)   └─────────────────────┘
                                       ▲
┌────────────────────────────┐          │
│ MCP client (Claude/ChatGPT │ ─────────┘
│  /Gemini via `freefall mcp`)│  stdio or HTTP+Bearer token
└────────────────────────────┘
```

Key files:

| Piece | File | Notes |
|---|---|---|
| WS serve + Hub + owner proof | `src/freefall/server/__init__.py` | `serve()` L252, `Hub.websocket` L110 |
| Session state machine | `src/freefall/server/session.py` | `create` L405, `receive` L621, `call` L1470 |
| Brain/gate/executor | `src/freefall/server/dispatch.py` | `SessionBrain`, `WireGate`, `WireSink` L226 |
| Safety gate | `src/freefall/safety/gate.py` | risk score, allow/confirm/block |
| Command language | `src/freefall/commands.py` | `parse_line`, verbs, GUIDE_VERBS |
| Executor + events | `src/freefall/act/executor.py`, `act/events.py` | `plan_events`, `HeldState` |
| Input backends | `src/freefall/act/backend.py` | `make_input_backend`: win32→`WindowsBackend`, else Quartz |
| Windows SendInput | `src/freefall/act/windows.py` | full key/mouse mapping |
| User input monitor | `src/freefall/act/interrupt.py`, `interrupt_win.py` | Esc×2, takeover, agent-tagged events ignored |
| Capture | `src/freefall/capture/*` | `MSSBackend` (cross-platform), `displays_win.py` (ctypes, DPI-aware) |
| MCP tools | `src/freefall/mcp/__init__.py` | FastMCP: observe/run_task/act/decide/stop/set_mode/… |
| Control channel | `server/__init__.py` `_start_windows_control` | Windows: TCP 127.0.0.1:0 + token file `~/.freefall/control-<port>.json` |
| Protocol schema | `protocol/freefall-protocol.v1.json` | the wire contract |
| macOS GUI | `app/Sources/FreefallApp/*` | SwiftUI, menu-bar app |
| macOS client runtime | `app/Sources/FreefallClient/*` | ClientSession, Executor, Capture, BrainProcess |
| Windows Rust client | `clients/` | headless CLI only, **never run on real Windows** |
| Tests | `tests/` | 178 files, incl. protocol conformance |

## 3. The protocol (v1)

Endpoint: `ws://127.0.0.1:8765/v1/session`, loopback only. First message **must** be
`session.create`; brain answers `session.created` within 10 s or the client closes.

### Client → brain (JSON text)

| Event | Required data | Purpose |
|---|---|---|
| `session.create` | `mode`, `modes` | displays, capabilities, `target_app`, `drive_consent`, `confirmations`, `platform`, `owner_nonce`/`owner_proof`, `capture` |
| `input.text.append` | `text` | user typed a task (`routine_only`, `replay` flags) |
| `computer.command.results` | `results[]` | ack of `computer.commands`: `{cmd_id, ok, at, error?, observed?}` |
| `computer.input.nack` | `scope`, `cmd_ids`, `released` | `scope`: `user-input` \| `escape` \| `permission` → brain `stop()`s |
| `confirm.reply` | `confirm_id`, `approved` | answer to `confirm.request` (timeout = deny) |
| `client.state` | `held`, `pointer` | held keys, pointer pos, `frontmost_app`, `ax_focus`, `drive_consent` — sent on change |
| `media.frame.meta` | `seq` | display, scale, `changed_rect`, `captured` (client clock) for a frame already sent |
| `task.activate`/`task.dismiss`/`task.finish` | `task_id` | task list actions; activate of running task → `stop()` then restart |
| `memory.set` / `routines.set` / `answer.insert` / `draw.event` / `ax.result` / `ax.elements` | … | optional features |
| `live.start`/`live.stop`/`input.audio.end` | … | voice (not in Windows v1 scope) |

### Brain → client

`session.created` (incl. `owner_proof` echo when proven), `computer.commands`
(`cmds: [{cmd_id, line, seq, frame_seq, mode, target?, element?, image?}]`), `confirm.request`
(`confirm_id, summary, countdown_s`), `computer.safety.started/finished` (risk, outcome
allow/confirm/block, target for overlay fly-to), `task.updated` (`task_id, state∈{active,queued,done,stopped},
title, notes?`), `computer.label.updated` (status label), `say`, `error`, `clock.report`,
`ink.draw`, `ax.query`, `live.*`.

### Binary media (13-byte header `>BdI` = kind:u8, ts:f64, seq:u32 big-endian, then payload)

- kind 1 `screen_frame` → JPEG, client→brain. Brain validates ≤16 MP, seq strictly increasing,
  stores with `meta.client_ts = ts`.
- kind 2 `audio_in` / kind 3 `voice_out` → PCM16 24 kHz mono (voice; out of scope for v1).

The brain's `stale_target` check compares the frame `seq` the model saw against the newest ring
frame; results carry `at` on the **client clock** (same clock as frame `ts`) and the brain converts
via `client_to_session(at, frame.t) = at + (frame.t - client_ts)` (session.py L364).

### Owner proof (anti-impersonation)

Brain started with `FREEFALL_OWNER_TOKEN` (≥32 chars) serves only the app that proves it:
`session.create.owner_proof = HMAC-SHA256(token, b"freefall owner app\n" + nonce)`, nonce 32–128
alnum, single-use. Brain answers `session.created.owner_proof = HMAC(token, b"freefall owner brain\n" + nonce)`
so the app verifies it talks to *its* brain (`server/__init__.py` L53–105). Owner status also
gates: drive consent, turning confirmations off, provider overrides.

## 4. The execution path (the critical finding)

**The brain never injects input on behalf of a WS session.** `WireSink` (dispatch.py L226) is an
`Executor` constructed with `DryRunBackend()` — it records events only. The real path:

1. Model emits a command line (`click 640 360`).
2. `WireGate` scores risk (gate.py): fast-path allow, confirm (→ `confirm.request`, 60 s countdown),
   or block. `computer.safety.started/finished` events carry `target` so the client can fly its
   overlay there while the gate decides.
3. `WireSink.execute` (dispatch.py L237): stale-frame check, builds the wire item, posts
   `computer.commands`, awaits the client's `computer.command.results` (30 s timeout).
4. **The client executes**: maps frame pixels → screen coords via `Mapping` (act/mapping.py:
   `to_global`/`to_shot`, display origin+scale), plans OS events (`plan_events`), posts them
   through its input backend (macOS: Quartz/AX; Windows: SendInput), tracks `HeldState`.
5. Client acks `{cmd_id, ok, at}`; mutating verbs append to `session.acted`.

Exceptions where the brain *does* act locally: MCP fallback sessions (`ws=None`, `local=True`)
use the in-process executor — still `DryRunBackend` for MCP (the MCP module docstring says
outright: *"The app is the only live input backend"*). The CLI `freefall run --live` path builds a
real backend directly (cli.py L765) — a separate, non-protocol product surface.

`open`/`copy` are refused by `Executor` when live ("needs the Freefall app client") — the client
implements them (Swift: NSWorkspace / clipboard; `copy`'s PNG is **cut by the brain from the frame
the model saw**, privacy guarantee: no fresh screenshot is ever copied).

## 5. Modes and consent

- `session.create.modes` advertises what the client supports; brain intersects with its 4 modes,
  always keeps `dry-run`. `mode` picks the starting one (`validate_mode` L386).
- **Drive requires `drive_consent: true` AND (`owner` OR config `drive_allowed`)** —
  `drive_consent()` L1223: a non-owner client's consent is only a request.
- `confirmations: false` only honored for owner (L444).
- `scripted_ok` (L394): fake/scripted models may input only in dry-run/guide, or background with
  a declared `target_app` on a non-local session.
- Mode change mid-life = **reconnect with a new `session.create`** (no mode-set event exists in
  the protocol; Swift `AppState` builds a fresh `ClientSession` on config change).
- Background mode: brain refuses global shortcuts (loop.py L643) and focus-stealing
  (`background_focus` recovery hint); Rust client refuses `Focus` commands (session.rs L575).

## 6. Safety stack

1. **Kill switch** (`safety/killswitch.py`): Esc×2 within 1.0 s → stop, regardless of mode.
2. **User input monitor** (`act/interrupt.py`, `interrupt_win.py`): WH_KEYBOARD_LL/WH_MOUSE_LL
   hooks on Windows; **agent-tagged events ignored** (our own injection must not count as the
   user); `idle_for()` feeds takeover — user moves first → remaining batch never runs
   (`computer.input.nack scope=user-input`), held keys released.
3. **Safety gate** (`safety/gate.py`): risk score per line (0.6 default threshold, `mutating`
   verb class), confirm dialog with countdown, block reasons.
4. **Acting lock** (`safety/acting.py`): one agent acts at a time — `acting.lock` in home dir,
   `msvcrt.locking` on Windows, exclusive across sessions/processes.
5. **Stale target**: command executed against the frame the model saw; newer frame → `stale_target`.
6. **Modes**: dry-run default; guide can't act; background can't focus/steal; drive = consented.
7. **Egress**: `egress.check` validates provider overrides against allowlist.
8. **KillSwitch + WireGate held-keys union**: gate sees both hook-held and client-reported keys.

## 7. MCP (`src/freefall/mcp/__init__.py`)

FastMCP tools: `freefall_observe`, `freefall_run_task`, `freefall_task_status`, `freefall_tasks`,
`freefall_act`, `freefall_point`, `freefall_decide`, `freefall_stop`, `freefall_set_mode`.

Transport:
- **stdio**: `freefall mcp` (Claude Desktop / ChatGPT desktop / Gemini CLI `command`+`args`).
- **HTTP**: `freefall mcp --http 127.0.0.1:8766` + `FREEFALL_MCP_TOKEN` (≥32 chars, Bearer,
  `hmac.compare_digest`) → Gemini CLI `httpUrl`, tunnels for ChatGPT/Claude web.

Bridge attaches to the **running session** via the control channel (`Hub.control`: one JSON line
request → `session.call(**req)` → `{"value"}|{"error"}`; refuses >1 session; `offline` with no
session). Falls back to an in-process `Session(load_config())` (dry-run only) when no brain runs.
⇒ **MCP tasks run in the GUI's session** — ChatGPT/Gemini/Claude drive the same screen the app
shows.

## 8. What was macOS-only (and its Windows replacement)

| macOS-only | Windows replacement already in freefall |
|---|---|
| Swift GUI app (`app/`) | **missing — this is what we build** (PySide6) |
| Quartz capture | `capture/backends.py` `MSSBackend` (mss, cross-platform) |
| CGDisplay enumeration | `capture/displays_win.py` (ctypes, DPI-aware, `SetProcessDpiAwareness`) |
| Quartz event injection | `act/windows.py` `WindowsBackend` (SendInput, full key map) |
| CGEventTap input monitor | `act/interrupt_win.py` (WH_KEYBOARD_LL/WH_MOUSE_LL, tagged events) |
| AX elements (UIA) | Rust `clients/windows/src/uia.rs` (not reused in v1; capability not advertised) |
| NSWorkspace `open` | `os.startfile` / ShellExecute (client-side) |
| Keychain for API keys | env vars only (freefall's rule: keys never touch disk) |
| `platform_id()` → `darwin-*` | `update.py` already returns `windows-x64` |

The brain itself needs **no changes** for Windows: no top-level `darwin` imports on the serve/MCP
path (AST-audited), `make_backend` win32 branch, pywin32 pinned in deps, TCP control channel,
`brain-lock-windows.txt`, PowerShell BOM-safe config read (`utf-8-sig`).

## 9. Client heartbeat & clocks

- Frames: ~4 fps change-gated (brain config defaults: `fps=4`, `max_edge=1280`, `jpeg_quality=70`,
  `ring_size=8`), plus ~1 s heartbeats (Swift `Capture.heartbeat`).
- `client.state` on change (held keys / pointer / frontmost).
- Client clock: single monotonic clock shared by frame `ts`, `media.frame.meta.captured`, and
  result `at` — the brain's `client_to_session` depends on this.
- `session.created` timeout 10 s; command result timeout 30 s; confirm countdown 60 s.

## 10. Config (`config.py`)

`~/.freefall/config.json` (+ platform paths), `FREEFALL_<FIELD>` env overrides (dicts skipped),
utf-8-sig. Defaults: provider `openrouter:google/gemini-3.1-flash-lite`, decider `openai:gpt-6-luna`,
`dry_run=True`, `drive_allowed=False`, `confirmations=True`, `risk_threshold=0.6`. Keys are
**never** stored in config — only env var names.
