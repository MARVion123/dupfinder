"""Deleting goes by the disk, not only by the index.

    python3 tests/test_delete_safety.py

Between a scan and a deletion lie hours or weeks in which files are edited and
removed in File Station. The index knows nothing of that: it called a copy
"present" that was long gone, and let the only remaining one be deleted.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_link_files import FAILURES, Copies, check       # noqa: E402

MODES = ("quarantine", "permanent")


def left(lib) -> list:
    return sorted(i for i, path in enumerate(lib.paths) if os.path.exists(path))


def edit(path: str) -> None:
    with open(path, "wb") as fh:
        fh.write(b"written after the scan, and nowhere else")


def main() -> int:
    base = os.path.realpath(tempfile.mkdtemp(prefix="delete-"))
    try:
        for mode in MODES:
            print("\n%s" % mode)

            lib = Copies(base, mode + "-plain", 3)
            result = lib.runner.delete_files([lib.ids[1], lib.ids[2]], mode)
            check("two of three copies go as before",
                  left(lib) == [0] and len(result["deleted"]) == 2, str(result))

            lib = Copies(base, mode + "-all", 3)
            lib.runner.delete_files(lib.ids, mode)
            check("of all three, one stays", left(lib) == [0], str(left(lib)))

            lib = Copies(base, mode + "-gone", 2)
            os.remove(lib.paths[0])
            result = lib.runner.delete_files([lib.ids[1]], mode)
            check("the last copy stays when the other one is gone",
                  left(lib) == [1] and not result["deleted"], str(result))
            check("and the message says why",
                  "no longer there" in str(result["skipped"]), str(result))

            lib = Copies(base, mode + "-other-edited", 2)
            edit(lib.paths[0])
            result = lib.runner.delete_files([lib.ids[1]], mode)
            check("and when the other one holds something else now",
                  left(lib) == [0, 1], str(result))

            lib = Copies(base, mode + "-first-gone", 3)
            os.remove(lib.paths[0])
            lib.runner.delete_files(lib.ids, mode)
            check("the one that stays is one that exists", left(lib) == [1],
                  str(left(lib)))

            lib = Copies(base, mode + "-edited", 3)
            edit(lib.paths[1])
            result = lib.runner.delete_files([lib.ids[1], lib.ids[2]], mode)
            check("a file edited since the scan is not deleted",
                  left(lib) == [0, 1] and len(result["deleted"]) == 1, str(result))

            lib = Copies(base, mode + "-simulated", 2)
            os.remove(lib.paths[0])
            result = lib.runner.delete_files([lib.ids[1]], mode, dry_run=True)
            check("a simulation says the same", not result["deleted"], str(result))

        print("\nputting files back")
        lib = Copies(base, "restore", 2)
        lib.runner.delete_files([lib.ids[1]], "quarantine")
        log = lib.db.one("SELECT id FROM actions")["id"]
        result = lib.runner.restore([log])
        check("a quarantined file returns", left(lib) == [0, 1], str(result))
        result = lib.runner.delete_files([lib.ids[1]], "quarantine")
        check("and can be deleted again", left(lib) == [0], str(result))

        lib = Copies(base, "restore-link", 2)
        lib.link(1)
        os.remove(lib.paths[1])
        log = lib.db.one("SELECT id FROM actions")["id"]
        result = lib.runner.restore([log])
        check("a link has nothing to put back, and its twin stays where it is",
              left(lib) == [0] and len(result["failed"]) == 1, str(result))
    finally:
        shutil.rmtree(base, ignore_errors=True)
    print()
    if FAILURES:
        print("%d check(s) failed: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
