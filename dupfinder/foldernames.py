"""Folders whose names differ only by something added to them.

`Urlaub`, `!Urlaub` and `Urlaub TODO` are one name to the person who typed
them: the exclamation mark sorts a folder to the top, the TODO is a note to
self. This module finds such pairs and counts what they have in common. It
reads the scan's index and nothing else - no file is opened, moved or deleted.

The `Folders` view starts from shared files and looks at the names afterwards,
so it never shows two such folders that share nothing. This starts from the
names.
"""

from __future__ import annotations

import heapq
import itertools
import os
import re
import unicodedata

from .db import sort_name

# What may stand between a name and the thing added to it.
_GLUE = " _-.,:;+"


def _tidy(name: str) -> str:
    # NFC, because a share written to from a Mac holds decomposed umlauts and
    # the two spellings of one name would not compare equal.
    return " ".join(unicodedata.normalize("NFC", name).split())


def _has_text(s: str) -> bool:
    return any(ch.isalnum() for ch in s)


def _without_symbol(name: str, symbol: str) -> str:
    if name.startswith(symbol):
        rest = name[len(symbol):].lstrip(" _-")
    elif name.endswith(symbol):
        rest = name[:-len(symbol)].rstrip(" _-")
    else:
        return name
    return rest if _has_text(rest) else name


def _without_word(name: str, word: str) -> str:
    """Take `word` off either end, but only where it is a word of its own.

    A bare suffix test would cut "Mastodo" down to "Mas". So there has to be a
    boundary: something that is not a letter or digit, or a visible change of
    case, as in "UrlaubTODO".
    """
    hit = re.search(r"%s[)\]}]*$" % re.escape(word), name, re.IGNORECASE)
    if hit and hit.start():
        before = name[hit.start() - 1]
        cased = (hit.group().startswith(word) and word[0].isupper()
                 and (before.islower() or before.isdigit()))
        rest = name[:hit.start()].rstrip(_GLUE + "([{")
        if (cased or not before.isalnum()) and _has_text(rest):
            return rest

    hit = re.match(r"[(\[{]*%s" % re.escape(word), name, re.IGNORECASE)
    if hit and hit.end() < len(name):
        after = name[hit.end():]
        cased = (hit.group().endswith(word) and word[-1].isupper()
                 and after[0].isupper() and after[1:2].islower())
        rest = after.lstrip(_GLUE + ")]}")
        if (cased or not after[0].isalnum()) and _has_text(rest):
            return rest
    return name


def name_key(name: str, extras) -> str:
    """The name without its extras; equal keys mean the same name.

    Extras come off either end, in any order and repeatedly, so "!!Urlaub" and
    "! Urlaub (TODO)" both arrive at "urlaub". What is left always holds a
    letter or digit: a folder called just "TODO" keeps its name instead of
    matching everything else that dissolved into nothing.
    """
    extras = [e for e in (_tidy(str(x)) for x in extras) if e]
    current, before = _tidy(name), None
    while current != before:
        before = current
        for extra in extras:
            take = _without_word if _has_text(extra) else _without_symbol
            current = take(current, extra)
    return current.casefold()


def _inside(path: str, folder: str) -> bool:
    return path.startswith(folder.rstrip("/\\") + os.sep)


def _ancestors(parent: str, root: str):
    """`parent` and every folder above it, up to and including the scan root."""
    while parent == root or _inside(parent, root):
        yield parent
        above = os.path.dirname(parent)
        if above == parent:
            return
        parent = above


# What the columns of the `Folders` window sort by: the number in the cell.
PAIR_COLUMNS = ("pair", "shared_files", "overlap", "shared_bytes")


def first_pairs(pairs, limit: int, column: str, descending: bool) -> list[dict]:
    """The `limit` folder pairs that come first when sorted by a column.

    The cut has to follow the sorting. Sorting only the rows on screen would
    call the pair with the most files of the sixty largest "the most files".
    """
    if column == "pair":
        pick = heapq.nlargest if descending else heapq.nsmallest
        return pick(limit, pairs, key=lambda p: (
            sort_name(p["a"]), sort_name(p["b"]), p["a"], p["b"]))
    sign = -1 if descending else 1
    return heapq.nsmallest(limit, pairs, key=lambda p: (
        sign * p[column], -p["shared_bytes"], p["a"], p["b"]))


def similar_folders(db, scan_id: int, extras, limit: int = 300,
                    column: str | None = None, descending: bool = True) -> dict:
    """Pairs of folders in one scan with the same name apart from extras.

    Both sides are counted with everything below them. `a_shared` is how many
    files under `a` have a byte-identical copy under `b`, and `b_shared` the
    other way round; they differ when one side holds a file twice. Files that
    were deleted, quarantined or have vanished since are not counted.

    Without a column the largest shared size comes first, and among equals the
    pairs that lie side by side.
    """
    scan = db.one("SELECT root, state FROM scans WHERE id=?", (scan_id,))
    if scan is None:
        return {"pairs": [], "total": 0, "complete": True}
    root = scan["root"].rstrip("/\\") or scan["root"]

    direct = {r["parent"]: r["c"] for r in db.query(
        """SELECT parent, COUNT(*) c FROM files
           WHERE scan_id=? AND status IN ('present','linked')
           GROUP BY parent""", (scan_id,))}

    # Folders that hold only sub-folders have no row of their own, and
    # "Urlaub/2023" beside "!Urlaub/2023" is just such a case.
    folders = set()
    for parent in direct:
        for folder in _ancestors(parent, root):
            if folder in folders:
                break
            folders.add(folder)

    # key -> name as written -> folders. Two folders with the very same name are
    # not a finding here: every year has a "January" in it. Kept apart from the
    # start rather than sorted out pair by pair, because a library with fifty
    # thousand folders called "sub" has a billion such pairs.
    by_key: dict[str, dict[str, list]] = {}
    for folder in folders:
        name = os.path.basename(folder)
        if name:
            by_key.setdefault(name_key(name, extras), {}).setdefault(
                _tidy(name).casefold(), []).append(folder)

    candidates = [(a, b) if a < b else (b, a)
                  for spellings in by_key.values()
                  for one, other in itertools.combinations(spellings.values(), 2)
                  for a in one for b in other]
    wanted = {folder for pair in candidates for folder in pair}

    files = dict.fromkeys(wanted, 0)
    holders = {}
    for parent, count in direct.items():
        holders[parent] = [f for f in _ancestors(parent, root) if f in wanted]
        for folder in holders[parent]:
            files[folder] += count

    # folder -> {exact group: how many of its files lie in this folder}
    contents: dict[str, dict] = {folder: {} for folder in wanted}
    sizes = {}
    if wanted:
        for row in db.connect().execute(
                """SELECT m.group_id AS g, f.parent AS parent, f.size AS size
                   FROM groups g
                   JOIN group_members m ON m.group_id = g.id
                   JOIN files f ON f.id = m.file_id
                   WHERE g.scan_id=? AND g.kind='exact'
                     AND f.status IN ('present','linked')""", (scan_id,)):
            for folder in holders.get(row["parent"], ()):
                held = contents[folder]
                held[row["g"]] = held.get(row["g"], 0) + 1
                sizes[row["g"]] = row["size"]

    def describe(a, b):
        a_files, b_files = files[a], files[b]
        in_a, in_b = contents[a], contents[b]
        # "Urlaub/Urlaub TODO": the inner folder's files are also under the
        # outer one, and a file is not a duplicate of itself. `a` sorts first,
        # so only `a` can be the outer one.
        if _inside(b, a):
            a_files -= b_files
            in_a = {g: n - in_b.get(g, 0) for g, n in in_a.items()
                    if n > in_b.get(g, 0)}
        common = in_a.keys() & in_b.keys()
        a_shared = sum(in_a[g] for g in common)
        b_shared = sum(in_b[g] for g in common)
        shared, smaller = ((a_shared, a_files) if a_files <= b_files
                           else (b_shared, b_files))
        return {
            "a": a, "b": b,
            "a_files": a_files, "b_files": b_files,
            "a_shared": a_shared, "b_shared": b_shared,
            "shared_files": min(a_shared, b_shared),
            "shared_bytes": sum(sizes[g] * min(in_a[g], in_b[g]) for g in common),
            # Of the smaller folder, rounded down: 100% has to mean all of it.
            "overlap": shared * 100 // smaller if smaller else 0,
            "same_place": os.path.dirname(a) == os.path.dirname(b),
        }

    described = (describe(a, b) for a, b in candidates)
    if column:
        pairs = first_pairs(described, limit, column, descending)
    else:
        pairs = heapq.nsmallest(limit, described, key=lambda p: (
            -p["shared_bytes"], not p["same_place"], p["a"], p["b"]))
    return {"pairs": pairs, "total": len(candidates),
            # Until the scan is through, a zero may only mean "not yet".
            "complete": scan["state"] == "done"}
