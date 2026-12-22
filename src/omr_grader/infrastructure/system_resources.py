"""How much this PC can do at once: logical processors and memory that can be had right now."""

from __future__ import annotations

import ctypes
import os


class _MemoryStatus(ctypes.Structure):
    _fields_ = [  # noqa: RUF012  ctypes _fields_ layout, never shared
        ("length", ctypes.c_ulong),
        ("load", ctypes.c_ulong),
        ("total_physical", ctypes.c_ulonglong),
        ("available_physical", ctypes.c_ulonglong),
        ("total_page_file", ctypes.c_ulonglong),
        ("available_page_file", ctypes.c_ulonglong),
        ("total_virtual", ctypes.c_ulonglong),
        ("available_virtual", ctypes.c_ulonglong),
        ("available_extended_virtual", ctypes.c_ulonglong),
    ]


def cpu_threads() -> int:
    return os.cpu_count() or 1


def available_memory_bytes() -> int | None:
    """Memory new processes can get, or ``None`` when Windows does not say.

    Windows refuses memory at its commit limit (RAM plus page file) even while physical memory
    is free, so the smaller of the two counts.
    """
    if os.name != "nt":
        return None
    status = _MemoryStatus(length=ctypes.sizeof(_MemoryStatus))
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return int(min(status.available_physical, status.available_page_file))


__all__ = ["available_memory_bytes", "cpu_threads"]
