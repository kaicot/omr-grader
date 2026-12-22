"""4.10.0: worker processes end when the program is killed, not only when it closes."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time

import pytest

PROGRAM = """
import os, sys, time
from concurrent.futures import ProcessPoolExecutor
from omr_grader.infrastructure.system_resources import exit_with_parent
if __name__ == "__main__":
    pool = ProcessPoolExecutor(2, initializer=exit_with_parent)
    pids = {pool.submit(os.getpid).result() for _ in range(4)}
    print(*pids, flush=True)
    os._exit(1)
"""


def _alive(pid: int) -> bool:
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) != 0
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


@pytest.mark.skipif(os.name != "nt", reason="Windows processes")
def test_workers_of_a_killed_program_end(tmp_path) -> None:
    script, output = tmp_path / "program.py", tmp_path / "pids.txt"
    script.write_text(PROGRAM, encoding="utf-8")
    # A file, not a pipe: a worker that stayed would hold a pipe open and hang this test.
    with output.open("w") as stream:
        subprocess.run([sys.executable, str(script)], stdout=stream, timeout=60, check=False)
    pids = [int(word) for word in output.read_text().split()]
    assert pids

    deadline = time.monotonic() + 10
    while any(map(_alive, pids)) and time.monotonic() < deadline:
        time.sleep(0.1)

    assert not any(map(_alive, pids))
