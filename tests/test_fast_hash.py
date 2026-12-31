"""The fast paths give the results of the slow ones they replaced.

    python3 tests/test_fast_hash.py

Signatures sit in the cache of every library scanned so far, and a helper
machine may run an older build. A fast hash that differed in one character
would not fail anywhere: files would quietly stop matching.
"""

from __future__ import annotations

import io
import os
import random
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dupfinder import hashing, scanner                    # noqa: E402
from dupfinder.config import Config                       # noqa: E402
from dupfinder.db import Database                         # noqa: E402

FAILURES: list[str] = []
rng = random.Random(20261231)


def check(label: str, ok: bool, detail: str = "") -> None:
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "  <- " + detail))
    if not ok:
        FAILURES.append(label)


def material():
    """(name, bytes): random, repetitive, empty stretches, text, tiny."""
    yield "random", rng.randbytes(400_000)
    yield "four letters", bytes(rng.choices(b"ab \n", k=300_000))
    yield "zeros", bytes(200_000)
    yield "zeros at the end", rng.randbytes(150_000) + bytes(50_000)
    yield "zeros at the start", bytes(50_000) + rng.randbytes(150_000)
    yield "all 255", b"\xff" * 150_000
    yield "one line repeated", b"The same line, over and over again.\n" * 6000
    for length in (0, 1, 6, 7, 8, 255, 256, 257, 8191, 8192, 8193):
        yield "%d bytes" % length, rng.randbytes(length)
    for _ in range(12):
        letters = rng.randint(1, 256)
        yield "%d values" % letters, bytes(
            rng.choices(range(letters), k=rng.randint(1000, 120_000)))


def byte_hash() -> None:
    print("the byte hash")
    wrong, compared, triggered = [], 0, 0
    whole = hashing.CHUNK
    try:
        for name, data in material():
            for blocksize in (768, 1536, 3072, 12288):
                expected = hashing._digest_bytewise(io.BytesIO(data), blocksize)
                triggered += len(expected[0]) > 1
                # Read in one go, and in pieces that cut through every window.
                for piece in (whole, 10_007):
                    hashing.CHUNK = piece
                    got = hashing._digest_stream(io.BytesIO(data), blocksize)
                    compared += 1
                    if got != expected:
                        wrong.append((name, blocksize, piece))
                hashing.CHUNK = whole
            limit, offset = len(data) // 2, len(data) // 5
            if (hashing._digest_stream(io.BytesIO(data), 768, None, limit, offset)
                    != hashing._digest_bytewise(io.BytesIO(data), 768, None, limit, offset)):
                wrong.append((name, "window"))
    finally:
        hashing.CHUNK = whole
    check("%d signatures are the same" % compared, not wrong, str(wrong[:5]))
    check("and enough of them have something to compare", triggered > 40,
          str(triggered))

    start, wrong = 0, 0
    for _ in range(300):
        data = rng.randbytes(rng.randint(1, 3000))
        start = rng.randrange(1 << 32)
        slow = start
        for b in data:
            slow = hashing._sum_hash(slow, b)
        wrong += hashing._sum_hash_low(start & 63, data) != slow & 63
    check("the sum hash agrees from any starting point", not wrong, str(wrong))


def edit_distance() -> None:
    print("\nthe distance between two signatures")

    def slow(a, b):
        before = list(range(len(b) + 1))
        for i, x in enumerate(a, 1):
            row = [i]
            for j, y in enumerate(b, 1):
                row.append(min(before[j] + 1, row[-1] + 1,
                               before[j - 1] + (0 if x == y else 2)))
            before = row
        return before[-1]

    wrong = []
    for _ in range(1500):
        letters = hashing.B64[:rng.choice((2, 5, 64))]
        a = "".join(rng.choices(letters, k=rng.randint(0, 64)))
        b = list(a) if rng.random() < 0.7 else rng.choices(letters, k=40)
        for _ in range(rng.randint(0, 20)):
            if b and rng.random() < 0.5:
                del b[rng.randrange(len(b))]
            else:
                b.insert(rng.randint(0, len(b)), rng.choice(letters))
        b = "".join(b)
        if hashing._edit_distance(a, b) != slow(a, b):
            wrong.append((a, b))
    check("1500 pairs are the same", not wrong, str(wrong[:2]))


def pictures(base: str) -> None:
    print("\npictures decoded at a smaller size")
    from PIL import Image, ImageDraw

    def full(path):
        with Image.open(path) as im:
            px = list(im.convert("L").resize((9, 8)).getdata())
        bits = 0
        for i in range(72):
            if i % 9 < 8:
                bits = bits << 1 | (px[i] > px[i + 1])
        return "%016x" % bits

    worst = 0
    for i in range(24):
        size = rng.choice(((2400, 1600), (1200, 1800), (700, 500), (90, 60)))
        im = Image.frombytes("RGB", (16, 12), rng.randbytes(576)).resize(size, 3)
        draw = ImageDraw.Draw(im)
        for _ in range(60):             # hard edges, as in screenshots
            x, y = rng.randrange(size[0]), rng.randrange(size[1])
            draw.line((x, y, x + rng.randint(-300, 300), y + rng.randint(-300, 300)),
                      fill=tuple(rng.randbytes(3)), width=rng.randint(1, 9))
        path = os.path.join(base, "%d.jpg" % i)
        im.convert(rng.choice(("RGB", "L", "CMYK"))).save(path, quality=85)
        worst = max(worst, bin(int(full(path), 16)
                               ^ int(hashing.image_dhash(path), 16)).count("1"))
    # 88% similarity is the bar, which is 7 bits.
    check("the hash stays within two bits of a full decode", worst <= 2,
          "%d bits" % worst)
    for suffix in ("png", "gif", "webp"):
        path = os.path.join(base, "same." + suffix)
        im.convert("RGB").save(path)
        check("%s is untouched" % suffix, hashing.image_dhash(path) == full(path))

    exif = Image.Exif()
    exif[0x0112] = 6                    # taken with the camera on its side
    path = os.path.join(base, "turned.jpg")
    im = Image.new("RGB", (1600, 1200), "blue")
    im.paste("red", (0, 0, 800, 1200))
    im.save(path, exif=exif)
    with Image.open(io.BytesIO(hashing.image_thumbnail(path))) as small:
        top, bottom = (small.convert("RGB").getpixel((135, y)) for y in (60, 300))
        check("a preview is still turned upright",
              small.size == (270, 360) and top[0] > 200 and bottom[2] > 200,
              "%s %s %s" % (small.size, top, bottom))


def workers(base: str) -> None:
    print("\nworker processes")
    from PIL import Image

    config = Config(os.path.join(base, "data"))
    config.update({"roots_allowlist": [base], "fuzzy_workers": 2})
    tree = os.path.join(base, "tree")
    os.makedirs(tree)
    for i in range(40):
        Image.frombytes("RGB", (8, 8), rng.randbytes(192)).resize((300, 300)).save(
            os.path.join(tree, "%d.png" % i))
    db = Database(config.db_path)
    engine = scanner.ScanEngine(db, config)
    opened = []
    real = engine._open_pool
    engine._open_pool = lambda work: opened.append(real(work)) or opened[-1]
    engine.start(tree)
    engine._thread.join(60)
    check("a folder of pictures is read by several", bool(opened and opened[0]),
          str(opened))
    hashed = db.one("SELECT COUNT(*) FROM files WHERE dhash IS NOT NULL")[0]
    check("and every one of them is hashed", hashed == 40, str(hashed))
    check("a handful of files does not start any", real(31) is None)

    plan = " ".join(row["detail"] for row in db.query(
        "EXPLAIN QUERY PLAN DELETE FROM verify_cache WHERE a_path=? OR b_path=?",
        ("x", "x")))
    check("a deletion does not read the whole comparison cache",
          "SCAN" not in plan, plan)


def main() -> int:
    base = os.path.realpath(tempfile.mkdtemp(prefix="fast-"))
    try:
        byte_hash()
        edit_distance()
        pictures(base)
        workers(base)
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
