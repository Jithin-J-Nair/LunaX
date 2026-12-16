"""User input monitoring: Esc twice to stop, takeover while the agent types.

Wraps freefall's `UserInputMonitor`, which installs WH_KEYBOARD_LL /
WH_MOUSE_LL hooks on Windows and ignores events tagged with OUR_TAG (our own
injection), so only the user's hands count.
"""

from __future__ import annotations

import logging
import time
from typing import Callable

from freefall.act.interrupt import UserInputMonitor
from freefall.safety.killswitch import KillSwitch

log = logging.getLogger("freefall_windows.hooks")


class InputHooks:
    def __init__(
        self,
        killswitch: KillSwitch,
        *,
        on_user_input: Callable[[str, int | None, float], None] | None = None,
        on_kill: Callable[[], None] | None = None,
    ):
        self.killswitch = killswitch
        self.on_user_input = on_user_input
        self.on_kill = on_kill
        self.monitor = UserInputMonitor(killswitch, on_user_input=on_user_input, on_kill=on_kill)

    def start(self) -> bool:
        """Start the hook thread. False when the platform hook is unavailable."""
        try:
            self.monitor.start()
        except Exception as exc:
            log.warning("input monitor unavailable: %s", exc)
            return False
        return self.monitor.error is None

    def rebind(self, killswitch: KillSwitch) -> None:
        """A reconnect builds a new session (and a new one-shot KillSwitch)
        while the hook thread keeps running: both the wrapper and the monitor
        must watch the fresh switch (defect k)."""
        self.killswitch = killswitch
        self.monitor.killswitch = killswitch

    @property
    def error(self) -> str | None:
        return self.monitor.error

    @property
    def user_events(self) -> int:
        return self.monitor.user_events

    def idle_for(self) -> float:
        return self.monitor.idle_for()

    def stop(self) -> None:
        try:
            self.monitor.stop()
        except Exception:
            pass
