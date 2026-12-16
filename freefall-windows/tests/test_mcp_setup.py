"""MCP install helpers: config shapes for Claude/ChatGPT/Gemini + HTTP."""

from __future__ import annotations

import json
import sys
import time

import pytest

from freefall_windows.mcp_setup import (
    HttpMcp,
    chatgpt_config,
    claude_config,
    claude_config_path,
    gemini_config,
    gemini_settings_path,
    mcp_command,
    merge_mcp_server,
)


def test_mcp_command_is_freefall_stdio():
    cmd = mcp_command()
    assert cmd[-1] == "mcp"
    assert "freefall" in " ".join(cmd)
    assert sys.executable in cmd or cmd[0].endswith("freefall")


def test_frozen_mcp_command_prefers_console_companion(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    fake_exe = tmp_path / "FreefallWindow.exe"
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    # No companion next to it: fall back to this exe's --mcp passthrough.
    assert mcp_command() == [str(fake_exe), "--mcp"]
    # With the console companion built by build.ps1, MCP uses that (stdio!).
    companion = tmp_path / "FreefallMcp.exe"
    companion.write_text("", encoding="utf-8")
    assert mcp_command() == [str(companion)]


def test_claude_config_shape():
    cfg = claude_config()
    assert set(cfg) == {"mcpServers"}
    srv = cfg["mcpServers"]["freefall"]
    assert srv["args"][-1] == "mcp"
    assert srv["command"] and isinstance(srv["command"], str)


def test_chatgpt_config_shape():
    cfg = chatgpt_config()
    assert cfg["name"] == "freefall"
    assert cfg["args"][-1] == "mcp"
    assert cfg["command"]


def test_gemini_config_stdio_and_http():
    stdio = gemini_config()
    assert stdio["mcpServers"]["freefall"]["args"][-1] == "mcp"
    http = gemini_config("http://127.0.0.1:8766/mcp", "tok123")
    block = http["mcpServers"]["freefall"]
    assert block["httpUrl"] == "http://127.0.0.1:8766/mcp"
    assert block["headers"] == {"Authorization": "Bearer tok123"}
    # HTTP without a token falls back to stdio (headers would be required).
    assert "httpUrl" not in gemini_config("http://127.0.0.1:8766/mcp", None)["mcpServers"]["freefall"]


def test_merge_mcp_server_preserves_others(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    merge_mcp_server(path, claude_config()["mcpServers"]["freefall"])
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data["mcpServers"]) == {"other", "freefall"}
    assert data["mcpServers"]["other"] == {"command": "x"}
    # Merging again overwrites only our entry.
    merge_mcp_server(path, gemini_config()["mcpServers"]["freefall"])
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data["mcpServers"]) == {"other", "freefall"}


def test_merge_creates_missing_file(tmp_path):
    path = tmp_path / "deep" / "settings.json"
    merge_mcp_server(path, chatgpt_config(), key="mcpServers")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "freefall" in data["mcpServers"]


def test_config_paths_are_the_documented_locations():
    assert claude_config_path().name == "claude_desktop_config.json"
    assert "Claude" in str(claude_config_path())
    posix = str(gemini_settings_path()).replace("\\", "/")
    assert posix.endswith(".gemini/settings.json")


def test_http_mcp_start_and_stop():
    h = HttpMcp(host="127.0.0.1", port=0)  # port 0: OS picks; command still carries it
    # Use a concrete free port instead — the child binds what it is given.
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    h = HttpMcp(host="127.0.0.1", port=port)
    assert not h.running
    assert h.url == f"http://127.0.0.1:{port}/mcp"
    assert len(h.token) >= 32
    h.start()
    try:
        assert h.proc is not None
        # Survives ~1.5 s: a failed bind would kill the child quickly.
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            assert h.running, f"mcp http process died (exit {h.proc.poll()})"
            time.sleep(0.1)
        # Idempotent start.
        first = h.proc
        h.start()
        assert h.proc is first
    finally:
        h.stop()
    assert not h.running
