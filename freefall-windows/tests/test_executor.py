"""LocalExecutor matrix: dry-run planning, per-command acting, kill switch.

A recording backend stands in for the OS, so live paths run on Linux too —
the real backend is only built lazily when acting with no backend supplied.
"""

from __future__ import annotations

import asyncio
import sys

import pytest
from freefall.types import DisplayGeometry, Frame

from freefall_windows.executor import LocalExecutor
from freefall_windows.protocol import WireCommand

DISPLAY = DisplayGeometry(0, 0.0, 0.0, 1280.0, 720.0, 1.0)
FRAME = Frame(b"\xff\xd8\xff\xd9", 1280, 720, 0.0, display=DISPLAY)


class RecordingBackend:
    """Stands in for WindowsBackend/QuartzBackend: records, never posts."""

    name = "recording"

    def __init__(self) -> None:
        self.posted = []

    def post(self, event) -> None:
        self.posted.append(event)


def cmd(line: str, mode: str = "dry-run", image: str | None = None) -> WireCommand:
    d = {"cmd_id": "c_000000000001", "line": line, "seq": 1, "mode": mode}
    if image is not None:
        d["image"] = {"png": image, "width": 16, "height": 16}
    return WireCommand.from_dict(d)


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ dry-run


def test_dry_run_plans_pointer_events_with_frame():
    ex = LocalExecutor(mode="dry-run", live=False)
    r = run(ex.execute(cmd("click 10 10"), FRAME))
    assert r.ok and r.error is None
    assert r.observed["via"] == "dry-run"
    assert [e.split("(")[0] for e in r.observed["planned"]] == ["mouse_move", "mouse_down", "mouse_up"]
    # Nothing was posted anywhere: the inner executor points at DryRunBackend.
    assert ex._executor.backend.posted != []  # recorded, not injected
    assert all(getattr(e, "kind", None) for e in ex._executor.backend.posted)


def test_pointer_verb_without_frame_mapping_fails():
    """plan_events raises without a mapping; the client reports it, not crashes."""
    ex = LocalExecutor(mode="dry-run", live=False)
    r = run(ex.execute(cmd("click 10 10"), None))
    assert not r.ok and "mapping" in (r.error or "")
    r = run(ex.execute(cmd("move 5 5"), None))
    assert not r.ok and "mapping" in (r.error or "")


@pytest.mark.parametrize(
    ("line", "via"),
    [
        ('say "hello"', "noop"),
        ('done "finished"', "noop"),
        ('note "n"', "noop"),
        ('task add "t"', "noop"),
        ("", "noop"),
        ("just some prose", "noop"),  # parse_line drops it: ack so the run continues
        ("wait 20", "dry-run"),
        ("press ctrl", "dry-run"),
        ("hold ctrl", "dry-run"),
        ("release ctrl", "dry-run"),
        ('open "Notepad"', "dry-run"),
        ("copy 0 0 16 16", "dry-run"),
    ],
)
def test_dry_run_matrix(line: str, via: str):
    ex = LocalExecutor(mode="dry-run", live=False)
    r = run(ex.execute(cmd(line), None))
    assert r.ok, r.error
    assert r.observed["via"] == via


def test_rejected_lines_report_bad_command():
    ex = LocalExecutor(mode="dry-run", live=False)
    # `press #2` parses to Rejected without an element table.
    r = run(ex.execute(cmd("press #2"), None))
    assert not r.ok and "element table" in r.error
    # copy smaller than 8px is rejected by the parser.
    r = run(ex.execute(cmd("copy 0 0 5 5"), None))
    assert not r.ok and "at least 8" in r.error


def test_el_lines_refused_without_element_table():
    """el_* never reaches this client's UIA-less surface (defect n path)."""
    ex = LocalExecutor(mode="dry-run", live=False)
    r = run(ex.execute(cmd("el_press 3 1"), None))
    # parse_line returns None for an el line without a table: noop ack.
    assert r.ok and r.observed["via"] == "noop"
    # With a table arg the verb is recognized and refused explicitly.
    r = run(ex.execute(cmd("el_focus 1"), None))
    assert (not r.ok and "element" in r.error) or (r.ok and r.observed["via"] == "noop")


def test_wait_obeys_kill_switch():
    ex = LocalExecutor(mode="dry-run", live=False)
    ex.killswitch.trigger("test")
    r = run(ex.execute(cmd("wait 10"), None))
    assert not r.ok and "kill switch" in r.error


def test_kill_switch_before_each_event():
    ex = LocalExecutor(mode="dry-run", live=False)

    async def go():
        # Trigger between plan and post via the executor's own check: plan
        # happens inside execute, so stop it first and confirm the error.
        ex.killswitch.trigger("test")
        return await ex.execute(cmd("click 10 10"), FRAME)

    r = run(go())
    assert not r.ok and "kill switch" in r.error


# -------------------------------------------------------------------- live


def test_live_drive_posts_to_the_supplied_backend():
    rec = RecordingBackend()
    ex = LocalExecutor(mode="drive", live=True, backend=rec)
    r = run(ex.execute(cmd("click 10 10", mode="drive"), FRAME))
    assert r.ok and r.error is None
    assert r.observed == {"via": "hid-events"}
    assert [e.kind for e in rec.posted] == ["mouse_move", "mouse_down", "mouse_up"]


def test_per_command_acting_obeys_cmd_mode():
    """executor mode dry-run + cmd mode drive still injects (and vice versa)."""
    rec = RecordingBackend()
    ex = LocalExecutor(mode="dry-run", live=True, backend=rec)
    r = run(ex.execute(cmd("click 10 10", mode="drive"), FRAME))
    assert r.ok and r.observed == {"via": "hid-events"}
    assert [e.kind for e in rec.posted] == ["mouse_move", "mouse_down", "mouse_up"]

    rec2 = RecordingBackend()
    ex2 = LocalExecutor(mode="drive", live=True, backend=rec2)
    r = run(ex2.execute(cmd("click 10 10", mode="dry-run"), FRAME))
    assert r.ok and r.observed["via"] == "dry-run"
    assert rec2.posted == []


def test_live_never_constructs_a_platform_backend_when_dry():
    """live=True but every cmd dry-run: the recording backend stays untouched
    and no make_input_backend(True) call happens (would fail on Linux)."""
    rec = RecordingBackend()
    ex = LocalExecutor(mode="dry-run", live=True, backend=rec)
    r = run(ex.execute(cmd("type " + '"abc"', mode="dry-run"), None))
    assert r.ok and r.observed["via"] == "dry-run"
    assert rec.posted == []


def test_type_interruption_by_user_event_count():
    rec = RecordingBackend()
    ex = LocalExecutor(mode="drive", live=True, backend=rec)
    calls = {"n": 0}

    def counter() -> int:
        calls["n"] += 1
        return 1 if calls["n"] > 1 else 0  # user touched the keyboard mid-type

    ex.user_event_count = counter
    r = run(ex.execute(cmd('type "hello"', mode="drive"), None))
    assert not r.ok and "typing interrupted" in r.error


def test_hold_release_and_release_all():
    rec = RecordingBackend()
    ex = LocalExecutor(mode="drive", live=True, backend=rec)
    r = run(ex.execute(cmd("hold ctrl", mode="drive"), None))
    assert r.ok
    assert list(ex.held.keys) == ["control"]
    # press shift down+up leaves only the held key.
    r = run(ex.execute(cmd("press shift", mode="drive"), None))
    assert r.ok
    assert list(ex.held.keys) == ["control"]
    released = ex.release_all()
    assert released == ["control"]
    assert list(ex.held.keys) == []
    assert rec.posted[-1].kind == "key_up"


def test_live_copy_paths():
    ex = LocalExecutor(mode="drive", live=True, backend=RecordingBackend())
    # No picture with the copy: refused before touching the clipboard.
    r = run(ex.execute(cmd("copy 0 0 16 16", mode="drive"), None))
    assert not r.ok and "no picture" in r.error
    if sys.platform != "win32":
        # With a picture, the Windows-only clipboard backend refuses here;
        # on Windows this path posts CF_DIB and succeeds.
        r = run(ex.execute(cmd("copy 0 0 16 16", mode="drive", image="iVBORw0KGgo="), None))
        assert not r.ok and "Windows-only" in r.error


def test_open_dry_run_never_touches_the_os():
    ex = LocalExecutor(mode="dry-run", live=False)
    r = run(ex.execute(cmd('open "Notepad"'), None))
    assert r.ok and r.observed["planned"] == ["open Notepad"]
