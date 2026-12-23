"""Per-user secret protection for the stored bot token.

Uses Windows DPAPI (``CryptProtectData``) so the token in ``prefs.json`` is only
readable by the same Windows user on the same machine. Implemented with
``ctypes`` so the redistributable build needs no extra dependency and no
PyInstaller hidden imports.

On non-Windows platforms (or if the call fails) everything degrades to
plaintext and :func:`available` reports ``False`` so the UI can warn.
"""

from __future__ import annotations

import base64
import ctypes
import sys
from typing import Optional

PREFIX = "dpapi:"
CRYPTPROTECT_UI_FORBIDDEN = 0x1


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def available() -> bool:
    """True when DPAPI encryption can be used on this machine."""
    if not sys.platform.startswith("win"):
        return False
    try:
        ctypes.windll.crypt32  # noqa: B018 - attribute probe
        ctypes.windll.kernel32  # noqa: B018
    except (AttributeError, OSError):
        return False
    return True


def _blob(data: bytes) -> tuple:
    if not data:
        return _DATA_BLOB(0, None), None
    buffer = ctypes.create_string_buffer(data, len(data))
    blob = _DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    return blob, buffer  # buffer must stay alive while the struct is used


def protect(text: str) -> str:
    """Encrypt ``text`` for this Windows user. Returns ``dpapi:<base64>``."""
    if not text:
        return ""
    if not available():
        return text
    blob_in, keep = _blob(text.encode("utf-8"))
    blob_out = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        "dbk token",
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    del keep
    if not ok:
        raise OSError("CryptProtectData failed (errno %s)" % ctypes.GetLastError())
    try:
        raw = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)
    return PREFIX + base64.b64encode(raw).decode("ascii")


def unprotect(value: Optional[str]) -> str:
    """Decrypt a ``dpapi:`` value. Returns ``""`` when it cannot be read.

    A prefs file copied from another machine/user yields ``""`` rather than an
    exception, so the user is simply asked for the token again.
    """
    if not value:
        return ""
    if not value.startswith(PREFIX):
        return value
    if not available():
        return ""
    try:
        raw = base64.b64decode(value[len(PREFIX) :], validate=True)
    except (ValueError, TypeError):
        return ""

    blob_in, keep = _blob(raw)
    blob_out = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out)
    )
    del keep
    if not ok:
        return ""
    try:
        plain = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)
    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def describe() -> str:
    return "Windows DPAPI (per-user encryption)" if available() else "plaintext (DPAPI unavailable)"
