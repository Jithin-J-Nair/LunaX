"""Takeover arbiter: user input interrupts the agent (Rust parity).

_drives _poll_user and _kill_async with a fake WebSocket, plus the
Esc-twice monitor logic (UserInputMonitor.handle + KillSwitch.on_escape).
"""

from __future__ import annotations

import asyncio
import json
import time

from freefall.act.interrupt import ESC_KEYCODE, UserInputMonitor
from freefall.safety.killswitch import KillSwitch

from freefall_windows.client import ClientConfig, ProtocolClient, WireCommand


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def close(self) -> None:
        pass

    def types(self) -> list[str]:
        return [e["type"] for e in self.sent]


def make_client(mode: str = "dry-run") -> ProtocolClient:
    c = ProtocolClient(ClientConfig(owner_token="", mode=mode))
    c._ws = FakeWS()
    return c


def queued(line: str = 'type "x"', cmd_id: str = "c_000000000009") -> WireCommand:
    return WireCommand.from_dict({"cmd_id": cmd_id, "line": line, "seq": 1, "mode": "dry-run"})


def test_idle_input_is_discarded():
    c = make_client()

    async def go():
        c.note_user_input("key_down", 0x1B, time.monotonic())
        return await c._poll_user()

    took = asyncio.run(go())
    assert took is False
    assert len(c._pending) == 0
    assert c._ws.types() == []  # nothing sent when not busy


def test_busy_key_down_interrupts_and_nacks():
    c = make_client()
    c._queue.put_nowait(queued())

    async def go():
        c.note_user_input("key_down", 0x1B, time.monotonic())
        return await c._poll_user(busy=True)

    took = asyncio.run(go())
    assert took is True
    assert c._queue.qsize() == 0
    types = c._ws.types()
    assert types == ["computer.command.results", "computer.input.nack"]
    results = c._ws.sent[0]["data"]["results"]
    assert results[0]["ok"] is False and "interrupted by the user" in results[0]["error"]
    nack = c._ws.sent[1]["data"]
    assert nack["scope"] == "user-input" and nack["cmd_ids"] == ["c_000000000009"]
    assert nack["released"] == []


def test_during_execute_the_current_command_is_failed_too():
    c = make_client()

    async def go():
        current = queued(cmd_id="c_000000000001")
        c.note_user_input("mouse_down", 0x01, time.monotonic())
        return await c._poll_user(busy=True, current=current)

    assert asyncio.run(go()) is True
    assert c._ws.sent[0]["data"]["results"][0]["cmd_id"] == "c_000000000001"
    assert c._ws.sent[1]["data"]["scope"] == "user-input"


def test_mouse_move_burst_interrupts():
    c = make_client()

    async def go():
        now = time.monotonic()
        for i in range(3):
            c.note_user_input("mouse_move", None, now + i * 0.01)
        return await c._poll_user(busy=True)

    assert asyncio.run(go()) is True
    assert c._ws.types() == ["computer.input.nack"]  # queue was empty
    assert c._ws.sent[0]["data"]["scope"] == "user-input"


def test_key_up_never_interrupts():
    c = make_client()

    async def go():
        c.note_user_input("key_up", 0x1B, time.monotonic())
        return await c._poll_user(busy=True)

    assert asyncio.run(go()) is False
    assert len(c._pending) == 0
    assert c._ws.types() == []


def test_background_mode_discards_pending_input():
    c = make_client(mode="background")

    async def go():
        c.note_user_input("key_down", 0x1B, time.monotonic())
        return await c._poll_user(busy=True)

    assert asyncio.run(go()) is False
    assert len(c._pending) == 0
    assert c._ws.types() == []


def test_kill_async_drains_queue_with_escape_nack():
    c = make_client()
    c._queue.put_nowait(queued(cmd_id="c_000000000007"))
    c.note_user_input("key_down", 0x1B, time.monotonic())

    async def go():
        await c._kill_async()

    asyncio.run(go())
    assert c._queue.qsize() == 0
    assert len(c._pending) == 0
    types = c._ws.types()
    assert types == ["computer.command.results", "computer.input.nack"]
    assert c._ws.sent[1]["data"]["scope"] == "escape"
    assert c._ws.sent[1]["data"]["cmd_ids"] == ["c_000000000007"]


def test_popleft_drain_keeps_events_arriving_during_the_drain():
    """A snapshot+clear would drop hook events landing between read and clear."""
    c = make_client()
    now = time.monotonic()
    c.note_user_input("key_down", 0x1B, now)

    async def go():
        # Append from "another thread" while the drain runs: the deque loop
        # must still see both events (single-threaded proof of the loop).
        events = []
        while c._pending:
            events.append(c._pending.popleft())
            if len(events) == 1:
                c.note_user_input("mouse_down", 0x01, now + 0.01)
        return events

    events = asyncio.run(go())
    assert [e[0] for e in events] == ["key_down", "mouse_down"]


def test_monitor_escalates_to_kill_on_second_esc():
    ks = KillSwitch(window_s=1.0)
    kills: list[int] = []
    fed: list[str] = []
    m = UserInputMonitor(ks, on_user_input=lambda k, c, t: fed.append(k), on_kill=lambda: kills.append(1))
    now = time.monotonic()

    m.handle("key_down", ESC_KEYCODE, False, now)  # first Esc: interrupt, not kill
    assert not ks.stopped and kills == [] and fed == ["key_down"]

    m.handle("key_down", ESC_KEYCODE, False, now + 0.2)  # second within 1s: kill
    assert ks.stopped and ks.reason == "Esc pressed twice" and kills == [1]
    # The killing Esc never reaches the takeover queue (monitor returns first).
    assert fed == ["key_down"]
    # Injected (OUR_TAG) events never count.
    m.handle("key_down", ESC_KEYCODE, True, now + 0.3)
    assert kills == [1]


def test_monitor_esc_window_expires():
    ks = KillSwitch(window_s=1.0)
    kills: list[int] = []
    m = UserInputMonitor(ks, on_user_input=None, on_kill=lambda: kills.append(1))
    m.handle("key_down", ESC_KEYCODE, False, 100.0)
    m.handle("key_down", ESC_KEYCODE, False, 102.0)  # outside the window
    assert not ks.stopped and kills == []


def test_killswitch_trigger_is_one_shot():
    ks = KillSwitch()
    ks.trigger("first")
    ks.trigger("second")
    assert ks.stopped and ks.reason == "first"
