"""Help → Diagnostics: a plain-text, doctor-lite report.

Mirrors the *spirit* of the official ``freefall doctor``: what model the brain
will use, which API keys it can see (names only, never values — freefall's
own rule), and whether each local server answers. The GUI composes live state
(brain port, session); everything else is injectable for tests.
"""

from __future__ import annotations

import platform
import sys

from .settings import VENDORS, fetch_models, key_env_for, stored_key

_LOCAL_PROBE = ("ollama", "lmstudio", "vllm")


def key_names_present() -> list[str]:
    """Key env NAMES that hold a value (environment or Credential Manager)."""
    names: list[str] = []
    for _vid, _label, env, _model in VENDORS:
        if env and env not in names and stored_key(env):
            names.append(env)
    if stored_key("OPENAI_API_KEY") and "OPENAI_API_KEY" not in names:
        names.append("OPENAI_API_KEY")  # also feeds the decision model
    return sorted(names)


def build_diagnostics(
    *,
    form: dict,
    version: str,
    brain_port: int,
    brain_open: bool,
    connected: bool,
    provider: str | None,
    prober=fetch_models,
) -> str:
    lines = [
        f"Freefall for Windows {version}  (protocol v1 client)",
        f"Python {platform.python_version()} · {platform.system()} {platform.release()}",
        f"platform: {sys.platform}",
        "",
        "Model settings:",
        f"  planner:   {form.get('vendor', '?')}:{form.get('model', '?')}",
        f"  decision:  {form.get('decider') or '(brain default)'}",
        f"  speech:    {form.get('stt') or '(brain default)'}"
        + (f" · language {form['stt_language']}" if form.get("stt_language") else ""),
        f"  base URL:  {form.get('base_url') or '(vendor default)'}",
        f"  effective: {provider or '(not connected — start the app)'}",
        "",
        "Session:",
        f"  brain:     {'answering' if brain_open else 'not running'} "
        f"on 127.0.0.1:{brain_port}",
        f"  connected: {'yes (owner-verified or attached)' if connected else 'no'}",
        "",
        "API keys (names only, never values):",
        "  " + (", ".join(key_names_present()) or "none set"),
        "",
        "Local servers:",
    ]
    for vendor in _LOCAL_PROBE:
        base = form.get("base_url", "") if form.get("vendor") == vendor else ""
        _models, status = prober(vendor, str(base or ""), None)
        lines.append(f"  {vendor:<16} {hint_for(vendor, status)}")
    return "\n".join(lines)


def hint_for(vendor: str, status: str) -> str:
    """One-line 'what to do' next to a failed local probe (Settings UI)."""
    if status.startswith("not running"):
        tip = {"ollama": "run: ollama serve   (then ollama pull <model>)",
               "lmstudio": "start the server in LM Studio",
               "vllm": "run: vllm serve <model>"}.get(vendor, "start the server")
        return f"{status} — {tip}"
    if status.startswith("reachable") and status.endswith("no models loaded"):
        return f"{status} — load a model first"
    return status


def spec_hint(vendor: str) -> str:
    return {
        "ollama": "run: ollama serve, then ollama pull <model>",
        "lmstudio": "start the server in LM Studio and load a model",
        "vllm": "run: vllm serve <model>",
    }.get(vendor, "")
