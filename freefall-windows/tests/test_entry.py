"""Entry-point routing: frozen brain spawn and MCP passthrough.

A PyInstaller build has no `python -m freefall`; BrainProcess re-enters the
executable with --serve-brain, and mcp_command() points at the console
companion (or --mcp). These tests pin the routing without starting servers.
"""

from __future__ import annotations

import sys

import freefall_windows.__main__ as entry
from freefall_windows.brain import BrainProcess


def test_serve_brain_routes_to_freefall_serve(monkeypatch):
    import freefall.cli as cli

    seen: dict = {}

    def fake_main(argv):
        seen["argv"] = list(argv)
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    rc = entry.main(["--serve-brain", "--port", "12345"])
    assert rc == 0
    assert seen["argv"] == ["serve", "--port", "12345"]


def test_mcp_flag_routes_to_freefall_mcp(monkeypatch):
    import freefall.cli as cli

    seen: dict = {}

    def fake_main(argv):
        seen["argv"] = list(argv)
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    rc = entry.main(["--mcp"])
    assert rc == 0 and seen["argv"] == ["mcp"]
    rc = entry.main(["--mcp-http", "127.0.0.1:8766"])
    assert rc == 0 and seen["argv"] == ["mcp", "--http", "127.0.0.1:8766"]


def test_brain_process_serve_command_frozen_and_plain(monkeypatch):
    bp = BrainProcess(port=4321)
    plain = bp._serve_command()
    assert plain == [bp.python, "-m", "freefall", "serve", "--port", "4321"]
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    frozen = bp._serve_command()
    assert frozen == [bp.python, "--serve-brain", "--port", "4321"]


def test_brain_process_owner_fields_shape():
    bp = BrainProcess(port=8765)
    fields = bp.owner_fields()
    assert set(fields) == {"owner_nonce", "owner_proof"}
    assert len(fields["owner_nonce"]) == 32
    assert len(fields["owner_proof"]) == 64
    assert int(fields["owner_proof"], 16) >= 0  # hex
    # The brain's half of the proof differs (different role label).
    assert bp.expected_brain_proof(fields["owner_nonce"]) != fields["owner_proof"]
    # Fresh per call.
    assert bp.owner_fields()["owner_nonce"] != fields["owner_nonce"]


def test_brain_process_url_and_port_probe():
    bp = BrainProcess(port=8765)
    assert bp.url == "ws://127.0.0.1:8765/v1/session"
    # Nothing listens on a fresh high port.
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert BrainProcess.port_open(port) is False
