"""The one client clock: monotonic seconds since construction.

Frame ts, media.frame.meta `captured` and command-result `at` all read this
clock — the brain converts them with `client_to_session(at, frame.t) =
at + (frame.t - client_ts)`, which only holds when they share one clock.
"""

from __future__ import annotations

import time


class ClientClock:
    def __init__(self) -> None:
        self.t0 = time.monotonic()

    def now(self) -> float:
        return time.monotonic() - self.t0
