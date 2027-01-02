"""Every pair of perceptual hashes within a given distance, and no others.

Comparing N hashes one pair at a time is quadratic: 100,000 videos are five
billion pairs, and at a microsecond each in Python that is hours on a desktop
and days on a NAS. An index does not rescue it either. Two films count as the
same with 40 of their 192 bits different, and at that distance any index that
is still exact ends up visiting a large share of the library anyway.

So this stays a full comparison and makes each one nearly free. The hashes are
turned on their side: one big integer per bit position, holding that bit for
32,768 files at once. Python's `^` and `&` on such an integer work through all
of those files in one C loop, and adding up the differing bits is ordinary
binary addition written with those two operators. One hash is measured against
a whole block in a fraction of a millisecond - a few nanoseconds per pair, in
the standard library, with nothing approximated and nothing dropped.

It is still quadratic: twice the files take four times as long.
"""

from __future__ import annotations

# Files per block. Larger blocks spread Python's own overhead over more files;
# the tables below cost about 850 bytes per file of a block and are the whole
# memory bill, so this is also what bounds it: 27 MB for video.
BLOCK = 32768

# Bits looked up at once. Six of them differ in at most six places, which
# still fits the three planes a counter starts with.
STEP = 6
PLANES = 3

# Similarity of one 64-bit frame by number of differing bits. The same
# rounding as hashing.dhash_similarity, which is where a score comes from
# everywhere else.
FRAME_BITS = 64
_SCORE = [int(round((FRAME_BITS - d) * 100 / FRAME_BITS))
          for d in range(FRAME_BITS + 1)]
_FRAME_MASK = (1 << FRAME_BITS) - 1


def score(a: int, b: int, frames: int) -> int:
    """0-100, identical to hashing.dhash_similarity / hashing.video_compare."""
    diff = a ^ b
    total = 0
    for _ in range(frames):
        total += _SCORE[bin(diff & _FRAME_MASK).count("1")]
        diff >>= FRAME_BITS
    return int(round(total / frames))


def _add(a, b):
    """Add two bit-sliced counters: a[k] holds bit k of every file's count."""
    if len(a) < len(b):
        a, b = b, a
    if len(b) < len(a):
        b = b + [0] * (len(a) - len(b))
    out = []
    carry = 0
    for x, y in zip(a, b):
        half = x ^ y
        out.append(half ^ carry)
        carry = (x & y) | (half & carry)
    out.append(carry)
    return out


def _tables(block, bits):
    """For each group of STEP bits and each value a query can have there: how
    many of those bits differ, for every file of the block at once.

    Returns [(shift, mask, counters by value), ...].
    """
    full = (1 << len(block)) - 1
    # Reversed, so that file 0 ends up in bit 0 of each plane.
    text = "".join([format(v, "0%db" % bits) for v in reversed(block)])
    tables = []
    for shift in range(0, bits, STEP):
        width = min(STEP, bits - shift)
        planes = [int(text[bits - 1 - shift - k::bits], 2) for k in range(width)]
        by_value = []
        for value in range(1 << width):
            count = [0] * PLANES
            for k, plane in enumerate(planes):
                carry = plane ^ full if (value >> k) & 1 else plane
                for n in range(PLANES):
                    count[n], carry = count[n] ^ carry, count[n] & carry
            by_value.append(count)
        tables.append((shift, (1 << width) - 1, by_value))
    return tables


def _within(value, tables, limit, full):
    """Bit j set for every file j of the block at most `limit` bits away."""
    counts = [by_value[(value >> shift) & mask] for shift, mask, by_value in tables]
    while len(counts) > 1:
        paired = [_add(counts[i], counts[i + 1])
                  for i in range(0, len(counts) - 1, 2)]
        if len(counts) % 2:
            paired.append(counts[-1])
        counts = paired
    count = counts[0]

    # Compare against the limit from the top bit down: `equal` marks the files
    # still level with it, `over` the ones that have passed it.
    over, equal = 0, full
    for k in range(max(len(count), limit.bit_length()) - 1, -1, -1):
        plane = count[k] if k < len(count) else 0
        if (limit >> k) & 1:
            equal &= plane
        else:
            over |= equal & plane
            equal ^= equal & plane
    return full ^ over


def similar_pairs(values, frames, floor, tick=None, skip=0):
    """Yield (i, j, score) for every pair scoring at least `floor`.

    `values` are distinct integers of `frames` * 64 bits. Every qualifying pair
    comes out exactly once, in no particular order. `tick(done, total)` is
    called for each hash measured, which is where a caller cancels or reports.

    When it is called, every pair of the first `done` measurements has been
    handed over. So that number, given back as `skip` with the same `values` in
    the same order, carries on from there.
    """
    # The score is a mean of rounded percentages, the filter below counts bits.
    # Rounding happens twice and can lift a score by half a point each time, so
    # the filter allows for a whole one and the real score decides afterwards.
    limit = frames * (100 * FRAME_BITS - FRAME_BITS * (floor - 1)) // 100
    if limit < 0 or len(values) < 2:
        return
    bits = frames * FRAME_BITS

    # Sorted by number of set bits: two hashes cannot be closer than the
    # difference between those numbers, so for each block the queries start at
    # the first one that could reach it.
    weight = [bin(v).count("1") for v in values]
    order = sorted(range(len(values)), key=weight.__getitem__)
    spans = []
    first = 0
    for lo in range(0, len(order), BLOCK):
        while weight[order[first]] < weight[order[lo]] - limit:
            first += 1
        spans.append((first, lo, min(lo + BLOCK, len(order))))
    total = sum(hi - start for start, _lo, hi in spans)

    done = 0
    for start, lo, hi in spans:
        if done + hi - start <= skip:
            done += hi - start
            continue
        if done < skip:
            start, done = start + skip - done, skip
        tables = _tables([values[i] for i in order[lo:hi]], bits)
        full = (1 << (hi - lo)) - 1
        for pos in range(start, hi):
            if tick is not None:
                tick(done, total)
            done += 1
            i = order[pos]
            value = values[i]
            hits = _within(value, tables, limit, full)
            if pos >= lo:           # inside the block, only look ahead
                hits = hits >> (pos - lo + 1) << (pos - lo + 1)
            if not hits:
                continue
            flags = bin(hits)[:1:-1]
            at = flags.find("1")
            while at >= 0:
                j = order[lo + at]
                points = score(value, values[j], frames)
                if points >= floor:
                    yield i, j, points
                at = flags.find("1", at + 1)
