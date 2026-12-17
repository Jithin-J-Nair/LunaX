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


def _undefined_nm(lib: pathlib.Path) -> dict[str, set[str]]:
    """undefined syms in *lib*: base name -> set of version tags ("" = none).

    nm prints versioned undefined symbols as ``name@VERSION``; the C stub can
    only define ``name``, but the version script must declare the exact
    version node the consumer VERNEEDs (e.g. V_0.5.0, LIBDBUS_1_3).
    """
    out = subprocess.run(
        ["nm", "-D", "--undefined-only", str(lib)], capture_output=True, text=True, check=False
    )
    names: dict[str, set[str]] = {}
    for line in out.stdout.splitlines():
        parts = line.split()
        if not parts:
            continue
        tok = parts[-1]
        if "@" in tok:
            base, _, ver = tok.partition("@")
            ver = ver.lstrip("@")
        else:
            base, ver = tok, ""
        if not base or not all(c.isalnum() or c == "_" for c in base):
            continue  # not a C identifier we could compile
        names.setdefault(base, set()).add(ver)
    return names


def _qt_shared_libs() -> list[pathlib.Path]:
    import PySide6

    root = pathlib.Path(PySide6.__file__).parent
    return [p for p in root.rglob("*.so*") if p.is_file()]


def _build_stub(name: str) -> None:
    """Compile a stub `name` for the undefined Qt symbols of its family."""
    pattern = PREFIX[name]
    undefined: dict[str, set[str]] = {}
    for lib in _qt_shared_libs():
        for base, vers in _undefined_nm(lib).items():
            if pattern.match(base):
                undefined.setdefault(base, set()).update(vers)
    if not undefined:
        raise RuntimeError(f"no undefined {name} symbols found in PySide6")
    # Version script: one node per exact version Qt VERNEEDs, plus a node
    # named after the soname for unversioned symbols (or the whole set when
    # nothing is versioned, as with GL/EGL).
    versions = sorted(set().union(*undefined.values()) - {""})
    lines: list[str] = []
    if not versions:
        syms = "; ".join(sorted(undefined))
        lines.append(f"{name} {{ global: {syms}; }};")
    else:
        plain = sorted(b for b, v in undefined.items() if "" in v)
        if plain:
            lines.append(f"{name} {{ global: {'; '.join(plain)}; }};")
        for ver in versions:
            members = sorted(b for b, v in undefined.items() if ver in v)
            lines.append(f"{ver} {{ global: {'; '.join(members)}; }};")
    version_script = "\n".join(lines)
    c_src = "\n".join(f"void {s}(void) {{}}" for s in sorted(undefined))
    STUB_DIR.mkdir(parents=True, exist_ok=True)
    c_path = STUB_DIR / (name.replace(".so", "") + ".c")
    map_path = STUB_DIR / (name.replace(".so", "") + ".map")
    so_path = STUB_DIR / name
    c_path.write_text(c_src + "\n", encoding="utf-8")
    map_path.write_text(version_script + "\n", encoding="utf-8")
    proc = subprocess.run(
        ["gcc", "-shared", "-fPIC", "-o", str(so_path), str(c_path),
         "-Wl,--version-script," + str(map_path), "-Wl,-soname," + name],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gcc failed for {name}: {proc.stderr.strip()[:500]}")


QT_READY = True
if sys.platform != "win32":
    missing = [n for n in MISSING_LIBS if not _loadable(n)]
    if missing and shutil.which("gcc") and shutil.which("nm"):
        for name in missing:
            if not (STUB_DIR / name).exists():
                try:
                    _build_stub(name)
                except Exception as exc:  # noqa: BLE001 — skip GUI tests, say why
                    print(f"stub build failed for {name}: {exc}", file=sys.stderr)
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
