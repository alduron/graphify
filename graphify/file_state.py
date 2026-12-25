# file identity for the hash caches, and exclusive temp files beside a cache entry
from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [
            ("creation", ctypes.c_longlong),
            ("access", ctypes.c_longlong),
            ("write", ctypes.c_longlong),
            ("change", ctypes.c_longlong),
            ("attributes", wintypes.DWORD),
        ]

    _kernel32 = ctypes.WinDLL("kernel32")
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _kernel32.GetFileInformationByHandleEx.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _INVALID_HANDLE = ctypes.c_void_p(-1).value
    _READ_ATTRIBUTES = 0x80
    _SHARE_ALL = 7
    _OPEN_EXISTING = 3
    _BACKUP_SEMANTICS = 0x02000000
    #: 100 ns ticks between the Windows epoch (1601) and the Unix one.
    _UNIX_EPOCH_TICKS = 116_444_736_000_000_000

    def _change_time_ns(path: str, st: os.stat_result) -> int:
        """The file's last change in ns, from the file system: Python's ``st_ctime`` on Windows is the
        CREATION time, which an in-place write with a restored mtime leaves alone. Opening for attributes
        only reads no content (about 50 us per file). A file system that keeps no change time (FAT, some
        network shares) falls back to the creation time."""
        handle = _kernel32.CreateFileW(
            path, _READ_ATTRIBUTES, _SHARE_ALL, None, _OPEN_EXISTING, _BACKUP_SEMANTICS, None
        )
        if handle is None or handle == _INVALID_HANDLE:
            return st.st_ctime_ns
        try:
            info = _FileBasicInfo()
            read = _kernel32.GetFileInformationByHandleEx(handle, 0, ctypes.byref(info), ctypes.sizeof(info))
        finally:
            _kernel32.CloseHandle(handle)
        return (info.change - _UNIX_EPOCH_TICKS) * 100 if read and info.change else st.st_ctime_ns
else:
    def _change_time_ns(path: str, st: os.stat_result) -> int:
        return st.st_ctime_ns


def file_stamp(path: "str | Path", st: os.stat_result) -> list[int]:
    """``[size, mtime_ns, change_ns, inode]`` of ``path``, whose stat is ``st``: equal stamps mean the same,
    unchanged file. Size and mtime alone do not: a tool can restore both (``cp -p``, ``tar``, ``utime``),
    but not the change time and the inode."""
    return [st.st_size, st.st_mtime_ns, _change_time_ns(str(path), st), st.st_ino]


def open_temp_beside(target: Path) -> tuple[int, str]:
    """Create a new ``*.tmp`` file next to ``target`` and return its descriptor and path.

    Not ``tempfile.mkstemp``: on Windows that takes a denied create (an ACL on the folder) for a name clash
    and retries it without end. Here a denial raises PermissionError at once."""
    name = f"{target.with_suffix('')}.{uuid.uuid4().hex[:8]}.tmp"
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    return os.open(name, flags, 0o600), name
