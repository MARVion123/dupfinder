"""Does a paused comparison carry on where it stopped?

    python3 tests/test_compare_resume.py

Comparing 1.6 million pictures takes hours on a NAS, and a pause used to throw
all of it away: every other pass leaves its hashes on disk, this one left
nothing. Two claims to settle. What was compared is not compared again, and
the result is exactly that of a run nobody interrupted.
"""

from __future__ import annotations

import os
import random
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dupfinder import hashing, nearest, scanner           # noqa: E402
from dupfinder.config import Config                       # noqa: E402
from dupfinder.db import Database                         # noqa: E402
from dupfinder.hashing import Cancelled                   # noqa: E402
from dupfinder.scanner import ScanEngine                  # noqa: E402
from dupfinder.server import App                          # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "  <- " + detail))
    if not ok:
        FAILURES.append(label)


def sig(value, frames):
    parts = ["%016x" % ((value >> (64 * k)) & (2**64 - 1)) for k in range(frames)]
    return parts[0] if frames == 1 else ":".join(["v1"] + parts)


def population(rng):
    """Pictures and films: strangers, near copies, chains and equal hashes."""
    info = {}
    for frames in (1, 3):
        bits = 64 * frames
        values = [rng.getrandbits(bits) for _ in range(120)]
        for _ in range(120):
            value = rng.choice(values)
            for k in rng.sample(range(bits), rng.randint(0, 9 * frames)):
                value ^= 1 << k
            values.append(value)
        for value in values:
            info[len(info) + 1] = {"dhash": sig(value, frames)}
    return info


class Watch:
    """Stands in for nearest.similar_pairs: counts, and pauses on request."""

    def __init__(self):
        self.real = nearest.similar_pairs
        self.at = None          # call this...
        self.act = None         # ...when that many were measured
        self.measured = 0
        self.skips = []

    def __call__(self, values, frames, floor, tick=None, skip=0):
        self.skips.append(skip)

        def counting(done, total):
            if self.at is not None and self.measured >= self.at:
                self.at = None
                self.act()
            tick(done, total)
            self.measured += 1

        return self.real(values, frames, floor, counting, skip)


def outcome(links):
    return links.best, {frozenset(m) for m in links.groups()}


def wait(eng, seconds=60):
    end = time.time() + seconds
    while eng.is_running() and time.time() < end:
        time.sleep(0.02)
    return eng.status()


def groups(db, scan_id):
    found = {}
    for row in db.query(
            "SELECT m.group_id g, f.name n, m.similarity s FROM group_members m "
            "JOIN files f ON f.id=m.file_id JOIN groups x ON x.id=m.group_id "
            "WHERE x.scan_id=?", (scan_id,)):
        found.setdefault(row["g"], []).append((row["n"], row["s"]))
    return sorted(sorted(g) for g in found.values())


def saved_rows(db):
    return db.one("SELECT COUNT(*) AS n FROM compare_progress")["n"]


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="compare-resume-")
    keep = nearest.similar_pairs, nearest.BLOCK, hashing.image_dhash, \
        hashing.pillow_available, scanner.COMPARE_SAVE_SECONDS
    watch = nearest.similar_pairs = Watch()
    try:
        cfg = Config(os.path.join(tmp, "data"))
        cfg.update({"roots_allowlist": [tmp], "ctph_min_size": 1 << 40})
        db = Database(cfg.db_path)
        eng = ScanEngine(db, cfg)

        print("\npaused again and again, at any point, the answer is the same")
        wrong = twice = pauses = 0
        for seed in range(12):
            rng = random.Random(seed)
            nearest.BLOCK = rng.choice((7, 50, 64, 32768))
            info = population(rng)
            ids = list(info)
            ctph = {tuple(sorted(rng.sample(ids, 2))): rng.randint(70, 98)
                    for _ in range(20 if seed % 2 else 0)}
            watch.measured, watch.at = 0, None
            plain = scanner._Links(dict(ctph))
            eng._set(scan_id=None)
            eng._compare_perceptual(info, 70, plain)
            needed = watch.measured

            eng._set(scan_id=1000 + seed)
            watch.measured = 0
            while True:
                # A resume starts with nothing in memory, and the files come
                # back in another order than the workers delivered them in.
                rng.shuffle(ids)
                links = scanner._Links(dict(ctph))

                def pause():
                    eng._paused = True
                    eng._cancel.set()

                watch.at = watch.measured + rng.randint(1, needed // 3)
                watch.act = pause
                try:
                    eng._compare_perceptual({i: info[i] for i in ids}, 70, links)
                    break
                except Cancelled:
                    pauses += 1
                finally:
                    eng._cancel.clear()
                    eng._paused = False
            wrong += outcome(links) != outcome(plain)
            twice += watch.measured != needed
        check("same groups, same scores", not wrong, "%d of 12 differ" % wrong)
        check("and nothing measured twice", not twice, "%d of 12" % twice)
        check("after %d pauses" % pauses, pauses >= 24)

        print("\na position is only used for the hashes it belongs to")
        nearest.BLOCK = 50
        watch.at = None
        rng = random.Random(99)
        info = population(rng)
        eng._set(scan_id=2000)
        eng._compare_perceptual(info, 70, scanner._Links({}))

        def skipped(changed, threshold=70, ctph=None):
            del watch.skips[:]
            eng._compare_perceptual(changed, threshold, scanner._Links(ctph or {}))
            # Put the original position back for the next question.
            skips = list(watch.skips)
            eng.db.drop_compare_progress(2000)
            eng._compare_perceptual(info, 70, scanner._Links({}))
            return [bool(s) for s in skips]

        check("unchanged: pictures and films are both carried on",
              skipped(info) == [True, True])
        check("one picture more: pictures start over, films do not",
              skipped({**info, 9999: {"dhash": sig(12345, 1)}}) == [False, True])
        fewer = dict(info)
        del fewer[1]
        check("one picture fewer: the same", skipped(fewer) == [False, True])
        check("another threshold: both start over",
              skipped(info, 95) == [False, False])
        check("other byte-hash matches: pictures start over",
              skipped(info, 70, {(1, 2): 80}) == [False, True])

        print("\na position that cannot be written does not end the scan")
        real_execute = db.execute

        def full_disk(sql, *args):
            if "compare_progress" in sql:
                raise scanner.sqlite3.OperationalError("disk is full")
            return real_execute(sql, *args)

        db.execute = full_disk
        try:
            eng._set(scan_id=3000)
            links = scanner._Links({})
            eng._compare_perceptual(info, 70, links)
            reference = scanner._Links({})
            eng._set(scan_id=None)
            eng._compare_perceptual(info, 70, reference)
            check("same answer", outcome(links) == outcome(reference))
        finally:
            db.execute = real_execute
        db.execute("DELETE FROM compare_progress")
        eng._set(scan_id=None)

        # ---- a whole scan ------------------------------------------------
        # The pictures are made up, and so is their hash: it is read from the
        # first bytes of the file.
        def fake_dhash(path, *_args):
            with open(path, "rb") as fh:
                return fh.read(16).decode()

        hashing.image_dhash = fake_dhash
        hashing.pillow_available = lambda: True
        tree = os.path.join(tmp, "tree")
        os.makedirs(tree)
        rng = random.Random(5)
        values = [rng.getrandbits(64) for _ in range(300)]
        values += [v ^ 5 for v in values[:60]]
        for n, value in enumerate(values):
            with open(os.path.join(tree, "p%04d.jpg" % n), "wb") as fh:
                fh.write(sig(value, 1).encode() + os.urandom(5000 + n))

        watch.at, watch.measured = None, 0
        first = eng.start(tree)
        wait(eng)
        whole = watch.measured
        expected = groups(db, first)
        print("\na whole scan, paused and resumed")
        check("60 pairs without a pause", len(expected) == 60,
              str(len(expected)))
        check("a finished scan leaves no position behind", saved_rows(db) == 0)

        watch.measured, watch.at, watch.act = 0, whole // 2, eng.pause
        second = eng.start(tree)
        state = wait(eng)["state"]
        check("paused half way", state == "paused" and watch.measured == whole // 2,
              "%s after %d of %d" % (state, watch.measured, whole))
        # Another engine, as after a restart of the service.
        db = Database(cfg.db_path)
        eng = ScanEngine(db, cfg)
        eng.resume(second)
        state = wait(eng)["state"]
        check("resumed to the end", state == "done", str(eng.status()["error"]))
        check("only the other half was compared", watch.measured == whole,
              "%d of %d" % (watch.measured, whole))
        check("with the same groups", groups(db, second) == expected)
        check("and no position left behind", saved_rows(db) == 0)

        print("\nno pause at all: the service just dies")
        scanner.COMPARE_SAVE_SECONDS = 0

        class Died(BaseException):
            pass

        def die():
            raise Died()

        # Reports come at most once a second; here every 256th does.
        real_time = scanner.time.time
        ahead = [0.0]

        def racing():
            ahead[0] += 1
            return real_time() + ahead[0]

        watch.measured, watch.at, watch.act = 0, 300, die
        scanner.time.time = racing
        hook, threading.excepthook = threading.excepthook, lambda _a: None
        try:
            third = eng.start(tree)
            while eng.is_running():
                time.sleep(0.02)
        finally:
            scanner.time.time = real_time
            threading.excepthook = hook
        row = db.one("SELECT done FROM compare_progress WHERE scan_id=?", (third,))
        check("the last save is there", bool(row) and row["done"] == 256,
              str(row and row["done"]))
        cfg.update({"resume_on_start": True})
        del watch.skips[:]
        app = App(cfg)              # the service starting again
        state = wait(app.scanner)["state"]
        check("the restarted service carries on from it",
              state == "done" and watch.skips == [256],
              "%s, %s" % (state, watch.skips))
        check("with the same groups", groups(app.db, third) == expected)

        print("\na position goes when its scan does")
        for what, end in (
                ("stopped", lambda i: app.scanner.cancel()),
                ("paused, then discarded", lambda i: app.scanner.pause())):
            watch.measured, watch.at = 0, 300
            watch.act = lambda: end(0)
            app.scanner.start(tree)
            wait(app.scanner)
            if "discarded" in what:
                check("a paused scan has one", saved_rows(app.db) == 1)
                app.api_scan_discard({})
            check(what, saved_rows(app.db) == 0)
        app.db.execute("INSERT INTO compare_progress VALUES(1,'images','x',1,'','','')")
        app.db.clear(keep_cache=True)
        check("database emptied", saved_rows(app.db) == 0)
    finally:
        (nearest.similar_pairs, nearest.BLOCK, hashing.image_dhash,
         hashing.pillow_available, scanner.COMPARE_SAVE_SECONDS) = keep
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILURES:
        print("%d check(s) failed: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
