"""The date a match was first found, and the order of the result table.

    python3 tests/test_found_at.py

Groups are built anew by every scan, so the date must survive that, along with
a pruned scan, a further copy and a changed choice of representative. And a
column must sort by what it shows, not by what was stored during the scan.
"""

from __future__ import annotations

import os
import random
import shutil
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dupfinder.config import Config                       # noqa: E402
from dupfinder.db import Database, sort_name              # noqa: E402
from dupfinder.scanner import ScanEngine                  # noqa: E402
from dupfinder.server import SORT_COLUMNS, App            # noqa: E402

FAILURES: list[str] = []
RANDOM = random.Random(33)


def check(label: str, ok: bool, detail: object = "") -> None:
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "  <- %s" % (detail,)))
    if not ok:
        FAILURES.append(label)


class Tree:
    def __init__(self, base, name, **settings):
        self.root = os.path.join(base, name, "tree")
        os.makedirs(self.root)
        config = Config(os.path.join(base, name, "data"))
        config.update(dict({"roots_allowlist": [self.root], "fuzzy_workers": 1},
                           **settings))
        self.app = App(config)
        self.db, self.engine = self.app.db, self.app.scanner

    def write(self, path, data):
        full = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(data)

    def remove(self, path):
        os.remove(os.path.join(self.root, path))

    def scan(self):
        scan_id = self.engine.start(self.root, {})
        self.engine._thread.join(60)
        assert self.engine.status()["state"] == "done", self.engine.status()
        return scan_id

    def age(self, days):
        """Move every date found so far into the past."""
        self.db.execute("UPDATE match_seen SET found_at=found_at-?", (days * 86400,))
        self.db.execute("UPDATE groups SET found_at=found_at-?", (days * 86400,))

    def dates(self, scan_id, kind="exact"):
        """File names of each group -> when it was found."""
        out = {}
        for g in self.db.query("SELECT id, found_at FROM groups "
                               "WHERE scan_id=? AND kind=?", (scan_id, kind)):
            names = [r["name"] for r in self.db.query(
                "SELECT f.name FROM group_members m JOIN files f ON f.id=m.file_id "
                "WHERE m.group_id=? ORDER BY f.name", (g["id"],))]
            out[" ".join(names)] = g["found_at"]
        return out

    def order(self, sort, direction, pick):
        answer = self.app.api_groups({"sort": [sort], "dir": [direction]})
        return [pick(g) for g in answer["groups"]]


def test_exact(base):
    print("exact matches")
    t = Tree(base, "exact", near_duplicates=False)
    one, two = RANDOM.randbytes(9000), RANDOM.randbytes(8000)
    t.write("a/one.bin", one)
    t.write("b/one2.bin", one)
    first = t.dates(t.scan())["one.bin one2.bin"]
    check("a new match is dated", bool(first))
    t.age(10)
    old = first - 10 * 86400

    t.write("a/two.bin", two)
    t.write("b/two2.bin", two)
    again = t.dates(t.scan())
    check("the next scan keeps the date",
          abs(again["one.bin one2.bin"] - old) < 0.01, again)
    check("a match that is new is dated new", again["two.bin two2.bin"] >= first, again)

    t.write("c/one3.bin", one)
    more = t.dates(t.scan())
    check("a further copy does not make it new",
          abs(more["one.bin one2.bin one3.bin"] - old) < 0.01, more)

    t.remove("a/one.bin")
    t.remove("b/one2.bin")
    t.write("d/one4.bin", one)
    other = t.dates(t.scan())
    check("one file in common is not the same match",
          other["one3.bin one4.bin"] >= first, other)

    t.age(10)
    before = t.dates(t.app.scanner.db.one("SELECT MAX(id) FROM scans")[0])
    t.db.prune(keep_scans=0)
    check("the date outlives the scans", all(
        abs(before[k] - v) < 0.01 for k, v in t.dates(t.scan()).items()))
    check("prune drops files that are gone", not t.db.one(
        "SELECT 1 FROM match_seen WHERE path LIKE '%one2.bin'"))
    t.db.clear(keep_cache=True)
    check("an emptied database keeps no paths",
          t.db.one("SELECT COUNT(*) FROM match_seen")[0] == 0)


def group(db, scan_id, kind, *paths):
    """A group as the scanner writes it, without a scan."""
    ids = []
    for path in paths:
        row = db.one("SELECT id FROM files WHERE scan_id=? AND path=?", (scan_id, path))
        ids.append(row["id"] if row else db.execute(
            "INSERT INTO files(scan_id,path,parent,name,size,mtime) VALUES(?,?,?,?,1,1)",
            (scan_id, path, os.path.dirname(path), os.path.basename(path))).lastrowid)
    engine = ScanEngine.__new__(ScanEngine)
    engine.db = db
    conn = db.connect()
    gid = engine._insert_group(conn, scan_id, kind, None, 90.0, False, ids, {})
    conn.commit()
    return db.one("SELECT found_at FROM groups WHERE id=?", (gid,))[0]


def test_near(base):
    print("near-duplicate matches")
    db = Database(os.path.join(base, "near.db"))
    group(db, 1, "exact", "/a", "/a2")
    first = group(db, 1, "near", "/a", "/b")
    db.execute("UPDATE match_seen SET found_at=found_at-1000")
    group(db, 2, "exact", "/a2", "/a")
    check("the other identical copy may stand for the file",
          abs(group(db, 2, "near", "/a2", "/b") - first + 1000) < 0.01)
    group(db, 3, "exact", "/a", "/a2")
    check("two copies of one file are not a match with a new one",
          group(db, 3, "near", "/a", "/c") >= first)
    many = ["/m%d" % i for i in range(2500)]
    first = group(db, 4, "exact", *many)
    check("a group larger than one statement's parameters",
          group(db, 5, "exact", *reversed(many)) == first)


def test_migration(base):
    print("database written before this column existed")
    path = os.path.join(base, "old.db")
    db = Database(path)
    for scan_id, at in ((1, 1000.0), (2, 2000.0)):
        db.execute("INSERT INTO scans(id,root,state,started_at,finished_at) "
                   "VALUES(?,'/',?,?,?)", (scan_id, "done", at - 5, at))
    group(db, 1, "exact", "/a", "/b")
    group(db, 2, "exact", "/a", "/b")
    group(db, 2, "exact", "/c", "/d")
    db.connect().close()
    raw = sqlite3.connect(path)
    # The table as build 0036 created it. Not DROP COLUMN: older SQLite versions
    # fail on the comment above the column.
    old = ("id,scan_id,kind,signature,similarity,verified,file_count,"
           "total_bytes,wasted_bytes,max_size,folder_span,label")
    raw.executescript("""
        ALTER TABLE groups RENAME TO newer;
        CREATE TABLE groups (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_id      INTEGER NOT NULL,
            kind         TEXT NOT NULL,           -- exact|near
            signature    TEXT,
            similarity   REAL NOT NULL,
            verified     INTEGER DEFAULT 0,
            file_count   INTEGER NOT NULL,
            total_bytes  INTEGER NOT NULL,
            wasted_bytes INTEGER NOT NULL,
            max_size     INTEGER NOT NULL,
            folder_span  INTEGER DEFAULT 1,
            label        TEXT
        );
        INSERT INTO groups(%s) SELECT %s FROM newer;
        DROP TABLE newer;
        DROP TABLE match_seen;""" % (old, old))
    raw.commit()
    raw.close()
    for start in ("first", "second"):
        db = Database(path)
        dates = [r[0] for r in db.query("SELECT found_at FROM groups ORDER BY id")]
        check("dated by the oldest scan that has it, %s start" % start,
              dates == [1000.0, 1000.0, 2000.0], dates)
    check("and the next scan carries on from there",
          group(db, 3, "exact", "/a", "/b") == 1000.0)


def test_sorting(base):
    print("order of the table")
    t = Tree(base, "sort", near_duplicates=False)
    # The name shown is that of the first path, not of the first file indexed.
    for size, names in ((90000, ["z/Zebra.bin", "a/\u00c4pfel.bin"]),
                        (50000, ["k/apple.bin", "l/apple.bin", "m/apple.bin"]),
                        (70000, ["k/Banane.bin", "l/Banane.bin"]),
                        (20000, ["k/mango.bin", "k/mango2.bin"]),
                        (33000, ["q/aaa.bin", "b/zzz.bin"])):
        data = RANDOM.randbytes(size)
        for name in names:
            t.write(name, data)
    t.scan()
    t.db.execute("UPDATE groups SET found_at=found_at-id*100")
    # A deletion after the scan: the row now shows two copies, not three.
    t.db.execute("UPDATE files SET status='quarantined' WHERE path LIKE '%m/apple.bin'")
    shown = {
        "name": lambda g: sort_name(g["files"][0]["name"]),
        "count": lambda g: g["file_count"],
        "largest": lambda g: g["max_size"],
        "wasted": lambda g: g["wasted_bytes"],
        "folders": lambda g: g["folder_span"],
        "similarity": lambda g: g["similarity"],
        "found": lambda g: g["found_at"],
        "confidence": lambda g: g["sugg_confidence"],
    }
    for sort, pick in shown.items():
        up, down = t.order(sort, "asc", pick), t.order(sort, "desc", pick)
        check("%s, both ways" % sort,
              len(up) == 5 and up == sorted(up) and down == up[::-1], (up, down))
    names = t.order("name", "asc", lambda g: g["files"][0]["name"])
    check("upper case and umlauts sort like their letters", names == [
        "\u00c4pfel.bin", "apple.bin", "Banane.bin", "mango.bin", "zzz.bin"], names)

    page = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "dupfinder", "static", "index.html")
    with open(page, encoding="utf-8") as fh:
        head = fh.read().split('id="grid"')[1].split("</thead>")[0]
    columns = [part.split('"')[0] for part in head.split('data-sort="')[1:]]
    check("every column but the checkbox can be sorted",
          len(columns) == head.count("<th ") - 1 and
          set(columns) == set(shown) <= set(SORT_COLUMNS), columns)


def main() -> int:
    base = tempfile.mkdtemp(prefix="dupfinder-found-")
    try:
        for test in (test_exact, test_near, test_migration, test_sorting):
            test(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    if FAILURES:
        print("\n%d check(s) failed: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
