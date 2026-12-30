"""Linking instead of deleting: every path keeps its content.

    python3 tests/test_link_files.py

A scan compares each copy with the first of its group, so linking two of three
copies can meet a pair nobody has compared yet. That case ended in an error,
because the comparison was stored through a method that did not exist.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dupfinder import actions                             # noqa: E402
from dupfinder.actions import ActionRunner                # noqa: E402
from dupfinder.config import Config                       # noqa: E402
from dupfinder.db import Database                         # noqa: E402
from dupfinder.scanner import ScanEngine                  # noqa: E402

FAILURES: list[str] = []
SIZE = 200_000


def check(label: str, ok: bool, detail: str = "") -> None:
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "  <- " + detail))
    if not ok:
        FAILURES.append(label)


class Copies:
    """Identical files, scanned once."""

    def __init__(self, base: str, name: str, count: int):
        self.tree = os.path.join(base, name, "lib")
        os.makedirs(self.tree)
        self.data = os.urandom(SIZE)
        for i in range(count):
            with open(os.path.join(self.tree, "%d.bin" % i), "wb") as fh:
                fh.write(self.data)
        config = Config(os.path.join(base, name, "data"))
        config.update({"roots_allowlist": [base], "near_duplicates": False})
        self.db = Database(config.db_path)
        self.engine = ScanEngine(self.db, config)
        self.runner = ActionRunner(self.db, config)
        self.scan()
        # In the order the scan met them, which is up to the file system: the
        # first is the one the others have been compared with.
        rows = self.db.query("SELECT id, path FROM files ORDER BY id")
        self.ids = [r["id"] for r in rows]
        self.paths = [r["path"] for r in rows]

    def scan(self) -> int:
        self.engine.start(self.tree)
        self.engine._thread.join(60)
        return self.engine.status()["groups_found"]

    def link(self, *which, **kwargs) -> dict:
        try:
            return self.runner.delete_files(
                [self.ids[i] for i in which], "link", **kwargs)
        except Exception as exc:                        # noqa: BLE001
            return {"deleted": [], "skipped": [], "failed": [repr(exc)],
                    "freed_bytes": 0}

    def inodes(self) -> set:
        return {os.stat(os.path.join(self.tree, n)).st_ino
                for n in os.listdir(self.tree)}

    def intact(self) -> bool:
        for name in os.listdir(self.tree):
            with open(os.path.join(self.tree, name), "rb") as fh:
                if fh.read() != self.data:
                    return False
        return True


def main() -> int:
    base = os.path.realpath(tempfile.mkdtemp(prefix="link-"))
    try:
        print("whichever copy is kept")
        for count, keep in ((2, 0), (2, 1), (3, 0), (3, 1), (3, 2), (5, 3)):
            lib = Copies(base, "keep-%d-of-%d" % (keep, count), count)
            result = lib.link(*[i for i in range(count) if i != keep])
            check("%d copies, number %d kept" % (count, keep + 1),
                  len(result["deleted"]) == count - 1 and not result["failed"]
                  and result["freed_bytes"] == SIZE * (count - 1)
                  and len(lib.inodes()) == 1 and lib.intact()
                  and len(os.listdir(lib.tree)) == count, str(result))
            check("and the next scan has nothing left to report", lib.scan() == 0)

        print("\nwhat is not linked")
        lib = Copies(base, "simulated", 3)
        result = lib.link(0, 1, dry_run=True)
        check("nothing in a simulation",
              len(result["deleted"]) == 2 and len(lib.inodes()) == 3, str(result))

        lib = Copies(base, "all", 3)
        result = lib.link(0, 1, 2)
        check("not every copy of a group at once",
              not result["deleted"] and len(lib.inodes()) == 3, str(result))

        lib = Copies(base, "edited", 3)
        with open(lib.paths[1], "r+b") as fh:
            fh.seek(SIZE // 2)
            fh.write(b"edited since the scan")
        os.utime(lib.paths[1], (1, 1))
        with open(lib.paths[1], "rb") as fh:
            edited = fh.read()
        result = lib.link(0, 1)
        with open(lib.paths[1], "rb") as fh:
            after = fh.read()
        check("not a file edited since the scan",
              len(result["deleted"]) == 1 and len(result["skipped"]) == 1
              and after == edited, str(result))

        lib = Copies(base, "unreadable", 3)
        real = actions.files_identical
        actions.files_identical = lambda *a, **k: False     # as on a read error
        try:
            result = lib.link(0, 1)
        finally:
            actions.files_identical = real
        check("not a pair that could not be compared",
              len(result["skipped"]) >= 1, str(result))
        result = lib.link(0, 1)
        check("but the failure is not remembered as a difference",
              lib.intact() and len(lib.inodes()) == 1, str(result))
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
