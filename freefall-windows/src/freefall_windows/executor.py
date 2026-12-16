"""Execute the brain's computer.commands locally.

Delegates to freefall's own async `Executor` (plan_events, HeldState,
kill-switch checks, unicode pacing) so the Windows client behaves exactly
like the macOS client: frame pixels map through the display geometry the
frame was captured from, dry-run plans events without posting any of them,
and injected events carry OUR_TAG so the input hook never counts them as
the user.

Whether a command really posts is decided per command: `acting` when this
client may inject (live) AND the command's mode is background or drive.
Dry-run and guide always run against freefall's DryRunBackend, so nothing
can reach the OS no matter what `live` says — freefall's Executor posts
every planned event to whatever backend it holds (defect (a)).

Special verbs the generic Executor refuses when live (`open`, `copy`) are
handled here, exactly as the Swift client does before its generic path.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from typing import Any

from freefall.act.backend import DryRunBackend
from freefall.act.executor import Executor
from freefall.commands import Rejected, SHOW_VERBS, parse_line
from freefall.safety.killswitch import KillSwitch
from freefall.types import Frame

from .protocol import WireCommand

# Verbs with no OS input at all: the brain already did its part (say emits a
# `say` event, task republishes the list) — the client only acknowledges.
NO_INPUT_VERBS = {"say", "done", "note", "task", "inspect", "point"}

# The modes in which input is really injected (guide never acts; dry-run only
# plans). Mirror of the Rust client's `interrupts`/acting set.
ACTING_MODES = ("background", "drive")


@dataclass
class ExecOutcome:
    ok: bool
    error: str | None = None
    observed: dict[str, Any] | None = None


@dataclass
class LocalExecutor:
    """One session's input lane over freefall's Executor.

    `backend` is the real backend used while acting: pass one explicitly
    (tests) or leave None and it is built lazily on the first acting command
    (WindowsBackend on Windows) — a dry-run-only client on Linux never
    touches the platform backend.
    """

    mode: str = "dry-run"
    live: bool = False  # True when this machine may inject (Windows, live modes)
    killswitch: KillSwitch = field(default_factory=KillSwitch)
    backend: Any = None  # the real backend while acting (app-provided or lazy)
    last_error: str | None = None
    _executor: Executor | None = field(default=None, repr=False)
    _real_backend: Any = field(default=None, repr=False)
    _dry: Any = field(default=None, repr=False)

    def __post_init__(self) -> None:
        from .clock import ClientClock

        self._dry = DryRunBackend()
        self._real_backend = self.backend
        self._executor = Executor(self._dry, ClientClock(), killswitch=self.killswitch, live=False)
        self._apply_acting(self.live and self.mode in ACTING_MODES)

    # -------------------------------------------------------- acting mode --

    def _apply_acting(self, acting: bool) -> None:
        """Point the inner Executor at the real or the dry backend (defect a)."""
        if acting:
            if self._real_backend is None:
                from freefall.act.backend import make_input_backend

                self._real_backend = make_input_backend(True)
            self._executor.backend = self._real_backend
        else:
            self._executor.backend = self._dry
        self._executor.live = acting

    @property
    def held(self) -> Any:
        return self._executor.held

    @property
    def user_event_count(self) -> Any:
        return self._executor.user_event_count

    @user_event_count.setter
    def user_event_count(self, fn: Any) -> None:
        # Wired by the GUI to the input hook's counter so `type` pacing can
        # see the user's hands (defect c); read by freefall's Executor.
        self._executor.user_event_count = fn

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        self._apply_acting(self.live and mode in ACTING_MODES)

    # ----------------------------------------------------------- execute --

    async def execute(self, cmd: WireCommand, frame: Frame | None) -> ExecOutcome:
        line = cmd.line.strip()
        if not line:
            return ExecOutcome(ok=True, observed={"via": "noop"})
        parsed = parse_line(line)
        if parsed is None:
            # Prose/blank the parser drops: nothing to do, ack so the run continues.
            return ExecOutcome(ok=True, observed={"via": "noop"})
        if isinstance(parsed, Rejected):
            return ExecOutcome(ok=False, error=f"bad_command: {parsed.reason}")

        verb = parsed.verb
        acting = self.live and (cmd.mode or self.mode) in ACTING_MODES

        # Overlay/show lines: the Windows v1 client has no drawing layer, so it
        # acknowledges them as no input (protocol x-draw.x-todo.windows).
        if verb in SHOW_VERBS:
            return ExecOutcome(ok=True, observed={"via": "overlay"})

        if verb in NO_INPUT_VERBS:
            return ExecOutcome(ok=True, observed={"via": "noop"})

        if verb == "wait":
            # parse_line caps MS at MAX_WAIT_MS (10 s). Sleeps are not OS
            # events, but the batch keeps obeying the kill switch while it waits.
            ms = int(parsed.args.get("ms", 0))
            if self.killswitch.stopped:
                return ExecOutcome(ok=False, error="stopped by kill switch")
            if ms > 0:
                await asyncio.sleep(ms / 1000.0)
                if self.killswitch.stopped:
                    return ExecOutcome(ok=False, error="stopped by kill switch")
            if not acting:
                return ExecOutcome(ok=True, observed={"via": "dry-run", "planned": [f"wait {ms}"]})
            return ExecOutcome(ok=True, observed={"via": "noop"})

        if verb == "open":
            text = str(parsed.args.get("text", ""))
            if not acting:
                return ExecOutcome(ok=True, observed={"via": "dry-run", "planned": [f"open {text}"]})
            try:
                from .ops import open_path

                open_path(text)
            except Exception as exc:
                self.last_error = str(exc)
                return ExecOutcome(ok=False, error=f"bad_command: {exc}")
            return ExecOutcome(ok=True, observed={"via": "pid-events"})

        if verb == "copy":
            a = parsed.args
            planned = f"copy {a.get('x')} {a.get('y')} {a.get('w')} {a.get('h')}"
            if not acting:
                return ExecOutcome(ok=True, observed={"via": "dry-run", "planned": [planned]})
            png = cmd.image  # base64 PNG cut by the brain from the frame the model saw
            if not png:
                return ExecOutcome(ok=False, error="bad_command: no picture with this copy")
            try:
                from .ops import clipboard_png

                clipboard_png(base64.b64decode(png))
            except Exception as exc:
                self.last_error = str(exc)
                return ExecOutcome(ok=False, error=f"bad_command: {exc}")
            return ExecOutcome(ok=True, observed={"via": "noop"})

        # Element lines: this client never sends an element table (no UIA
        # capability advertised), so the brain cannot legitimately send them.
        if verb.startswith("el_"):
            return ExecOutcome(ok=False, error="bad_command: element commands need a client with an element table")

        # Generic path: freefall's Executor plans and posts only while acting.
        self._apply_acting(acting)
        try:
            res = await self._executor.execute(parsed, frame)
        except Exception as exc:
            self.last_error = str(exc)
            return ExecOutcome(ok=False, error=f"bad_command: {exc}")

        if res.error:
            return ExecOutcome(ok=False, error=res.error)
        if not acting:
            planned = [e.describe() for e in res.events]
            return ExecOutcome(ok=True, observed={"via": "dry-run", "planned": planned})
        return ExecOutcome(ok=True, observed={"via": "hid-events"})

    def release_all(self) -> list[str]:
        """Let go of every held key/button (stop, takeover, Esc, end of run).

        Delegates to freefall's Executor, which posts even after the kill
        switch (it only lets go) and clears the held set; returns the names
        captured before releasing for the nack's `released` field.
        """
        held = self._executor.held
        released = list(held.keys)
        if held.button:
            released.append(f"mouse:{held.button}")
        try:
            self._executor.release_all()
        except Exception:
            pass
        return released
