"""Kill a program at every step and check what happened. See README.md."""

import argparse
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PYTHON = [sys.executable, str(Path(__file__).parent / "program.py")]


def run(program: list[str], command: str, folder: Path, *args: str, crash_at: int = 0) -> str:
    result = subprocess.run(
        [*program, command, str(folder), *args],
        env={**os.environ, "CRASH_AT": str(crash_at)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != (9 if crash_at else 0) and not (crash_at and result.returncode == 0):
        raise AssertionError(f"exit code {result.returncode}\n{result.stderr}")
    return result.stdout


def charges(folder: Path) -> int:
    world = folder / "world"
    return world.read_text().splitlines().count("charge") if world.exists() else 0


def check(program: list[str], crashes: tuple[int, ...]) -> bool:
    """Run the job with these crashes. Returns whether someone had to be asked."""
    with tempfile.TemporaryDirectory() as d:
        folder = Path(d)
        for crash_at in crashes:
            run(program, "run", folder, crash_at=crash_at)
        run(program, "run", folder)

        before = charges(folder)
        doubts = run(program, "doubts", folder).split()
        assert before <= 1, f"charged {before} times"
        assert before == 1 or doubts, "the charge was lost without a trace"
        for key in doubts:  # a person looks up what really happened
            run(program, "settle", folder, key, "done" if before else "not-done")
        run(program, "run", folder)

        assert not run(program, "doubts", folder).split(), "still in doubt after settling"
        assert charges(folder) == 1, f"charged {charges(folder)} times"
        receipts = {line for line in (folder / "world").read_text().splitlines()} - {"charge"}
        assert len(receipts) == 1, f"{len(receipts)} different receipts"
        return bool(doubts)


def check_all(program: list[str], twice: bool = False) -> tuple[int, int]:
    """Crash at every step. Returns (runs, runs where someone had to be asked)."""
    with tempfile.TemporaryDirectory() as d:
        steps = int(run(program, "run", Path(d)).split()[-1])
    assert steps > 0
    plans: list[tuple[int, ...]] = [(i,) for i in range(1, steps + 1)]
    if twice:
        plans += [(i, j) for i in range(1, steps + 1) for j in range(1, steps + 1)]

    def one(plan: tuple[int, ...]) -> bool:
        try:
            return check(program, plan)
        except AssertionError as e:
            raise AssertionError(f"crash at step {plan} of {steps}: {e}") from None

    with ThreadPoolExecutor(os.cpu_count()) as pool:
        asked = list(pool.map(one, plans))
    return len(plans), sum(asked)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--twice", action="store_true", help="also crash during recovery")
    parser.add_argument("program", nargs="*", help="command to test (default: the Python one)")
    options = parser.parse_args()
    runs, asked = check_all(options.program or PYTHON, options.twice)
    print(f"{runs} crash scenarios: one charge and one receipt in each. {asked} needed an answer.")
