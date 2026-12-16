"""Spawn and supervise the Freefall brain (`freefall serve`) for the app.

Mirrors the macOS app's BrainProcess: the app starts the brain with a fresh
owner token, proves it in session.create (HMAC nonce, never the raw token),
and the brain proves it back. A brain started by the app serves only that app.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

OWNER_APP_ROLE = b"freefall owner app\n"
OWNER_BRAIN_ROLE = b"freefall owner brain\n"


def owner_proof(token: str, role: bytes, nonce: str) -> str:
    return hmac.new(token.encode(), role + nonce.encode(), hashlib.sha256).hexdigest()


def new_nonce() -> str:
    return secrets.token_hex(16)  # 32 hex chars, fits ^[A-Za-z0-9]{32,128}$


class BrainProcess:
    """The brain the app started: token, subprocess, readiness."""

    def __init__(self, port: int = 8765, *, python: str | None = None, config_env: dict[str, str] | None = None):
        self.port = port
        self.token = secrets.token_hex(32)  # ≥32 chars as required
        self.python = python or sys.executable
        self.config_env = dict(config_env or {})
        self.proc: subprocess.Popen | None = None
        self._log: list[str] = []
        self._log_lock = threading.Lock()

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/v1/session"

    def owner_fields(self) -> dict[str, str]:
        """session.create owner_nonce + owner_proof (app role)."""
        nonce = new_nonce()
        return {
            "owner_nonce": nonce,
            "owner_proof": owner_proof(self.token, OWNER_APP_ROLE, nonce),
        }

    def expected_brain_proof(self, nonce: str) -> str:
        return owner_proof(self.token, OWNER_BRAIN_ROLE, nonce)

    def log(self, line: str) -> None:
        with self._log_lock:
            self._log.append(line)

    @property
    def log_lines(self) -> list[str]:
        with self._log_lock:
            return list(self._log)

    @staticmethod
    def port_open(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.25)
            return s.connect_ex(("127.0.0.1", port)) == 0

    def _serve_command(self) -> list[str]:
        """How this process asks for `freefall serve`.

        A frozen build (PyInstaller, sys.frozen) has no `python -m freefall`:
        it re-enters itself with --serve-brain and __main__ routes that to
        freefall's serve subcommand. A normal install uses the interpreter.
        """
        if getattr(sys, "frozen", False):
            return [self.python, "--serve-brain", "--port", str(self.port)]
        return [self.python, "-m", "freefall", "serve", "--port", str(self.port)]

    def start(self, timeout: float = 20.0) -> None:
        """Start `freefall serve` unless a brain already answers the port."""
        if self.port_open(self.port):
            self.log(f"brain already answering on {self.port}; attaching without owner token")
            self.token = ""  # attached: not our brain, no owner powers
            return
        env = dict(os.environ)
        env.update(self.config_env)
        if self.token:
            env["FREEFALL_OWNER_TOKEN"] = self.token
        self.proc = subprocess.Popen(
            self._serve_command(),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            # The brain reads ~/.freefall and ~/.config/freefall; the working
            # directory only picks up an untrusted ./freefall.toml, so run it
            # from the user's home, never the install dir (defect l).
            cwd=str(Path.home()),
        )
        threading.Thread(target=self._drain, daemon=True).start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.port_open(self.port):
                self.log(f"brain up on {self.port}")
                return
            if self.proc.poll() is not None:
                raise RuntimeError("brain exited during startup:\n" + "\n".join(self.log_lines[-20:]))
            time.sleep(0.1)
        self.stop()
        raise TimeoutError("brain did not open its port in time:\n" + "\n".join(self.log_lines[-20:]))

    def _drain(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        for line in self.proc.stdout:
            self.log(line.rstrip())

    def stop(self) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        self.log("brain stopped")
