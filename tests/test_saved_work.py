"""Finished work reaches the database, and only while it is still true.

    python3 tests/test_saved_work.py

Three ways a scan used to lose or falsify what it had already computed: a
pause during full hashing dropped up to 399 finished files, a helper returning
a small batch ended the scan with an error, and an edited file kept the
hashes of its old content in the cache.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dupfinder import hashing, scanner                    # noqa: E402
from dupfinder.config import Config                       # noqa: E402
from dupfinder.db import Database                         # noqa: E402
from dupfinder.scanner import ScanEngine                  # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "  <- " + detail))
    if not ok:
        FAILURES.append(label)


def write(path: str, data: bytes, mtime: float | None = None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def engine_for(base: str, name: str, **settings):
    config = Config(os.path.join(base, name))
    config.update(dict({"roots_allowlist": [base], "fuzzy_workers": 1,
                        "near_duplicates": False}, **settings))
    db = Database(config.db_path)
    return db, ScanEngine(db, config)


def finish(engine: ScanEngine) -> dict:
    engine._thread.join(60)
    return engine.status()


def count(db: Database, sql: str) -> int:
    return db.one(sql)[0]


class After:
    """Calls `then` once `name` in `module` has returned `n` times."""

    def __init__(self, module, name, n, then):
        self.module, self.name, self.calls = module, name, 0
        self.real = real = getattr(module, name)

        def counted(*args, **kwargs):
            result = real(*args, **kwargs)
            self.calls += 1
            if self.calls == n:
                then()
            return result
        setattr(module, name, counted)

    def undo(self):
        setattr(self.module, self.name, self.real)


def pause_keeps_work(base: str) -> None:
    print("a pause keeps every file that was finished")
    tree = os.path.join(base, "pause")
    for i in range(20):
        blob = os.urandom(200_000)
        write(os.path.join(tree, "a", "%d.bin" % i), blob)
        write(os.path.join(tree, "b", "%d.bin" % i), blob)

    for what, name, table in (
            ("partial hashes", "quick_hash", "hash_cache WHERE quick IS NOT NULL"),
            ("full hashes", "full_md5", "hash_cache WHERE md5 IS NOT NULL"),
            ("both at once", "hash_and_compare", "verify_cache"),
            ("byte comparisons", "files_identical", "verify_cache")):
        db, engine = engine_for(base, "pause-" + name,
                                verify_bytes=name != "full_md5")
        if name == "files_identical":
            # Left to do on its own when the hashes are known already.
            engine.start(tree, {"verify_bytes": False})
            finish(engine)
        after = After(hashing, name, 10, engine.pause)
        try:
            engine.start(tree)
            state = finish(engine)["state"]
        finally:
            after.undo()
        kept = count(db, "SELECT COUNT(*) FROM " + table)
        check("%s: paused with all of them saved" % what,
              state == "paused" and kept == after.calls,
              "%s, %d of %d" % (state, kept, after.calls))
        engine.resume()
        state = finish(engine)["state"]
        groups = count(db, "SELECT COUNT(*) FROM groups WHERE scan_id="
                           "(SELECT MAX(id) FROM scans)")
        check("%s: and the resumed scan finds all pairs" % what,
              state == "done" and groups == 20, "%s, %d" % (state, groups))


def pause_near_duplicates(base: str) -> None:
    print("\nthe near-duplicate pass does not finish a whole batch first")
    tree = os.path.join(base, "slow")
    for i in range(300):
        write(os.path.join(tree, "%03d.bin" % i), os.urandom(5000 + i))

    def slow(_job):
        time.sleep(0.05)
        return "3:signature:sig", None, None

    real, real_cpus = scanner._fuzzy_job, scanner._cpu_count
    scanner._fuzzy_job = slow
    try:
        for cpus, how in ((1, "on one core"), (3, "with workers")):
            scanner._cpu_count = lambda: cpus
            db, engine = engine_for(base, "slow-%d" % cpus, near_duplicates=True)
            engine.start(tree)
            while engine.status()["phase"] != "fuzzy" or engine.status()["done"] < 5:
                time.sleep(0.01)
            engine.pause()
            asked = time.time()
            state = finish(engine)
            took = time.time() - asked
            kept = count(db, "SELECT COUNT(*) FROM hash_cache WHERE fuzzy IS NOT NULL")
            # A whole batch would be 13 seconds on one core, 6 on two.
            check("%s: stops at once" % how,
                  state["state"] == "paused" and took < 2 and kept < 100,
                  "%s after %.1f s, %d files" % (state["state"], took, kept))
            check("%s: and every counted file is saved" % how,
                  kept == state["done"], "%d of %d" % (kept, state["done"]))
    finally:
        scanner._fuzzy_job, scanner._cpu_count = real, real_cpus


def saved_while_running(base: str) -> None:
    print("\na power cut finds the results on disk, not in memory")
    db, engine = engine_for(base, "running", verify_bytes=False)
    seen = []
    real = scanner.SAVE_SECONDS
    scanner.SAVE_SECONDS = 0
    after = After(hashing, "full_md5", 10, lambda: seen.append(
        count(db, "SELECT COUNT(*) FROM hash_cache WHERE md5 IS NOT NULL")))
    try:
        engine.start(os.path.join(base, "pause"))
        finish(engine)
    finally:
        after.undo()
        scanner.SAVE_SECONDS = real
    check("nine of ten are written when the tenth is done", seen == [9], str(seen))


def small_helper_batch(base: str) -> None:
    print("\na helper may return a handful of files")
    tree = os.path.join(base, "helped")
    # One full chunk, in which the helper proves itself, and a short one whose
    # two-percent sample rounds down to nothing.
    for i in range(scanner.FUZZY_CHUNK + 14):
        write(os.path.join(tree, "%03d.bin" % i), os.urandom(5000 + i))
    db, engine = engine_for(base, "helper", near_duplicates=True,
                            helpers_enabled=True)
    stop = threading.Event()

    def helper():
        while not stop.is_set():
            job_id, job = engine.helpers.claim("test")
            if job_id is None:
                time.sleep(0.005)
                continue
            engine.helpers.submit(job_id, hashing.fuzzy_hash(
                job["path"], job["size"], None, job["max_bytes"]))

    threading.Thread(target=helper, daemon=True).start()
    while not engine.helpers.active():
        time.sleep(0.005)
    try:
        engine.start(tree)
        status = finish(engine)
    finally:
        stop.set()
    check("the scan runs to the end", status["state"] == "done", str(status["error"]))
    signed = count(db, "SELECT COUNT(*) FROM files WHERE fuzzy IS NOT NULL")
    check("with a signature for every file", signed == scanner.FUZZY_CHUNK + 14,
          str(signed))


def edited_file(base: str) -> None:
    print("\nan edited file does not inherit the hashes of its old content")
    tree = os.path.join(base, "edited")
    old, new = os.urandom(200_000), os.urandom(200_000)
    write(os.path.join(tree, "a.bin"), old, 1_500_000_000)
    write(os.path.join(tree, "b.bin"), old, 1_500_000_000)
    write(os.path.join(tree, "c.bin"), new, 1_500_000_000)
    db, engine = engine_for(base, "edit", near_duplicates=True)
    engine.start(tree)
    finish(engine)
    write(os.path.join(tree, "a.bin"), new, 1_600_000_000)
    engine.start(tree)
    finish(engine)

    row = db.one("SELECT * FROM hash_cache WHERE path LIKE '%a.bin'")
    path = os.path.join(tree, "a.bin")
    check("its MD5 is the one of what it holds now",
          row["md5"] == hashing.full_md5(path), str(row["md5"]))
    names = [r["name"] for r in db.query(
        "SELECT f.name FROM group_members m JOIN groups g ON g.id=m.group_id "
        "JOIN files f ON f.id=m.file_id WHERE g.scan_id=2 AND g.kind='exact' "
        "ORDER BY f.name")]
    check("and its new twin is found", names == ["a.bin", "c.bin"], str(names))

    db.cache_put("/x", 10, 1.0, md5="m", fuzzy="f", dhash="d", taken_at=5.0)
    db.cache_put("/x", 10, 1.0, quick="q")
    row = db.one("SELECT * FROM hash_cache WHERE path='/x'")
    check("an unchanged file keeps what is already known",
          (row["quick"], row["md5"], row["fuzzy"], row["dhash"], row["taken_at"])
          == ("q", "m", "f", "d", 5.0), str(tuple(row)))
    db.cache_put_many([("/x", 10, 2.0, "q2")])
    row = db.one("SELECT * FROM hash_cache WHERE path='/x'")
    check("a changed one keeps nothing",
          (row["quick"], row["md5"], row["fuzzy"], row["dhash"], row["taken_at"])
          == ("q2", None, None, None, None), str(tuple(row)))


def main() -> int:
    base = os.path.realpath(tempfile.mkdtemp(prefix="saved-"))
    try:
        pause_keeps_work(base)
        pause_near_duplicates(base)
        saved_while_running(base)
        small_helper_batch(base)
        edited_file(base)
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
