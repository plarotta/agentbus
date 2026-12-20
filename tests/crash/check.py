"""Kill a program at every step and check what happened. See README.md."""

import argparse
import os
import random
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ORDERS = ["ann 1", "ben 1", "ann 2"]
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


def happened(folder: Path, what: str) -> list[str]:
    """What the world saw, such as ``["ann 1", "ben 1"]`` for charges."""
    world = folder / "world"
    lines = world.read_text().splitlines() if world.exists() else []
    return [line.removeprefix(what + " ") for line in lines if line.startswith(what + " ")]


def check(program: list[str], crashes: tuple[int, ...]) -> bool:
    """Run the job with these crashes. Returns whether someone had to be asked."""
    with tempfile.TemporaryDirectory() as d:
        folder = Path(d)
        for crash_at in crashes:
            run(program, "run", folder, crash_at=crash_at)
        run(program, "run", folder)

        asked = False
        for _ in ORDERS:  # settling one order can bring up the next one
            doubts = [line.split(" ", 1) for line in run(program, "doubts", folder).splitlines()]
            if not doubts:
                break
            asked = True
            charges = happened(folder, "charge")
            for order in ORDERS:
                customer = order.split()[0]
                if not any(doubt.startswith(customer) for _, doubt in doubts):
                    assert order in charges, f"{order} was not served while another was in doubt"
            for key, order in doubts:  # a person looks up what really happened
                run(program, "settle", folder, key, "done" if order in charges else "not-done")
            run(program, "run", folder)

        assert not run(program, "doubts", folder).split(), "still in doubt after settling"
        charges = happened(folder, "charge")
        assert sorted(charges) == sorted(ORDERS), f"charges: {charges}"
        assert charges.index("ann 1") < charges.index("ann 2"), "charged out of order"
        receipts = {receipt.rsplit(" ", 1)[0] for receipt in happened(folder, "receipt")}
        keys = set(happened(folder, "receipt"))
        assert receipts == set(ORDERS) and len(keys) == len(ORDERS), f"receipts: {keys}"
        for customer, expected in (("ann", "1 2"), ("ben", "1")):
            memory = run(program, "memory", folder, customer).strip()
            assert memory == expected, f"{customer} is remembered with orders {memory!r}"
        return asked


def check_all(
    program: list[str], twice: bool = False, sample: int | None = None
) -> tuple[int, int]:
    """Crash at every step. Returns (runs, runs where someone had to be asked)."""
    with tempfile.TemporaryDirectory() as d:
        steps = int(run(program, "run", Path(d)).split()[-1])
    assert steps > 0
    plans: list[tuple[int, ...]] = [(i,) for i in range(1, steps + 1)]
    if twice:
        plans = [(i, j) for i in range(1, steps + 1) for j in range(1, steps + 1)]
    if sample is not None:
        plans = random.sample(plans, sample)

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
    parser.add_argument("--sample", type=int, help="only try this many, chosen at random")
    parser.add_argument("program", nargs="*", help="command to test (default: the Python one)")
    options = parser.parse_args()
    runs, asked = check_all(options.program or PYTHON, options.twice, options.sample)
    print(f"{runs} crash scenarios, all correct. {asked} needed someone to look up a charge.")
