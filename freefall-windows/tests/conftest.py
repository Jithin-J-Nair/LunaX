"""Shared test setup for freefall-windows.

Headless box: Qt's plugins link against libGL/libEGL/libxkbcommon/libdbus-1,
which this image does not have. Before PySide6 is imported we build link
stubs (gcc + nm) for whatever is missing and preload them — a loaded library
with the right soname satisfies Qt's NEEDED entries, and QT_QPA_PLATFORM=
offscreen never calls into them. On Windows, or on a normal Linux desktop,
the real libraries load and nothing here runs.

GUI tests skip when QT_READY is False (no gcc to build stubs and the real
libraries are absent); everything else is platform-independent.
"""

from __future__ import annotations

import ctypes
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

STUB_DIR = pathlib.Path(__file__).parent / "_stubs"
MISSING_LIBS = ("libGL.so.1", "libEGL.so.1", "libxkbcommon.so.0", "libdbus-1.so.3")
# Undefined symbols Qt actually references, by library family.
PREFIX = {
    "libGL.so.1": re.compile(r"^(gl[A-Z]|glX)"),
    "libEGL.so.1": re.compile(r"^egl"),
    "libxkbcommon.so.0": re.compile(r"^xkb_"),
    "libdbus-1.so.3": re.compile(r"^dbus_"),
}
# Soname version the library must carry (None: unversioned).
SONAME_VER = {
    "libGL.so.1": None,
    "libEGL.so.1": None,
    "libxkbcommon.so.0": "0.5.0",
    "libdbus-1.so.3": "3",
}


def _loadable(name: str) -> bool:
    try:
        ctypes.CDLL(name)
        return True
    except OSError:
        return False


def _undefined_nm(lib: pathlib.Path) -> set[str]:
    out = subprocess.run(
        ["nm", "-D", "--undefined-only", str(lib)], capture_output=True, text=True, check=False
    )
    names: set[str] = set()
    for line in out.stdout.splitlines():
        parts = line.split()
        if parts:
            names.add(parts[-1])
    return names


def _qt_shared_libs() -> list[pathlib.Path]:
    import PySide6

    root = pathlib.Path(PySide6.__file__).parent
    return [p for p in root.rglob("*.so*") if p.is_file()]


def _build_stub(name: str) -> None:
    """Compile a stub `name` for the undefined Qt symbols of its family."""
    pattern = PREFIX[name]
    undefined: set[str] = set()
    for lib in _qt_shared_libs():
        undefined.update(s for s in _undefined_nm(lib) if pattern.match(s))
    if not undefined:
        raise RuntimeError(f"no undefined {name} symbols found in PySide6")
    ver = SONAME_VER[name]
    version_script = "\n".join(
        f"{name} {{ global: {'; '.join(sorted(undefined))}; }};" if ver is None
        else f"{name} {{ global: {'; '.join(sorted(undefined))}; }} {name}.{ver};"
    )
    c_src = "\n".join(f"void {s}(void) {{}}" for s in sorted(undefined))
    STUB_DIR.mkdir(parents=True, exist_ok=True)
    c_path = STUB_DIR / (name.replace(".so", "") + ".c")
    map_path = STUB_DIR / (name.replace(".so", "") + ".map")
    so_path = STUB_DIR / name
    c_path.write_text(c_src + "\n", encoding="utf-8")
    map_path.write_text(version_script + "\n", encoding="utf-8")
    subprocess.run(
        ["gcc", "-shared", "-fPIC", "-o", str(so_path), str(c_path),
         "-Wl,--version-script," + str(map_path), "-Wl,-soname," + name],
        check=True, capture_output=True,
    )


QT_READY = True
if sys.platform != "win32":
    missing = [n for n in MISSING_LIBS if not _loadable(n)]
    if missing and shutil.which("gcc") and shutil.which("nm"):
        for name in missing:
            if not (STUB_DIR / name).exists():
                try:
                    _build_stub(name)
                except Exception:
                    QT_READY = False
    for name in missing:
        path = STUB_DIR / name
        if path.exists():
            try:
                ctypes.CDLL(str(path), mode=ctypes.RTLD_GLOBAL)
            except OSError:
                QT_READY = False
        else:
            QT_READY = False


@pytest.fixture(scope="session")
def qt_app():
    """A session-wide offscreen QApplication (needs QT_READY)."""
    if not QT_READY:
        pytest.skip("Qt libraries unavailable (no GL/EGL/xkb/dbus and no gcc for stubs)")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app
