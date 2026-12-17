"""Voice input + model discovery + diagnostics: the new surface.

Covers the push-to-talk wire contract (audio_in kind 2, input.audio.end),
the resample path PushToTalk uses when the mic cannot open at 24 kHz,
``fetch_models`` against real local HTTP servers (Ollama and OpenAI shapes),
and the diagnostics report's injectable prober. Device-dependent capture is
skipped when a microphone cannot be opened (this headless box has none).
"""

from __future__ import annotations

import array
import json
import math
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from freefall_windows.diagnostics import build_diagnostics, hint_for
from freefall_windows.protocol import (
    KIND_AUDIO_IN,
    MEDIA_HEADER,
    audio_end,
    audio_message,
    parse_envelope,
)
from freefall_windows.settings import (
    DEFAULT_DECIDER,
    build_env,
    brain_env,
    fetch_models,
    provider_spec,
)
from freefall_windows.voice import AUDIO_RATE, PushToTalk

# ------------------------------------------------------------- protocol ----


def test_audio_message_header_and_payload():
    pcm = b"\x01\x02" * 10
    msg = audio_message(pcm, seq=7)
    kind, ts, seq = MEDIA_HEADER.unpack_from(msg)
    assert kind == KIND_AUDIO_IN == 2
    assert seq == 7
    assert ts > 0
    assert msg[MEDIA_HEADER.size :] == pcm


def test_audio_message_rejects_partial_sample():
    with pytest.raises(ValueError):
        audio_message(b"\x01", seq=1)


def test_audio_end_is_an_empty_envelope():
    env = parse_envelope(audio_end())
    assert env["type"] == "input.audio.end"
    assert env["data"] == {}
    assert "ts" in env


# ------------------------------------------------------------ push to talk --


def test_deliver_resamples_device_rate_to_protocol_rate():
    sent: list[bytes] = []
    ptt = PushToTalk(send_chunk=sent.append, send_end=lambda: None)
    ptt._rate = 48000  # as if the device opened at 48 kHz
    raw = array.array(
        "h", (int(9000 * math.sin(2 * math.pi * 440 * i / 48000)) for i in range(4800))
    ).tobytes()  # 0.1 s at 48 kHz
    ptt._deliver(raw)
    assert sent, "one chunk delivered"
    out = sent[0]
    assert len(out) % 2 == 0
    assert abs(len(out) / 2 / AUDIO_RATE - 0.1) < 0.01  # still ~0.1 s
    assert ptt.seconds == pytest.approx(len(out) / 2 / AUDIO_RATE)


def test_deliver_passthrough_at_protocol_rate_and_swallows_sender_errors():
    def boom(_pcm: bytes) -> None:
        raise RuntimeError("disconnected")

    ptt = PushToTalk(send_chunk=boom, send_end=lambda: None)
    ptt._rate = AUDIO_RATE
    ptt._deliver(b"\x01\x02\x03\x04")  # must not raise into the audio callback
    ptt._deliver(b"\x01\x02\x03")  # odd tail is trimmed, not sent
    assert ptt.seconds == pytest.approx(6 / 2 / AUDIO_RATE)  # 4 + 2 bytes


def test_stop_without_start_sends_end_and_returns_zero():
    ends: list[bool] = []
    ptt = PushToTalk(send_chunk=lambda _p: None, send_end=lambda: ends.append(True))
    assert ptt.stop() == 0.0
    assert ends == [True]
    ptt2 = PushToTalk(send_chunk=lambda _p: None, send_end=lambda: ends.append(True))
    assert ptt2.stop(send_end=False) == 0.0
    assert ends == [True]  # aborting sends nothing


def test_start_reports_error_when_no_device_is_available():
    ptt = PushToTalk(send_chunk=lambda _p: None, send_end=lambda: None)
    err = ptt.start()
    if err is None:
        # A real microphone exists (e.g. a desktop CI) — close it cleanly.
        assert ptt.recording
        ptt.stop(send_end=False)
        pytest.skip("microphone present on this host")
    assert "microphone" in err.lower()


# --------------------------------------------------------- model discovery --


class _ModelsHandler(BaseHTTPRequestHandler):
    """OpenAI shape: {"object":"list","data":[{"id":...}]} + auth echo."""

    auth_headers: list[str | None] = []

    def do_GET(self) -> None:  # noqa: N802
        if self.path.endswith("/models"):
            type(self).auth_headers.append(self.headers.get("Authorization"))
            body = json.dumps(
                {
                    "object": "list",
                    "data": [
                        {"id": "llama3.2"},
                        {"id": "llava:7b"},
                        {"id": "llama3.2"},  # dedupe
                    ],
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args) -> None:  # noqa: D102
        pass


class _OllamaShapeHandler(BaseHTTPRequestHandler):
    """Older/local shape some servers use: {"models":[{"name":...}]}."""

    def do_GET(self) -> None:  # noqa: N802
        body = json.dumps({"models": [{"name": "phi3"}, {"name": "mistral"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:  # noqa: D102
        pass


@pytest.fixture()
def models_server():
    def serve(handler_cls):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}/v1"
        try:
            return server, base
        finally:
            pass

    servers = []

    def make(handler_cls):
        server, base = serve(handler_cls)
        servers.append(server)
        return base

    try:
        yield make
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


def test_fetch_models_reachable_lists_and_bearer(models_server):
    base = models_server(_ModelsHandler)
    models, status = fetch_models("ollama", base, key="sk-test", timeout=2.0)
    assert models == ["llama3.2", "llava:7b"]  # sorted + deduped
    assert status.startswith("reachable · 2 model")
    assert _ModelsHandler.auth_headers[-1] == "Bearer sk-test"

    models2, _status2 = fetch_models("ollama", base, key=None, timeout=2.0)
    assert models2 == models
    assert _ModelsHandler.auth_headers[-1] is None  # no key → no header


def test_fetch_models_accepts_models_key_shape(models_server):
    base = models_server(_OllamaShapeHandler)
    models, status = fetch_models("lmstudio", base, timeout=2.0)
    assert models == ["mistral", "phi3"]
    assert status.startswith("reachable · 2")


def test_fetch_models_closed_port_is_not_running():
    # Port 1 refuses on every host — exactly what a stopped Ollama looks like.
    models, status = fetch_models("ollama", "http://127.0.0.1:1/v1", timeout=0.5)
    assert models == []
    assert status.startswith("not running")


def test_fetch_models_uses_vendor_default_when_base_empty():
    models, status = fetch_models("ollama", "", timeout=0.4)
    assert models == []
    assert "11434" in status or "not running" in status  # official default base


# ------------------------------------------------------------- diagnostics --


def test_build_diagnostics_report_and_hints():
    report = build_diagnostics(
        form={
            "vendor": "ollama",
            "model": "llava",
            "decider": DEFAULT_DECIDER,
            "stt": "whisper-local",
            "stt_language": "en",
            "base_url": "",
        },
        version="9.9.9",
        brain_port=1234,
        brain_open=True,
        connected=True,
        provider="ollama:llava",
        prober=lambda vendor, base, key: ([], "not running (http://localhost:11434/v1)"),
    )
    assert "9.9.9" in report
    assert "ollama:llava" in report
    assert "whisper-local" in report
    assert "answering on 127.0.0.1:1234" in report
    assert "ollama serve" in report  # start hint appended by hint_for
    assert "keys (names only" in report.lower()
    # Names only — never a value.
    assert "sk-" not in report


def test_hint_for_branches():
    assert hint_for("ollama", "reachable · 3 models") == "reachable · 3 models"
    assert "load a model" in hint_for("vllm", "reachable · no models loaded")
    assert "ollama serve" in hint_for("ollama", "not running (x)")
    assert "unreachable" in hint_for("lmstudio", "unreachable: nope")


# --------------------------------------------------- settings / env glue ----


def test_build_env_carries_stt_and_language():
    env = build_env("ollama", "llava", stt="whisper-local", stt_language="en")
    assert env["FREEFALL_PROVIDER"] == "ollama:llava"
    assert env["FREEFALL_STT"] == "whisper-local"
    assert env["FREEFALL_STT_LANGUAGE"] == "en"


def test_brain_env_adds_openai_key_when_speech_model_needs_it(monkeypatch):
    import freefall_windows.settings as settings_mod

    # A stored Credential Manager key is handed to the brain we start.
    monkeypatch.setattr(
        settings_mod,
        "get_secret",
        lambda name: "sk-stored" if name == "OPENAI_API_KEY" else None,
    )
    env = brain_env(
        {
            "vendor": "ollama",
            "model": "llava",
            "decider": "",
            "stt": "openai:gpt-4o-mini-transcribe",
            "stt_language": "",
            "base_url": "",
            "allow_cleartext": False,
        }
    )
    assert env["FREEFALL_STT"].startswith("openai:")
    assert env["OPENAI_API_KEY"] == "sk-stored"
    # Without an openai speech/decision model the key is not re-sent.
    env2 = brain_env(
        {
            "vendor": "ollama",
            "model": "llava",
            "decider": "local",
            "stt": "whisper-local",
            "stt_language": "",
            "base_url": "",
            "allow_cleartext": False,
        }
    )
    assert "OPENAI_API_KEY" not in env2


def test_provider_spec_chatgpt_is_empty_model():
    assert provider_spec("chatgpt", "") == "chatgpt:"
    assert provider_spec("chatgpt", "gpt-6-codex") == "chatgpt:"
