"""New duplicates are read once, and proven exactly as strictly as before.

    python3 tests/test_read_once.py

The full-hash pass compares files while it hashes them, and the verify pass
takes those comparisons as its own. Deletion rests on that proof, so most of
this file is about when it must NOT be given - and about both ways of scanning
reaching the same groups on a tree full of near misses.
"""

from __future__ import annotations

import hashlib
import os
import random
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dupfinder import hashing, scanner                    # noqa: E402
from dupfinder.config import Config                       # noqa: E402
from dupfinder.db import Database                         # noqa: E402
from dupfinder.scanner import ScanEngine                  # noqa: E402

FAILURES: list[str] = []
MB = 1 << 20


def check(label: str, ok: bool, detail: str = "") -> None:
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "  <- " + detail))
    if not ok:
        FAILURES.append(label)


def write(path: str, data: bytes) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def flip(data: bytes, at: int) -> bytes:
    return data[:at] + bytes([data[at] ^ 1]) + data[at + 1:]


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def engine_for(base: str, name: str, **settings):
    config = Config(os.path.join(base, name))
    config.update(dict({"roots_allowlist": [base], "near_duplicates": False},
                       **settings))
    db = Database(config.db_path)
    return db, ScanEngine(db, config)


def scan(engine: ScanEngine, tree: str, **options) -> dict:
    engine.start(tree, options)
    engine._thread.join(60)
    return engine.status()


def groups_of(db: Database) -> list:
    """The groups of the last scan as sorted lists of paths."""
    found = {}
    for row in db.query(
            "SELECT m.group_id, f.path FROM group_members m "
            "JOIN groups g ON g.id=m.group_id JOIN files f ON f.id=m.file_id "
            "WHERE g.verified=1 AND g.scan_id=(SELECT MAX(id) FROM scans)"):
        found.setdefault(row["group_id"], []).append(row["path"])
    return sorted(sorted(paths) for paths in found.values())


class Reads:
    """Counts the bytes hashing.py reads, per file name."""

    def __init__(self, before_read=None):
        self.bytes = {}
        self.before_read = before_read

    def __enter__(self):
        reads = self

        class Counted:
            def __init__(self, path, mode="r"):
                self.path, self.fh = path, open(path, mode)

            def read(self, n=-1):
                if reads.before_read:
                    reads.before_read(self.path)
                block = self.fh.read(n)
                name = os.path.basename(self.path)
                reads.bytes[name] = reads.bytes.get(name, 0) + len(block)
                return block

            def seek(self, *a):
                return self.fh.seek(*a)

            def close(self):
                self.fh.close()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.close()

        hashing.open = Counted
        return self

    def __exit__(self, *a):
        del hashing.open


def the_function(base: str) -> None:
    print("hash_and_compare answers True only for what it has seen")
    d = os.path.join(base, "unit")
    size = 20 * MB + 17
    data = random.Random(1).randbytes(size)
    a = write(os.path.join(d, "a"), data)
    b = write(os.path.join(d, "b"), data)
    last = write(os.path.join(d, "last"), flip(data, size - 1))
    middle = write(os.path.join(d, "middle"), flip(data, 9 * MB))
    result = hashing.hash_and_compare([a, b, last, middle], size, [True] * 4)
    check("all four hashes are right",
          [r[0] for r in result] == [md5(data), md5(data),
                                     md5(flip(data, size - 1)),
                                     md5(flip(data, 9 * MB))], str(result))
    check("only the identical one is the same",
          [r[1] for r in result] == [None, True, None, None], str(result))

    short = write(os.path.join(d, "short"), data[:-1])
    longer = write(os.path.join(d, "longer"), data + b"x")
    result = hashing.hash_and_compare([a, short, longer], size, [True] * 3)
    check("a file cut off or grown is not the same",
          [r[1] for r in result] == [None, None, None], str(result))
    result = hashing.hash_and_compare([short, short], size, [True] * 2)
    check("nor are two that agree but are not the size the index says",
          result[1][1] is None, str(result))

    gone = os.path.join(d, "gone")
    result = hashing.hash_and_compare([gone, a, b], size, [True] * 3)
    check("without the first file nothing is proven, but all is hashed",
          result == [(None, None), (md5(data), None), (md5(data), None)],
          str(result))
    result = hashing.hash_and_compare([a, gone, b], size, [True] * 3)
    check("a missing one does not disturb the others",
          result == [(md5(data), None), (None, None), (md5(data), True)],
          str(result))

    with Reads() as reads:
        result = hashing.hash_and_compare([a, middle], size, [False, True])
    check("a known first file is read only as far as it matches",
          result[1] == (md5(flip(data, 9 * MB)), None)
          and reads.bytes["a"] < size, str(reads.bytes))
    with Reads() as reads:
        result = hashing.hash_and_compare([a, middle, b], size,
                                          [True, False, False])
    check("and so is any other whose hash is known",
          reads.bytes["middle"] < size and result[2] == (None, True),
          "%s %s" % (reads.bytes, result))


def same_groups(base: str) -> None:
    print("\nboth ways of scanning find the same groups")
    tree = os.path.join(base, "mixed")
    rng = random.Random(7)
    expected = []
    for g in range(12):
        # Same size and same first and last 64 KiB: only a full read tells
        # these variants apart.
        data = rng.randbytes(300_000)
        for v in range(rng.choice((1, 2, 3))):
            variant = flip(data, 150_000 + v) if v else data
            paths = [write(os.path.join(tree, "d%d" % rng.randrange(5),
                                        "g%d-v%d-%d" % (g, v, c)), variant)
                     for c in range(rng.choice((1, 2, 3, 5)))]
            if len(paths) > 1:
                expected.append(sorted(paths))
    many = rng.randbytes(200_000)
    expected.append(sorted(write(os.path.join(tree, "many", "%03d" % i), many)
                           for i in range(2 * hashing.SIDE_BY_SIDE + 5)))
    expected.sort()

    db, engine = engine_for(base, "new")
    status = scan(engine, tree)
    check("read once: exactly the expected groups", groups_of(db) == expected,
          "%s %s" % (status["state"], status["error"]))
    check("and nothing claims to come from the cache",
          status["cache_hits"] == 0, str(status["cache_hits"]))

    db, engine = engine_for(base, "old")
    scan(engine, tree, verify_bytes=False)      # hashes only, as before
    scan(engine, tree)                          # the comparison on its own
    check("hashed first, compared afterwards: the same", groups_of(db) == expected)

    # A file added next to known ones, before and after them in the listing.
    db, engine = engine_for(base, "added")
    scan(engine, tree)
    group = expected[0]
    with open(group[0], "rb") as fh:
        data = fh.read()
    added = [write(os.path.join(tree, name), data) for name in ("0-new", "zz-new")]
    scan(engine, tree)
    check("files added later join their group",
          sorted(group + added) in groups_of(db))


def bytes_read(base: str) -> None:
    print("\na new pair is read once")
    tree = os.path.join(base, "pair")
    data = os.urandom(5 * MB)
    write(os.path.join(tree, "one"), data)
    write(os.path.join(tree, "two"), data)
    db, engine = engine_for(base, "pair-db")
    with Reads() as reads:
        scan(engine, tree)
    quick = 2 * hashing.EDGE
    check("5 MiB each, plus the quick hash",
          reads.bytes == {"one": 5 * MB + quick, "two": 5 * MB + quick},
          str(reads.bytes))
    check("and proven", len(groups_of(db)) == 1)
    with Reads() as reads:
        scan(engine, tree)
    check("unchanged, it is not read again", reads.bytes == {}, str(reads.bytes))


def changed_meanwhile(base: str) -> None:
    print("\na file that changes during the scan proves nothing")
    tree = os.path.join(base, "moving")
    data = os.urandom(5 * MB)
    write(os.path.join(tree, "one"), data)
    two = write(os.path.join(tree, "two"), data)
    db, engine = engine_for(base, "moving-db")
    real = scanner.hashing.hash_and_compare

    def touched(*args, **kwargs):
        result = real(*args, **kwargs)
        write(two, flip(data, 3 * MB))      # same size, other content
        os.utime(two, (1, 1))
        return result

    scanner.hashing.hash_and_compare = touched
    try:
        scan(engine, tree)
    finally:
        scanner.hashing.hash_and_compare = real
    check("the comparison is not recorded as equal",
          not db.query("SELECT 1 FROM verify_cache WHERE same=1"))
    check("and there is no group", groups_of(db) == [], str(groups_of(db)))


def main() -> int:
    base = os.path.realpath(tempfile.mkdtemp(prefix="once-"))
    try:
        the_function(base)
        same_groups(base)
        bytes_read(base)
        changed_meanwhile(base)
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
