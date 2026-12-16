# REA — How Reverse Engineering Is Done There

Reverse-engineered from `morluto/rea` (TypeScript). REA is an MCP-based reverse-engineering
assistant: it wraps real RE tools (Hopper, Ghidra, IDA, Frida, GDB, Rizin, objdump, apktool, JEB…)
as ~67 MCP tool modules so an LLM client can analyze binaries evidence-first.

## 1. Shape of the project

```
rea/
├── mcp.json            # MCP server registration for clients
├── package.json        # npm workspace: oxlint, knip, stryker, vitest
├── AGENTS.md           # rules for AI agents working in the repo
├── src/                # ~67 tool modules, one per RE capability
│   ├── core/rea_core.py… (facade)
│   └── <tool>/         # hopper, ghidra, ida, frida, gdb, rizin, objdump, apktool, jeb…
├── bridge/             # process bridges to external tools
├── docs/               # architecture + usage docs
└── website/            # docs site
```

## 2. Method (the lessons we reuse)

1. **Wrap, don't reimplement.** Each module is a thin, typed adapter over a real tool's CLI/API.
   The LLM supplies reasoning; the tool supplies ground truth. No hallucinated binary content:
   every result carries the raw output the tool produced.
2. **One capability per module, uniform interface.** Every tool module exposes the same shape of
   MCP tool (name, typed input schema, text/JSON result), so the client composes them freely.
3. **Evidence-first answers.** The docs push: disassemble → cite address → conclude. Claims are
   only as good as the last tool output — same discipline as freefall's safety gate (no action
   without a fresh frame).
4. **Bridge processes for heavyweight tools.** Long-lived tool processes (Ghidra/IDA) sit behind a
   bridge so the MCP layer stays stateless and restartable.
5. **Repo hygiene as a feature.** Workspace lint (oxlint), dead-code (knip), mutation testing
   (stryker), unit tests (vitest) — the same "goal-driven, verifiable checks" posture.

## 3. How we applied it here

- **Read the real thing, cite files.** Every architectural claim in
  `FREEFALL-ARCHITECTURE.md` points at a file/line we actually read — REA's evidence-first rule
  applied to source code instead of binaries.
- **Reuse existing adapters.** freefall already contains Windows adapters for every macOS
  primitive (SendInput, hooks, mss, displays). The Windows app *wraps* them the way REA wraps
  Ghidra — it does not reimplement input injection.
- **Uniform client surface.** The Windows client speaks one protocol with typed events, mirroring
  REA's one-shape-per-tool rule; MCP exposes the same session to three different LLM vendors
  without vendor-specific code.
