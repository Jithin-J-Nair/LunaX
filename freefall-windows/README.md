# Freefall for Windows

The Windows desktop app for the [Freefall](https://github.com/walidboulanouar/freefall)
AI computer-use brain: it starts the brain (`freefall serve`), connects as a
protocol-v1 app client over WebSocket, streams your screen to it, executes the
`computer.commands` the planner writes with a real Windows input backend
(SendInput), supplies owner proof, client state and confirmations, and ships
MCP install helpers for Claude Desktop, ChatGPT and Gemini CLI.

```
┌────────────┐  ws://127.0.0.1:8765/v1/session  ┌──────────────┐
│ freefall-  │ ───────────────────────────────► │ freefall     │
│ windows    │  frames · client.state · results │ serve (brain)│
│ (this app) │ ◄─────────────────────────────── │ planner+gate │
└─────┬──────┘  commands · say · tasks · asks   └──────┬───────┘
      │ hooks (Esc twice, takeover)                    │ control socket
      ▼                                                ▼
  SendInput / clipboard                        `freefall mcp` (Claude,
                                               ChatGPT, Gemini)
```

## Features

- **Modes**: Dry-run (plan only, default), Background (one app, no focus
  steal), Drive (real pointer + keyboard, needs the consent checkbox), Guide
  (explain, never acts).
- **Owner handshake**: the app starts the brain with a random token and
  proves it per session with HMAC nonces (never the raw token); the brain
  proves it back — a foreign client cannot attach to an app-started brain.
- **Frame streaming**: change-gated JPEG capture → binary media frames +
  `media.frame.meta`, the display geometry the planner's coordinates map
  through.
- **Input execution**: freefall's own `Executor` (plan_events, held keys,
  kill-switch, unicode pacing) over a Windows backend; dry-run plans without
  posting anything, and `open`/`copy` are handled app-side (startfile,
  clipboard PNG).
- **Takeover**: the user's hands always win — Esc interrupts the running
  batch, Esc twice stops and reconnects, a mouse-move burst interrupts,
  injected events (OUR_TAG) never count as the user.
- **Confirmations**: safety-gate asks arrive as `confirm.request`; the dialog
  auto-denies on a 60 s countdown. Deny rules hold even with confirmations
  off.
- **MCP helpers** (menu → MCP): ready-to-paste configs for Claude Desktop,
  ChatGPT and Gemini CLI, plus an optional local HTTP endpoint with a Bearer
  token.
- **Any local LLM**: Settings → Models lists the models any Ollama /
  LM Studio / vLLM / OpenAI-compatible server actually has (⟳ Fetch models)
  — pick one from the dropdown or type any model id.
- **Voice**: 🎤 hold-to-talk streams your speech to the brain's
  speech-to-text (local or hosted); the transcript becomes the request.
- **Help menu**: takeover shortcuts, a Diagnostics doctor report (model,
  keys by name, local-server reachability), and About.

## Requirements

- Windows 10/11 (x64) for the real app; the test suite also runs headless on
  Linux (synthetic frames, offscreen Qt).
- Python 3.11+ and pip (for the source install; `build.ps1` produces a
  self-contained exe that needs no Python).

## Install & run (source)

```powershell
git clone <this repo>
cd freefall-windows
python -m venv .venv
.venv\Scripts\activate
pip install -e .            # pulls freefall (the brain) + PySide6-Essentials
freefall-windows           # or: python -m freefall_windows
```

Useful flags: `--no-live` (never inject input), `--headless` (start brain +
client without the window), `--mcp` / `--mcp-http 127.0.0.1:8766` (run the
Freefall MCP server instead of the GUI).

The app starts the brain on `127.0.0.1:8765` with a fresh owner token
(`FREEFALL_OWNER_TOKEN`, consumed by the brain and never logged).

## Choosing a model (Settings → Models & Voice)

**Settings — Models & Voice…** picks the planner the brain uses — the same
surface the official macOS app exposes under Settings → brain vendor, plus
the speech model for push-to-talk:

- **Cloud**: OpenRouter, OpenAI, Anthropic, Gemini, DeepSeek, or the
  **ChatGPT plan** (`chatgpt:` — uses your signed-in Codex CLI, no key) —
  paste the key (`OPENROUTER_API_KEY`, …); it is stored in **Windows
  Credential Manager** and handed only to the brain process this app starts
  (never written to the settings file, never logged).
- **Local LLMs — any model, any server**: **Ollama**
  (`http://localhost:11434/v1`), **LM Studio** (`http://localhost:1234/v1`),
  **vLLM** (`http://localhost:8000/v1`) or any **OpenAI-compatible** server
  (set *Base URL* for anything non-default). Press **⟳ Fetch models** and
  the dropdown fills with whatever that server has — every pulled Ollama
  model, every loaded LM Studio model — or type any id yourself (the app
  warns if it isn't in the server's list). Pick a model with vision for
  screen understanding (e.g. `qwen2.5vl:7b`, `llava`, `llama3.2-vision`).
- **Decision model**: `local` (offline heuristic, no key — the default
  here) or `openai:gpt-6-luna` (the brain's official default; needs
  `OPENAI_API_KEY`).
- **Demo**: `fake:demo`, offline, no key.

**Save & restart** reboots the brain with the new environment and
reconnects; the Activity line then shows the effective
`provider=vendor:model`. Without a saved setting the app behaves exactly
as before: it inherits your shell environment (`OPENROUTER_API_KEY`,
`FREEFALL_PROVIDER`, `~/.config/freefall/config.toml`, …). Settings live in
`%LOCALAPPDATA%\FreefallForWindows\settings.json`.

Quick recipes:

```powershell
# Cloud (one key, many models)
#   Settings → OpenRouter → paste OPENROUTER_API_KEY → Save & restart

# Any local model through Ollama
ollama serve
ollama pull qwen2.5vl:7b          # or llava, llama3.2, deepseek-r1, ...
#   Settings → Ollama (local) → ⟳ Fetch models → pick from the list
#   Decision model: local → Save & restart
```

Or keep using plain environment variables before launch:

```powershell
$env:OPENROUTER_API_KEY = "sk-..."
$env:FREEFALL_DECIDER   = "local"
freefall-windows
```

The same provider rules come from the official repo: one `vendor:model`
string picks the planner, and a scripted provider works offline:

```powershell
$env:FREEFALL_PROVIDER = "fake:demo"   # plays the first-run dry demo
freefall-windows
```

## Voice — push to talk (🎤)

Hold the 🎤 button next to the input, speak, release: the audio is streamed
to the brain as `audio_in` frames (PCM16 24 kHz mono, the official
protocol), and `input.audio.end` on release hands it to the brain's
**speech-to-text** — the transcript starts a task exactly like typing it.

**Settings → Speech model** picks the transcriber:

| Spec                     | Where the audio goes                          |
|--------------------------|-----------------------------------------------|
| `openai:gpt-4o-mini-transcribe` (default) | OpenAI — needs `OPENAI_API_KEY` |
| `parakeet:v3`            | **on this computer** (freefall's local speech) |
| `whisper-local`          | **on this computer** (local whisper server)    |
| `groq:whisper-large-v3-turbo` | Groq — needs `GROQ_API_KEY`                |
| `off`                    | push-to-talk disabled                          |

Anything `freefall serve --stt …` accepts can be typed in. "No speech
heard", "No key for …" and friends arrive as Activity errors, same as the
official app. If Windows blocks the mic: Settings → Privacy → Microphone.

**Help → Diagnostics** shows a doctor report you can copy: effective model,
decision/speech specs, brain & session state, API key *names* (never
values), and whether ollama/lmstudio/vllm answer — with the exact start
command (`ollama serve`, …) when one doesn't.

## MCP setup (Claude / ChatGPT / Gemini)

The brain ships the MCP server: `freefall mcp` (stdio newline-JSON) or
`freefall mcp --http 127.0.0.1:8766` with `FREEFALL_MCP_TOKEN` (≥32 chars).
Tools: `freefall_observe`, `freefall_run_task`, `freefall_task_status`,
`freefall_tasks`, `freefall_act`, `freefall_point`, `freefall_decide`,
`freefall_stop`, `freefall_set_mode`. The app must be connected (the bridge
talks to the brain's control socket; it selects the brain via
`FREEFALL_PORT`).

**Claude Desktop** — `%APPDATA%\Claude\claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "freefall": { "command": "C:\\path\\to\\python.exe", "args": ["-m", "freefall", "mcp"] }
  }
}
```

**ChatGPT desktop** — Settings → MCP servers → Add server (stdio); paste:

```json
{ "name": "freefall", "command": "C:\\path\\to\\python.exe", "args": ["-m", "freefall", "mcp"] }
```

**Gemini CLI** — `~\.gemini\settings.json`:

```json
{
  "mcpServers": {
    "freefall": { "command": "C:\\path\\to\\python.exe", "args": ["-m", "freefall", "mcp"] }
  }
}
```

Gemini also accepts an HTTP block — only when you run the HTTP endpoint
(it requires an `Authorization` header, which is why stdio is the default):

```json
{
  "mcpServers": {
    "freefall": {
      "httpUrl": "http://127.0.0.1:8766/mcp",
      "headers": { "Authorization": "Bearer <token from the app>" }
    }
  }
}
```

The app's **MCP menu** writes/merges the Claude and Gemini files for you and
copies the ChatGPT block to the clipboard; **Toggle local HTTP endpoint**
starts/stops `freefall mcp --http` and shows the URL + token. In a frozen
build the configs point at the bundled `FreefallMcp.exe` console companion
(the windowed GUI exe has no stdio for MCP).

## Tests

```powershell
pip install pytest jsonschema pillow
pytest                       # from freefall-windows/
```

What runs:

| File | Covers |
| --- | --- |
| `test_protocol.py` | envelope/frame round-trips, jsonschema against the brain's contract, owner-HMAC cross-check |
| `test_executor.py` | dry-run planning, per-command acting, kill switch, held keys, `open`/`copy`/`el_*`/Rejected lines |
| `test_takeover.py` | `_poll_user` / `_kill_async` arbiter, Esc-twice monitor, move bursts, background discard |
| `test_e2e.py` | real `freefall serve` + `fake:demo` + frames → task `done` → MCP tasks/run_task/status/stop → task after stop; wrong owner token refused |
| `test_mcp_setup.py` | Claude/ChatGPT/Gemini config shapes, merge safety, HTTP endpoint start/stop |
| `test_gui_smoke.py` | offscreen `MainWindow` (boot stubbed), mode/consent rules, confirm countdown, bridge signals |
| `test_entry.py` | `--serve-brain` / `--mcp` routing, BrainProcess command + owner fields |

Headless Linux notes: Qt's offscreen plugin needs libGL/libEGL/
libxkbcommon/libdbus-1; when the box lacks them, `tests/conftest.py` builds
tiny link stubs with gcc and preloads them (nothing is called — the offscreen
platform never touches them), and GUI tests skip if that is impossible. No
Windows APIs are touched: live input paths run against a recording backend.

## Build a Windows exe

On Windows, from a checkout with Python 3.11+:

```powershell
powershell -ExecutionPolicy Bypass -File build.ps1
```

This installs PyInstaller and produces:

- `dist\FreefallWindow\FreefallWindow.exe` — the windowed app;
- `dist\FreefallWindow\FreefallMcp.exe` — the console MCP companion the
  generated MCP configs point at.

The frozen app spawns its brain through itself (`--serve-brain` →
`freefall serve`), so no Python installation is required on the target
machine. Run `dist\FreefallWindow\FreefallWindow.exe`.

## Architecture & protocol

- `docs/FREEFALL-ARCHITECTURE.md` — how this client maps onto the brain:
  session lifecycle, events, executor semantics, takeover parity, MCP bridge.
- `docs/REA-ANALYSIS.md` — notes from the REA platform analysis that shaped
  the MCP helpers.
- The wire contract is the brain's own
  `freefall/protocol/freefall-protocol.v1.json` (validated in
  `test_protocol.py`): envelopes `{type,id,session,ts,data}`, binary frames
  `>BdI kind,ts,seq` + JPEG, `computer.command.results` with
  `{cmd_id,ok,at}`, `input.nack` scopes `user-input|escape|permission`.

## Troubleshooting

- **"brain did not prove the owner token"** — another brain is already on
  port 8765 (the app attaches without owner powers) or a proxy rewrote the
  handshake; stop other Freefall instances.
- **Tasks never start** — no planner key and no `FREEFALL_PROVIDER`; the
  status line shows the provider the brain reports.
- **MCP tools error "unknown task" / wrong brain** — `FREEFALL_PORT` must
  match the brain's port; launch MCP through the app's menu so the token and
  port are set.
- **No screen preview** — capture permission (Screen Recording) or a headless
  session; the app logs capture failures and keeps the client connected.
