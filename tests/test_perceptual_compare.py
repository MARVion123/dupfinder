"""Checks on the image and video comparison.

    python3 tests/test_perceptual_compare.py

The comparison used to stop at the 2,400 largest files and say nothing about
the others. Two claims to settle: that a match is found wherever in the library
it sits, and that the fast comparison which made this affordable answers
exactly what the plain pair-by-pair loop answered.
"""

from __future__ import annotations

import os
import random
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dupfinder import hashing, scanner                    # noqa: E402
from dupfinder.config import Config                       # noqa: E402
from dupfinder.db import Database                         # noqa: E402
from dupfinder.hashing import Cancelled                   # noqa: E402
from dupfinder.scanner import ScanEngine                  # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "  <- " + detail))
    if not ok:
        FAILURES.append(label)


def flip(value, count, rng, bits):
    for k in rng.sample(range(bits), count):
        value ^= 1 << k
    return value


def signature(value, frames):
    if frames == 1:
        return "%016x" % value
    return ":".join(["v1"] + ["%016x" % ((value >> (64 * (frames - 1 - k))) & (2**64 - 1))
                              for k in range(frames)])


def library(db, sigs, ext):
    """A finished index whose hashes are all cached, so nothing is decoded."""
    scan_id = db.execute(
        "INSERT INTO scans(root,options,state,started_at) VALUES('/v','{}','done',0)"
    ).lastrowid
    files, cache = [], []
    for n, sig in enumerate(sigs):
        path = "/v/%d-%06d%s" % (scan_id, n, ext)
        size = 900_000_000 - n * 1000           # largest first
        files.append((scan_id, path, "/v", os.path.basename(path), ext, size, 1.0))
        cache.append((path, size, 1.0, None, None, None, sig, None))
    db.executemany("INSERT INTO files(scan_id,path,parent,name,ext,size,mtime) "
                   "VALUES(?,?,?,?,?,?,?)", files)
    db.cache_put_many(cache)
    return scan_id


def near_groups(eng, db, scan_id, threshold=70):
    near = eng._fuzzy_pass(scan_id, [], {"near_threshold": threshold,
                                         "image_similarity": True})
    eng._build_groups(scan_id, [], near)
    found = {}
    for row in db.query(
            """SELECT m.group_id AS g, f.name, m.similarity AS s
               FROM group_members m JOIN files f ON f.id=m.file_id
               WHERE f.scan_id=?""", (scan_id,)):
        found.setdefault(row["g"], []).append((row["name"], row["s"]))
    return sorted(sorted(members) for members in found.values())


def reference(info, threshold, pairs):
    """The loop this replaced, word for word, minus the line that cut it off."""
    images = [fid for fid, m in info.items() if m["dhash"]]
    for i in range(len(images)):
        a = images[i]
        for j in range(i + 1, len(images)):
            b = images[j]
            key = (min(a, b), max(a, b))
            if key in pairs:
                continue
            sig_a, sig_b = info[a]["dhash"], info[b]["dhash"]
            if hashing.is_video_signature(sig_a) or hashing.is_video_signature(sig_b):
                score = hashing.video_compare(sig_a, sig_b)
                floor = max(threshold, 80)
            else:
                score = hashing.dhash_similarity(sig_a, sig_b)
                floor = max(threshold, 88)
            if score >= floor:
                pairs[key] = score


def reference_answer(info, threshold, ctph):
    pairs = dict(ctph)
    reference(info, threshold, pairs)
    uf = scanner._UnionFind()
    best = {}
    for (a, b), score in pairs.items():
        uf.union(a, b)
        best[a] = max(best.get(a, 0), score)
        best[b] = max(best.get(b, 0), score)
    return pairs, best, {frozenset(m) for m in uf.groups().values()}


def population(rng):
    """Images and videos: strangers, copies at every distance up to and past
    the limit, chains, identical hashes, and frames that are nearly flat."""
    info, fid = {}, 0
    for frames, reach, strangers in ((1, 12, 150), (3, 50, 200)):
        bits = 64 * frames
        values = [rng.getrandbits(bits) for _ in range(strangers)]
        for _ in range(120):
            values.append(flip(rng.choice(values), rng.randint(0, reach), rng, bits))
        values += [0] * 5 + [flip(0, rng.randint(1, 6), rng, bits) for _ in range(15)]
        for value in values:
            fid += 1
            info[fid] = {"dhash": signature(value, frames)}
    ids = list(info)
    rng.shuffle(ids)
    for fid in ids[:10]:
        info[fid + 10_000] = {"dhash": None}    # a file with no hash at all
    return {fid: info.get(fid, {"dhash": None}) for fid in ids}


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="perceptual-")
    saved = hashing.ffmpeg_available, hashing.pillow_available
    # Neither is needed: every hash comes out of the cache. Without them the
    # pass would skip the comparison and this file would test nothing.
    hashing.ffmpeg_available = hashing.pillow_available = lambda: True
    try:
        cfg = Config(os.path.join(tmp, "data"))
        cfg.update({"ctph_min_size": 1 << 40})  # perceptual hashes only
        db = Database(cfg.db_path)
        eng = ScanEngine(db, cfg)
        rng = random.Random(7)

        for frames, ext, what in ((3, ".mp4", "videos"), (1, ".jpg", "images")):
            print("\na library of 2,600 %s" % what)
            values = [rng.getrandbits(64 * frames) for _ in range(2600)]
            values[10] = flip(values[5], 3, rng, 64 * frames)
            values[2500] = flip(values[20], 3, rng, 64 * frames)
            values[2599] = flip(values[2450], 3, rng, 64 * frames)
            scan_id = library(db, [signature(v, frames) for v in values], ext)
            got = {tuple(int(name[-10:-4]) for name, _s in g)
                   for g in near_groups(eng, db, scan_id)}
            check("a pair among the largest files is found", (5, 10) in got, str(got))
            check("a pair reaching past the 2,400th file is found",
                  (20, 2500) in got, str(got))
            check("a pair entirely past it is found", (2450, 2599) in got, str(got))
            check("and nothing else", len(got) == 3, str(got))

        if not hasattr(eng, "_compare_perceptual"):
            return 1                            # the version before the change

        print("\nthe same answers as the pair-by-pair loop")
        from dupfinder import nearest
        block = nearest.BLOCK
        wrong = {"pairs": 0, "best": 0, "groups": 0}
        matches = rounds = 0
        try:
            for seed in range(5):
                rng = random.Random(seed)
                info = population(rng)
                ids = list(info)
                # Some files matched by byte hash too, a few of them the same
                # pairs the perceptual hash finds: those keep the byte score.
                near, _best, _groups = reference_answer(info, 70, {})
                ctph = {key: rng.randint(70, 98)
                        for key in rng.sample(sorted(near), min(60, len(near)))}
                for _ in range(15):
                    a, b = sorted(rng.sample(ids, 2))
                    ctph[(a, b)] = rng.randint(70, 98)
                for threshold in (70, 93, 100):
                    # Small blocks, so that pairs across blocks get their turn.
                    nearest.BLOCK = rng.choice((7, 64, 100, block))
                    pairs, best, groups = reference_answer(info, threshold, ctph)
                    links = scanner._Links(dict(ctph))
                    eng._compare_perceptual(info, threshold, links)
                    wrong["pairs"] += sum(
                        links.score(a, b) != pairs.get((min(a, b), max(a, b)), 0)
                        for n, a in enumerate(ids) for b in ids[n + 1:])
                    wrong["best"] += links.best != best
                    wrong["groups"] += {frozenset(m) for m in links.groups()} != groups
                    matches += len(pairs)
                    rounds += 1
        finally:
            nearest.BLOCK = block
        print("    %d populations, %d matching pairs" % (rounds, matches))
        check("every pair has the same score", not wrong["pairs"], str(wrong))
        check("every file has the same best score", not wrong["best"], str(wrong))
        check("the groups are the same", not wrong["groups"], str(wrong))

        print("\na match right at the limit counts, one bit further does not")
        for frames, bits, floor in ((1, 64, 88), (3, 192, 80)):
            for _ in range(200):
                a = rng.getrandbits(bits)
                b = flip(a, rng.randint(6, 10) if frames == 1 else rng.randint(36, 42),
                         rng, bits)
                hit = [s for _i, _j, s in nearest.similar_pairs([a, b], frames, floor)]
                plain = (hashing.dhash_similarity if frames == 1 else
                         hashing.video_compare)(signature(a, frames), signature(b, frames))
                if hit != ([plain] if plain >= floor else []):
                    check("%d frame(s)" % frames, False, "%s, expected %s" % (hit, plain))
                    break
            else:
                check("%d frame(s), 200 pairs around the limit" % frames, True)

        print("\nvery many files with one and the same hash")
        # A black opening frame is enough for this. Every pair of them matches,
        # and a list of those pairs would be 800 million entries long.
        scan_id = library(db, [signature(0, 3)] * 40_000, ".mp4")
        got = near_groups(eng, db, scan_id)
        check("one group of 40,000", [len(g) for g in got] == [40_000],
              str([len(g) for g in got][:5]))

        print("\nit can be stopped")
        info = {n: {"dhash": signature(rng.getrandbits(192), 3)} for n in range(500)}
        eng._cancel.set()
        try:
            eng._compare_perceptual(info, 70, scanner._Links({}))
            stopped = False
        except Cancelled:
            stopped = True
        finally:
            eng._cancel.clear()
        check("a cancel ends the comparison", stopped)
    finally:
        hashing.ffmpeg_available, hashing.pillow_available = saved
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILURES:
        print("%d check(s) failed: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
