"""Hashing primitives: quick hash, full MD5, fuzzy (CTPH) hash, image dHash.

The fuzzy hash is a pure-Python spamsum/ssdeep implementation. It is what lets
the scanner say "these two files are 84% alike" instead of only "identical" or
"different" - no C extension needed, which matters on a stock DSM box.
"""

from __future__ import annotations

import hashlib
import io
import os

CHUNK = 1024 * 1024
EDGE = 64 * 1024

# --- spamsum constants (matching the reference ssdeep implementation) -----
ROLL_WINDOW = 7
HASH_PRIME = 0x01000193
HASH_INIT = 0x28021967
SPAMSUM_LENGTH = 64
MIN_BLOCKSIZE = 3
B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
MASK32 = 0xFFFFFFFF


class Cancelled(Exception):
    """Raised when a long-running hash is aborted by the user."""


def _check(cancel):
    if cancel is not None and cancel.is_set():
        raise Cancelled()


# ---------------------------------------------------------------------------
# Level 1: cheap signature (head + tail + size). Kills most non-duplicates
# after reading 128 KiB instead of the whole file.
# ---------------------------------------------------------------------------
def quick_hash(path: str, size: int) -> str:
    h = hashlib.md5()
    h.update(str(size).encode())
    with open(path, "rb") as fh:
        head = fh.read(EDGE)
        h.update(head)
        if size > EDGE * 2:
            fh.seek(-EDGE, os.SEEK_END)
            h.update(fh.read(EDGE))
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Level 2: full MD5.
# ---------------------------------------------------------------------------
def full_md5(path: str, cancel=None, progress=None) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        while True:
            _check(cancel)
            block = fh.read(CHUNK)
            if not block:
                break
            h.update(block)
            if progress is not None:
                progress(len(block))
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Level 3: byte-for-byte comparison. MD5 collisions are astronomically
# unlikely but deletion is irreversible, so we can afford to prove it.
# ---------------------------------------------------------------------------
def files_identical(path_a: str, path_b: str, cancel=None) -> bool:
    try:
        if os.path.getsize(path_a) != os.path.getsize(path_b):
            return False
        with open(path_a, "rb") as fa, open(path_b, "rb") as fb:
            while True:
                _check(cancel)
                ba = fa.read(CHUNK)
                bb = fb.read(CHUNK)
                if ba != bb:
                    return False
                if not ba:
                    return True
    except OSError:
        return False


# Files read side by side by hash_and_compare, and the memory they may share.
# Large portions matter on rotating disks: every switch to the next file is a
# head movement.
SIDE_BY_SIDE = 32
SIDE_BY_SIDE_BYTES = 32 * CHUNK
SIDE_BY_SIDE_MAX_READ = 8 * CHUNK


def hash_and_compare(paths, size, wanted, cancel=None, progress=None):
    """Levels 2 and 3 in one read: MD5 of each file, and whether it is
    byte-identical to the first.

    `paths` are at most SIDE_BY_SIDE files of `size` bytes, `wanted` says for
    each whether its MD5 is needed. Returns one (digest, same) per path.
    `digest` is None where it was not wanted or the file could not be read.
    `same` is True only if both files were read to their end, held exactly
    `size` bytes and never differed. Everything else is None: not proven, which
    leaves the question to files_identical.

    A file that stops matching is still hashed to the end. The first file is
    read no further than somebody needs it.
    """
    count = len(paths)
    portion = max(CHUNK, min(SIDE_BY_SIDE_MAX_READ, SIDE_BY_SIDE_BYTES // count))
    # One byte more than the file should have, so that growth shows up and a
    # small file does not reserve megabytes.
    portion = min(portion, size + 1)
    files = [None] * count
    hashes = [hashlib.md5() if want else None for want in wanted]
    length = [0] * count
    ended = [False] * count
    failed = [False] * count
    same = [True] * count

    def read(i):
        """The next portion; empty at the end and after an error."""
        if ended[i] or failed[i]:
            return b""
        _check(cancel)
        try:
            block = files[i].read(portion)
        except OSError:
            failed[i] = True
            return b""
        if not block:
            ended[i] = True
        length[i] += len(block)
        if hashes[i] is not None:
            hashes[i].update(block)
            if progress is not None:
                progress(len(block))
        return block

    try:
        for i, path in enumerate(paths):
            try:
                files[i] = open(path, "rb")
            except OSError:
                failed[i] = True
        while True:
            matching = any(same[i] and not failed[i] for i in range(1, count))
            first = read(0) if wanted[0] or matching else None
            for i in range(1, count):
                if not wanted[i] and not same[i]:
                    continue
                block = read(i)
                if same[i] and block != first:
                    same[i] = False
            if all(ended[i] or failed[i] or not (wanted[i] or same[i] and i)
                   for i in range(count)):
                break
    finally:
        for fh in files:
            if fh is not None:
                fh.close()

    whole = [ended[i] and not failed[i] and length[i] == size
             for i in range(count)]
    return [(hashes[i].hexdigest() if hashes[i] is not None and not failed[i]
             else None,
             True if i and same[i] and whole[i] and whole[0] else None)
            for i in range(count)]


# ---------------------------------------------------------------------------
# Level 4: context-triggered piecewise hash (fuzzy / CTPH).
# ---------------------------------------------------------------------------
class _Roller:
    __slots__ = ("win", "h1", "h2", "h3", "n")

    def __init__(self):
        self.win = [0] * ROLL_WINDOW
        self.h1 = 0
        self.h2 = 0
        self.h3 = 0
        self.n = 0

    def update(self, b: int) -> int:
        self.h2 = (self.h2 - self.h1) & MASK32
        self.h2 = (self.h2 + ROLL_WINDOW * b) & MASK32
        self.h1 = (self.h1 + b) & MASK32
        self.h1 = (self.h1 - self.win[self.n]) & MASK32
        self.win[self.n] = b
        self.n = (self.n + 1) % ROLL_WINDOW
        self.h3 = ((self.h3 << 5) & MASK32) ^ b
        return (self.h1 + self.h2 + self.h3) & MASK32


def _sum_hash(h: int, b: int) -> int:
    return (((h * HASH_PRIME) & MASK32) ^ b) & MASK32


# The two halves of the byte hash, done on whole blocks instead of byte by byte.
#
# A Python loop costs a fraction of a microsecond per byte however little it
# does. An operation on a big integer runs through megabytes in one C loop. So
# the block becomes one integer, and both questions become arithmetic on it:
# where does the rolling hash trigger, and what does the sum hash of the bytes
# in between come to. nearest.py plays the same trick on perceptual hashes.
#
# Both give exactly what _digest_bytewise gives; tests/test_fast_hash.py
# compares them. Signatures already in the cache stay valid.

# Bytes turned into one integer at a time. Eight bytes each, so this stays
# within the processor's cache.
_LANES = 8192

# Below this block size a trigger cannot be told from the low byte alone. Only
# files under 48 KiB start there.
_LANES_FROM = MIN_BLOCKSIZE * 256


def _triggers(data: bytes, before: bytes, blocksize: int):
    """Yield (position, rolling hash) wherever the hash triggers in `data`.

    `before` are the six bytes ahead of it. Every byte gets a lane of 64 bits,
    and shifting the whole integer by one lane lines each byte up with the one
    before it. The hash looks at seven bytes: their sum, their sum weighted 7
    down to 1, and their exclusive-or shifted by 5 bits per position.
    """
    low = blocksize - 1
    for start in range(0, len(data), _LANES):
        block = before + data[start:start + _LANES]
        before = block[-6:]
        lanes = bytearray(8 * len(block))
        lanes[::8] = block
        value = int.from_bytes(lanes, "little")
        total, mixed = value * 8, value
        for back in range(1, ROLL_WINDOW):
            older = value << (64 * back)
            total += older * (8 - back)
            mixed ^= older << (5 * back)
        rolled = (total + mixed).to_bytes(8 * len(block) + 64, "little")
        # The block size is 3 * 2^k with k >= 8, so the hash can only trigger
        # where its low byte is 255. That leaves one position in 256 to look at.
        lowest = rolled[48:8 * len(block):8]
        at = lowest.find(255)
        while at >= 0:
            lane = 8 * (at + 6)
            r = int.from_bytes(rolled[lane:lane + 4], "little")
            if r % blocksize == low:
                yield start + at, r
            at = lowest.find(255, at + 1)


# _BIT[k] maps a byte to the digit "0" or "1" that is its bit k.
_BIT = [bytes(48 + ((b >> k) & 1) for b in range(256)) for k in range(6)]


def _sum_hash_low(h: int, data: bytes) -> int:
    """The low six bits of _sum_hash after all of `data`.

    Six are all a signature ever shows of it, and they depend on nothing above
    them: h * prime is h * 19 there, or h + 18h. Bit k of 18h and every carry
    into bit k come from lower bits of h. So with those known for all positions
    at once, bit k is a running exclusive-or, and that takes log2(n) shifts.
    """
    count = len(data)
    if count < 256:
        for b in data:
            h = (h * 19 ^ b) & 63
        return h
    full = (1 << count) - 1
    backwards = data[::-1]              # so that byte 0 ends up in bit 0
    ahead = []                          # bit k of h ahead of every byte
    carry18 = carry = out = 0
    for k in range(6):
        two = ahead[k - 1] if k >= 1 else 0
        sixteen = ahead[k - 4] if k >= 4 else 0
        eighteen = two ^ sixteen ^ carry18
        carry18 = (two & sixteen) | (carry18 & (two ^ sixteen))
        after = eighteen ^ carry ^ int(backwards.translate(_BIT[k]), 2)
        shift = 1
        while shift < count:
            after ^= after << shift
            shift *= 2
        after &= full
        first = (h >> k) & 1
        if first:
            after ^= full
        plane = (after << 1) & full | first
        carry = (plane & eighteen) | (carry & (plane ^ eighteen))
        ahead.append(plane)
        out |= (after >> (count - 1)) << k
    return out


def _digest_stream(fh, blocksize: int, cancel=None, limit: int = 0, offset: int = 0):
    """One pass over the file at a given block size -> (sig1, sig2).

    `limit` > 0 stops after that many bytes, starting at `offset`.
    """
    if blocksize < _LANES_FROM:
        return _digest_bytewise(fh, blocksize, cancel, limit, offset)
    sig1: list[str] = []
    sig2: list[str] = []
    cap1 = SPAMSUM_LENGTH - 1
    cap2 = SPAMSUM_LENGTH // 2 - 1
    bs2 = blocksize * 2
    init = HASH_INIT & 63
    h1 = h2 = init
    before = bytes(ROLL_WINDOW)
    remaining = limit if limit > 0 else -1
    fh.seek(offset)
    while remaining != 0:
        _check(cancel)
        block = fh.read(CHUNK if remaining < 0 else min(CHUNK, remaining))
        if not block:
            break
        if remaining > 0:
            remaining -= len(block)
        from1 = from2 = 0               # what the two hashes have not seen yet
        for at, r in _triggers(block, before[1:], blocksize):
            if len(sig1) < cap1:
                sig1.append(B64[_sum_hash_low(h1, block[from1:at + 1])])
                h1, from1 = init, at + 1
            if r % bs2 == bs2 - 1 and len(sig2) < cap2:
                sig2.append(B64[_sum_hash_low(h2, block[from2:at + 1])])
                h2, from2 = init, at + 1
        h1 = _sum_hash_low(h1, block[from1:])
        h2 = _sum_hash_low(h2, block[from2:])
        before = (before + block[-ROLL_WINDOW:])[-ROLL_WINDOW:]
    if any(before):                     # the rolling hash is not zero
        sig1.append(B64[h1])
        sig2.append(B64[h2])
    return "".join(sig1), "".join(sig2)


def _digest_bytewise(fh, blocksize: int, cancel=None, limit: int = 0, offset: int = 0):
    """The same, one byte after the other: the definition of the signature, and
    what small files are hashed with.

    The roller and both sum hashes are inlined here on purpose, at the cost of
    readability: this loop body runs once per byte of every candidate file, and
    on a NAS CPU the three function calls the tidy version needed cost more
    than the arithmetic between them. Worth about 1.6x. `_Roller` and
    `_sum_hash` above are kept as the readable statement of what this does.
    """
    win = [0] * ROLL_WINDOW
    r1 = r2 = r3 = 0
    n = 0
    h1 = h2 = HASH_INIT
    sig1: list[str] = []
    sig2: list[str] = []
    add1 = sig1.append
    add2 = sig2.append
    cap1 = SPAMSUM_LENGTH - 1
    cap2 = SPAMSUM_LENGTH // 2 - 1
    bs2 = blocksize * 2
    rw = ROLL_WINDOW
    prime = HASH_PRIME
    mask = MASK32
    init = HASH_INIT
    b64 = B64
    remaining = limit if limit > 0 else -1
    fh.seek(offset)
    while remaining != 0:
        _check(cancel)
        block = fh.read(CHUNK if remaining < 0 else min(CHUNK, remaining))
        if not block:
            break
        if remaining > 0:
            remaining -= len(block)
        for b in block:
            h1 = ((h1 * prime) & mask) ^ b
            h2 = ((h2 * prime) & mask) ^ b
            r2 = (r2 - r1 + rw * b) & mask
            r1 = (r1 + b - win[n]) & mask
            win[n] = b
            n = n + 1 if n + 1 < rw else 0
            r3 = ((r3 << 5) & mask) ^ b
            r = (r1 + r2 + r3) & mask
            if r % blocksize == blocksize - 1:
                if len(sig1) < cap1:
                    add1(b64[h1 % 64])
                    h1 = init
                # r % 2*bs == 2*bs-1 implies r % bs == bs-1, so the second
                # trigger can only ever fire when the first one did. Nesting it
                # saves a modulo on every byte.
                if r % bs2 == bs2 - 1 and len(sig2) < cap2:
                    add2(b64[h2 % 64])
                    h2 = init
    if r1 or r2 or r3:
        add1(b64[h1 % 64])
        add2(b64[h2 % 64])
    return "".join(sig1), "".join(sig2)


def fuzzy_blocksize_for(size: int, max_bytes: int = 0) -> int:
    """The block size fuzzy_hash() starts from for a file of this size.

    Derivable without touching the file, which lets the scanner spot a cached
    signature that was produced under a different byte budget.
    """
    if size < MIN_BLOCKSIZE * SPAMSUM_LENGTH:
        return 0
    span = size if max_bytes <= 0 else min(size, max_bytes)
    blocksize = MIN_BLOCKSIZE
    while blocksize * SPAMSUM_LENGTH < span:
        blocksize *= 2
    return blocksize


def fuzzy_window(size: int, max_bytes: int = 0) -> tuple[int, int]:
    """(offset, span) that fuzzy_hash reads for a file of this size.

    Split out so the server can hand a helper machine exactly the bytes it
    would have hashed itself, without either side re-deriving the arithmetic
    and getting it subtly different. Centred, because the start of a media file
    is its container header - see fuzzy_hash for the measurements.
    """
    span = size if max_bytes <= 0 else min(size, max_bytes)
    offset = max(0, (size - span) // 2) if max_bytes > 0 else 0
    return offset, span


def fuzzy_hash_window(data: bytes, size: int, max_bytes: int = 0) -> str | None:
    """The signature fuzzy_hash would produce, from the window bytes alone.

    What a helper on another machine runs: it never sees the file, only the
    window the server chose. `size` is the length of the whole file, because
    that is what decides the block size - the helper cannot work it out from
    the bytes it holds.

    tests/test_helper.py checks this against fuzzy_hash on the same files. Two
    implementations of one thing is a standing invitation to drift, and the
    only defence is a test that fails when they do.
    """
    if size < MIN_BLOCKSIZE * SPAMSUM_LENGTH:
        return None
    _offset, span = fuzzy_window(size, max_bytes)
    blocksize = MIN_BLOCKSIZE
    while blocksize * SPAMSUM_LENGTH < span:
        blocksize *= 2
    stream = io.BytesIO(data)
    for _ in range(6):
        sig1, sig2 = _digest_stream(stream, blocksize, None, span, 0)
        if len(sig1) >= SPAMSUM_LENGTH // 2 or blocksize <= MIN_BLOCKSIZE:
            return "%d:%s:%s" % (blocksize, sig1, sig2)
        blocksize = max(MIN_BLOCKSIZE, blocksize // 2)
    return None


def fuzzy_hash(path: str, size: int | None = None, cancel=None,
               max_bytes: int = 0) -> str | None:
    """Return "blocksize:sig1:sig2", or None if the file is too small/unreadable.

    `max_bytes` > 0 hashes only that many bytes, taken from the *middle* of the
    file rather than the start. The block size then follows the number of bytes
    actually hashed rather than the file length, so a 2 GiB and a 6 GiB video
    still land in the same bucket and remain comparable to each other.

    The middle, because the start of a media file is the container header and
    the opening of the stream: the part two unrelated recordings from the same
    camera share, and the part a remux rewrites. Measured on a payload wrapped
    in two different headers, against an unrelated file with the same header:

        window            remux    remux, header 300 KiB shorter   unrelated
        2 MiB from start    71%                              72%          0%
        1 MiB from middle  100%                              88%          0%

    Half the bytes, and the difference decides the outcome rather than just
    looking better: the near-duplicate threshold is 70 by default and often
    raised to 90, and at 90 neither prefix score is reported at all. Three
    smaller windows spread across the file were tried too and are worse under a
    shifted payload (44%) - a short window tolerates less drift.

    A shift larger than the window still defeats this, and so does a
    re-encode; neither is something byte-level hashing can reach.
    """
    if size is None:
        try:
            size = os.path.getsize(path)
        except OSError:
            return None
    if size < MIN_BLOCKSIZE * SPAMSUM_LENGTH:
        return None
    span = size if max_bytes <= 0 else min(size, max_bytes)

    blocksize = MIN_BLOCKSIZE
    while blocksize * SPAMSUM_LENGTH < span:
        blocksize *= 2

    offset, _span = fuzzy_window(size, max_bytes)

    try:
        with open(path, "rb") as fh:
            # The loop below halves the block size and starts over when the
            # signature came out too short. Buffering the window to spare those
            # re-reads was tried and reverted: on low-entropy files, where the
            # retries actually fire, it changed 19.50s to 19.61s. The cost is
            # the per-byte Python loop running again, not the read - the second
            # pass comes out of the page cache either way.
            for _ in range(6):
                sig1, sig2 = _digest_stream(fh, blocksize, cancel, span, offset)
                # Too few trigger points -> signature carries little information.
                if len(sig1) >= SPAMSUM_LENGTH // 2 or blocksize <= MIN_BLOCKSIZE:
                    return "%d:%s:%s" % (blocksize, sig1, sig2)
                blocksize = max(MIN_BLOCKSIZE, blocksize // 2)
    except (OSError, Cancelled) as exc:
        if isinstance(exc, Cancelled):
            raise
        return None
    return None


def _strip_runs(s: str) -> str:
    """Collapse runs of >3 identical characters (ssdeep does this too)."""
    out = []
    run = 0
    prev = ""
    for ch in s:
        if ch == prev:
            run += 1
        else:
            run = 1
            prev = ch
        if run <= 3:
            out.append(ch)
    return "".join(out)


def _has_common_substring(a: str, b: str, n: int = 7) -> bool:
    if len(a) < n or len(b) < n:
        return False
    seen = {a[i:i + n] for i in range(len(a) - n + 1)}
    return any(b[i:i + n] in seen for i in range(len(b) - n + 1))


def _edit_distance(a: str, b: str) -> int:
    """Weighted Levenshtein: insert/delete = 1, substitute = 2 (ssdeep weights).

    With these weights a substitution is a deletion and an insertion, so the
    distance is what both strings have beyond their longest common subsequence.
    That can be counted a whole row at a time, with one bit per character of
    `a` (Hyyrö 2004): a bit is cleared where the subsequence grows.
    """
    la, lb = len(a), len(b)
    where: dict[str, int] = {}
    for i, ch in enumerate(a):
        where[ch] = where.get(ch, 0) | 1 << i
    full = (1 << la) - 1
    row = full
    for ch in b:
        match = row & where.get(ch, 0)
        row = (row + match | row - match) & full
    common = la - bin(row).count("1")
    return la + lb - 2 * common


def _score(sig_a: str, sig_b: str, blocksize: int) -> int:
    a = _strip_runs(sig_a)
    b = _strip_runs(sig_b)
    if not a or not b:
        return 0
    if a == b:
        return 100
    if not _has_common_substring(a, b):
        return 0
    dist = _edit_distance(a, b)
    # ssdeep's staged integer scaling: normalise the distance against the
    # combined signature length, then re-express it as a percentage.
    scaled = (dist * SPAMSUM_LENGTH) // (len(a) + len(b))
    score = 100 - (scaled * 100) // SPAMSUM_LENGTH
    if score <= 0:
        return 0
    # Small block sizes describe small files; cap the confidence accordingly so
    # two tiny files sharing a few trigger points cannot claim 99% similarity.
    cap = int(blocksize / MIN_BLOCKSIZE * min(len(a), len(b)))
    return min(score, cap, 100)


_B64_INDEX = {ch: i for i, ch in enumerate(B64)}


def _gram_key(gram: str) -> int:
    """Pack seven signature characters into one integer.

    The alphabet is 64 symbols, so seven of them fit in 42 bits exactly - this
    is a change of representation, not a hash, and two different windows can
    never collide into the same key.
    """
    key = 0
    for ch in gram:
        key = (key << 6) | _B64_INDEX.get(ch, 0)
    return key


def fuzzy_grams(signature: str | None, n: int = 7):
    """(level, key) pairs a comparison could possibly match on.

    _score gives up and returns 0 unless the two strings share a window of
    seven characters, and it strips runs before looking. So two signatures can
    only score above zero if they share one of these pairs - which makes an
    index over them lossless, and lets the scanner skip comparing everything
    with everything.

    "level" is the block size the string describes: a signature "bs:s1:s2"
    carries s1 at bs and s2 at 2*bs, and only strings at the same level are
    ever compared.
    """
    parts = str(signature or "").split(":", 2)
    if len(parts) != 3:
        return
    try:
        blocksize = int(parts[0])
    except ValueError:
        return
    for level, text in ((blocksize, _strip_runs(parts[1])),
                        (blocksize * 2, _strip_runs(parts[2]))):
        seen = set()
        for i in range(len(text) - n + 1):
            gram = text[i:i + n]
            if gram not in seen:
                seen.add(gram)
                yield level, _gram_key(gram)


def fuzzy_compare(hash_a: str | None, hash_b: str | None) -> int:
    """Similarity 0-100 between two fuzzy hashes."""
    if not hash_a or not hash_b:
        return 0
    try:
        bs_a, a1, a2 = hash_a.split(":", 2)
        bs_b, b1, b2 = hash_b.split(":", 2)
        bs_a = int(bs_a)
        bs_b = int(bs_b)
    except ValueError:
        return 0
    # A signature "bs:s1:s2" describes the file at two levels: s1 at bs and s2
    # at 2*bs. Only strings at the same level may be compared - the arguments
    # below used to be crossed, so a pair whose block sizes differed by two
    # scored its level-bs string against the other's level-4bs string and came
    # out at 0 however alike the files were. Two signatures that were identical
    # on their shared level scored zero.
    if bs_a == bs_b:
        return max(_score(a1, b1, bs_a), _score(a2, b2, bs_a * 2))
    if bs_a == bs_b * 2:                    # a's low level is b's high level
        return _score(a1, b2, bs_a)
    if bs_b == bs_a * 2:                    # b's low level is a's high level
        return _score(a2, b1, bs_b)
    return 0


def fuzzy_blocksize(h: str | None) -> int:
    if not h:
        return 0
    try:
        return int(h.split(":", 1)[0])
    except ValueError:
        return 0


# ---------------------------------------------------------------------------
# Level 5 (optional): perceptual hash for images.
# Catches re-encoded / resized photos that share no bytes at all. Needs Pillow;
# degrades silently to "no image signal" when it is not installed.
# ---------------------------------------------------------------------------
IMAGE_EXTS = {
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff",
    ".webp", ".heic", ".heif",
}

_PIL_CHECKED = False
_PIL_IMAGE = None
_PIL_OPS = None


def pillow_available() -> bool:
    global _PIL_CHECKED, _PIL_IMAGE, _PIL_OPS
    if not _PIL_CHECKED:
        _PIL_CHECKED = True
        try:
            from PIL import Image, ImageOps  # type: ignore

            _PIL_IMAGE = Image
            _PIL_OPS = ImageOps
        except Exception:
            _PIL_IMAGE = None
            _PIL_OPS = None
    return _PIL_IMAGE is not None


# ---------------------------------------------------------------------------
# Video frames. Byte-level hashing cannot see through a re-encode at all - the
# same film at two bitrates shares no bytes and scores 0 - so the only way to
# recognise it is to look at the picture. ffmpeg decodes a few frames, Pillow
# hashes them, and the frames are taken at fractions of the running time so two
# encodes of the same material line up regardless of length in bytes.
#
# Both are optional. Without either, video falls back to CTPH, which still
# catches a remux.
# ---------------------------------------------------------------------------
VIDEO_EXTS = {
    ".mp4", ".m4v", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm",
    ".mpg", ".mpeg", ".m2ts", ".mts", ".ts", ".vob", ".3gp", ".ogv", ".divx",
}

# Where the frames are taken from, as fractions of the duration. Not 0.0: the
# opening seconds are often a logo or black, which every unrelated film shares.
VIDEO_FRAMES = (0.15, 0.45, 0.75)
VIDEO_SIG_PREFIX = "v1"

_FFMPEG_CHECKED = False
_FFMPEG = None
_FFPROBE = None
# ffmpeg builds found but turned down, and why - see _can_pipe_png.
_FFMPEG_REJECTED = []

# DSM keeps its copies inside packages rather than on PATH.
_FFMPEG_HINTS = (
    "/var/packages/ffmpeg7/target/bin",
    "/var/packages/ffmpeg6/target/bin",
    "/var/packages/ffmpeg/target/bin",
    "/var/packages/VideoStation/target/bin",
    "/usr/local/bin",
    "/usr/bin",
)


def _find_tool(name):
    """The first of these this machine has. Kept for callers that want a path."""
    candidates = _tool_candidates(name)
    return candidates[0] if candidates else None


def _tool_candidates(name):
    """Every copy of this tool on the machine, the package builds first.

    PATH comes last on purpose, and that reverses the old order. On DSM the
    PATH entry is Synology's own stripped build, while the full one sits in a
    package directory - so asking PATH first found the weaker tool and never
    looked at the better one lying beside it.
    """
    import shutil as _shutil

    seen, out = set(), []
    for folder in _FFMPEG_HINTS:
        candidate = os.path.join(folder, name)
        if (candidate not in seen and os.path.isfile(candidate)
                and os.access(candidate, os.X_OK)):
            seen.add(candidate)
            out.append(candidate)
    found = _shutil.which(name)
    if found and found not in seen:
        out.append(found)
    return out


def _can_pipe_png(ffmpeg) -> bool:
    """Whether this build can write a PNG to a pipe, which is all we ask of it.

    Order alone is a guess about which build is better. This is the question
    itself: `video_dhash` pipes single frames out as PNG, and Synology's
    ffmpeg has no image2pipe muxer compiled in at all - it answers
    "Requested output format 'image2pipe' is not a suitable output format"
    and writes nothing. A build that cannot list its own muxers is not one to
    rely on either, so a failed listing counts as a no.
    """
    import subprocess

    try:
        muxers = subprocess.run([ffmpeg, "-hide_banner", "-muxers"],
                                capture_output=True, timeout=30, check=False)
        encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"],
                                  capture_output=True, timeout=30, check=False)
    except Exception:                                   # noqa: BLE001
        return False
    return (b"image2pipe" in muxers.stdout
            and b" png " in encoders.stdout.replace(b"	", b" "))


def _pick_ffmpeg(candidates, probe):
    """(the first candidate that passes, the ones that did not).

    Split out from the lookup so the choice can be tested without needing two
    differently-crippled ffmpeg builds on the machine running the tests.
    """
    rejected = []
    for candidate in candidates:
        if probe(candidate):
            return candidate, rejected
        rejected.append(candidate)
    return None, rejected


def _locate_tools():
    global _FFMPEG_CHECKED, _FFMPEG, _FFPROBE, _FFMPEG_REJECTED
    if not _FFMPEG_CHECKED:
        _FFMPEG_CHECKED = True
        _FFMPEG, _FFMPEG_REJECTED = _pick_ffmpeg(
            _tool_candidates("ffmpeg"), _can_pipe_png)
        _FFPROBE = _find_tool("ffprobe")
    return _FFMPEG, _FFPROBE


def ffmpeg_available() -> bool:
    """Whether a video can actually be hashed - not merely whether ffmpeg exists.

    ffprobe belongs in this answer. Frames are taken at fractions of the
    running time so that two encodes of the same film line up, and the running
    time comes from ffprobe; without it `video_dhash` returns None for every
    single file. DSM ships a stripped /bin/ffmpeg with no ffprobe beside it, so
    "ffmpeg is there" was true and meaningless on exactly the machine this was
    written for - a scan reported video matching as on and found nothing, for
    sixty-seven hours, without a word.
    """
    ffmpeg, ffprobe = _locate_tools()
    return bool(ffmpeg) and bool(ffprobe) and pillow_available()


def video_support():
    """What the video pass can do here, and if it cannot, which piece is missing.

    Returned by the status endpoint rather than merely logged: a silently
    disabled pass is indistinguishable from a library with no re-encodes in
    it, and the two call for completely different reactions.
    """
    ffmpeg, ffprobe = _locate_tools()
    missing = []
    if not ffmpeg:
        # Saying "ffmpeg" when there is an ffmpeg right there sends people
        # off to install one they already have.
        if _FFMPEG_REJECTED:
            missing.append("a usable ffmpeg (no image2pipe muxer in %s)"
                           % ", ".join(_FFMPEG_REJECTED))
        else:
            missing.append("ffmpeg")
    if not ffprobe:
        missing.append("ffprobe")
    if not pillow_available():
        missing.append("Pillow")
    return {
        "ok": not missing,
        "ffmpeg": ffmpeg or "",
        "ffprobe": ffprobe or "",
        "rejected": list(_FFMPEG_REJECTED),
        "pillow": pillow_available(),
        "missing": missing,
    }


def video_probe(path: str):
    """(duration in seconds, creation time as epoch or None).

    Both out of one ffprobe call. They are wanted at the same moment and
    starting a second process per video would cost more than the two values
    are worth - at twenty thousand videos that is twenty thousand avoidable
    process starts.
    """
    # Look the tools up here rather than trusting a caller to have done it.
    # This read a module global that only ffmpeg_available() ever filled in,
    # so calling video_probe first returned a duration of zero - and a zero
    # duration makes video_dhash give up, because it cannot know where to
    # seek. In a scan the order happens to work out; depending on that is
    # not a design, and it hid behind an answer that looked like a fact
    # about the file.
    _, ffprobe = _locate_tools()
    if not ffprobe:
        return 0.0, None
    import subprocess

    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-threads", "1", "-show_entries",
             "format=duration:format_tags=creation_time",
             "-of", "default=nw=1:nk=1", path],
            capture_output=True, timeout=30, check=False)
    except Exception:
        return 0.0, None

    duration, created = 0.0, None
    for line in out.stdout.decode("utf-8", "ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        # Unkeyed output, one value per line and in the order asked for:
        # a duration parses as a float, a timestamp does not.
        try:
            duration = max(duration, float(line))
        except ValueError:
            created = created or _epoch_from_iso(line)
    return duration, created


def video_duration(path: str) -> float:
    """Seconds, or 0 if ffprobe cannot say."""
    return video_probe(path)[0]


def _epoch_from_exif(raw):
    """EXIF writes "2019:07:14 18:22:05" - local time, no zone. Returns epoch."""
    import datetime
    try:
        return datetime.datetime.strptime(raw.strip(), "%Y:%m:%d %H:%M:%S").timestamp()
    except Exception:
        return None


def _epoch_from_iso(raw):
    """ffprobe writes "2019-07-14T18:22:05.000000Z"."""
    import datetime
    try:
        text = raw.strip().replace("Z", "+00:00")
        return datetime.datetime.fromisoformat(text).timestamp()
    except Exception:
        return None


def taken_at(path: str, ext: str | None = None):
    """When the content was created, from the content itself. None if unknown.

    The point of this is that it survives copying. A file's mtime is the last
    time the *file* changed, and copy tools disagree about it: cp -p, rsync -a
    and Syno Drive carry the original mtime across, plain cp and a browser
    download set it to now. So mtime answers "which file was touched last",
    which is not the question "which of these is the original".

    EXIF DateTimeOriginal and a video container's creation_time travel with
    the bytes. A copy keeps them; a re-encode usually loses them. That makes
    them evidence about the content rather than about the filesystem.
    """
    ext = (ext if ext is not None else os.path.splitext(path)[1]).lower()

    if ext in VIDEO_EXTS:
        if not _FFPROBE:
            return None
        import subprocess
        try:
            out = subprocess.run(
                [_FFPROBE, "-v", "error", "-show_entries",
                 "format_tags=creation_time", "-of", "default=nw=1:nk=1", path],
                capture_output=True, timeout=30, check=False)
            return _epoch_from_iso(out.stdout.decode("utf-8", "ignore"))
        except Exception:
            return None

    if ext not in IMAGE_EXTS or not pillow_available():
        return None
    try:
        with _PIL_IMAGE.open(path) as im:  # type: ignore[union-attr]
            exif = im.getexif()
    except Exception:
        return None
    if not exif:
        return None
    try:
        sub = exif.get_ifd(_EXIF_IFD) or {}
    except Exception:
        sub = {}
    for source, tag in ((sub, _EXIF_DATETIME_ORIGINAL),
                        (sub, _EXIF_DATETIME_DIGITIZED),
                        (exif, _TIFF_DATETIME)):
        raw = _exif_text(source.get(tag)) if source else None
        if raw:
            return _epoch_from_exif(raw)
    return None


def video_dhash(path: str, duration: float | None = None) -> str | None:
    """Perceptual hash of a few frames: "v1:<hex>:<hex>:<hex>".

    Returns None when ffmpeg or Pillow is missing, the file is not decodable,
    or the duration is unknown - a guess at where to seek would compare frames
    from unrelated moments, which is worse than no signal at all.
    """
    if not ffmpeg_available():
        return None
    import subprocess

    seconds = video_duration(path) if duration is None else duration
    if seconds <= 1:
        return None

    frames = []
    for fraction in VIDEO_FRAMES:
        # -ss before -i seeks by keyframe without decoding everything up to it,
        # which is the difference between a fifth of a second and minutes.
        try:
            out = subprocess.run(
                # -threads 1 because this decodes exactly one frame.
                # ffmpeg's default is one thread per core, and the fuzzy pass
                # runs three of these at once - so on a four-core NAS that is
                # twelve decode threads fighting over four cores, to produce
                # three single images. Thread startup costs more than it can
                # possibly save on one frame, and the contention is paid by
                # everything else the box is doing.
                [_FFMPEG, "-v", "error", "-threads", "1",
                 "-ss", "%.3f" % (seconds * fraction),
                 "-i", path, "-frames:v", "1", "-vf", "scale=9:8",
                 "-filter_threads", "1",
                 "-f", "image2pipe", "-vcodec", "png", "-"],
                capture_output=True, timeout=60, check=False)
        except Exception:
            return None
        if not out.stdout:
            return None
        frames.append(_dhash_png(out.stdout))
    if any(f is None for f in frames):
        return None
    return ":".join([VIDEO_SIG_PREFIX] + frames)


def _dhash_png(data: bytes) -> str | None:
    """dHash of a 9x8 PNG already scaled by ffmpeg."""
    try:
        with _PIL_IMAGE.open(io.BytesIO(data)) as im:   # type: ignore[union-attr]
            im = im.convert("L")
            if im.size != (9, 8):
                im = im.resize((9, 8))
            px = list(im.getdata())
    except Exception:
        return None
    bits = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            bits <<= 1
            if px[base + col] > px[base + col + 1]:
                bits |= 1
    return "%016x" % bits


def is_video_signature(sig) -> bool:
    return bool(sig) and str(sig).startswith(VIDEO_SIG_PREFIX + ":")


def video_compare(a: str | None, b: str | None) -> int:
    """0-100 over the frames the two signatures have in common."""
    if not is_video_signature(a) or not is_video_signature(b):
        return 0
    fa, fb = str(a).split(":")[1:], str(b).split(":")[1:]
    if len(fa) != len(fb) or not fa:
        return 0
    scores = [dhash_similarity(x, y) for x, y in zip(fa, fb)]
    # The mean, not the best frame: one matching still is a coincidence, three
    # matching stills at the same points of the running time is the same film.
    return int(round(sum(scores) / len(scores)))


def image_dhash(path: str) -> str | None:
    """64-bit difference hash of an image, as 16 hex chars."""
    if not pillow_available():
        return None
    try:
        with _PIL_IMAGE.open(path) as im:  # type: ignore[union-attr]
            # A JPEG can be decoded at an eighth of its size, in a fraction of
            # the time and memory. Sixteen times the 9x8 below is kept, so the
            # hash moves by a bit at most: it still fits the ones in the cache.
            # For other formats, and for small pictures, this does nothing.
            im.draft("L", (9 * 16, 8 * 16))
            im = im.convert("L").resize((9, 8))
            px = list(im.getdata())
    except Exception:
        return None
    bits = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            bits <<= 1
            if px[base + col] > px[base + col + 1]:
                bits |= 1
    return "%016x" % bits


# EXIF tag numbers straight from the spec - Pillow hands them back as plain
# ints, and importing PIL.ExifTags just to name them would make this module
# depend on Pillow at import time.
_EXIF_IFD = 0x8769
_EXIF_DATETIME_ORIGINAL = 0x9003
_EXIF_DATETIME_DIGITIZED = 0x9004
_TIFF_DATETIME = 0x0132
_TIFF_MAKE = 0x010F
_TIFF_MODEL = 0x0110


def _exif_text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    value = str(value).replace("\x00", " ").strip()
    return value or None


def image_meta(path: str) -> dict | None:
    """Dimensions and, for photos, the capture date and the camera.

    Deliberately not called while listing results: that would mean opening and
    header-parsing every image on the page. It runs for one group at a time,
    when the group is expanded.
    """
    if not pillow_available():
        return None
    try:
        with _PIL_IMAGE.open(path) as im:  # type: ignore[union-attr]
            meta = {"width": im.width, "height": im.height, "format": im.format}
            try:
                exif = im.getexif()
            except Exception:
                exif = None
    except Exception:
        return None
    if not exif:
        return meta

    try:
        sub = exif.get_ifd(_EXIF_IFD) or {}
    except Exception:
        sub = {}
    for source, tag in ((sub, _EXIF_DATETIME_ORIGINAL),
                        (sub, _EXIF_DATETIME_DIGITIZED),
                        (exif, _TIFF_DATETIME)):
        raw = _exif_text(source.get(tag)) if source else None
        if raw:
            # EXIF writes "2019:07:14 18:22:05". Only the date part uses colons
            # as separators, so replace exactly the first two.
            meta["taken"] = raw.replace(":", "-", 2)
            break

    make = _exif_text(exif.get(_TIFF_MAKE))
    model = _exif_text(exif.get(_TIFF_MODEL))
    if make and model and model.lower().startswith(make.split()[0].lower()):
        make = None                      # "NIKON CORPORATION" + "NIKON D750"
    camera = " ".join(x for x in (make, model) if x)
    if camera:
        meta["camera"] = camera
    return meta


def image_thumbnail(path: str, size: int = 360) -> bytes | None:
    """JPEG bytes of a downscaled preview, or None if it cannot be rendered."""
    if not pillow_available():
        return None
    try:
        with _PIL_IMAGE.open(path) as im:  # type: ignore[union-attr]
            # Honour the EXIF orientation flag. Without this, phone photos are
            # shown rotated here and upright in every other viewer, which reads
            # as "these two files differ" when they do not.
            # Scaled first, which lets a JPEG be decoded at a smaller size. The
            # box is square, so turning it afterwards changes nothing.
            im.thumbnail((size, size))
            im = _PIL_OPS.exif_transpose(im)  # type: ignore[union-attr]
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=80, optimize=True)
            return buf.getvalue()
    except Exception:
        return None


def dhash_similarity(a: str | None, b: str | None) -> int:
    if not a or not b:
        return 0
    try:
        diff = bin(int(a, 16) ^ int(b, 16)).count("1")
    except ValueError:
        return 0
    return int(round((64 - diff) * 100 / 64))
