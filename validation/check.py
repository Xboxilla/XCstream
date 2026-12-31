"""Run the offline source suite in a clean checkout; loopback and local tools required."""
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


def main():
    subprocess.run([sys.executable, "-IB", str(ROOT / "validation/verify_protected.py")],
                   check=True)
    sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
    if not suite.countTestCases():
        raise SystemExit("No source tests found")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        return 1
    return subprocess.call([sys.executable, "-B", str(ROOT / "packaging/test_release_verification.py")])


if __name__ == "__main__":
    sys.exit(main())
