"""Model & voice settings: which LLM the brain plans with, and how push-to-talk
transcribes.

Mirrors the official Freefall.app *Settings → brain vendor* surface (plus the
*Voice* STT choice), the local-LLM vendors the brain itself supports (Ollama,
LM Studio, vLLM, any OpenAI-compatible server) and — new here — **live model
discovery**: fetching each local server's ``/models`` list so any model you
have pulled can be picked, not just a typed guess.

The dialog edits a plain form; on save the form becomes ``FREEFALL_*`` / key
environment for the brain process the GUI starts (the same mechanism the
macOS app uses: config names env vars, keys travel only to our child process).

Qt-free helpers live at the top so they can be unit-tested without a display.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

from .store import get_secret, load_settings

# vendor id, menu label, key env (None = no key), default/suggested model
VENDORS: list[tuple[str, str, str | None, str]] = [
    ("openrouter", "OpenRouter (cloud)", "OPENROUTER_API_KEY", "google/gemini-3.1-flash-lite"),
    ("openai", "OpenAI", "OPENAI_API_KEY", "gpt-6-luna"),
    ("anthropic", "Anthropic Claude", "ANTHROPIC_API_KEY", "claude-haiku-5-5"),
    ("gemini", "Google Gemini", "GEMINI_API_KEY", "gemini-3.1-flash-lite"),
    ("deepseek", "DeepSeek", "DEEPSEEK_API_KEY", "deepseek-flash"),
    ("chatgpt", "ChatGPT plan (Codex CLI, no key)", None, ""),
    ("ollama", "Ollama (local)", None, ""),
    ("lmstudio", "LM Studio (local)", None, ""),
    ("vllm", "vLLM (local)", None, ""),
    ("openai-compatible", "OpenAI-compatible server", "OPENAI_COMPATIBLE_API_KEY", ""),
    ("fake", "Demo (offline, no key)", None, "demo"),
]

# Vendors whose models live on a local HTTP server we can interrogate.
LOCAL_VENDORS = frozenset({"ollama", "lmstudio", "vllm", "openai-compatible"})

START_HINTS = {
    "ollama": "run: ollama serve   (then ollama pull <model>)",
    "lmstudio": "start the server in LM Studio and load a model",
    "vllm": "run: vllm serve <model>",
    "openai-compatible": "start your OpenAI-compatible server",
}

# Decision-model suggestions (the brain's official default is the first
# keyed one; "local" is the offline heuristic that needs no key).
DECIDER_CHOICES = ["local", "openai:gpt-6-luna"]

# Push-to-talk speech-to-text — specs `freefall serve` accepts (stt.py).
# The first is the official default (needs OPENAI_API_KEY); the local ones
# keep audio on this machine.
STT_CHOICES = [
    "openai:gpt-4o-mini-transcribe",
    "parakeet:v3",
    "whisper-local",
    "groq:whisper-large-v3-turbo",
    "off",
]

DEFAULT_VENDOR = "openrouter"
DEFAULT_MODEL = "google/gemini-3.1-flash-lite"
DEFAULT_DECIDER = "local"
DEFAULT_STT = "openai:gpt-4o-mini-transcribe"  # matches freefall's Config.stt

LOCAL_PLACEHOLDERS = {
    "ollama": "any pulled model — click ⟳ to list them",
    "lmstudio": "any loaded model — click ⟳ to list them",
    "vllm": "model id as the vLLM server serves it",
    "openai-compatible": "model id your server expects",
    "chatgpt": "leave empty (uses your signed-in Codex CLI)",
}


def key_env_for(vendor: str) -> str | None:
    for vid, _label, env, _model in VENDORS:
        if vid == vendor:
            return env
    return None


def is_local_vendor(vendor: str) -> bool:
    return vendor in LOCAL_VENDORS


def provider_spec(vendor: str, model: str) -> str:
    """Combine the form into the brain's ``vendor:model`` provider string.

    A full spec pasted into the model box (``ollama:qwen2.5vl``) is used
    as-is when it already starts with the chosen vendor."""
    model = (model or "").strip()
    if not model:
        model = dict((v[0], v[3]) for v in VENDORS).get(vendor, "") or "demo"
    head, sep, tail = model.partition(":")
    if sep and head.strip().lower() == vendor:
        return f"{vendor}:{tail.strip()}"
    if vendor == "chatgpt":
        return "chatgpt:"  # the brain finds the signed-in Codex CLI
    return f"{vendor}:{model}"


def default_base_url(vendor: str) -> str:
    from freefall.config import DEFAULT_BASE_URLS  # hard dep; cheap import

    return DEFAULT_BASE_URLS.get(vendor, "")


def fetch_models(
    vendor: str, base_url: str = "", key: str | None = None, timeout: float = 1.5
) -> tuple[list[str], str]:
    """GET ``{base}/models`` for a local (or custom) OpenAI-compatible server.

    Returns ``(models, status)`` — status is a ready-to-show line:
    ``reachable · 12 models`` / ``not running (…)`` / ``unreachable: …``.
    Discovery only; nothing is written and no key is logged.
    """
    base = (base_url or "").strip() or default_base_url(vendor)
    if not base:
        return [], f"no server URL for {vendor!r}"
    url = base.rstrip("/") + "/models"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(1 << 20)
    except urllib.error.HTTPError as exc:
        return [], f"server answered HTTP {exc.code} ({url})"
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        text = str(reason).lower()
        if isinstance(reason, ConnectionRefusedError) or "refused" in text:
            return [], f"not running ({base})"
        if "timed out" in text or "timeout" in text:
            return [], f"timed out ({url})"
        return [], f"unreachable: {reason}"
    except OSError as exc:
        text = str(exc).lower()
        if "timed out" in text or "timeout" in text:
            return [], f"timed out ({url})"
        return [], f"unreachable: {exc}"
    try:
        data = json.loads(raw)
    except ValueError:
        return [], "invalid JSON from the server"
    if not isinstance(data, dict):
        return [], "unexpected response shape"
    items = data.get("data") or data.get("models") or []
    models: list[str] = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict):
            name = str(item.get("id") or item.get("name") or "").strip()
            if name:
                models.append(name)
    models = sorted(set(models))
    if not models:
        return [], "reachable · no models loaded"
    plural = "s" if len(models) != 1 else ""
    return models, f"reachable · {len(models)} model{plural}"


def build_env(
    vendor: str,
    model: str,
    *,
    decider: str | None = None,
    base_url: str = "",
    allow_cleartext: bool = False,
    stt: str | None = None,
    stt_language: str | None = None,
    keys: dict[str, str] | None = None,
) -> dict[str, str]:
    """The FREEFALL_*/key environment for a brain started with this form."""
    env: dict[str, str] = {"FREEFALL_PROVIDER": provider_spec(vendor, model)}
    if decider:
        env["FREEFALL_DECIDER"] = decider
    if stt:
        env["FREEFALL_STT"] = stt
    if stt_language:
        env["FREEFALL_STT_LANGUAGE"] = stt_language
    base_url = (base_url or "").strip()
    if base_url:
        env[f"FREEFALL_{vendor.upper().replace('-', '_')}_BASE_URL"] = base_url.rstrip("/")
        if allow_cleartext:
            env["FREEFALL_ALLOW_CLEARTEXT_BASE_URL"] = "1"
    for name, value in (keys or {}).items():
        if name and value:
            env[name] = value
    return env


def form_from_env() -> dict[str, Any]:
    """Best-effort current form from the process environment (used when no
    settings file exists yet, so a shell-configured user sees their setup)."""
    spec = os.environ.get("FREEFALL_PROVIDER", "").strip()
    vendor, model = DEFAULT_VENDOR, DEFAULT_MODEL
    if spec:
        head, sep, tail = spec.partition(":")
        vendor = head.strip().lower() or DEFAULT_VENDOR
        model = tail.strip() or dict((v[0], v[3]) for v in VENDORS).get(vendor, "")
    decider = os.environ.get("FREEFALL_DECIDER", "").strip() or DEFAULT_DECIDER
    stt = os.environ.get("FREEFALL_STT", "").strip() or DEFAULT_STT
    stt_language = os.environ.get("FREEFALL_STT_LANGUAGE", "").strip()
    base_url = ""
    for vid, _l, _k, _m in VENDORS:
        raw = os.environ.get(f"FREEFALL_{vid.upper().replace('-', '_')}_BASE_URL")
        if raw:
            base_url = raw
            break
    return {
        "vendor": vendor,
        "model": model,
        "decider": decider,
        "base_url": base_url,
        "allow_cleartext": os.environ.get("FREEFALL_ALLOW_CLEARTEXT_BASE_URL") == "1",
        "stt": stt,
        "stt_language": stt_language,
    }


_FORM_KEYS = ("vendor", "model", "decider", "base_url", "allow_cleartext", "stt", "stt_language")


def current_form() -> dict[str, Any]:
    """Saved settings win; else the environment; else the defaults."""
    saved = load_settings()
    if saved:
        base = form_from_env()
        for key in _FORM_KEYS:
            if key in saved:
                base[key] = saved[key]
        return base
    return form_from_env()


def stored_key(env_name: str | None) -> str | None:
    """Key from the Credential Manager/session memory, else the inherited
    environment (the value itself never enters the form)."""
    if not env_name:
        return None
    return get_secret(env_name) or os.environ.get(env_name)


def brain_env(form: dict[str, Any]) -> dict[str, str]:
    """Environment overrides for BrainProcess, with stored keys attached."""
    keys: dict[str, str] = {}
    vkey = key_env_for(str(form.get("vendor", "")))
    secret = get_secret(vkey) if vkey else None
    if secret:
        keys[vkey] = secret
    openai_secret = get_secret("OPENAI_API_KEY")
    needs_openai = str(form.get("decider", "")).startswith("openai:") or str(
        form.get("stt", "")
    ).startswith("openai:")
    if openai_secret and needs_openai:
        keys["OPENAI_API_KEY"] = openai_secret
    return build_env(
        str(form.get("vendor", DEFAULT_VENDOR)),
        str(form.get("model", DEFAULT_MODEL)),
        decider=str(form.get("decider", "") or "") or None,
        base_url=str(form.get("base_url", "") or ""),
        allow_cleartext=bool(form.get("allow_cleartext")),
        stt=str(form.get("stt", "") or "") or None,
        stt_language=str(form.get("stt_language", "") or "") or None,
        keys=keys,
    )


# ------------------------------------------------------------------ UI -----

try:  # Qt is optional for the helpers above (tests import them headless)
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QDialog,
        QDialogButtonBox,
        QFormLayout,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QMessageBox,
        QPushButton,
        QVBoxLayout,
        QWidget,
    )
except ImportError:  # pragma: no cover — widgets simply unavailable
    SettingsDialog = None  # type: ignore[assignment,misc]
else:

    class SettingsDialog(QDialog):
        """Settings → Models & Voice: planner provider/model (with live model
        lists for local servers), decision model, keys, base URL, STT.

        ``values()`` distinguishes untouched secrets (None → keep what is
        stored) from cleared ones ("" → delete)."""

        def __init__(self, form: dict[str, Any] | None = None, parent=None):
            super().__init__(parent)
            self.setWindowTitle("Freefall — settings")
            self.setMinimumWidth(520)
            form = dict(form or {})
            # NB: flags are *_edited — an attribute named like the slot method
            # would shadow it (connect would see a bool, not a callable).
            self._vendor_key_edited = False
            self._openai_key_edited = False
            self._fetched: dict[str, list[str]] = {}  # vendor -> last /models

            root = QVBoxLayout(self)
            layout = QFormLayout()
            self.form_layout = layout  # labelForField lives here, not on root
            root.addLayout(layout)

            self.vendor_box = QComboBox()
            for vid, label, _env, _model in VENDORS:
                self.vendor_box.addItem(label, vid)
            idx = self.vendor_box.findData(form.get("vendor", DEFAULT_VENDOR))
            self.vendor_box.setCurrentIndex(max(idx, 0))
            self.vendor_box.currentIndexChanged.connect(self._vendor_changed)
            layout.addRow("Planner provider:", self.vendor_box)

            # Model: editable combo everywhere — local vendors fill it from
            # /models, cloud vendors keep the suggested default as free text.
            model_cell = QWidget()
            model_row = QHBoxLayout(model_cell)
            model_row.setContentsMargins(0, 0, 0, 0)
            self.model_box = QComboBox()
            self.model_box.setEditable(True)
            self.model_box.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
            self.model_box.lineEdit().setText(str(form.get("model", DEFAULT_MODEL)))
            self.model_box.lineEdit().setPlaceholderText("model id (vendor:model also accepted)")
            model_row.addWidget(self.model_box, 1)
            self.fetch_btn = QPushButton("⟳ Fetch models")
            self.fetch_btn.setToolTip("Ask the local server which models it has (GET /models)")
            self.fetch_btn.clicked.connect(self._fetch_clicked)
            model_row.addWidget(self.fetch_btn)
            layout.addRow("Model:", model_cell)
            self.fetch_status = QLabel("")
            self.fetch_status.setWordWrap(True)
            self.fetch_status.setStyleSheet("color:gray;")
            layout.addRow("", self.fetch_status)

            self.decider_box = QComboBox()
            self.decider_box.setEditable(True)
            for choice in DECIDER_CHOICES:
                self.decider_box.addItem(choice)
            self.decider_box.setCurrentText(str(form.get("decider", DEFAULT_DECIDER)))
            self.decider_box.currentTextChanged.connect(self._decider_changed)
            layout.addRow("Decision model:", self.decider_box)
            tip = QLabel("local = offline heuristic, no key. The brain's default is openai:gpt-6-luna.")
            tip.setWordWrap(True)
            tip.setStyleSheet("color:gray;")
            layout.addRow("", tip)

            self.key_edit = QLineEdit()
            self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
            layout.addRow(self.key_label_text(), self.key_edit)
            self._key_row_label = layout.labelForField(self.key_edit)
            self.key_edit.textChanged.connect(self._key_touched)

            self.openai_key_edit = QLineEdit()
            self.openai_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
            layout.addRow("OpenAI key (decision model):", self.openai_key_edit)
            self.openai_key_edit.textChanged.connect(self._openai_key_touched)

            self.base_edit = QLineEdit(str(form.get("base_url", "") or ""))
            self.base_edit.setPlaceholderText("optional — e.g. http://127.0.0.1:11434/v1")
            layout.addRow("Base URL:", self.base_edit)

            self.cleartext_box = QCheckBox("Allow plain-http to a non-local host (sends keys unencrypted)")
            self.cleartext_box.setChecked(bool(form.get("allow_cleartext", False)))
            layout.addRow("", self.cleartext_box)

            # ---- Voice: push-to-talk speech-to-text --------------------
            sep = QLabel("Push to talk — speech-to-text")
            sep.setStyleSheet("font-weight:600; margin-top:8px;")
            layout.addRow(sep)
            self.stt_box = QComboBox()
            self.stt_box.setEditable(True)
            for choice in STT_CHOICES:
                self.stt_box.addItem(choice)
            self.stt_box.setCurrentText(str(form.get("stt", DEFAULT_STT)))
            layout.addRow("Speech model:", self.stt_box)
            self.stt_hint = QLabel(
                "parakeet:v3 / whisper-local keep audio on this computer; the default needs OPENAI_API_KEY."
            )
            self.stt_hint.setWordWrap(True)
            self.stt_hint.setStyleSheet("color:gray;")
            layout.addRow("", self.stt_hint)
            self.language_edit = QLineEdit(str(form.get("stt_language", "") or ""))
            self.language_edit.setPlaceholderText("auto (e.g. en, es, ja)")
            layout.addRow("Language:", self.language_edit)

            hint = QLabel(
                "Save restarts the brain with these settings. Keys are kept in Windows "
                "Credential Manager and handed only to the brain we start."
            )
            hint.setWordWrap(True)
            hint.setStyleSheet("color:gray;")
            root.addWidget(hint)

            buttons = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
            )
            buttons.button(QDialogButtonBox.StandardButton.Save).setText("Save && restart")
            buttons.accepted.connect(self.accept)
            buttons.rejected.connect(self.reject)
            root.addWidget(buttons)

            self._vendor_changed()

        # ------------------------------------------------------------ glue --

        def key_label_text(self) -> str:
            env = key_env_for(self.vendor_box.currentData()) or "API key"
            return f"API key ({env}):"

        def current_vendor(self) -> str:
            return str(self.vendor_box.currentData())

        def model_text(self) -> str:
            return (self.model_box.currentText() or "").strip()

        def _vendor_changed(self, _index: int = 0) -> None:
            vendor = self.current_vendor()
            if getattr(self, "_key_row_label", None) is not None:
                self._key_row_label.setText(self.key_label_text())
            local = is_local_vendor(vendor)
            self.fetch_btn.setVisible(local)
            if local:
                self.fetch_status.setText(self.fetch_status.text() or "")
            else:
                self.fetch_status.setText("")
            self.model_box.lineEdit().setPlaceholderText(
                LOCAL_PLACEHOLDERS.get(vendor) or "model id (vendor:model also accepted)"
            )
            # Cloud vendors show their suggested default when the box is empty.
            if vendor not in LOCAL_VENDORS and not self.model_box.lineEdit().text():
                default = dict((v[0], v[3]) for v in VENDORS).get(vendor, "")
                if default:
                    self.model_box.lineEdit().setText(default)
            key_env = key_env_for(vendor)
            has = bool(stored_key(key_env))
            if not self._vendor_key_edited:
                if has:
                    self.key_edit.setPlaceholderText("•••• stored — type to replace")
                else:
                    self.key_edit.setPlaceholderText(
                        "not set" + ("" if key_env else " (no key needed)")
                    )
            needs_openai = self.decider_box.currentText().startswith("openai:")
            self.openai_key_edit.setVisible(needs_openai)
            self._refresh_openai_placeholder()

        def _decider_changed(self, _text: str) -> None:
            needs_openai = self.decider_box.currentText().startswith("openai:")
            self.openai_key_edit.setVisible(needs_openai)
            self._refresh_openai_placeholder()

        def _refresh_openai_placeholder(self) -> None:
            if not self._openai_key_edited:
                has = bool(stored_key("OPENAI_API_KEY"))
                self.openai_key_edit.setPlaceholderText(
                    "•••• stored — type to replace" if has else "not set"
                )

        def _key_touched(self, text: str) -> None:
            if text:
                self._vendor_key_edited = True

        def _openai_key_touched(self, text: str) -> None:
            if text:
                self._openai_key_edited = True

        # ------------------------------------------------- model discovery --

        def _fetch_clicked(self) -> None:
            vendor = self.current_vendor()
            base = self.base_edit.text().strip() if vendor in LOCAL_VENDORS else ""
            key = stored_key(key_env_for(vendor))
            prev = self.model_box.lineEdit().text().strip()
            self.fetch_btn.setEnabled(False)
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                models, status = fetch_models(vendor, base, key)
            finally:
                QApplication.restoreOverrideCursor()
                self.fetch_btn.setEnabled(True)
            self._fetched[vendor] = models
            if status.startswith("not running") and START_HINTS.get(vendor):
                status = f"{status} — {START_HINTS[vendor]}"
            self.fetch_status.setText(status)
            if not models:
                return
            self.model_box.clear()
            self.model_box.addItems(models)
            if prev and any(m.lower() == prev.lower() for m in models):
                # Keep the user's case when their entry exists.
                self.model_box.lineEdit().setText(prev)
            elif prev:
                self.model_box.lineEdit().setText(prev)
            else:
                self.model_box.setCurrentIndex(0)

        # ----------------------------------------------------------- accept --

        def accept(self) -> None:  # noqa: N802
            vendor = self.current_vendor()
            text = self.model_text()
            cached = self._fetched.get(vendor) or []
            if vendor in LOCAL_VENDORS and cached and text and text not in cached:
                answer = QMessageBox.question(
                    self,
                    "Model not on the server",
                    f"{text!r} is not in {vendor}'s model list.\n\n"
                    f"Save it anyway? ({START_HINTS.get(vendor, '')})",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
            super().accept()

        def values(self) -> dict[str, Any]:
            return {
                "vendor": self.current_vendor(),
                "model": self.model_text(),
                "decider": self.decider_box.currentText().strip(),
                "base_url": self.base_edit.text().strip(),
                "allow_cleartext": self.cleartext_box.isChecked(),
                "stt": self.stt_box.currentText().strip(),
                "stt_language": self.language_edit.text().strip(),
                # None = untouched → keep whatever is stored; "" = user cleared.
                "vendor_key": self.key_edit.text() if self._vendor_key_edited else None,
                "openai_key": self.openai_key_edit.text() if self._openai_key_edited else None,
            }
