"""Compare the direct-call benchmarks between a base ref and this checkout.

Creates a temporary git worktree of the base ref, runs the same script
against base and head (``PYTHONPATH`` selects the pyhap under test), and
prints a side-by-side table of the ``ms/request`` lines with deltas.

Usage (from the repository root)::

    python benchmarks/direct/compare_refs.py --base dev
    python benchmarks/direct/compare_refs.py --base 6e64947 --lights 150
    python benchmarks/direct/compare_refs.py --base dev --races  # also v01/v03
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DIRECT_DIR = Path(__file__).resolve().parent

_PERF_LINE = re.compile(r"^(?P<name>.+?)\s+(?P<ms>\d+\.\d+) ms/request$")
_VERDICT_LINE = re.compile(r"^(?P<verdict>OK|BUG)\b")
_HEADER_LINE = re.compile(r"^(?P<kind>base|head): ")


def _run_script(script: Path, pyhap_root: Path, args: list[str]) -> str:
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(pyhap_root), str(DIRECT_DIR)]),
    }
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
        timeout=600,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"{script.name} failed against {pyhap_root}:\n{result.stderr[-2000:]}"
        )
    return result.stdout


def _parse_perf(stdout: str) -> tuple[str | None, dict[str, float]]:
    header = None
    timings: dict[str, float] = {}
    for line in stdout.splitlines():
        if match := _HEADER_LINE.match(line):
            header = line
        elif match := _PERF_LINE.match(line):
            timings[match["name"].strip()] = float(match["ms"])
    return header, timings


def _parse_verdicts(stdout: str) -> list[str]:
    return [line for line in stdout.splitlines() if _VERDICT_LINE.match(line)]


def _add_base_worktree(ref: str) -> Path:
    """A temporary worktree of ``ref``; remove it with :func:`_remove_worktree`."""
    tmp = tempfile.mkdtemp(prefix="hap-bench-base-")
    subprocess.run(
        ["git", "-C", str(REPO_ROOT), "worktree", "add", "--detach", tmp, ref],
        check=True,
        capture_output=True,
    )
    return Path(tmp)


def _remove_worktree(path: Path) -> None:
    subprocess.run(
        ["git", "-C", str(REPO_ROOT), "worktree", "remove", "--force", str(path)],
        check=False,
        capture_output=True,
    )


def _print_perf_table(base: dict[str, float], head: dict[str, float]) -> None:
    print(f"{'benchmark':44s} {'base ms':>9s} {'head ms':>9s} {'delta':>7s}")
    for name, b in base.items():
        if name not in head:
            continue
        h = head[name]
        delta = (h - b) / b * 100 if b else 0.0
        print(f"{name:44s} {b:9.3f} {h:9.3f} {delta:+6.1f}%")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="dev", help="git ref to compare against")
    parser.add_argument("--lights", type=int, default=150, help="accessory count")
    parser.add_argument(
        "--races", action="store_true", help="also run the v01/v03 race repros"
    )
    args = parser.parse_args()

    perf = DIRECT_DIR / "v04_perf.py"
    base_root = _add_base_worktree(args.base)
    try:
        base_header, base_perf = _parse_perf(
            _run_script(perf, base_root, [str(args.lights)])
        )
        head_header, head_perf = _parse_perf(
            _run_script(perf, REPO_ROOT, [str(args.lights)])
        )
        if base_header:
            print(f"base: {base_header.removeprefix('base: ')}")
        if head_header:
            print(f"head: {head_header.removeprefix('head: ')}")
        _print_perf_table(base_perf, head_perf)

        if args.races:
            for script in (
                DIRECT_DIR / "v01_read_race.py",
                DIRECT_DIR / "v03_restore_legacy.py",
            ):
                base_out = _parse_verdicts(_run_script(script, base_root, []))
                head_out = _parse_verdicts(_run_script(script, REPO_ROOT, []))
                print(f"\n{script.name}:")
                for b_line, h_line in zip(base_out, head_out, strict=True):
                    mark = "  " if b_line == h_line else "->"
                    print(f"  {mark} base: {b_line}")
                    print(f"  {mark} head: {h_line}")
    finally:
        _remove_worktree(base_root)


if __name__ == "__main__":
    main()
