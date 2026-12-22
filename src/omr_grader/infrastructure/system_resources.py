"""How much this PC can do at once: logical processors and memory that can be had right now."""

from __future__ import annotations

import ctypes
import multiprocessing
import os
import threading

_GIB = 1024**3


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


def exit_with_parent() -> None:
    """Pool initializer: a worker ends when the program does, even if it was killed.

    A worker waiting for its next page never learns that a killed program is gone, and would
    stay in memory until Windows restarts.
    """
    parent = multiprocessing.parent_process()
    if parent is None:
        return

    def watch() -> None:
        parent.join()
        os._exit(1)

    threading.Thread(target=watch, name="exit-with-parent", daemon=True).start()


def pages_at_once(threads: int, available_memory: int | None) -> int:
    """How many pages to read at the same time on this PC.

    A worker takes about 200 to 300 MB.  Four is the long-standing default; six pays off from
    ten threads up when memory allows it, and a PC short of memory gets two.
    """
    if available_memory is not None and available_memory < 3 * _GIB // 2:
        return 2
    roomy = available_memory is not None and available_memory >= 3 * _GIB
    return 6 if threads >= 10 and roomy else 4


__all__ = ["available_memory_bytes", "cpu_threads", "exit_with_parent", "pages_at_once"]
