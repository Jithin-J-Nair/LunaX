"""Model settings: which LLM the brain plans with, and how the GUI asks it.

Mirrors the official Freefall.app *Settings → brain vendor* surface, plus
the local-LLM vendors the brain itself supports (Ollama, LM Studio, vLLM,
any OpenAI-compatible server).  The dialog edits a plain form; on save the
form becomes ``FREEFALL_*`` / key environment for the brain process the GUI
starts (the same mechanism the macOS app uses: config names env vars, keys
travel only to our child process).

All helpers here are Qt-free except :class:`SettingsDialog` so they can be
unit-tested without a display.
"""

from __future__ import annotations

import os
from typing import Any

from .store import get_secret, load_settings

# vendor id, menu label, key env (None = no key), default/suggested model
VENDORS: list[tuple[str, str, str | None, str]] = [
    ("openrouter", "OpenRouter (cloud)", "OPENROUTER_API_KEY", "google/gemini-3.1-flash-lite"),
    ("openai", "OpenAI", "OPENAI_API_KEY", "gpt-6-luna"),
    ("anthropic", "Anthropic Claude", "ANTHROPIC_API_KEY", "claude-haiku-5-5"),
    ("gemini", "Google Gemini", "GEMINI_API_KEY", "gemini-3.1-flash-lite"),
    ("deepseek", "DeepSeek", "DEEPSEEK_API_KEY", "deepseek-flash"),
    ("ollama", "Ollama (local)", None, ""),
    ("lmstudio", "LM Studio (local)", None, ""),
    ("vllm", "vLLM (local)", None, ""),
    ("openai-compatible", "OpenAI-compatible server", "OPENAI_COMPATIBLE_API_KEY", ""),
    ("fake", "Demo (offline, no key)", None, "demo"),
]

# Decision-model suggestions (the brain's official default is the first
# keyed one; "local" is the offline heuristic that needs no key).
DECIDER_CHOICES = ["local", "openai:gpt-6-luna"]

DEFAULT_VENDOR = "openrouter"
DEFAULT_MODEL = "google/gemini-3.1-flash-lite"
DEFAULT_DECIDER = "local"

LOCAL_PLACEHOLDERS = {
    "ollama": "model id, e.g. qwen2.5vl:7b (vision recommended)",
    "lmstudio": "model id as LM Studio lists it",
    "vllm": "model id as the vLLM server serves it",
    "openai-compatible": "model id your server expects",
}


def key_env_for(vendor: str) -> str | None:
    for vid, _label, env, _model in VENDORS:
        if vid == vendor:
            return env
    return None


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
    return f"{vendor}:{model}"


def build_env(
    vendor: str,
    model: str,
    *,
    decider: str | None = None,
    base_url: str = "",
    allow_cleartext: bool = False,
    keys: dict[str, str] | None = None,
) -> dict[str, str]:
    """The FREEFALL_*/key environment for a brain started with this form."""
    env: dict[str, str] = {"FREEFALL_PROVIDER": provider_spec(vendor, model)}
    if decider:
        env["FREEFALL_DECIDER"] = decider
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
    }


def current_form() -> dict[str, Any]:
    """Saved settings win; else the environment; else the defaults."""
    saved = load_settings()
    if saved:
        base = form_from_env()
        for key in ("vendor", "model", "decider", "base_url", "allow_cleartext"):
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
    if openai_secret and str(form.get("decider", "")).startswith("openai:"):
        keys["OPENAI_API_KEY"] = openai_secret
    return build_env(
        str(form.get("vendor", DEFAULT_VENDOR)),
        str(form.get("model", DEFAULT_MODEL)),
        decider=str(form.get("decider", "") or "") or None,
        base_url=str(form.get("base_url", "") or ""),
        allow_cleartext=bool(form.get("allow_cleartext")),
        keys=keys,
    )


# ------------------------------------------------------------------ UI -----

try:  # Qt is optional for the helpers above (tests import them headless)
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import (
        QCheckBox,
        QComboBox,
        QDialog,
        QDialogButtonBox,
        QFormLayout,
        QLabel,
        QLineEdit,
        QVBoxLayout,
    )
except ImportError:  # pragma: no cover — widgets simply unavailable
    SettingsDialog = None  # type: ignore[assignment,misc]
else:

    class SettingsDialog(QDialog):
        """Settings → Models: planner provider/model, decision model, key,
        base URL.  ``values()`` distinguishes untouched secrets (None → keep
        what is stored) from cleared ones ("" → delete)."""

        def __init__(self, form: dict[str, Any] | None = None, parent=None):
            super().__init__(parent)
            self.setWindowTitle("Freefall — model settings")
            self.setMinimumWidth(460)
            form = dict(form or {})
            # NB: flags are *_edited — an attribute named like the slot method
            # would shadow it (connect would see a bool, not a callable).
            self._vendor_key_edited = False
            self._openai_key_edited = False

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

            self.model_edit = QLineEdit(str(form.get("model", DEFAULT_MODEL)))
            self.model_edit.setPlaceholderText("model id (vendor:model also accepted)")
            layout.addRow("Model:", self.model_edit)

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

            hint = QLabel(
                "Save restarts the brain with this model. Keys are kept in Windows "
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

        def _vendor_changed(self, _index: int = 0) -> None:
            if getattr(self, "_key_row_label", None) is not None:
                self._key_row_label.setText(self.key_label_text())
            vid = self.vendor_box.currentData()
            self.model_edit.setPlaceholderText(
                LOCAL_PLACEHOLDERS.get(vid) or "model id (vendor:model also accepted)"
            )
            key_env = key_env_for(vid)
            has = bool(stored_key(key_env))
            if not self._vendor_key_edited:
                if has:
                    self.key_edit.setPlaceholderText("•••• stored — type to replace")
                else:
                    self.key_edit.setPlaceholderText(
                        "not set" + ("" if key_env else " (local vendor: no key needed)")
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

        def values(self) -> dict[str, Any]:
            return {
                "vendor": self.vendor_box.currentData(),
                "model": self.model_edit.text().strip(),
                "decider": self.decider_box.currentText().strip(),
                "base_url": self.base_edit.text().strip(),
                "allow_cleartext": self.cleartext_box.isChecked(),
                # None = untouched → keep whatever is stored; "" = user cleared.
                "vendor_key": self.key_edit.text() if self._vendor_key_edited else None,
                "openai_key": self.openai_key_edit.text() if self._openai_key_edited else None,
            }
