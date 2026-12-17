"""End to end: BrainProcess (freefall serve, fake:demo) + ProtocolClient + MCP.

The full chain on the headless box: owner-token handshake, synthetic JPEG
frames, dry-run planning through the local decider (step_done p=0.5 meets
the 0.5 threshold → task `done`), command execution, `say`, then the MCP
bridge over the control socket (tasks / run_task / task_status / stop) and a
fresh task after a stop (the fresh-frame requirement).

The brain subprocess gets FREEFALL_PROVIDER=fake:demo; the MCP subprocess
gets FREEFALL_PORT so its Bridge opens this brain's control socket instead
of falling back to a local session.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import sys
import threading
import time

import pytest
from PIL import Image

from freefall.server import socket_path
from freefall.types import DisplayGeometry, Frame
from freefall_windows.brain import BrainProcess
from freefall_windows.client import ClientConfig, ProtocolClient
from freefall_windows.protocol import now

DISPLAY = DisplayGeometry(0, 0.0, 0.0, 1280.0, 720.0, 1.0)
DEMO_SAY = "This is a dry run. I plan every click and key, and post nothing."
TERMINAL = ("done", "stopped")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def jpeg(color: str = "#123456") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (1280, 720), color).save(buf, "JPEG", quality=70)
    return buf.getvalue()


def wait_until(cond, timeout: float, what: str, extra=lambda: "") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError(f"timeout waiting for {what}\n{extra()}")


@pytest.fixture()
def e2e(monkeypatch):
    port = free_port()
    control = socket_path(port)
    if control.exists():
        control.unlink()  # stale socket from an earlier run on this port
    brain = BrainProcess(port=port, config_env={"FREEFALL_PROVIDER": "fake:demo"})
    brain.start()
    monkeypatch.setenv("FREEFALL_PORT", str(port))
    try:
        yield brain
    finally:
        brain.stop()
        try:
            control.unlink(missing_ok=True)
        except OSError:
            pass


def connect(brain: BrainProcess):
    """ProtocolClient wired to collectors; started, waiting for handshake."""
    st = {
        "connected": None,
        "disconnected": None,
        "says": [],
        "tasks": {},
        "errors": [],
        "labels": [],
        "lines": [],
        "frame_sent": threading.Event(),
        "confirms": [],
    }
    cfg = ClientConfig(
        url=brain.url,
        mode="dry-run",
        owner_token=brain.token,
        platform="windows",
        input_backend="dry-run",
    )
    client = ProtocolClient(cfg)
    client.on_connected = lambda info: st.__setitem__("connected", info)
    client.on_disconnected = lambda why: st.__setitem__("disconnected", why)
    client.on_say = lambda text: st["says"].append(text)
    client.on_error = lambda code, msg: st["errors"].append((code, msg))
    client.on_label = lambda label, detail: st["labels"].append(label)
    client.on_confirm = lambda req: (
        st["confirms"].append(req),
        client.call(client.reply_confirm(req["confirm_id"], True)),
    )
    client.on_frame_sent = lambda jpeg, seq: st["frame_sent"].set()

    def on_task(t):
        st["tasks"][t["task_id"]] = t

    client.on_task = on_task

    # Count every line handed to the executor (what actually ran).
    orig = client.executor.execute

    async def counting(cmd, frame):
        st["lines"].append(cmd.line)
        return await orig(cmd, frame)

    client.executor.execute = counting
    client.start()
    return client, st


def start_pump(client: ProtocolClient, stop: threading.Event) -> None:
    """Push an identical fresh frame every 250 ms (fresh() waits on t > now)."""

    def run():
        while not stop.is_set():
            j = jpeg()
            client.submit_frame(j, 1280, 720, 0, 1.0, Frame(j, 1280, 720, now(), display=DISPLAY))
            stop.wait(0.25)

    threading.Thread(target=run, name="frame-pump", daemon=True).start()


def dbg(brain: BrainProcess, st: dict) -> str:
    return (
        "\n--- brain log (tail) ---\n" + "\n".join(brain.log_lines[-25:])
        + "\n--- client ---"
        + f"\nconnected={st['connected']} disconnected={st['disconnected']}"
        + f"\nerrors={st['errors']}"
        + f"\ntasks={ {k: v.get('state') for k, v in st['tasks'].items()} }"
        + f"\nsays={st['says']}"
        + f"\nlabels={st['labels'][-8:]}"
        + f"\nlines={st['lines'][-10:]}"
        + f"\nconfirms={st['confirms']}"
    )


def terminal_tasks(st: dict) -> list[dict]:
    return [t for t in st["tasks"].values() if t.get("state") in TERMINAL]


async def mcp_session():
    """(session, async-exit-stack helper) for a stdio `freefall mcp` client."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "freefall", "mcp"],
        env=dict(os.environ),  # keep FREEFALL_PORT — mcp's default env strips it
    )
    return stdio_client(params), ClientSession


async def mcp_call(session, name: str, *, as_list: bool = False, **args):
    res = await session.call_tool(name, args or None)
    texts = [c.text for c in res.content if getattr(c, "type", "") == "text"]
    assert texts, f"no text content from {name}: {res}"
    # FastMCP emits one text block per element for list returns (a one-element
    # list is indistinguishable from an object unless the caller says so).
    parsed = [json.loads(t) for t in texts]
    if as_list:
        data = []
        for p in parsed:
            data.extend(p) if isinstance(p, list) else data.append(p)
    else:
        data = parsed[0] if len(parsed) == 1 else parsed
    if isinstance(data, dict) and data.get("error"):
        raise AssertionError(f"{name} -> {data['error']}")
    return data


def test_full_flow_through_brain_and_mcp(e2e):
    brain = e2e
    client, st = connect(brain)
    stop_pump = threading.Event()
    try:
        wait_until(lambda: st["connected"] is not None, 20, "session.created",
                   lambda: dbg(brain, st))
        assert st["connected"].owner_verified is True, dbg(brain, st)
        assert st["connected"].brain.startswith("freefall/"), dbg(brain, st)

        start_pump(client, stop_pump)
        wait_until(lambda: st["frame_sent"].is_set(), 20, "first frame sent to the brain",
                   lambda: dbg(brain, st))

        # 1. A typed task runs the demo script end to end.
        client.call(client.submit("greet me and click the middle of the screen")).result(timeout=10)
        wait_until(lambda: bool(terminal_tasks(st)), 90, "task 1 reaching a terminal state",
                   lambda: dbg(brain, st))
        task1 = terminal_tasks(st)[0]
        assert task1["state"] == "done", dbg(brain, st)
        assert DEMO_SAY in st["says"], dbg(brain, st)
        assert any(line.startswith("click 640 360") for line in st["lines"]), dbg(brain, st)
        assert any(line.startswith('type "hello from Freefall"') for line in st["lines"]), dbg(brain, st)
        assert any(lbl in ("Thinking", "Working") for lbl in st["labels"]), dbg(brain, st)
        assert st["errors"] == [], dbg(brain, st)

        # 2. The MCP bridge reaches THIS brain over the control socket.
        async def mcp_flow():
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client

            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "freefall", "mcp"],
                env=dict(os.environ),
            )
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    tasks = await mcp_call(session, "freefall_tasks", as_list=True)
                    assert isinstance(tasks, list) and len(tasks) >= 1, tasks
                    assert tasks[0]["state"] == "done", tasks
                    started = await mcp_call(
                        session, "freefall_run_task",
                        text="run the dry demo one more time through MCP",
                    )
                    tid = started["task_id"]
                    assert isinstance(tid, int), started
                    status = {}
                    for _ in range(240):  # ≤60 s
                        status = await mcp_call(session, "freefall_task_status", id=tid)
                        if status.get("state") in TERMINAL:
                            break
                        await asyncio.sleep(0.25)
                    assert status.get("state") == "done", status
                    tasks = await mcp_call(session, "freefall_tasks", as_list=True)
                    assert len(tasks) >= 2, tasks
                    stopped = await mcp_call(session, "freefall_stop")
                    assert stopped == {"stopped": True}, stopped
                    return tasks

        tasks_after = asyncio.run(mcp_flow())
        assert st["errors"] == [], dbg(brain, st)
        assert any(t["state"] == "done" for t in tasks_after), dbg(brain, st)

        # 3. After a stop the brain needs a fresh frame; the pump keeps them
        #    flowing, so a new typed task starts and finishes again.
        before = len(terminal_tasks(st))
        client.call(client.submit("do one final dry pass now")).result(timeout=10)
        wait_until(lambda: len(terminal_tasks(st)) > before, 90, "task 3 after the stop",
                   lambda: dbg(brain, st))
        assert st["errors"] == [], dbg(brain, st)
    finally:
        stop_pump.set()
        try:
            client.stop()
        except Exception:
            pass


def test_push_to_talk_voice_starts_task():
    """Protocol voice path end to end: binary audio_in (PCM16 24 kHz) chunks
    while 'holding the button', input.audio.end on release, the brain's
    scripted STT (fake:<text>) transcribes it, and the resulting text starts
    a real task — exactly what 🎤 does in the GUI."""
    import array
    import math

    from freefall_windows.protocol import audio_message

    stt_text = "run the voice demo task"  # 5 words: FakeSTT yields them all
    # ~2.2 s of loud 440 Hz at 24 kHz: heard_speech passes, FakeSTT's
    # words-per-second growth covers every word (needs >= 5/3 s).
    n = int(AUDIO_RATE := 24000) * 22 // 10
    pcm = array.array(
        "h", (int(9000 * math.sin(2 * math.pi * 440 * i / 24000)) for i in range(n))
    ).tobytes()

    port = free_port()
    control = socket_path(port)
    if control.exists():
        control.unlink()
    brain = BrainProcess(
        port=port,
        config_env={"FREEFALL_PROVIDER": "fake:demo", "FREEFALL_STT": f"fake:{stt_text}"},
    )
    brain.start()
    client, st = connect(brain)
    stop_pump = threading.Event()
    try:
        wait_until(lambda: st["connected"] is not None, 20, "session.created",
                   lambda: dbg(brain, st))
        start_pump(client, stop_pump)
        wait_until(lambda: st["frame_sent"].is_set(), 20, "first frame sent",
                   lambda: dbg(brain, st))

        # Hold: stream the utterance as audio_in frames (0.15 s each).
        step = 24000 * 2 * 15 // 100  # bytes per 150 ms
        for i in range(0, len(pcm), step):
            chunk = pcm[i : i + step]
            assert chunk == audio_message(chunk, seq=1)[13:]  # wire format
            client.send_audio(chunk)
        # Release: input.audio.end closes the utterance.
        client.call(client.audio_end()).result(timeout=10)

        wait_until(
            lambda: any(t.get("state") in TERMINAL for t in st["tasks"].values()),
            90,
            "the voice task reaching a terminal state",
            lambda: dbg(brain, st),
        )
        task = next(t for t in st["tasks"].values() if t.get("state") in TERMINAL)
        assert task["state"] == "done", dbg(brain, st)
        # The transcript became the task text (title carries the words).
        title = str(task.get("title") or task.get("text") or "")
        assert "voice demo" in title.lower(), (title, dbg(brain, st))
        assert st["errors"] == [], dbg(brain, st)
        assert st["connected"].provider == "fake:demo", dbg(brain, st)
    finally:
        stop_pump.set()
        try:
            client.stop()
        except Exception:
            pass
        brain.stop()
        try:
            control.unlink(missing_ok=True)
        except OSError:
            pass


def test_owner_mismatch_is_refused(e2e):
    """A client with the wrong owner token never gets a session (owner_only)."""
    brain = e2e
    cfg = ClientConfig(url=brain.url, mode="dry-run", owner_token="f" * 64,
                       platform="windows", input_backend="dry-run")
    client = ProtocolClient(cfg)
    seen: dict = {"connected": None, "disconnected": None, "errors": []}
    client.on_connected = lambda info: seen.__setitem__("connected", info)
    client.on_disconnected = lambda why: seen.__setitem__("disconnected", why)
    client.on_error = lambda c, m: seen["errors"].append((c, m))
    try:
        client.start()
        wait_until(lambda: seen["connected"] is not None or seen["disconnected"] is not None
                   or bool(seen["errors"]), 20,
                   "the wrong-token client being refused",
                   lambda: str(seen))
        assert seen["connected"] is None, seen
        assert seen["disconnected"] is not None or seen["errors"], seen
    finally:
        try:
            client.stop()
        except Exception:
            pass
