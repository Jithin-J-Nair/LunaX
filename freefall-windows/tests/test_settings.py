"""Model settings: env composition, persistence, secrets, dialog.

The store is redirected to tmp_path (autouse) so no test touches a real
home directory; secrets use the non-Windows in-memory fallback here, which
is the same code path Windows exercises when Credential Manager fails.
"""

from __future__ import annotations

import json
import os

import pytest

from freefall_windows import store
from freefall_windows.settings import (
    DEFAULT_DECIDER,
    VENDORS,
    SettingsDialog,
    brain_env,
    build_env,
    current_form,
    form_from_env,
    key_env_for,
    provider_spec,
)

ENV_KEYS = [
    "FREEFALL_PROVIDER",
    "FREEFALL_DECIDER",
    "FREEFALL_OLLAMA_BASE_URL",
    "FREEFALL_ALLOW_CLEARTEXT_BASE_URL",
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
]


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEFALL_WINDOWS_SETTINGS_DIR", str(tmp_path))
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    store._MEMORY.clear()
    yield


# ------------------------------------------------------- env composition ---

def test_build_env_cloud_with_key_and_decider():
    env = build_env(
        "openrouter", "google/gemini-3.1-flash-lite",
        decider="local", keys={"OPENROUTER_API_KEY": "sk-or-x"},
    )
    assert env["FREEFALL_PROVIDER"] == "openrouter:google/gemini-3.1-flash-lite"
    assert env["FREEFALL_DECIDER"] == "local"
    assert env["OPENROUTER_API_KEY"] == "sk-or-x"


def test_build_env_local_ollama_base_url():
    env = build_env("ollama", "qwen2.5vl:7b", base_url="http://127.0.0.1:11434/v1/")
    assert env["FREEFALL_PROVIDER"] == "ollama:qwen2.5vl:7b"
    assert env["FREEFALL_OLLAMA_BASE_URL"] == "http://127.0.0.1:11434/v1"
    # Loopback http never needs the cleartext override, and none is set
    # unless the box was ticked.
    assert "FREEFALL_ALLOW_CLEARTEXT_BASE_URL" not in env


def test_build_env_cleartext_flag_only_with_base_url():
    assert "FREEFALL_ALLOW_CLEARTEXT_BASE_URL" not in build_env(
        "openai", "gpt-x", allow_cleartext=True
    )
    env = build_env("openai-compatible", "m", base_url="http://10.0.0.5:8000/v1",
                    allow_cleartext=True)
    assert env["FREEFALL_ALLOW_CLEARTEXT_BASE_URL"] == "1"


def test_build_env_demo():
    assert build_env("fake", "")["FREEFALL_PROVIDER"] == "fake:demo"


def test_provider_spec_accepts_pasted_full_spec():
    assert provider_spec("ollama", "ollama:llava") == "ollama:llava"
    assert provider_spec("ollama", "llava") == "ollama:llava"
    # Model ids may contain slashes (openrouter) — only a matching vendor
    # prefix is treated as a full spec.
    assert provider_spec("openrouter", "google/gemini-3.1-flash-lite") == (
        "openrouter:google/gemini-3.1-flash-lite"
    )


def test_key_env_for_covers_every_vendor():
    for vid, _label, env, _model in VENDORS:
        assert key_env_for(vid) == env
    assert key_env_for("nope") is None


# ---------------------------------------------------------- persistence ----

def test_settings_roundtrip(tmp_path):
    data = {"vendor": "ollama", "model": "llava", "decider": "local",
            "base_url": "", "allow_cleartext": False}
    store.save_settings(data)
    assert store.load_settings() == data
    assert store.settings_path().is_file()
    # The file must never contain key material:
    raw = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert set(raw) <= {"vendor", "model", "decider", "base_url", "allow_cleartext"}


def test_corrupt_settings_file_is_tolerated(tmp_path):
    (tmp_path / "settings.json").write_text("{not json", encoding="utf-8")
    assert store.load_settings() == {}


def test_clear_settings(tmp_path):
    store.save_settings({"vendor": "openai", "model": "x"})
    store.clear_settings()
    assert store.load_settings() == {}


# ------------------------------------------------------------- secrets -----

def test_secret_roundtrip_and_delete_in_memory():
    # Non-Windows CI path: process memory (Windows uses Credential Manager
    # with this as fallback — see store.get_secret).
    store.set_secret("OPENROUTER_API_KEY", "sk-or-123")
    assert store.get_secret("OPENROUTER_API_KEY") == "sk-or-123"
    store.set_secret("OPENROUTER_API_KEY", None)
    assert store.get_secret("OPENROUTER_API_KEY") is None


def test_get_secret_missing_returns_none():
    assert store.get_secret("NEVER_SET") is None
    assert store.get_secret("") is None


# ------------------------------------------------------------ form/env -----

def test_form_from_env_provider(monkeypatch):
    monkeypatch.setenv("FREEFALL_PROVIDER", "ollama:llava")
    monkeypatch.setenv("FREEFALL_DECIDER", "local")
    form = form_from_env()
    assert form["vendor"] == "ollama"
    assert form["model"] == "llava"
    assert form["decider"] == "local"


def test_form_from_env_defaults_without_anything():
    form = form_from_env()
    assert form["vendor"] == "openrouter"
    assert form["model"] == "google/gemini-3.1-flash-lite"
    assert form["decider"] == DEFAULT_DECIDER


def test_current_form_prefers_saved_settings(monkeypatch):
    monkeypatch.setenv("FREEFALL_PROVIDER", "openai:gpt-x")  # shell says one thing
    store.save_settings({"vendor": "gemini", "model": "gemini-3.1-flash-lite",
                         "decider": "local", "base_url": "", "allow_cleartext": False})
    form = current_form()
    assert form["vendor"] == "gemini"  # the dialog's saved truth wins


def test_current_form_reads_env_when_no_file(monkeypatch):
    monkeypatch.setenv("FREEFALL_PROVIDER", "deepseek:deepseek-flash")
    assert current_form()["vendor"] == "deepseek"


def test_brain_env_with_stored_secret():
    store.set_secret("OPENROUTER_API_KEY", "sk-or-9")
    form = {"vendor": "openrouter", "model": "google/gemini-3.1-flash-lite",
            "decider": "local", "base_url": "", "allow_cleartext": False}
    env = brain_env(form)
    assert env["FREEFALL_PROVIDER"] == "openrouter:google/gemini-3.1-flash-lite"
    assert env["OPENROUTER_API_KEY"] == "sk-or-9"
    assert env["FREEFALL_DECIDER"] == "local"


def test_brain_env_openai_key_only_for_openai_decider():
    store.set_secret("OPENAI_API_KEY", "sk-oai")
    base = {"vendor": "ollama", "model": "llava", "base_url": "",
            "allow_cleartext": False}
    assert "OPENAI_API_KEY" not in brain_env({**base, "decider": "local"})
    assert brain_env({**base, "decider": "openai:gpt-6-luna"})["OPENAI_API_KEY"] == "sk-oai"


# -------------------------------------------------------------- dialog -----
qt_skip = pytest.mark.skipif(
    __import__("conftest").QT_READY is False,
    reason="Qt libraries unavailable (no GL/EGL/xkb/dbus and no gcc for stubs)",
)


@qt_skip
def test_dialog_roundtrip(qt_app):
    form = {"vendor": "ollama", "model": "qwen2.5vl:7b", "decider": "local",
            "base_url": "http://127.0.0.1:11434/v1", "allow_cleartext": False}
    dlg = SettingsDialog(form)
    vals = dlg.values()
    assert vals["vendor"] == "ollama"
    assert vals["model"] == "qwen2.5vl:7b"
    assert vals["decider"] == "local"
    assert vals["base_url"] == "http://127.0.0.1:11434/v1"
    # Untouched key fields are None (keep whatever is stored).
    assert vals["vendor_key"] is None
    assert vals["openai_key"] is None
    dlg.close() if hasattr(dlg, "close") else None


@qt_skip
def test_dialog_typed_key_is_returned_and_clear_is_empty(qt_app):
    dlg = SettingsDialog({"vendor": "openrouter", "model": "m", "decider": "local",
                          "base_url": "", "allow_cleartext": False})
    assert dlg.values()["vendor_key"] is None
    dlg.key_edit.setText("sk-or-new")
    assert dlg.values()["vendor_key"] == "sk-or-new"
    dlg.key_edit.setText("")  # touched then cleared → explicit deletion
    assert dlg.values()["vendor_key"] == ""


@qt_skip
def test_dialog_openai_key_row_follows_decider(qt_app):
    dlg = SettingsDialog({"vendor": "openrouter", "model": "m", "decider": "local",
                          "base_url": "", "allow_cleartext": False})
    assert not dlg.openai_key_edit.isVisibleTo(dlg)
    dlg.decider_box.setCurrentText("openai:gpt-6-luna")
    assert dlg.openai_key_edit.isVisibleTo(dlg)
    dlg.decider_box.setCurrentText("local")
    assert not dlg.openai_key_edit.isVisibleTo(dlg)


@qt_skip
def test_dialog_vendor_switch_updates_key_label(qt_app):
    dlg = SettingsDialog()
    dlg.vendor_box.setCurrentIndex(dlg.vendor_box.findData("anthropic"))
    label = dlg.form_layout.labelForField(dlg.key_edit)
    assert "ANTHROPIC_API_KEY" in label.text()


@qt_skip
def test_dialog_model_placeholder_for_local_vendor(qt_app):
    dlg = SettingsDialog()
    dlg.vendor_box.setCurrentIndex(dlg.vendor_box.findData("ollama"))
    # Local vendors point at the fetch button; the box is a combo now.
    assert "list them" in dlg.model_box.lineEdit().placeholderText()
    assert not dlg.fetch_btn.isHidden()  # hidden state, not screen visibility
    dlg.vendor_box.setCurrentIndex(dlg.vendor_box.findData("openai"))
    assert "model id" in dlg.model_box.lineEdit().placeholderText()
    assert dlg.fetch_btn.isHidden()  # cloud vendors have nothing to fetch


# --------------------------------------------------------- main window -----

@qt_skip
def test_main_window_has_settings_menu(qt_app, monkeypatch):
    from freefall_windows.gui import MainWindow

    monkeypatch.setattr(MainWindow, "_boot", lambda self: None)
    win = MainWindow(live=False, headless_brain=True)
    try:
        titles = [a.text() for a in win.menuBar().actions()]
        assert any("Settings" in t for t in titles), titles
        settings_menu = next(a.menu() for a in win.menuBar().actions()
                             if "Settings" in a.text())
        actions = [a.text() for a in settings_menu.actions()]
        assert any("Models" in t for t in actions), actions
        assert any("Voice" in t for t in actions), actions
        # Help: shortcuts, diagnostics, about.
        titles = [a.text() for a in win.menuBar().actions()]
        assert any("Help" in t for t in titles), titles
        help_menu = next(a.menu() for a in win.menuBar().actions() if "Help" in a.text())
        helps = [a.text() for a in help_menu.actions()]
        assert any("Diagnostics" in t for t in helps), helps
        assert any("Shortcuts" in t for t in helps), helps
        assert any("About" in t for t in helps), helps
        # Push-to-talk button between the input and Run.
        assert win.mic_btn.isCheckable()
        assert win.mic_btn.toolTip().startswith("Push to talk")
        # No saved settings → the brain inherits the environment untouched.
        assert win.brain_env == {}
    finally:
        win.close()


@qt_skip
def test_main_window_brain_env_applies_saved_settings(qt_app, monkeypatch):
    from freefall_windows.gui import MainWindow

    monkeypatch.setattr(MainWindow, "_boot", lambda self: None)
    store.save_settings({"vendor": "ollama", "model": "llava", "decider": "local",
                         "base_url": "", "allow_cleartext": False})
    win = MainWindow(live=False, headless_brain=True)
    try:
        assert win.brain_env["FREEFALL_PROVIDER"] == "ollama:llava"
        assert win.brain_env["FREEFALL_DECIDER"] == "local"
    finally:
        win.close()
