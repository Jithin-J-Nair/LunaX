"""Offscreen GUI smoke: MainWindow builds, wires and reacts without a brain.

_boot is monkeypatched to a no-op so no brain process, hooks or frame pump
start; everything else (UI, bridge signals, mode/consent rules) runs for real
under QT_QPA_PLATFORM=offscreen.
"""

from __future__ import annotations

import pytest

from freefall_windows.gui import MainWindow

pytestmark = pytest.mark.skipif(
    __import__("conftest").QT_READY is False,
    reason="Qt libraries unavailable (no GL/EGL/xkb/dbus and no gcc for stubs)",
)


def test_main_window_builds_offscreen(qt_app, monkeypatch):
    monkeypatch.setattr(MainWindow, "_boot", lambda self: None)
    win = MainWindow(live=False, headless_brain=True)
    try:
        win.show()
        qt_app.processEvents()
        assert win.windowTitle() == "Freefall for Windows"
        assert win.mode_box.count() == 4
        assert win.mode_box.currentData() == "dry-run"  # default
        assert win.status_label.text() == "Starting brain…"  # _boot never ran
        assert win.stop_btn.isEnabled() is False

        # Drive without consent reverts to dry-run and does not reconnect.
        win.mode_box.setCurrentIndex(2)
        assert win.mode_box.currentData() == "dry-run"
        assert "consent" in win.log.toPlainText().lower()

        # Ticking consent moves the mode to drive (reconnect is a no-op:
        # brain/client are None, _start_client returns early).
        win.consent_box.setChecked(True)
        qt_app.processEvents()
        assert win.mode_box.currentData() == "drive"

        # Unticking consent while driving drops back to dry-run.
        win.consent_box.setChecked(False)
        qt_app.processEvents()
        assert win.mode_box.currentData() == "dry-run"
    finally:
        win.close()
        qt_app.processEvents()


def test_submit_and_kill_without_client_are_safe(qt_app, monkeypatch):
    monkeypatch.setattr(MainWindow, "_boot", lambda self: None)
    win = MainWindow(live=False, headless_brain=True)
    try:
        win.show()
        qt_app.processEvents()
        # No client yet: submit must not crash and must keep the text.
        win.input.setText("do something")
        win._submit()
        assert win.input.text() == "do something"
        # Stop with no task: no-op.
        win._stop()
        # Esc-twice path through the bridge: logs and schedules reconnect;
        # with brain=None the reconnect's _start_client returns immediately.
        win.bridge.kill_requested.emit()
        qt_app.processEvents()
        assert "Esc twice" in win.log.toPlainText()
        # Reconnect timer fires only after 300 ms of event loop time.
        qt_app.processEvents()
    finally:
        win.close()
        qt_app.processEvents()


def test_confirm_dialog_counts_down(qt_app):
    from freefall_windows.gui import ConfirmDialog

    dlg = ConfirmDialog({"summary": "click 10 10", "cmd_id": "c_1", "countdown_s": 7})
    try:
        assert dlg._remaining == 7
        assert "click 10 10" in dlg.text()
        dlg._tick()
        dlg._tick()
        assert dlg._remaining == 5
        assert "Auto-deny" in dlg.informativeText()
        # Timeout is a denial.
        dlg._remaining = 1
        dlg._tick()
        assert dlg.confirmed is False
        assert dlg._remaining == 0
    finally:
        dlg.close()


def test_client_bridge_signals_exist(qt_app, monkeypatch):
    monkeypatch.setattr(MainWindow, "_boot", lambda self: None)
    win = MainWindow(live=False, headless_brain=True)
    try:
        b = win.bridge
        # _wire_bridge connected the signals: prove it behaviourally (PySide6
        # signals expose no receivers() count) by emitting through them.
        b.disconnected.emit("test-drop")
        qt_app.processEvents()
        assert "test-drop" in win.log.toPlainText()
        # A task update reaches the list widget.
        b.task_updated.emit({"task_id": 1, "state": "active", "title": "hello", "notes": [], "origin": "user"})
        qt_app.processEvents()
        assert win.task_list.count() == 1
        assert "hello" in win.task_list.item(0).text()
        # A say event lands in the log.
        b.said.emit("spoken line")
        qt_app.processEvents()
        assert "spoken line" in win.log.toPlainText()
    finally:
        win.close()
        qt_app.processEvents()
