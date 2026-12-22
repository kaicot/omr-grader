"""Run the whole test suite in several processes at once.

usage: python tools/run_tests.py [--jobs 4]

Integration files run one by one from a shared queue, the many small unit and GUI files in
batches, so the processes finish at about the same time.  Every test runs, each process in its
own temporary folder.  The exit code is 1 when anything fails; the failures are printed.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BATCH = 5
NEEDED_BYTES = 3 * 1024**3 // 2
sys.path.insert(0, str(ROOT / "src"))

from omr_grader.infrastructure.system_resources import available_memory_bytes  # noqa: E402

_COUNTS = re.compile(r"(\d+) (passed|failed|skipped|errors?)")


def batches() -> list[list[str]]:
    """Every test file once: slow integration files alone and first, the rest in batches."""
    files = sorted(path.relative_to(ROOT).as_posix() for path in ROOT.glob("tests/**/test_*.py"))
    slow = [name for name in files if name.startswith("tests/integration/")]
    slow.sort(key=lambda name: -(ROOT / name).stat().st_size)
    quick = [name for name in files if name not in set(slow)]
    return [[name] for name in slow] + [
        quick[start : start + BATCH] for start in range(0, len(quick), BATCH)
    ]


def wait_for_memory() -> None:
    """Hold the next batch while other programs leave too little memory for it."""
    for _ in range(120):
        available = available_memory_bytes()
        if available is None or available >= NEEDED_BYTES:
            return
        time.sleep(5)


def run(files: list[str], temporary: Path, number: int) -> tuple[int, str, float, list[str]]:
    wait_for_memory()
    started = time.monotonic()
    done = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            f"--basetemp={temporary / str(number)}", *files,
        ],
        cwd=ROOT,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "PYTHONIOENCODING": "utf-8"},
    )
    return done.returncode, done.stdout + done.stderr, time.monotonic() - started, files


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=4)
    jobs = max(1, parser.parse_args().jobs)
    started = time.monotonic()
    totals: dict[str, int] = {}
    failed = False
    # Batches whose process died without a result: their tests are missing from the totals.
    crashed: list[list[str]] = []
    timings: list[tuple[float, str]] = []
    with (
        tempfile.TemporaryDirectory(prefix="omr-tests-", ignore_cleanup_errors=True) as folder,
        ThreadPoolExecutor(jobs) as pool,
    ):
        pending = [
            pool.submit(run, files, Path(folder), number) for number, files in enumerate(batches())
        ]
        for future in pending:
            code, output, seconds, files = future.result()
            timings.append((seconds, files[0] + (f" (+{len(files) - 1})" if files[1:] else "")))
            summary = [line for line in output.splitlines() if _COUNTS.search(line)]
            for count, kind in _COUNTS.findall(summary[-1] if summary else ""):
                totals[kind] = totals.get(kind, 0) + int(count)
            # 5: every test of these files was deselected or none was collected.
            if code not in (0, 5):
                failed = True
                if not summary:
                    crashed.append(files)
                print(f"--- FAILED {' '.join(files)}\n{output[-6000:]}", flush=True)
    for seconds, name in sorted(timings, reverse=True)[:5]:
        print(f"{seconds:6.1f}s {name}")
    print(f"{totals} in {time.monotonic() - started:.0f}s with {jobs} processes")
    if crashed:
        print(f"INCOMPLETE: {len(crashed)} batch(es) died, starting with {crashed[0][0]}")
    print("FAILED" if failed else "ALL PASSED")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
