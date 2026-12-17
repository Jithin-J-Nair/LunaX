"""The v1 protocol client: one WebSocket session with the brain.

Runs on its own asyncio loop (a background thread in the GUI). Owns the
command queue (mirroring the Rust client's run_queue: user input NACKs the
rest before it runs), frame streaming, confirm replies and client.state.

Callbacks are plain callables invoked on the loop thread; the GUI wraps them
in Qt signal emissions (signals are thread-safe to emit).

Takeover (user input interrupts the agent) mirrors the Rust arbiter:
hook-thread events land in a pending deque (`note_user_input` — append
only), and `_poll_user` drains it at the Rust poll points: between brain
messages (idle input is discarded), before every command (busy) and after
each execute (busy = queue or held, else discard). First Esc is an ordinary
key_down (interrupt if busy); the monitor's second-Esc within 1.0 s fires
`on_kill`; mouse_move/mouse_drag interrupt at 3 in 0.25 s; key_up/mouse_up
are ignored (neither OS hook emits them).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

import websockets

from .clock import ClientClock
from .executor import ExecOutcome, LocalExecutor
from .protocol import (
    WireCommand,
    audio_end,
    audio_message,
    client_state,
    confirm_reply,
    envelope,
    frame_message,
    frame_meta,
    nack,
    now,
    parse_envelope,
)

log = logging.getLogger("freefall_windows.client")

OWNER_APP_ROLE = b"freefall owner app\n"
OWNER_BRAIN_ROLE = b"freefall owner brain\n"

# Takeover arbiter constants (Rust safety.rs): a mouse-move burst and the
# window it has to happen in.
MOVE_BURST = 3
MOVE_WINDOW_S = 0.25
PENDING_CAP = 256
# Labels after which the brain has cleared its held set: drop what never ran
# and let go locally too (parity with the brain's Paused/Listening reset).
RELEASING_LABELS = ("Paused", "Listening")


def owner_proof(token: str, role: bytes, nonce: str) -> str:
    return hmac.new(token.encode(), role + nonce.encode(), hashlib.sha256).hexdigest()


@dataclass
class SessionInfo:
    session: str = ""
    brain: str = ""
    provider: str | None = None
    decider: str | None = None
    owner_verified: bool = False


@dataclass
class ClientConfig:
    url: str = "ws://127.0.0.1:8765/v1/session"
    mode: str = "dry-run"
    modes: list[str] = field(default_factory=lambda: ["dry-run", "background", "drive", "guide"])
    platform: str = "windows"
    drive_consent: bool = False
    confirmations: bool = True
    target_app: str | None = None
    capture: str = "screen"
    displays: list[dict[str, Any]] = field(default_factory=list)
    client_name: str = "freefall-windows/0.1"
    input_backend: str = "dry-run"
    owner_token: str = ""
    live: bool = False  # may inject real input outside dry-run


class ProtocolClient:
    """One session. start()s the loop; close() tears everything down."""

    def __init__(self, cfg: ClientConfig, *, executor: LocalExecutor | None = None):
        self.cfg = cfg
        self.clock = ClientClock()
        if executor is None:
            executor = LocalExecutor(mode=cfg.mode, live=cfg.live)
        self.executor = executor
        self.executor.set_mode(cfg.mode)
        # One kill switch for the whole client: the hooks and the executor
        # watch the executor's switch, so `kill()` must trigger that one
        # (defect g).
        self.killswitch = executor.killswitch
        self.info = SessionInfo()
        # GUI-facing callbacks (invoked on the loop thread)
        self.on_connected: Callable[[SessionInfo], None] = lambda info: None
        self.on_disconnected: Callable[[str], None] = lambda why: None
        self.on_task: Callable[[dict[str, Any]], None] = lambda t: None
        self.on_label: Callable[[str, str], None] = lambda label, detail: None
        self.on_say: Callable[[str], None] = lambda text: None
        self.on_error: Callable[[str, str], None] = lambda code, message: None
        self.on_confirm: Callable[[dict[str, Any]], None] = lambda req: None
        self.on_safety: Callable[[dict[str, Any]], None] = lambda ev: None
        self.on_frame_sent: Callable[[bytes, int], None] = lambda jpeg, seq: None
        self.on_state_needed: Callable[[], dict[str, Any]] = lambda: {}
        # internals
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._ws: Any = None
        self._queue: asyncio.Queue[WireCommand] = asyncio.Queue()
        self._worker: asyncio.Task | None = None
        self._frames: dict[int, Any] = {}  # seq -> Frame (recent, for mapping)
        self._frame_order: list[int] = []
        self._seq = 0
        self._audio_seq = 0  # push-to-talk audio frames (kind 2)
        self._send_lock = asyncio.Lock()
        self._closing = False
        self._state_dirty = False
        self._stopped = False
        # Takeover state: fed from the hook thread (append only), drained on
        # the loop thread at the poll points.
        self._pending: deque[tuple[str, int | None, float]] = deque()
        self._recent_moves: list[float] = []

    # ---------------------------------------------------------------- loop --

    def start(self) -> None:
        """Run the session on a background thread's event loop."""
        import threading

        ready = threading.Event()

        def run() -> None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._task = self._loop.create_task(self._main())
            ready.set()
            self._loop.run_forever()

        threading.Thread(target=run, name="freefall-protocol", daemon=True).start()
        ready.wait(timeout=5)

    def call(self, coro) -> "asyncio.Future":
        """Schedule a coroutine on the client loop from any thread."""
        if self._loop is None:
            raise RuntimeError("client not started")
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def stop(self) -> None:
        if self._loop is None:
            return
        with contextlib.suppress(Exception):
            self.call(self._close()).result(timeout=5)
        # Cancel _main (reconnect wait) before stopping the loop, or asyncio
        # destroys a pending task and warns on interpreter teardown.
        task = self._task
        if task is not None and not task.done():
            self._loop.call_soon_threadsafe(task.cancel)
            with contextlib.suppress(Exception):
                self.call(asyncio.sleep(0)).result(timeout=2)
        self._loop.call_soon_threadsafe(self._loop.stop)

    # ------------------------------------------------------------- session --

    async def _main(self) -> None:
        delay = 1.0
        while not self._closing:
            try:
                async with websockets.connect(
                    self.cfg.url, max_size=8 << 20, open_timeout=10, ping_interval=20
                ) as ws:
                    self._ws = ws
                    await self._handshake(ws)
                    delay = 1.0
                    self._worker = asyncio.create_task(self._run_queue())
                    await self._recv_loop_and_state(ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._closing:
                    break
                log.warning("connection lost: %s", exc)
                self.on_disconnected(str(exc))
            finally:
                self._ws = None
                if self._worker:
                    self._worker.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await self._worker
                    self._worker = None
            if self._closing:
                break
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15.0)

    async def _handshake(self, ws) -> None:
        data: dict[str, Any] = {
            "client": self.cfg.client_name,
            "modes": self.cfg.modes,
            "mode": self.cfg.mode,
            "platform": self.cfg.platform,
            "capture": self.cfg.capture,
            "confirmations": self.cfg.confirmations,
            "input_backend": self.cfg.input_backend,
            "capabilities": [],
        }
        if self.cfg.displays:
            data["displays"] = self.cfg.displays
        if self.cfg.target_app:
            data["target_app"] = self.cfg.target_app
        if self.cfg.drive_consent:
            data["drive_consent"] = True
        nonce = None
        if self.cfg.owner_token:
            import secrets

            nonce = secrets.token_hex(16)
            data["owner_nonce"] = nonce
            data["owner_proof"] = owner_proof(self.cfg.owner_token, OWNER_APP_ROLE, nonce)
        await ws.send(envelope("session.create", data))
        raw = await asyncio.wait_for(ws.recv(), timeout=10)
        env = parse_envelope(raw)
        if env["type"] != "session.created":
            raise RuntimeError(f"expected session.created, got {env['type']}")
        d = env["data"]
        self.info = SessionInfo(
            session=str(d.get("session", "")),
            brain=str(d.get("brain", "")),
            provider=d.get("provider"),
            decider=d.get("decider"),
        )
        if nonce and self.cfg.owner_token:
            expected = owner_proof(self.cfg.owner_token, OWNER_BRAIN_ROLE, nonce)
            got = d.get("owner_proof")
            self.info.owner_verified = bool(got) and hmac.compare_digest(str(got), expected)
            if not self.info.owner_verified:
                # The brain is not the one we started: refuse the session.
                await ws.close(1008, "brain did not prove the owner token")
                raise RuntimeError("brain owner proof mismatch")
        self.on_connected(self.info)

    # --------------------------------------------------------------- recv --

    async def _recv_loop(self, ws) -> None:
        async for raw in ws:
            if isinstance(raw, bytes):
                continue  # voice_out (kind 3): out of scope for v1
            try:
                env = parse_envelope(raw)
            except Exception:
                log.warning("bad envelope dropped")
                continue
            await self._dispatch(env)

    async def _dispatch(self, env: dict[str, Any]) -> None:
        t = env["type"]
        d = env["data"]
        if t == "computer.commands":
            # Poll point between brain messages: input that arrived while
            # nothing was queued and nothing is held is idle input — the
            # arbiter discards it (Rust polls between messages with an empty
            # queue and ignores what it finds).
            if self._queue.empty() and not (self.executor.held.keys or self.executor.held.button):
                self._pending.clear()
            for c in d.get("cmds", []):
                try:
                    self._queue.put_nowait(WireCommand.from_dict(c))
                except Exception:
                    log.warning("bad wire command dropped: %r", c)
        elif t == "confirm.request":
            self.on_confirm(d)
        elif t == "task.updated":
            self.on_task(d)
        elif t == "computer.label.updated":
            label = str(d.get("label", ""))
            detail = str(d.get("detail", ""))
            if label in RELEASING_LABELS:
                # The brain cleared its held set: drop what never ran and let
                # go locally too (queue may hold stragglers the brain no
                # longer awaits — it stopped or went idle).
                self._pending.clear()
                while True:
                    try:
                        self._queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                with contextlib.suppress(Exception):
                    self.executor.release_all()
            self.on_label(label, detail)
        elif t == "say":
            self.on_say(str(d.get("text", "")))
        elif t == "error":
            self.on_error(str(d.get("code", "")), str(d.get("message", "")))
        elif t == "computer.safety.started":
            self.on_safety(d)
        elif t == "session.created":
            pass  # only at handshake
        elif t in ("clock.report", "computer.safety.finished", "ink.draw", "ax.query", "live.state"):
            pass  # informational in v1
        else:
            log.debug("unhandled event %s", t)

    # ------------------------------------------------------------ takeover --

    def note_user_input(self, kind: str, code: int | None, at: float) -> None:
        """Hook thread → loop thread: append only, nothing loop-unsafe."""
        if len(self._pending) >= PENDING_CAP:
            self._pending.popleft()
        self._pending.append((kind, code, at))

    def _agent_busy(self) -> bool:
        return bool(
            not self._queue.empty()
            or self.executor.held.keys
            or self.executor.held.button
        )

    async def _poll_user(self, *, busy: bool | None = None, current: WireCommand | None = None) -> bool:
        """One arbiter poll (loop thread). True = a takeover fired.

        `busy=None` computes busy = queue or held (between-message / after
        execute points); `busy=True` is the before-each-command point where
        the command in hand makes the agent busy. Not busy, or background /
        guide mode: the pending events are discarded (the user works
        alongside the agent there).
        """
        if not self._pending:
            return False
        if busy is None:
            busy = self._agent_busy()
        # Drain via popleft: the hook thread may append while we read, and a
        # snapshot+clear would drop events that landed in between.
        events: list[tuple[str, int | None, float]] = []
        while self._pending:
            events.append(self._pending.popleft())
        if not busy or self.executor.mode in ("background", "guide"):
            return False

        interrupt = False
        for kind, code, at in events:
            if kind in ("key_down", "mouse_down", "scroll"):
                interrupt = True  # includes the first Esc (key_down 0x1B)
            elif kind in ("mouse_move", "mouse_drag"):
                self._recent_moves = [t for t in self._recent_moves if at - t <= MOVE_WINDOW_S]
                self._recent_moves.append(at)
                if len(self._recent_moves) >= MOVE_BURST:
                    interrupt = True
            # key_up / mouse_up: Ignore — neither OS hook emits them.
        if not interrupt:
            return False
        self._recent_moves.clear()

        # Interrupt: release, drain, per-cmd results, then the nack — the
        # brain stops on any nack, and results keep its pending request from
        # timing out (Rust sends both).
        ids: list[str] = []
        if current is not None:
            ids.append(current.cmd_id)
        while True:
            try:
                ids.append(self._queue.get_nowait().cmd_id)
            except asyncio.QueueEmpty:
                break
        released = self.executor.release_all()
        if ids:
            await self._send_results([_fail(i, "bad_command: interrupted by the user") for i in ids])
        await self._send_nack("user-input", ids, released)
        return True

    # ------------------------------------------------------------ executor --

    async def _run_queue(self) -> None:
        """Execute queued commands in order; user input NACKs the rest."""
        while True:
            cmd = await self._queue.get()
            if self._stopped:
                # Arrived after Esc×2 / kill: the brain may still be waiting
                # for this one's result — fail it and say why.
                await self._send_results([_fail(cmd.cmd_id, "bad_command: interrupted by the user")])
                await self._send_nack("escape", [cmd.cmd_id])
                continue
            if await self._poll_user(busy=True, current=cmd):
                continue  # takeover already failed + nacked cmd and the rest
            outcome = await self._execute(cmd)
            await self._send_results([_wire_result(cmd, outcome)])
            await self._poll_user()  # busy = queue or held; idle input discarded
            self._mark_state_dirty()

    async def _execute(self, cmd: WireCommand) -> ExecOutcome:
        frame = self._frames.get(cmd.frame_seq) if cmd.frame_seq is not None else None
        if frame is None and cmd.frame_seq is not None and self._frames:
            # Newest frame is the best mapping we have (the brain's own
            # stale check already ran before sending).
            newest = self._frame_order[-1]
            frame = self._frames.get(newest)
        return await self.executor.execute(cmd, frame)

    # --------------------------------------------------------------- sends --

    async def _send(self, text: str) -> None:
        if self._ws is None:
            return
        async with self._send_lock:
            await self._ws.send(text)

    async def _send_results(self, results: list[dict[str, Any]]) -> None:
        await self._send(envelope("computer.command.results", {"results": results}))

    async def _send_nack(self, scope: str, cmd_ids: list[str], released: list[str] | None = None) -> None:
        await self._send(nack(scope, cmd_ids, released or []))

    def _mark_state_dirty(self) -> None:
        self._state_dirty = True

    async def _state_loop(self) -> None:
        """Send client.state when held/pointer/frontmost/consent changed (1 Hz)."""
        last = ""
        while True:
            await asyncio.sleep(1.0)
            if self._ws is None:
                continue
            extra = {}
            with contextlib.suppress(Exception):
                extra = self.on_state_needed() or {}
            held = list(self.executor.held.keys)
            if self.executor.held.button:
                held.append(f"mouse:{self.executor.held.button}")
            pointer = extra.get("pointer", (0.0, 0.0))
            # drive_consent travels every tick (defect h): the brain only
            # recomputes consent from state it actually receives, and revoking
            # consent has to reach it.
            payload = {
                "held": held,
                "pointer": {"x": pointer[0], "y": pointer[1]},
                "drive_consent": self.cfg.drive_consent,
            }
            if "frontmost_app" in extra:
                payload["frontmost_app"] = extra["frontmost_app"]
            text = str(payload)
            if text != last or self._state_dirty:
                self._state_dirty = False
                last = text
                with contextlib.suppress(Exception):
                    await self._send(
                        client_state(
                            held=held,
                            pointer=(pointer[0], pointer[1]),
                            frontmost_app=extra.get("frontmost_app"),
                            drive_consent=self.cfg.drive_consent,
                        )
                    )

    # ---------------------------------------------------------- public API --

    async def submit(self, text: str) -> None:
        """User typed a task (input.text.append)."""
        await self._send(envelope("input.text.append", {"text": text}))

    async def stop_task(self, task_id: int | str) -> None:
        await self._send(envelope("task.finish", {"task_id": task_id}))

    async def activate_task(self, task_id: int | str) -> None:
        await self._send(envelope("task.activate", {"task_id": task_id}))

    async def dismiss_task(self, task_id: int | str) -> None:
        await self._send(envelope("task.dismiss", {"task_id": task_id}))

    async def reply_confirm(self, confirm_id: str, approved: bool) -> None:
        await self._send(confirm_reply(confirm_id, approved))

    def kill(self, reason: str = "user") -> None:
        """Esc twice / stop: everything happens on the loop thread (defect j).

        The hook thread must not post input or touch state the loop owns, so
        `kill` only flips the switch and schedules `_kill_async`.
        """
        self.killswitch.trigger(reason)
        self._stopped = True
        if self._loop is not None and not self._loop.is_closed():
            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(self._kill_async(), self._loop)

    async def _kill_async(self) -> None:
        self._pending.clear()
        released = self.executor.release_all()
        ids: list[str] = []
        while True:
            try:
                ids.append(self._queue.get_nowait().cmd_id)
            except asyncio.QueueEmpty:
                break
        if ids:
            await self._send_results([_fail(i, "bad_command: interrupted by the user") for i in ids])
        await self._send_nack("escape", ids, released)

    def submit_frame(self, jpeg: bytes, width: int, height: int, display: int, scale: float,
                     frame: Any = None) -> None:
        """Thread-safe: called from the capture thread."""
        if self._loop is None or self._ws is None:
            return
        with contextlib.suppress(RuntimeError):  # loop closed under us
            asyncio.run_coroutine_threadsafe(
                self._send_frame(jpeg, width, height, display, scale, frame), self._loop
            )

    def send_audio(self, pcm: bytes) -> None:
        """Thread-safe: microphone callback → audio_in (protocol kind 2,
        PCM16 24 kHz mono). Never raises into the PortAudio callback."""
        if not pcm or self._loop is None or self._ws is None:
            return
        with contextlib.suppress(RuntimeError):  # loop closed under us
            asyncio.run_coroutine_threadsafe(self._send_audio(pcm), self._loop)

    async def _send_audio(self, pcm: bytes) -> None:
        self._audio_seq += 1
        seq = self._audio_seq
        try:
            async with self._send_lock:
                await self._ws.send(audio_message(pcm, seq))
        except Exception:
            return  # dropped on disconnect; the brain treats a gap as ordinary

    async def audio_end(self) -> None:
        """Push-to-talk release: the brain transcribes the utterance and
        starts (or refuses) a task — ordinary even with no PCM."""
        await self._send(audio_end())

    async def _send_frame(self, jpeg: bytes, width: int, height: int, display: int, scale: float,
                          frame: Any) -> None:
        self._seq += 1
        seq = self._seq
        ts = now()
        if frame is not None:
            frame.seq = seq
            self._frames[seq] = frame
            self._frame_order.append(seq)
            while len(self._frame_order) > 16:
                old = self._frame_order.pop(0)
                self._frames.pop(old, None)
        try:
            async with self._send_lock:
                await self._ws.send(frame_message(jpeg, seq, ts))
                await self._ws.send(frame_meta(seq, width=width, height=height, display=display,
                                               scale=scale, captured=ts))
        except Exception:
            return
        self.on_frame_sent(jpeg, seq)

    async def _close(self) -> None:
        self._closing = True
        if self._worker:
            self._worker.cancel()
        # Never leave keys down when the session ends.
        with contextlib.suppress(Exception):
            self.executor.release_all()
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()

    # state loop runs alongside recv for the life of the connection
    async def _recv_loop_and_state(self, ws) -> None:
        state = asyncio.create_task(self._state_loop())
        try:
            await self._recv_loop(ws)
        finally:
            state.cancel()


def _fail(cmd_id: str, error: str) -> dict[str, Any]:
    return {"cmd_id": cmd_id, "ok": False, "at": now(), "error": error}


def _wire_result(cmd: WireCommand, outcome: ExecOutcome) -> dict[str, Any]:
    r: dict[str, Any] = {"cmd_id": cmd.cmd_id, "ok": outcome.ok, "at": now()}
    if not outcome.ok and outcome.error:
        r["error"] = outcome.error
    if outcome.observed is not None:
        r["observed"] = outcome.observed
    return r
