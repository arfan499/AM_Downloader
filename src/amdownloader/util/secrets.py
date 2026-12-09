"""At-rest protection for settings secrets using Windows DPAPI (stdlib ``ctypes`` only).

The settings file (``config.json``) stores the update-proxy password. This module wraps it
with ``CryptProtectData`` (per-user scope, crypt32.dll) so no plaintext secret is ever
written to disk:

* :func:`protect` returns ``"dpapi:" + base64(crypt_protect(utf-8))``, or the input
  unchanged on any non-Windows platform or when crypt32 is unavailable (degrade to
  plaintext, never crash: losing the proxy password silently would break updates for
  users who need a proxy).
* :func:`unprotect` inverts it. A value without the ``"dpapi:"`` prefix is returned
  **as-is** (that is what a config written before this feature contains). A prefixed
  value that cannot be decrypted (corrupted, or protected under a different Windows
  user) returns ``""`` rather than raising: a settings load must never abort a launch.
* :func:`is_protected` reports the prefix, nothing else.

The optional entropy blob below is a **fixed, non-secret constant**: it is not a
password and provides domain separation only, so a DPAPI blob stolen from this app
cannot be blindly decrypted by another app running as the same user that passes no
entropy. Anyone able to call CryptUnprotectData as this user can read the OS master
key anyway; DPAPI per-user is at-rest protection against casual disclosure, not against
the logged-in user's own tools.

DPAPI salts each blob, so protecting the same input twice yields different ciphertext;
compare by decrypting, never by string equality. Nothing here prints or logs, and no
value is ever placed in an exception message; the module stores strings and nothing else.
"""

from __future__ import annotations

import base64
import binascii
from typing import Final

__all__ = ["PROTECTED_PREFIX", "available", "is_protected", "protect", "unprotect"]

#: Marks a protected value in the config file.
PROTECTED_PREFIX: Final[str] = "dpapi:"

#: Fixed domain-separation entropy. NOT a secret (it is in this file); see the module
#: docstring. Changing it invalidates every stored password, so bump the trailing
#: version only deliberately.
_ENTROPY: Final[bytes] = b"AMDownloader:settings:proxy-password:v1"

# CRYPTPROTECT_UI_FORBIDDEN: never pop a prompt; a background update check or a launch
# must not block on a dialog.
_CRYPTPROTECT_UI_FORBIDDEN: Final[int] = 0x01


class _Dpapi:
    """Bound ctypes view of crypt32/kernel32. Constructed at most once, lazily."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._crypt32 = ctypes.WinDLL("crypt32")
        self._kernel32 = ctypes.WinDLL("kernel32")

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [
                ("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char)),
            ]

        self._blob_type = DATA_BLOB
        pointer_to_blob = ctypes.POINTER(DATA_BLOB)
        for name in ("CryptProtectData", "CryptUnprotectData"):
            function = getattr(self._crypt32, name)
            function.argtypes = [
                pointer_to_blob,                    # pDataIn
                ctypes.c_wchar_p,                   # szDataDescr (display only)
                pointer_to_blob,                    # pOptionalEntropy
                ctypes.c_void_p,                    # pvReserved
                ctypes.c_void_p,                    # pPromptStruct (UI_FORBIDDEN: none)
                ctypes.c_ulong,                     # dwFlags
                pointer_to_blob,                    # pDataOut
            ]
            function.restype = ctypes.c_int         # BOOL

        self._kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        self._kernel32.LocalFree.restype = ctypes.c_void_p

    def _make_blob(self, data: bytes) -> tuple[object, object]:
        """Return ``(blob, buffer_keepalive)``; the caller must keep the buffer alive."""
        ctypes = self._ctypes
        buffer = ctypes.create_string_buffer(data, len(data))
        blob = self._blob_type()
        blob.cbData = len(data)
        blob.pbData = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))
        return blob, buffer

    def _call(self, name: str, data: bytes) -> bytes:
        ctypes = self._ctypes
        blob_in, _keep_in = self._make_blob(data)
        entropy, _keep_entropy = self._make_blob(_ENTROPY)
        blob_out = self._blob_type()
        ok = getattr(self._crypt32, name)(
            ctypes.byref(blob_in),
            "AMDownloader setting",
            ctypes.byref(entropy),
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(blob_out),
        )
        if not ok:
            raise OSError(f"{name} failed (WinError {ctypes.get_last_error()})")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            self._kernel32.LocalFree(blob_out.pbData)

    def protect(self, utf8: bytes) -> bytes:
        return self._call("CryptProtectData", utf8)

    def unprotect(self, blob: bytes) -> str:
        return self._call("CryptUnprotectData", blob).decode("utf-8")


# Tri-state cache: False = not tried yet, None = unavailable, _Dpapi = usable.
_api_state: object = False


def _api() -> _Dpapi | None:
    global _api_state
    if _api_state is not False:
        return _api_state  # type: ignore[return-value]
    import os
    import sys

    if os.name != "nt" or not sys.platform.startswith("win"):
        _api_state = None
        return None
    try:
        _api_state = _Dpapi()
    except Exception:  # pragma: no cover - missing crypt32 / non-CPython host
        _api_state = None
    return _api_state  # type: ignore[return-value]


def available() -> bool:
    """True when DPAPI is usable here (Windows with crypt32 loaded)."""
    return _api() is not None


def _as_text(value: object) -> str:
    if isinstance(value, str):
        return value
    return str(value) if value is not None else ""


def protect(plaintext: str) -> str:
    """Return *plaintext* DPAPI-protected with a ``dpapi:`` prefix.

    ``""`` returns ``""`` untouched. Off Windows (or when crypt32 cannot load, or a call
    fails) the input is returned unchanged as plaintext - a degraded file is better than
    a crash or a silently lost proxy password. Repeated calls return different
    ciphertext (DPAPI salts); decrypt to compare.
    """
    text = _as_text(plaintext)
    if not text:
        return ""
    api = _api()
    if api is None:
        return text
    try:
        blob = api.protect(text.encode("utf-8"))
    except Exception:
        return text
    return PROTECTED_PREFIX + base64.b64encode(blob).decode("ascii")


def unprotect(value: str) -> str:
    """Inverse of :func:`protect`.

    A value without the ``dpapi:`` prefix is returned exactly as given (legacy plaintext).
    A prefixed but undecryptable value returns ``""`` - never raises - so a settings load
    cannot abort a launch.
    """
    text = _as_text(value)
    if not text.startswith(PROTECTED_PREFIX):
        return text
    api = _api()
    if api is None:
        return ""
    try:
        blob = base64.b64decode(text[len(PROTECTED_PREFIX):], validate=True)
    except (binascii.Error, ValueError):
        return ""
    if not blob:
        return ""
    try:
        return api.unprotect(blob)
    except Exception:
        return ""


def is_protected(value: str) -> bool:
    """True when *value* carries the :data:`PROTECTED_PREFIX` marker."""
    return _as_text(value).startswith(PROTECTED_PREFIX)
