"""Settings persistence for Freefall for Windows.

Two kinds of state:

* **Settings** (provider, model, decider, base URL) — plain JSON, no secrets,
  in ``%LOCALAPPDATA%\\FreefallForWindows\\settings.json`` (Windows) or
  ``~/.config/freefall-windows/settings.json`` elsewhere.  The directory can
  be redirected with ``FREEFALL_WINDOWS_SETTINGS_DIR`` (tests).
* **Secrets** (API keys) — never written to JSON and never logged.  On
  Windows they go to the Credential Manager (generic credential,
  ``FreefallForWindows/<ENV>``); anywhere else — or if the Credential
  Manager misbehaves — they live in this process only.  Keys the user set
  in the shell stay where they are; we only pass along what the dialog
  saved, into the brain process environment (mirrors the macOS app's
  Keychain hand-off).
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

log = logging.getLogger("freefall_windows.store")

_MEMORY: dict[str, str] = {}  # fallback secret store (process-lifetime)


def settings_dir() -> Path:
    override = os.environ.get("FREEFALL_WINDOWS_SETTINGS_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "FreefallForWindows"
    return Path.home() / ".config" / "freefall-windows"


def settings_path() -> Path:
    return settings_dir() / "settings.json"


def load_settings() -> dict[str, Any]:
    """Saved form; {} when missing or unreadable (a corrupt file must not
    stop the app from booting)."""
    try:
        raw = settings_path().read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        log.warning("settings file unreadable; ignoring %s", settings_path())
        return {}


def save_settings(data: dict[str, Any]) -> None:
    path = settings_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        log.warning("could not save settings to %s: %s", path, exc)


def clear_settings() -> None:
    try:
        settings_path().unlink()
    except OSError:
        pass


# ------------------------------------------------------------- secrets -----

def _cred_target(env_name: str) -> str:
    return f"FreefallForWindows/{env_name}"


def get_secret(env_name: str) -> str | None:
    """Stored key for *env_name*, or None.  Never logs the value."""
    if not env_name:
        return None
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _Cred(ctypes.Structure):
                _fields_ = [
                    ("Flags", wintypes.DWORD),
                    ("Type", wintypes.DWORD),
                    ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR),
                    ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD),
                    ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD),
                    ("AttributeCount", wintypes.DWORD),
                    ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR),
                    ("UserName", wintypes.LPWSTR),
                ]

            advapi = ctypes.WinDLL("advapi32", use_last_error=True)
            advapi.CredReadW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                ctypes.POINTER(ctypes.POINTER(_Cred)),
            ]
            advapi.CredReadW.restype = wintypes.BOOL
            cred = ctypes.POINTER(_Cred)()
            ok = advapi.CredReadW(_cred_target(env_name), 1, 0, ctypes.byref(cred))  # TYPE_GENERIC
            if not ok:
                return None
            try:
                obj = cred.contents
                if not obj.CredentialBlobSize:
                    return None
                blob = ctypes.string_at(obj.CredentialBlob, obj.CredentialBlobSize)
                return blob.decode("utf-8")
            finally:
                advapi.CredFree(cred)
        except Exception as exc:  # noqa: BLE001 — degrade, never crash the UI
            log.warning("Credential Manager read failed (%s); using session memory", exc)
    return _MEMORY.get(env_name)


def set_secret(env_name: str, value: str | None) -> None:
    """Store (value), replace with None to delete.  Best-effort on disk,
    always mirrored in process memory so the current session works even if
    persistence fails."""
    if not env_name:
        return
    if value is None or value == "":
        _MEMORY.pop(env_name, None)
        if sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes

                advapi = ctypes.WinDLL("advapi32", use_last_error=True)
                advapi.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
                advapi.CredDeleteW.restype = wintypes.BOOL
                advapi.CredDeleteW(_cred_target(env_name), 1, 0)
            except Exception as exc:  # noqa: BLE001
                log.warning("Credential Manager delete failed (%s)", exc)
        return

    _MEMORY[env_name] = value
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _Cred(ctypes.Structure):
                _fields_ = [
                    ("Flags", wintypes.DWORD),
                    ("Type", wintypes.DWORD),
                    ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR),
                    ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD),
                    ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD),
                    ("AttributeCount", wintypes.DWORD),
                    ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR),
                    ("UserName", wintypes.LPWSTR),
                ]

            blob = value.encode("utf-8")
            buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
            cred = _Cred()
            cred.Type = 1  # CRED_TYPE_GENERIC
            cred.TargetName = _cred_target(env_name)
            cred.CredentialBlobSize = len(blob)
            cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
            cred.Persist = 2  # CRED_PERSIST_LOCAL_MACHINE
            cred.UserName = env_name  # shows in Credential Manager as the account
            advapi = ctypes.WinDLL("advapi32", use_last_error=True)
            advapi.CredWriteW.argtypes = [ctypes.POINTER(_Cred), wintypes.DWORD]
            advapi.CredWriteW.restype = wintypes.BOOL
            if not advapi.CredWriteW(ctypes.byref(cred), 0):
                raise ctypes.WinError(ctypes.get_last_error())
        except Exception as exc:  # noqa: BLE001
            log.warning("Credential Manager write failed (%s); key lives in this session only", exc)
