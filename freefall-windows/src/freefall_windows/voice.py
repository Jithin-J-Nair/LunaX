"""Push-to-talk microphone for protocol voice input.

The brain's contract (protocol x-media, ``audio_in`` kind 2): PCM16, 24 kHz,
mono, streamed as binary frames while the button is held; ``input.audio.end``
on release hands the utterance to the brain's speech-to-text (``cfg.stt``).

Capture reuses the official stack: ``sounddevice`` (the same extra freefall's
own ``--voice`` uses — the Windows wheel bundles PortAudio) and freefall's
``resample`` when the device cannot open at 24 kHz directly.
"""

from __future__ import annotations

import contextlib
import threading
from typing import Callable

from freefall.audio.sources import resample

AUDIO_RATE = 24000
# Windows shared-mode devices usually offer 48 kHz; try the protocol rate first.
_PREFERRED_RATES = (24000, 48000, 44100)
_CHUNK_MS = 100


class PushToTalk:
    """Hold-to-speak recorder.

    ``send_chunk`` is called from the PortAudio callback thread (it must be
    thread-safe and cheap — the client's path only schedules a coroutine).
    ``send_end`` fires once on release to close the utterance.
    """

    def __init__(
        self,
        send_chunk: Callable[[bytes], None],
        send_end: Callable[[], None],
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._send_chunk = send_chunk
        self._send_end = send_end
        self._on_error = on_error or (lambda _msg: None)
        self._stream = None
        self._rate: int | None = None
        self._bytes = 0
        self._lock = threading.Lock()

    @property
    def recording(self) -> bool:
        return self._stream is not None

    @property
    def seconds(self) -> float:
        """Audio sent so far, in seconds of 24 kHz PCM."""
        return (self._bytes / 2) / AUDIO_RATE

    def start(self) -> str | None:
        """Open the microphone. None = recording, else a ready-to-show error."""
        with self._lock:
            if self._stream is not None:
                return None
            try:
                import sounddevice as sd
            except (ImportError, OSError) as exc:  # missing extra / PortAudio
                return f"microphone unavailable: {exc}"
            last = "no input device found"
            for rate in _PREFERRED_RATES:
                try:
                    block = rate * _CHUNK_MS // 1000
                    stream = sd.RawInputStream(
                        samplerate=rate,
                        channels=1,
                        dtype="int16",
                        blocksize=block,
                        callback=self._audio,
                    )
                    stream.start()
                except Exception as exc:  # noqa: BLE001 — try the next rate
                    last = (str(exc) or type(exc).__name__).strip()
                    continue
                self._stream = stream
                self._rate = rate
                self._bytes = 0
                return None
            return f"could not open the microphone: {last}"

    def stop(self, *, send_end: bool = True) -> float:
        """Close the stream; send input.audio.end (unless aborting) and
        return the seconds sent."""
        with self._lock:
            stream, self._stream = self._stream, None
            rate, self._rate = self._rate, None
            secs = (self._bytes / 2) / AUDIO_RATE
            self._bytes = 0
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.stop()
            with contextlib.suppress(Exception):
                stream.close()
        if send_end:
            with contextlib.suppress(Exception):
                self._send_end()
        return secs

    # PortAudio callback thread -------------------------------------------------

    def _audio(self, indata, _frames, _time, status) -> None:  # pragma: no cover - device
        if status:
            self._on_error(str(status).strip())
        self._deliver(bytes(indata))

    def _deliver(self, raw: bytes) -> None:
        """Resample one device block to the protocol rate and hand it on.
        Split from the callback so tests can drive it with synthetic PCM."""
        if len(raw) % 2:
            raw = raw[:-1]
        if not raw:
            return
        rate = self._rate or AUDIO_RATE
        pcm = resample(raw, rate, AUDIO_RATE) if rate != AUDIO_RATE else raw
        if not pcm:
            return
        self._bytes += len(pcm)
        try:
            self._send_chunk(pcm)
        except Exception:  # noqa: BLE001 — never raise into PortAudio
            pass
