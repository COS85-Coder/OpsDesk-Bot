"""Windows DPAPI 加解密，只用标准库 ctypes。密文只能由同一台电脑上的同一个 Windows 用户解开。"""
from __future__ import annotations

import ctypes
from functools import lru_cache

_UI_FORBIDDEN = 0x1


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.c_void_p)]


def _call(name: str, data: bytes) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    fn = getattr(crypt32, name)
    blob_p = ctypes.POINTER(_Blob)
    fn.argtypes = [blob_p, ctypes.c_void_p, blob_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, blob_p]
    fn.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(data, len(data))
    src, out = _Blob(len(data), ctypes.addressof(buf)), _Blob()
    if not fn(ctypes.byref(src), None, None, None, None, _UI_FORBIDDEN, ctypes.byref(out)):
        raise OSError(f"{name} 失败，错误码 {ctypes.get_last_error()}")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def protect(data: bytes) -> bytes:
    return _call("CryptProtectData", data)


def unprotect(data: bytes) -> bytes:
    return _call("CryptUnprotectData", data)


@lru_cache(maxsize=1)
def available() -> bool:
    try:
        return unprotect(protect(b"opsdesk")) == b"opsdesk"
    except Exception:  # 不是 Windows，或系统组件不可用
        return False
