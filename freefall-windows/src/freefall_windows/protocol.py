"""Freefall protocol v1 wire format: JSON envelopes and binary media frames.

Source of truth: freefall's protocol/freefall-protocol.v1.json. This module
only packs/unpacks; no policy lives here.
"""

from __future__ import annotations

import json
import struct
import time
from dataclasses import dataclass, field
from typing import Any

# media header: kind:u8, ts:f64, seq:u32 — big endian (protocol x-media).
MEDIA_HEADER = struct.Struct(">BdI")
KIND_SCREEN_FRAME = 1
KIND_AUDIO_IN = 2
KIND_VOICE_OUT = 3


def now() -> float:
    """The one client clock: monotonic seconds, shared by frame ts, meta
    captured and command-result at (the brain converts via client_to_session)."""
    return time.monotonic()


def envelope(type_: str, data: dict[str, Any], *, id: str | None = None, ts: float | None = None) -> str:
    env: dict[str, Any] = {"type": type_, "data": data}
    if id is not None:
        env["id"] = id
    env["ts"] = now() if ts is None else ts
    return json.dumps(env, separators=(",", ":"))


def frame_message(jpeg: bytes, seq: int, ts: float | None = None) -> bytes:
    """Binary media frame: 13-byte header + JPEG payload."""
    return MEDIA_HEADER.pack(KIND_SCREEN_FRAME, now() if ts is None else ts, seq) + jpeg


def audio_message(pcm: bytes, seq: int, ts: float | None = None) -> bytes:
    """Binary audio_in frame (protocol x-media kind 2): PCM16 24 kHz mono.

    The brain validates the payload as whole PCM16 samples; `seq` is not
    checked for audio (only screen frames gate on it), but a per-session
    counter keeps the wire tidy.
    """
    if len(pcm) % 2:
        raise ValueError("PCM16 payload must contain whole samples")
    return MEDIA_HEADER.pack(KIND_AUDIO_IN, now() if ts is None else ts, seq) + pcm


def audio_end() -> str:
    """input.audio.end: release of the push-to-talk button — the brain now
    transcribes the accumulated utterance (empty data per the schema)."""
    return envelope("input.audio.end", {})


def frame_meta(seq: int, *, width: int, height: int, display: int, scale: float, captured: float) -> str:
    return envelope(
        "media.frame.meta",
        {
            "seq": seq,
            "width": width,
            "height": height,
            "display": display,
            "scale": scale,
            "captured": captured,
        },
    )


def parse_envelope(raw: str | bytes) -> dict[str, Any]:
    env = json.loads(raw)
    if not isinstance(env, dict) or not isinstance(env.get("type"), str) or not isinstance(env.get("data"), dict):
        raise ValueError("invalid envelope")
    return env


@dataclass
class WireCommand:
    """One computer.commands line the brain asks the client to execute."""

    cmd_id: str
    line: str
    seq: int | None = None
    frame_seq: int | None = None
    mode: str | None = None
    target: dict[str, Any] | None = None
    element: dict[str, Any] | None = None
    image: str | None = None  # base64 PNG, only with `copy`
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> WireCommand:
        return cls(
            cmd_id=str(d["cmd_id"]),
            line=str(d["line"]),
            seq=d.get("seq"),
            frame_seq=d.get("frame_seq"),
            mode=d.get("mode"),
            target=d.get("target"),
            element=d.get("element"),
            # The brain cuts the picture itself: image = {"png": b64, width, height}
            # (protocol $defs/WireCommand, required ["png"]) — defect (m).
            image=(d.get("image") or {}).get("png") if isinstance(d.get("image"), dict) else d.get("image"),
            raw=d,
        )


def result(cmd_id: str, ok: bool, *, at: float | None = None, error: str | None = None,
           observed: dict[str, Any] | None = None) -> str:
    r: dict[str, Any] = {"cmd_id": cmd_id, "ok": ok, "at": now() if at is None else at}
    if error is not None:
        r["error"] = error
    if observed is not None:
        r["observed"] = observed
    return envelope("computer.command.results", {"results": [r]})


def nack(scope: str, cmd_ids: list[str], released: list[str]) -> str:
    return envelope("computer.input.nack", {"scope": scope, "cmd_ids": cmd_ids, "released": released})


def confirm_reply(confirm_id: str, approved: bool) -> str:
    return envelope("confirm.reply", {"confirm_id": confirm_id, "approved": approved})


def client_state(*, held: list[str], pointer: tuple[float, float],
                 frontmost_app: str | None = None, drive_consent: bool | None = None) -> str:
    data: dict[str, Any] = {"held": held, "pointer": {"x": pointer[0], "y": pointer[1]}}
    if frontmost_app is not None:
        data["frontmost_app"] = frontmost_app
    if drive_consent is not None:
        data["drive_consent"] = drive_consent
    return envelope("client.state", data)
