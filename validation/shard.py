"""One slice of the source tests: python -B validation/shard.py SLICE SLICES [SIDE_BY_SIDE]

The slices run side by side on computers of their own, so all of them together take as long as the
slowest. When one fails, "Re-run failed jobs" in GitHub repeats only that one.

Tests are dealt out by how long they took (test-times.txt), longest first, each to the slice that has
the least to do. A class that starts something for all of its tests counts as longer in every slice
that has one of them. Each slice prints its times, so that the file can be made again."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
STARTS = 6    # seconds that a class with a setUpClass of its own needs before its first test
UNKNOWN = .2  # seconds of a test that is not in the file, and is not in such a class


def tests_in(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from tests_in(test)
        else:
            yield test


def starts(test):
    return type(test).setUpClass.__func__ is not unittest.TestCase.setUpClass.__func__


def deal(tests, slices, times):
    """The number of the slice of each test."""
    load, classes, where = [0.0] * slices, [set() for _ in range(slices)], {}
    took = {t.id(): times.get(t.id(), STARTS if starts(t) else UNKNOWN) for t in tests}
    for test in sorted(tests, key=lambda t: (-took[t.id()], t.id())):
        cost = [load[i] + (STARTS if starts(test) and type(test) not in classes[i] else 0) for i in range(slices)]
        i = cost.index(min(cost))
        load[i] = cost[i] + took[test.id()]
        classes[i].add(type(test))
        where[test.id()] = i
    return where


class Timed(unittest.TextTestResult):
    times = []

    def addDuration(self, test, elapsed):
        super().addDuration(test, elapsed)
        self.times.append((elapsed, test.id()))


def main(number, slices, side_by_side=1):
    sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
    found = tests_in(unittest.defaultTestLoader.discover(str(ROOT / "tests")))
    tests = list({t.id(): t for t in found}.values())   # one that another file imports is found twice
    file = Path(__file__).with_name("test-times.txt")
    lines = file.read_text(encoding="utf-8").splitlines() if file.exists() else []
    where = deal(tests, slices * side_by_side, {name: float(took) for name, took in map(str.split, lines)})
    if side_by_side > 1:
        return several(number, slices, side_by_side)
    # In the order they had, because unittest sets a class up again when its tests are not together.
    mine = [t for t in tests if where[t.id()] == number]
    print(f"Slice {number} of {slices}: {len(mine)} of {len(tests)} tests", flush=True)
    result = unittest.TextTestRunner(verbosity=2, resultclass=Timed).run(unittest.TestSuite(mine))
    print("::group::Times, for test-times.txt")
    for elapsed, name in sorted(Timed.times, reverse=True):
        if elapsed >= .5:
            print("time", name, round(elapsed, 1))
    print("::endgroup::")
    if not mine or result.testsRun < len(mine):   # so that a mistake in the dealing never looks like a success
        print(f"{len(mine)} tests were dealt to this slice and {result.testsRun} ran")
        return 1
    return not result.wasSuccessful()


def several(number, slices, side_by_side):
    """A slice in several processes, because most tests wait for video and need little of the computer. Each has
    folders of its own."""
    running = []
    for k in range(side_by_side):
        home = tempfile.mkdtemp(prefix=f"slice-{k}-")
        output = open(Path(home) / "output.txt", "w+", encoding="utf-8", errors="replace")
        running.append((output, subprocess.Popen([sys.executable, "-B", __file__, str(number * side_by_side + k), str(slices * side_by_side)], stdout=output,
                                                 stderr=subprocess.STDOUT, env={**os.environ, "HOME": home, "TMPDIR": home})))
    failed = 0
    for output, process in running:
        failed |= process.wait() != 0
        output.seek(0)
        print(output.read(), flush=True)
    return failed


if __name__ == "__main__":
    sys.exit(main(*map(int, sys.argv[1:4])))
