"""Side-effect verbs the app client owns: open and clipboard.

`open` is the Windows NSWorkspace: paths, URLs and app names through
ShellExecute semantics (os.startfile). `copy` receives the picture the brain
cut from the frame the model saw — never a fresh screenshot (privacy).

The clipboard runs on the protocol loop thread, so it must not touch Qt
(defect i): it writes the Win32 clipboard directly — the registered "PNG"
format (what modern apps read) plus a CF_DIB fallback converted with PIL.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time


def open_path(target: str) -> None:
    target = target.strip()
    if not target:
        raise ValueError("empty open target")
    if target.startswith(("http://", "https://", "file:", "mailto:")):
        os.startfile(target)  # noqa: S606 — a command line the model wrote and the gate approved
        return
    try:
        os.startfile(target)  # noqa: S606
    except OSError:
        # App name without a path: let the shell resolve it like Explorer would.
        subprocess.Popen(
            ["cmd", "/c", "start", "", target],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )


def png_to_dib(png: bytes) -> bytes | None:
    """PNG bytes -> CF_DIB payload (BMP without the file header), or None."""
    try:
        import io

        from PIL import Image

        img = Image.open(io.BytesIO(png)).convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="BMP")
        return buf.getvalue()[14:]  # strip BITMAPFILEHEADER
    except Exception:
        return None


def _set_data(user32, kernel32, fmt: int, payload: bytes) -> None:
    import ctypes

    GMEM_MOVEABLE = 0x0002
    hglobal = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(payload))
    if not hglobal:
        raise OSError("GlobalAlloc failed")
    ptr = kernel32.GlobalLock(hglobal)
    if not ptr:
        kernel32.GlobalFree(hglobal)
        raise OSError("GlobalLock failed")
    ctypes.memmove(ptr, payload, len(payload))
    kernel32.GlobalUnlock(hglobal)
    if not user32.SetClipboardData(fmt, hglobal):
        kernel32.GlobalFree(hglobal)
        raise OSError("SetClipboardData failed")
    # On success the system owns hglobal; do not free it.


def clipboard_png(data: bytes) -> None:
    """Put the brain-cut PNG on the Windows clipboard (defect i)."""
    if sys.platform != "win32":
        raise OSError("the clipboard backend is Windows-only")
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterClipboardFormatW.restype = wintypes.UINT
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    CF_DIB = 8
    png_format = user32.RegisterClipboardFormatW("PNG")
    if not png_format:
        raise OSError("RegisterClipboardFormatW(PNG) failed")

    opened = False
    for _ in range(10):  # the clipboard is frequently busy for a moment
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        raise OSError("OpenClipboard failed")
    try:
        user32.EmptyClipboard()
        _set_data(user32, kernel32, png_format, data)
        dib = png_to_dib(data)
        if dib:
            try:
                _set_data(user32, kernel32, CF_DIB, dib)
            except OSError:
                pass  # the PNG format above already carries the picture
    finally:
        user32.CloseClipboard()
