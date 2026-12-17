"""PySide6 main window: the Freefall app for Windows.

The GUI owns the brain process, the protocol client, the frame pump and the
input hooks; every callback from the client thread crosses into Qt through
signals (thread-safe to emit).
"""

from __future__ import annotations

import logging
import os
from typing import Any

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .brain import BrainProcess
from .capture import FramePump, display_infos, primary_display
from .client import ClientConfig, ProtocolClient, SessionInfo
from .diagnostics import build_diagnostics
from .executor import LocalExecutor
from .hooks import InputHooks
from .voice import PushToTalk
from .mcp_setup import (
    HttpMcp,
    chatgpt_config,
    claude_config,
    claude_config_path,
    gemini_config,
    gemini_settings_path,
    merge_mcp_server,
)
from .settings import (
    SettingsDialog,
    brain_env,
    current_form,
    key_env_for,
    provider_spec,
)
from .store import load_settings, save_settings, set_secret

log = logging.getLogger("freefall_windows.gui")

MODES = [("dry-run", "Dry-run (plan only)"), ("background", "Background (one app, no focus steal)"),
         ("drive", "Drive (real pointer + keyboard)"), ("guide", "Guide (explain, never act)")]


class ClientBridge(QObject):
    """Marshals protocol-client callbacks (loop thread) into Qt signals."""

    connected = Signal(object)
    disconnected = Signal(str)
    task_updated = Signal(object)
    label = Signal(str, str)
    said = Signal(str)
    error = Signal(str, str)
    confirm_requested = Signal(object)
    safety = Signal(object)
    frame = Signal(object, int)  # jpeg bytes, seq
    kill_requested = Signal()  # Esc twice, from the hook thread (defect j)


class ConfirmDialog(QMessageBox):
    """confirm.request: summary + countdown, approve/deny."""

    def __init__(self, req: dict[str, Any], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Freefall — confirmation")
        self.setIcon(QMessageBox.Icon.Warning)
        self.setText(str(req.get("summary", "Allow this action?")))
        self.setInformativeText(
            f"The agent wants to act ({req.get('cmd_id', '?')}). "
            "Deny stops this step; approve lets it run."
        )
        self.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        self.setDefaultButton(QMessageBox.StandardButton.No)
        self.confirmed = False
        self.buttonClicked.connect(self._clicked)
        self._remaining = int(float(req.get("countdown_s", 60)))
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(1000)

    def _clicked(self, _btn) -> None:
        self.confirmed = self.clickedButton() is not self.button(QMessageBox.StandardButton.No)
        self._timer.stop()

    def _tick(self) -> None:
        self._remaining -= 1
        if self._remaining <= 0:
            self._timer.stop()
            self.confirmed = False  # timeout is a denial
            self.reject()
            return
        self.setInformativeText(
            f"Auto-deny in {self._remaining}s. Approve lets the agent run this step."
        )


class MainWindow(QMainWindow):
    def __init__(self, *, live: bool = True, headless_brain: bool = False):
        super().__init__()
        self.setWindowTitle("Freefall for Windows")
        self.resize(1080, 720)

        self.bridge = ClientBridge()
        self.brain: BrainProcess | None = None
        self.client: ProtocolClient | None = None
        self.pump: FramePump | None = None
        self.hooks: InputHooks | None = None
        self.http_mcp = HttpMcp()
        self.live = live
        self.headless_brain = headless_brain
        self.tasks: dict[int | str, dict[str, Any]] = {}
        self.current_task: int | str | None = None
        self._confirm_pending: ConfirmDialog | None = None
        self._last_frame: bytes | None = None
        # Model settings (Settings → Models).  With no saved file we start
        # exactly as before — inherit the shell environment — so an explicit
        # env-configured launch keeps working untouched.
        self._form = current_form()
        self.brain_env: dict[str, str] = brain_env(self._form) if load_settings() else {}
        self.ptt: PushToTalk | None = None  # push-to-talk (voice) recorder

        self._build_ui()
        self._wire_bridge()
        QTimer.singleShot(0, self._boot)

    # ------------------------------------------------------------- UI ------

    def _build_ui(self) -> None:
        central = QWidget()
        root = QHBoxLayout(central)

        # Left: tasks + input
        left = QVBoxLayout()
        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Mode:"))
        self.mode_box = QComboBox()
        for value, label in MODES:
            self.mode_box.addItem(label, value)
        self.mode_box.currentIndexChanged.connect(self._mode_changed)
        mode_row.addWidget(self.mode_box, 1)
        self.consent_box = QCheckBox("Drive consent")
        self.consent_box.setToolTip("Allow the agent to move your real pointer and keyboard in Drive mode.")
        self.consent_box.stateChanged.connect(self._consent_changed)
        mode_row.addWidget(self.consent_box)
        left.addLayout(mode_row)

        self.status_label = QLabel("Starting brain…")
        self.status_label.setWordWrap(True)
        left.addWidget(self.status_label)

        input_row = QHBoxLayout()
        self.input = QLineEdit()
        self.input.setPlaceholderText("Tell Freefall what to do on this screen…")
        self.input.returnPressed.connect(self._submit)
        input_row.addWidget(self.input, 1)
        self.mic_btn = QPushButton("🎤")
        self.mic_btn.setCheckable(True)
        self.mic_btn.setFixedWidth(42)
        self.mic_btn.setToolTip(
            "Push to talk — hold to speak, release to send it to speech-to-text "
            "(Settings → Voice)."
        )
        self.mic_btn.pressed.connect(self._mic_down)
        self.mic_btn.released.connect(self._mic_up)
        input_row.addWidget(self.mic_btn)
        self.run_btn = QPushButton("Run")
        self.run_btn.clicked.connect(self._submit)
        input_row.addWidget(self.run_btn)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.clicked.connect(self._stop)
        self.stop_btn.setEnabled(False)
        input_row.addWidget(self.stop_btn)
        left.addLayout(input_row)

        left.addWidget(QLabel("Tasks"))
        self.task_list = QListWidget()
        self.task_list.itemDoubleClicked.connect(self._reactivate)
        left.addWidget(self.task_list, 1)

        # Right: preview + log
        right = QVBoxLayout()
        self.preview = QLabel("screen preview")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumHeight(240)
        self.preview.setStyleSheet("background:#111; color:#666; border:1px solid #333;")
        right.addWidget(self.preview, 2)
        right.addWidget(QLabel("Activity"))
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(500)
        right.addWidget(self.log, 1)

        split = QSplitter(Qt.Orientation.Horizontal)
        lw = QWidget(); lw.setLayout(left)
        rw = QWidget(); rw.setLayout(right)
        split.addWidget(lw); split.addWidget(rw)
        split.setStretchFactor(0, 1); split.setStretchFactor(1, 1)
        root.addWidget(split)
        self.setCentralWidget(central)

        # Menu: settings (model + voice — the official app's Settings panes)
        smnu = self.menuBar().addMenu("&Settings")
        models_act = QAction("Settings — Models && Voice…", self)
        models_act.triggered.connect(self._open_settings)
        smnu.addAction(models_act)

        # Menu: MCP setup
        mnu = self.menuBar().addMenu("&MCP")
        for name, handler in (
            ("Install Claude Desktop config", self._mcp_claude),
            ("Register with ChatGPT (copy)", self._mcp_chatgpt),
            ("Install Gemini CLI config", self._mcp_gemini),
            ("Toggle local HTTP endpoint", self._mcp_http),
        ):
            act = QAction(name, self)
            act.triggered.connect(handler)
            mnu.addAction(act)

        # Menu: Help
        hlp = self.menuBar().addMenu("&Help")
        for name, handler in (
            ("Shortcuts & takeover…", self._shortcuts),
            ("Diagnostics…", self._diagnostics),
            ("About…", self._about),
        ):
            act = QAction(name, self)
            act.triggered.connect(handler)
            hlp.addAction(act)

    def _wire_bridge(self) -> None:
        b = self.bridge
        b.connected.connect(self._on_connected)
        b.disconnected.connect(self._on_disconnected)
        b.task_updated.connect(self._on_task)
        b.label.connect(self._on_label)
        b.said.connect(self._on_say)
        b.error.connect(self._on_error)
        b.confirm_requested.connect(self._on_confirm)
        b.safety.connect(self._on_safety)
        b.frame.connect(self._on_frame)
        b.kill_requested.connect(self._on_kill)

    # ------------------------------------------------------------ boot -----

    def _boot(self) -> None:
        try:
            self.brain = BrainProcess(config_env=self.brain_env)
            self.brain.start()
        except Exception as exc:
            self.status_label.setText(f"Brain failed: {exc}")
            self._log(f"brain: {exc}")
            return

        displays = None
        try:
            display = primary_display()
            from freefall.capture.displays import list_displays

            displays = display_infos(list_displays())
        except Exception as exc:
            self._log(f"display enumeration degraded: {exc}")

        mode = self.mode_box.currentData()
        cfg = ClientConfig(
            mode=mode,
            displays=displays or [],
            drive_consent=self.consent_box.isChecked(),
            owner_token=self.brain.token,
            live=self.live,
            input_backend="sendinput" if self.live else "dry-run",
        )
        executor = LocalExecutor(mode=mode, live=self.live)
        self.client = ProtocolClient(cfg, executor=executor)
        self._wire_client(self.client)
        self.client.start()

        # Esc twice / takeover hooks (Windows low-level hooks). on_user_input
        # runs on the hook thread: it only feeds the client's pending deque.
        kill = executor.killswitch
        self.hooks = InputHooks(
            kill,
            on_user_input=self._on_user_input,
            on_kill=lambda: self.bridge.kill_requested.emit(),
        )
        if not self.hooks.start():
            self._log(f"input monitor: {self.hooks.error or 'unavailable'} — Esc-twice stop disabled")
        # `type` pacing inside freefall's Executor reads this counter (c).
        executor.user_event_count = lambda: self.hooks.user_events if self.hooks else 0

        # Frame streaming
        if displays is not None:
            try:
                self.pump = FramePump(self._frame_out)
                self.pump.start()
            except Exception as exc:
                self._log(f"capture: {exc}")

    def _wire_client(self, client: ProtocolClient) -> None:
        b = self.bridge
        client.on_connected = lambda info: b.connected.emit(info)
        client.on_disconnected = lambda why: b.disconnected.emit(why)
        client.on_task = lambda t: b.task_updated.emit(t)
        client.on_label = lambda label, detail: b.label.emit(label, detail)
        client.on_say = lambda text: b.said.emit(text)
        client.on_error = lambda code, msg: b.error.emit(code, msg)
        client.on_confirm = lambda req: b.confirm_requested.emit(req)
        client.on_safety = lambda ev: b.safety.emit(ev)
        client.on_frame_sent = lambda jpeg, seq: b.frame.emit(jpeg, seq)
        client.on_state_needed = self._client_state

    def _frame_out(self, jpeg: bytes, width: int, height: int, display: int, scale: float, frame) -> None:
        if self.client:
            self.client.submit_frame(jpeg, width, height, display, scale, frame)

    def _client_state(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        try:
            from freefall.capture.displays import cursor_position

            x, y = cursor_position()
            out["pointer"] = (x, y)
        except Exception:
            out["pointer"] = (0.0, 0.0)
        return out

    def _mark_state(self) -> None:
        if self.client:
            self.client._mark_state_dirty()

    def _on_user_input(self, kind: str, code: int | None, at: float) -> None:
        # Hook thread: append the event to the takeover queue (loop-safe),
        # then ask for a state refresh (defect c: this is also what feeds
        # the executor's user_event_count indirectly via hooks.user_events).
        if self.client is not None:
            self.client.note_user_input(kind, code, at)
        self._mark_state()

    # -------------------------------------------------------- callbacks ----

    def _on_connected(self, info: SessionInfo) -> None:
        owner = "owner-verified" if info.owner_verified else "attached"
        self.status_label.setText(
            f"Connected to {info.brain} · session {info.session} · {owner}\n"
            f"provider={info.provider} decider={info.decider}"
        )
        # The effective model stays visible even after labels overwrite the
        # status line (the question users ask most: which model is this on?).
        self.setWindowTitle(f"Freefall for Windows — {info.provider}")
        self._log(f"connected ({owner}); provider={info.provider}")

    def _on_disconnected(self, why: str) -> None:
        self.status_label.setText(f"Disconnected: {why} — retrying…")
        self._log(f"disconnected: {why}")

    def _on_task(self, t: dict[str, Any]) -> None:
        tid = t.get("task_id")
        self.tasks[tid] = t
        if t.get("state") == "active":
            self.current_task = tid
            self.stop_btn.setEnabled(True)
        elif self.current_task == tid and t.get("state") in ("done", "stopped"):
            self.current_task = None
            self.stop_btn.setEnabled(False)
        self._refresh_tasks()

    def _refresh_tasks(self) -> None:
        self.task_list.clear()
        for t in sorted(self.tasks.values(), key=lambda x: int(x.get("task_id", 0)), reverse=True):
            state = t.get("state", "?")
            icon = {"active": "▶", "queued": "…", "done": "✓", "stopped": "■"}.get(state, "•")
            item = QListWidgetItem(f"{icon} [{state}] {t.get('title', '')}")
            item.setData(Qt.ItemDataRole.UserRole, t.get("task_id"))
            self.task_list.addItem(item)

    def _on_label(self, label: str, detail: str) -> None:
        self.status_label.setText(f"{label}{(' — ' + detail) if detail else ''}")

    def _on_say(self, text: str) -> None:
        self._log(f"Freefall: {text}")

    def _on_error(self, code: str, message: str) -> None:
        self._log(f"error [{code}]: {message}")

    def _on_safety(self, ev: dict[str, Any]) -> None:
        outcome = ev.get("outcome", "")
        risk = ev.get("risk")
        self._log(f"safety: {outcome} risk={risk} {ev.get('reason') or ''}".rstrip())

    def _on_frame(self, jpeg: bytes, seq: int) -> None:
        self._last_frame = jpeg
        img = QImage.fromData(jpeg, "JPEG")
        if not img.isNull():
            pix = QPixmap.fromImage(img)
            target = self.preview.size()
            self.preview.setPixmap(pix.scaled(target, Qt.AspectRatioMode.KeepAspectRatio,
                                              Qt.TransformationMode.SmoothTransformation))

    def _on_confirm(self, req: dict[str, Any]) -> None:
        if self._confirm_pending is not None:
            # Only one at a time: deny the new one immediately (timeout semantics).
            if self.client:
                self.client.call(self.client.reply_confirm(str(req.get("confirm_id")), False))
            return
        dlg = ConfirmDialog(req, self)
        self._confirm_pending = dlg
        dlg.finished.connect(lambda _=0: self._confirm_done(req, dlg))
        dlg.show()

    def _confirm_done(self, req: dict[str, Any], dlg: ConfirmDialog) -> None:
        self._confirm_pending = None
        approved = dlg.confirmed  # Yes clicked and not timed out (defect d)
        if self.client:
            self.client.call(self.client.reply_confirm(str(req.get("confirm_id", "")), approved))
        self._log(f"confirmation {'approved' if approved else 'denied'}")

    def _on_kill(self) -> None:
        # Esc twice — arrives via bridge.kill_requested on the Qt thread
        # (the hook itself must never touch Qt, defect j). The kill switch is
        # one-shot, so reconnect with a fresh session and a fresh switch.
        if self.client:
            self.client.kill("Esc pressed twice")
        self._log("Esc twice — stopped; reconnecting")
        self._reconnect()

    # ---------------------------------------------------------- actions ----

    def _submit(self) -> None:
        text = self.input.text().strip()
        if not text or not self.client:
            return
        self.client.call(self.client.submit(text))
        self.input.clear()
        self._log(f"you: {text}")

    def _stop(self) -> None:
        if self.client and self.current_task is not None:
            self.client.call(self.client.stop_task(self.current_task))

    def _reactivate(self, item: QListWidgetItem) -> None:
        tid = item.data(Qt.ItemDataRole.UserRole)
        if self.client and tid is not None:
            self.client.call(self.client.activate_task(int(tid)))

    def _mode_changed(self, _index: int) -> None:
        mode = self.mode_box.currentData()
        if mode == "drive" and not self.consent_box.isChecked():
            self._log("Drive needs consent — tick the consent box first")
            self.mode_box.blockSignals(True)
            self.mode_box.setCurrentIndex(0)
            self.mode_box.blockSignals(False)
            return
        # Mode changes reconnect with a fresh session.create (protocol has no
        # mode-set event; the macOS app reconnects the same way).
        self._reconnect(mode=mode)

    def _consent_changed(self, state: int) -> None:
        if state and self.mode_box.currentData() != "drive":
            self.mode_box.setCurrentIndex(2)  # drive (reconnects via _mode_changed)
        elif not state and self.mode_box.currentData() == "drive":
            # Consent revoked mid-drive: go back to dry-run with it.
            self.mode_box.blockSignals(True)
            self.mode_box.setCurrentIndex(0)
            self.mode_box.blockSignals(False)
            self._reconnect(mode="dry-run")
        if self.client:
            # Drive consent also travels in client.state for mid-session
            # changes (defect h) — the brain recomputes only what it receives.
            self.client.cfg.drive_consent = bool(state)
            self._mark_state()

    def _reconnect(self, *, mode: str | None = None) -> None:
        self._mic_abort()  # the utterance belongs to the ending session
        if self.client:
            self.client.stop()  # stop() closes the socket and ends the loop
            self.client = None
        self.tasks.clear()
        self.current_task = None
        self._refresh_tasks()
        QTimer.singleShot(300, lambda: self._start_client(mode=mode))

    def _start_client(self, mode: str | None = None) -> None:
        if self.brain is None:
            return
        mode = mode or self.mode_box.currentData()
        displays = None
        try:
            from freefall.capture.displays import list_displays

            displays = display_infos(list_displays())
        except Exception:
            pass
        cfg = ClientConfig(
            mode=mode,
            displays=displays or [],
            drive_consent=self.consent_box.isChecked() or mode == "drive",
            owner_token=self.brain.token,
            live=self.live,
            input_backend="sendinput" if self.live else "dry-run",
        )
        executor = LocalExecutor(mode=mode, live=self.live)
        self.client = ProtocolClient(cfg, executor=executor)
        self._wire_client(self.client)
        self.client.start()
        # The hooks keep running across a reconnect: rebind them to the new
        # session's kill switch and re-wire the type-pacing counter (defects
        # e/k — the old executor and switch are gone).
        if self.hooks is not None:
            self.hooks.rebind(executor.killswitch)
        executor.user_event_count = lambda: self.hooks.user_events if self.hooks else 0

    # ------------------------------------------------- model settings ------

    def _open_settings(self) -> None:
        dlg = SettingsDialog(self._form, self)
        if not dlg.exec():
            return
        vals = dlg.values()
        # Secrets first: untouched (None) keeps the stored key, "" deletes it.
        vendor_key_env = key_env_for(str(vals["vendor"]))
        if vals["vendor_key"] is not None:
            self._apply_secret(vendor_key_env, vals["vendor_key"])
        if vals["openai_key"] is not None:
            self._apply_secret("OPENAI_API_KEY", vals["openai_key"])
        form = {
            k: vals[k]
            for k in ("vendor", "model", "decider", "base_url", "allow_cleartext",
                      "stt", "stt_language")
        }
        self._form = form
        save_settings(form)
        self.brain_env = brain_env(form)
        self._log(
            f"settings saved: provider={provider_spec(str(form['vendor']), str(form['model']))} "
            f"decider={form['decider'] or '-'} stt={form['stt'] or '-'}; restarting brain…"
        )
        self._restart_brain()

    @staticmethod
    def _apply_secret(env_name: str | None, value: str) -> None:
        if not env_name:
            return
        if value == "":
            set_secret(env_name, None)
            os.environ.pop(env_name, None)  # a cleared key must not leak back in
        else:
            set_secret(env_name, value)

    def _restart_brain(self) -> None:
        """Provider/model live in the brain's config, so applying means a
        fresh brain process (same port), then a fresh session."""
        self._mic_abort()
        if self.client:
            self.client.stop()
            self.client = None
        if self.brain:
            self.brain.stop()
        self.tasks.clear()
        self.current_task = None
        self._refresh_tasks()
        self.status_label.setText("Restarting brain with the new model…")
        try:
            self.brain = BrainProcess(config_env=self.brain_env)
            self.brain.start()
        except Exception as exc:
            self.status_label.setText(f"Brain failed: {exc}")
            self._log(f"brain: {exc}")
            return
        QTimer.singleShot(300, self._start_client)

    # ------------------------------------------------------------- MCP -----

    def _mcp_claude(self) -> None:
        path = claude_config_path()
        try:
            merge_mcp_server(path, claude_config()["mcpServers"]["freefall"])
            QMessageBox.information(self, "MCP", f"Claude Desktop config written:\n{path}\n\nRestart Claude Desktop.")
        except Exception as exc:
            QMessageBox.warning(self, "MCP", f"Could not write config: {exc}")

    def _mcp_chatgpt(self) -> None:
        import json

        from PySide6.QtWidgets import QInputDialog

        cfg = chatgpt_config()
        text, ok = QInputDialog.getMultiLineText(
            self, "ChatGPT MCP", "Paste into ChatGPT → Settings → MCP servers → Add server:",
            json.dumps(cfg, indent=2),
        )
        if ok and text:
            QApplication.clipboard().setText(text)
            self._log("ChatGPT config copied to clipboard")

    def _mcp_gemini(self) -> None:
        path = gemini_settings_path()
        try:
            block = gemini_config()["mcpServers"]["freefall"]
            merge_mcp_server(path, block)
            QMessageBox.information(self, "MCP", f"Gemini CLI config written:\n{path}\n\nRun `gemini mcp list` to verify.")
        except Exception as exc:
            QMessageBox.warning(self, "MCP", f"Could not write config: {exc}")

    def _mcp_http(self) -> None:
        if self.http_mcp.running:
            self.http_mcp.stop()
            self._log("HTTP MCP stopped")
            return
        try:
            self.http_mcp.start(brain_port=self.brain.port if self.brain else 8765)
            self._log(f"HTTP MCP at {self.http_mcp.url} (Bearer token in env of that process)")
            QMessageBox.information(
                self, "MCP HTTP",
                f"Endpoint: {self.http_mcp.url}\nToken: {self.http_mcp.token}\n\n"
                f"Use in Gemini settings.json:\n"
                f"{gemini_config(self.http_mcp.url, self.http_mcp.token)}",
            )
        except Exception as exc:
            QMessageBox.warning(self, "MCP", f"Could not start HTTP MCP: {exc}")

    # ------------------------------------------------------------- voice ---

    def _mic_down(self) -> None:
        """Hold 🎤: open the mic; chunks stream to the brain as audio_in."""
        if self.client is None:
            self.mic_btn.setChecked(False)
            self._log("voice: connect first (no session)")
            return
        client = self.client
        ptt = PushToTalk(
            send_chunk=client.send_audio,
            send_end=lambda: client.call(client.audio_end()),
            on_error=lambda msg: self.bridge.error.emit("mic", msg),
        )
        err = ptt.start()
        if err:
            self.mic_btn.blockSignals(True)
            self.mic_btn.setChecked(False)
            self.mic_btn.blockSignals(False)
            self._log(f"voice: {err}")
            if "privacy" in err.lower() or "denied" in err.lower():
                self._log("hint: Windows Settings → Privacy → Microphone")
            return
        self.ptt = ptt
        self._log("🎙 listening — release to send")

    def _mic_up(self) -> None:
        ptt = self.ptt
        self.ptt = None
        if ptt is None or not ptt.recording:
            return
        secs = ptt.stop()
        if secs <= 0.05:
            self._log("voice: nothing recorded (held too short)")
            return
        self._log(f"🎙 {secs:.1f}s sent — transcribing…")

    def _mic_abort(self) -> None:
        """Session going away: close the mic without sending input.audio.end."""
        ptt, self.ptt = self.ptt, None
        if ptt is not None:
            ptt.stop(send_end=False)
        if getattr(self, "mic_btn", None) is not None and self.mic_btn.isChecked():
            self.mic_btn.blockSignals(True)
            self.mic_btn.setChecked(False)
            self.mic_btn.blockSignals(False)

    # -------------------------------------------------------------- help ---

    def _shortcuts(self) -> None:
        QMessageBox.information(
            self,
            "Freefall — shortcuts & takeover",
            "Your hands always win over the agent:\n\n"
            "• Type a request and press Enter or Run\n"
            "• 🎤 Hold to talk — release to send it to speech-to-text\n"
            "• Esc — interrupt the current batch (the agent pauses)\n"
            "• Esc twice — stop everything and reconnect\n"
            "• Moving the mouse fast also interrupts a busy batch\n"
            "• Drive mode needs the consent checkbox; the confirmation\n"
            "  dialog auto-denies after 60 seconds\n"
            "• Dry-run plans and shows; Background works one app;\n"
            "  Drive acts for real; Guide only explains",
        )

    def _diagnostics(self) -> None:
        from PySide6.QtWidgets import QDialogButtonBox, QPlainTextEdit

        try:
            from importlib import metadata

            version = metadata.version("freefall-windows")
        except Exception:
            version = "0.1.0"
        report = build_diagnostics(
            form=self._form,
            version=version,
            brain_port=self.brain.port if self.brain else 8765,
            brain_open=bool(self.brain and BrainProcess.port_open(self.brain.port)),
            connected=self.client is not None,
            provider=self.status_label.text().split("provider=")[-1].split("\n")[-1].split(" decider=")[0]
            if "provider=" in self.status_label.text()
            else None,
        )
        dlg = QDialog(self)
        dlg.setWindowTitle("Freefall — diagnostics")
        dlg.setMinimumSize(560, 420)
        v = QVBoxLayout(dlg)
        text = QPlainTextEdit(report)
        text.setReadOnly(True)
        v.addWidget(text, 1)
        buttons = QDialogButtonBox()
        copy_btn = buttons.addButton("Copy report", QDialogButtonBox.ButtonRole.ActionRole)
        close_btn = buttons.addButton(QDialogButtonBox.StandardButton.Close)
        copy_btn.clicked.connect(lambda: QApplication.clipboard().setText(report))
        close_btn.clicked.connect(dlg.accept)
        v.addWidget(buttons)
        dlg.exec()

    def _about(self) -> None:
        try:
            from importlib import metadata

            version = metadata.version("freefall-windows")
        except Exception:
            version = "0.1.0"
        QMessageBox.about(
            self,
            "About Freefall for Windows",
            f"<b>Freefall for Windows</b> {version}<br><br>"
            "The Windows desktop client for the Freefall AI computer-use brain: "
            "it starts the brain locally, streams your screen, runs its plans with "
            "a real Windows input backend, and connects MCP to Claude/ChatGPT/Gemini."
            "<br><br>Upstream project: "
            "<a href='https://github.com/walidboulanouar/freefall'>"
            "github.com/walidboulanouar/freefall</a><br>"
            "Protocol: freefall-protocol.v1 · MIT licensed",
        )

    # ----------------------------------------------------------- misc ------

    def _log(self, line: str) -> None:
        self.log.appendPlainText(line)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._mic_abort()
        if self.pump:
            self.pump.stop()
        if self.hooks:
            self.hooks.stop()
        if self.client:
            try:
                self.client.stop()
            except Exception:
                pass
        if self.http_mcp.running:
            self.http_mcp.stop()
        if self.brain:
            self.brain.stop()
        super().closeEvent(event)
