"""Screen capture → the brain, using freefall's own capture stack.

`Capturer` (change-gated, JPEG, heartbeat) runs on its own thread; each kept
frame is handed to the protocol client, which sends the binary media frame
plus `media.frame.meta`. Display enumeration is DPI-aware on Windows through
freefall's `displays_win`.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from freefall.capture.backends import MSSBackend
from freefall.capture.capturer import Capturer
from freefall.capture.displays import list_displays
from freefall.clock import SessionClock
from freefall.types import DisplayGeometry, Frame

log = logging.getLogger("freefall_windows.capture")


def primary_display() -> DisplayGeometry:
    displays = list_displays()
    if not displays:
        raise RuntimeError("no displays found")
    return displays[0]


def display_infos(displays: list[DisplayGeometry] | None = None) -> list[dict[str, Any]]:
    """session.create `displays` payload."""
    out = []
    for d in displays or list_displays():
        out.append(
            {
                "id": d.display_id,
                "width_pt": d.width_pt,
                "height_pt": d.height_pt,
                "scale": d.scale,
                "origin": [d.x, d.y],
            }
        )
    return out


class FramePump:
    """Captures the chosen display and feeds the protocol client."""

    def __init__(
        self,
        on_frame: Callable[[bytes, int, int, int, float, Frame], None],
        *,
        display: DisplayGeometry | None = None,
        fps: float = 4.0,
        max_edge: int = 1280,
        jpeg_quality: int = 70,
        backend: Any = None,
        clock: SessionClock | None = None,
    ):
        self.on_frame = on_frame
        self.display = display or primary_display()
        self._capturer = Capturer(
            backend or MSSBackend(),
            self.display,
            clock or SessionClock(),
            fps=fps,
            max_edge=max_edge,
            jpeg_quality=jpeg_quality,
            on_frame=self._emit,
            on_capture_lost=self._lost,
        )

    def _emit(self, frame: Frame) -> None:
        try:
            self.on_frame(
                frame.jpeg,
                frame.width,
                frame.height,
                self.display.display_id,
                self.display.scale,
                frame,
            )
        except Exception:
            log.exception("frame callback failed")

    def _lost(self) -> None:
        log.warning("capture lost (screen locked or display gone)")

    def start(self) -> None:
        self._capturer.start()

    def stop(self) -> None:
        self._capturer.stop()
