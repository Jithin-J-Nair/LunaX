"""MCP connectivity: ready-to-paste configs for Claude, ChatGPT and Gemini.

The brain already ships the MCP server (`freefall mcp` stdio, or HTTP with a
Bearer token). This module generates the exact configuration each client
needs and manages the optional local HTTP endpoint.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path


def mcp_command() -> list[str]:
    """The stdio command that starts Freefall's MCP server.

    Frozen builds ship a console companion (FreefallMcp.exe, built by
    build.ps1) because the windowed GUI exe has no stdio for MCP; without it,
    fall back to this executable's --mcp passthrough.
    """
    if getattr(sys, "frozen", False):
        here = Path(sys.executable)
        companion = here.with_name("FreefallMcp.exe")
        if companion.exists():
            return [str(companion)]
        return [str(here), "--mcp"]
    exe = shutil.which("freefall")
    if exe:
        return [exe, "mcp"]
    return [sys.executable, "-m", "freefall", "mcp"]


def claude_config() -> dict:
    """Claude Desktop: %APPDATA%\\Claude\\claude_desktop_config.json"""
    cmd = mcp_command()
    return {"mcpServers": {"freefall": {"command": cmd[0], "args": cmd[1:]}}}


def chatgpt_config() -> dict:
    """ChatGPT desktop (Windows): Settings → MCP servers → Add server (stdio).

    Same shape as Claude's; ChatGPT desktop reads command+args directly.
    """
    cmd = mcp_command()
    return {"name": "freefall", "command": cmd[0], "args": cmd[1:]}


def gemini_config(http_url: str | None = None, token: str | None = None) -> dict:
    """Gemini CLI: ~/.gemini/settings.json → mcpServers.

    stdio by default; `httpUrl` + Authorization header when the local HTTP
    endpoint is running.
    """
    if http_url and token:
        return {
            "mcpServers": {
                "freefall": {
                    "httpUrl": http_url,
                    "headers": {"Authorization": f"Bearer {token}"},
                }
            }
        }
    cmd = mcp_command()
    return {"mcpServers": {"freefall": {"command": cmd[0], "args": cmd[1:]}}}


def claude_config_path() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(base) / "Claude" / "claude_desktop_config.json"


def gemini_settings_path() -> Path:
    return Path.home() / ".gemini" / "settings.json"


def merge_mcp_server(path: Path, server_block: dict, key: str = "mcpServers") -> None:
    """Merge our server into an existing JSON config without disturbing others."""
    data: dict = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            data = {}
    data.setdefault(key, {})["freefall"] = server_block
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


@dataclass
class HttpMcp:
    """`freefall mcp --http 127.0.0.1:8766` with a Bearer token."""

    host: str = "127.0.0.1"
    port: int = 8766
    token: str = field(default_factory=lambda: secrets.token_hex(24))
    proc: subprocess.Popen | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/mcp"

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, brain_port: int | None = None) -> None:
        if self.running:
            return
        env = dict(os.environ)
        env["FREEFALL_MCP_TOKEN"] = self.token
        if brain_port is not None:
            # The MCP bridge reaches the brain through socket_path(FREEFALL_PORT).
            env["FREEFALL_PORT"] = str(brain_port)
        cmd = mcp_command()
        self.proc = subprocess.Popen(
            [cmd[0], *cmd[1:], "--http", f"{self.host}:{self.port}"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
