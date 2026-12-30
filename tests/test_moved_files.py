"""A renamed folder is recognised, and anything doubtful is computed again.

    python3 tests/test_moved_files.py

Recognition only saves time. Whatever it gets wrong would stay in the cache
for good, so every rule that refuses a file has a case here that breaks only
that rule.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dupfinder import hashing, scanner                    # noqa: E402
from dupfinder.config import Config                       # noqa: E402
from dupfinder.db import Database                         # noqa: E402
from dupfinder.scanner import ScanEngine                  # noqa: E402

FAILURES: list[str] = []
WHEN = 1_500_000_000


def check(label: str, ok: bool, detail: str = "") -> None:
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "  <- " + detail))
    if not ok:
        FAILURES.append(label)


class Library:
    """A folder with files in it, its database, and what a scan computes."""

    def __init__(self, base: str, name: str, files: int = 3):
        self.base = os.path.join(base, name)
        self.tree = os.path.join(self.base, "lib")
        os.makedirs(self.tree)
        for i in range(files):
            self.write("Urlaub/%d.bin" % i, os.urandom(20_000 + i))
        config = Config(os.path.join(self.base, "data"))
        config.update({"roots_allowlist": [base], "fuzzy_workers": 1})
        self.db = Database(config.db_path)
        self.engine = ScanEngine(self.db, config)
        self.scan()

    def path(self, name: str) -> str:
        return os.path.join(self.tree, name)

    def write(self, name: str, data: bytes) -> str:
        path = self.path(name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        os.utime(path, (WHEN, WHEN))
        return path

    def rename(self, old: str, new: str) -> None:
        os.makedirs(os.path.dirname(self.path(new)), exist_ok=True)
        os.rename(self.path(old), self.path(new))

    def scan(self) -> list:
        """Scans, and returns the names whose signature was computed."""
        computed = []
        real = scanner._fuzzy_job

        def job(item):
            computed.append(os.path.relpath(item[0], self.tree))
            return real(item)

        scanner._fuzzy_job = job
        try:
            self.engine.start(self.tree)
            self.engine._thread.join(60)
        finally:
            scanner._fuzzy_job = real
        status = self.engine.status()
        if status["state"] != "done":
            check("scan of %s" % self.base, False, str(status["error"]))
        return sorted(computed)

    def wrong(self) -> list:
        """Files of the last scan whose stored signature is not their own."""
        return [r["path"] for r in self.db.query(
            "SELECT path, size, fuzzy FROM files WHERE status='present' "
            "AND scan_id=(SELECT MAX(id) FROM scans)")
            if r["fuzzy"] != hashing.fuzzy_hash(
                r["path"], r["size"], None,
                self.engine.config["fuzzy_max_bytes"])]


def recognised(base: str) -> None:
    print("what is recognised")
    lib = Library(base, "folder")
    lib.rename("Urlaub", "!Urlaub")
    check("a renamed folder costs nothing", lib.scan() == [])
    check("and every signature is the right one", lib.wrong() == [], str(lib.wrong()))
    lib.rename("!Urlaub", "2020/Urlaub TODO")
    check("nor does moving it on", lib.scan() == [])
    lib.rename("2020/Urlaub TODO", "Urlaub")
    check("nor back again", lib.scan() == [])
    check("still right", lib.wrong() == [], str(lib.wrong()))
    lib.rename("Urlaub/0.bin", "Urlaub/Strand.bin")
    check("a single renamed file", lib.scan() == [])

    lib = Library(base, "reboot")
    lib.db.execute("UPDATE files SET dev=dev+1")
    lib.rename("Urlaub", "!Urlaub")
    check("another device number, as after a restart, same names", lib.scan() == [])

    lib = Library(base, "resumed")
    lib.db.execute("UPDATE scans SET state='paused'")
    lib.rename("Urlaub", "!Urlaub")
    computed = []
    real = scanner._fuzzy_job
    scanner._fuzzy_job = lambda item: (computed.append(item[0]), real(item))[1]
    try:
        lib.engine.resume()
        lib.engine._thread.join(60)
    finally:
        scanner._fuzzy_job = real
    check("a rename while the scan was paused", computed == [], str(computed))


def refused(base: str) -> None:
    print("\nwhat is computed again")
    lib = Library(base, "both")
    lib.db.execute("UPDATE files SET dev=dev+1")
    lib.rename("Urlaub/0.bin", "Urlaub/other.bin")
    check("other device number and other name", lib.scan() == ["Urlaub/other.bin"])

    lib = Library(base, "mtime")
    lib.rename("Urlaub/0.bin", "Urlaub/x.bin")
    os.utime(lib.path("Urlaub/x.bin"), (WHEN + 1, WHEN + 1))
    check("other mtime", lib.scan() == ["Urlaub/x.bin"])

    lib = Library(base, "extension")
    lib.rename("Urlaub/0.bin", "Urlaub/0.dat")
    check("other extension", lib.scan() == ["Urlaub/0.dat"])

    lib = Library(base, "copy")
    shutil.copy2(lib.path("Urlaub/0.bin"), lib.path("copy.bin"))
    os.remove(lib.path("Urlaub/0.bin"))
    # A copy normally gets an inode of its own; some file systems hand the
    # number of the deleted file straight out again.
    computed = lib.scan()
    check("a copy is never given a wrong signature",
          computed in (["copy.bin"], []) and lib.wrong() == [], str(computed))

    lib = Library(base, "exists")
    lib.rename("Urlaub/0.bin", "Urlaub/x.bin")
    lib.write("Urlaub/0.bin", os.urandom(20_005))
    check("something else at the old path",
          "Urlaub/x.bin" in lib.scan() and lib.wrong() == [], str(lib.wrong()))

    # From here on the disk cannot be made to produce the case on demand, so
    # the index is told that two files are one: a reused inode.
    lib = Library(base, "claimed")
    lib.write("Urlaub/0.bin", os.urandom(20_000))
    lib.scan()
    inode = os.stat(lib.path("Urlaub/0.bin")).st_ino
    lib.rename("Urlaub/0.bin", "a/0.bin")
    lib.write("b/0.bin", os.urandom(20_000))
    real_flush = ScanEngine._flush_files

    def flush(self, batch):
        real_flush(self, batch)
        self.db.execute("UPDATE files SET inode=? WHERE name='0.bin'", (inode,))

    ScanEngine._flush_files = flush
    try:
        computed = lib.scan()
    finally:
        ScanEngine._flush_files = real_flush
    check("two files claiming one old path",
          computed == ["a/0.bin", "b/0.bin"], str(computed))
    check("both are right", lib.wrong() == [], str(lib.wrong()))

    lib = Library(base, "disagree", files=0)
    lib.write("p/one.bin", os.urandom(20_000))
    lib.write("p/two.bin", os.urandom(20_000))
    lib.write("p/third.bin", os.urandom(20_001))    # one file has no partner
    lib.scan()
    inode = os.stat(lib.path("p/one.bin")).st_ino
    lib.db.execute("UPDATE files SET inode=? WHERE name<>'third.bin'", (inode,))
    lib.db.execute("UPDATE hash_cache SET quick=NULL")
    lib.rename("p/one.bin", "p/new.bin")
    os.remove(lib.path("p/two.bin"))
    check("two old paths that disagree", lib.scan() == ["p/new.bin"])

    lib = Library(base, "quick")
    lib.db.execute("UPDATE hash_cache SET quick='something else' "
                   "WHERE path LIKE '%/0.bin'")
    lib.rename("Urlaub", "!Urlaub")
    check("a quick hash that does not fit", lib.scan() == ["!Urlaub/0.bin"])


def proof_is_taken_anew(base: str) -> None:
    print("\nwhat may be deleted was read under its present path")
    lib = Library(base, "proof", files=0)
    data = os.urandom(300_000)
    lib.write("Urlaub/a.bin", data)
    lib.write("Urlaub/b.bin", data)
    lib.scan()
    lib.rename("Urlaub", "!Urlaub")
    read = []
    real = hashing.hash_and_compare

    def watched(paths, *args, **kwargs):
        read.extend(os.path.relpath(p, lib.tree) for p in paths)
        return real(paths, *args, **kwargs)

    hashing.hash_and_compare = watched
    try:
        lib.scan()
    finally:
        hashing.hash_and_compare = real
    check("both files are read and compared again",
          sorted(read) == ["!Urlaub/a.bin", "!Urlaub/b.bin"], str(read))

    # Same inode, size and mtime, other bytes: the worst case for recognition.
    lib.rename("!Urlaub", "Urlaub 2")
    with open(lib.path("Urlaub 2/b.bin"), "r+b") as fh:
        fh.seek(150_000)
        fh.write(b"changed")
    os.utime(lib.path("Urlaub 2/b.bin"), (WHEN, WHEN))
    lib.scan()
    check("a secretly changed copy is not offered as identical",
          lib.db.one("SELECT COUNT(*) FROM groups WHERE kind='exact' AND "
                     "scan_id=(SELECT MAX(id) FROM scans)")[0] == 0)


def main() -> int:
    base = os.path.realpath(tempfile.mkdtemp(prefix="moved-"))
    try:
        recognised(base)
        refused(base)
        proof_is_taken_anew(base)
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
