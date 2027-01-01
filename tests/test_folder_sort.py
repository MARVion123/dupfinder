"""Sorting the `Folders` window by its columns.

    python3 tests/test_folder_sort.py

The window lists the first pairs only. So the whole list has to be sorted
before it is cut, in both of its views, and by the numbers the cells show.
"""

from __future__ import annotations

import os
import random
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dupfinder.config import Config                       # noqa: E402
from dupfinder.db import sort_name                        # noqa: E402
from dupfinder.server import App                          # noqa: E402

FAILURES: list[str] = []
RANDOM = random.Random(38)
COLUMNS = {
    "pair": lambda p: (sort_name(p["a"]), sort_name(p["b"])),
    "shared_files": lambda p: p["shared_files"],
    "overlap": lambda p: p["overlap"],
    "shared_bytes": lambda p: p["shared_bytes"],
}


def check(label: str, ok: bool, detail: object = "") -> None:
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "  <- %s" % (detail,)))
    if not ok:
        FAILURES.append(label)


class Library:
    """A scan written straight into the database: folder pairs on demand."""

    def __init__(self, base):
        root = os.path.join(base, "tree")
        os.makedirs(root)
        config = Config(os.path.join(base, "data"))
        config.update({"roots_allowlist": [root]})
        self.app = App(config)
        self.db = self.app.db
        self.scan = self.db.execute(
            "INSERT INTO scans(root,state,started_at) VALUES('/v','done',1)").lastrowid
        self.files = 0

    def file(self, folder, size):
        self.files += 1
        return self.db.execute(
            "INSERT INTO files(scan_id,path,parent,name,size,mtime) VALUES(?,?,?,?,?,0)",
            (self.scan, "%s/%d" % (folder, self.files), folder,
             str(self.files), size)).lastrowid

    def pair(self, a, b, shared, size, own=0):
        """`shared` files of `size` bytes in both, `own` more in each."""
        for _ in range(shared):
            group = self.db.execute(
                "INSERT INTO groups(scan_id,kind,similarity,file_count,"
                "total_bytes,wasted_bytes,max_size) VALUES(?,'exact',100,2,0,0,0)",
                (self.scan,)).lastrowid
            for folder in (a, b):
                self.db.execute(
                    "INSERT INTO group_members(group_id,file_id,similarity) VALUES(?,?,100)",
                    (group, self.file(folder, size)))
        for _ in range(own):
            self.file(a, 1)
            self.file(b, 1)

    def ask(self, view, **query):
        call = (self.app.api_folder_names if view == "names"
                else self.app.api_folders)
        return call(dict({"scan_id": [str(self.scan)]},
                         **{k: [str(v)] for k, v in query.items()}))


def every_column(library) -> None:
    for view, query in (("shared", {}), ("shared", {"depth": 2}), ("names", {})):
        print("\n%s %s" % (view, query or ""))
        # The view's own cut: 60 pairs, or 300 by name.
        cut = 300 if view == "names" else 60
        usual = library.ask(view, **query)
        everything = (library.ask(view, limit=300, **query)["pairs"]
                      if view == "shared" else None)
        check("there is more than fits", usual["total"] > cut, usual["total"])
        if everything is not None:
            check("and the test sees all of it", len(everything) == usual["total"],
                  usual["total"])
        for column, value in COLUMNS.items():
            for direction in ("asc", "desc"):
                found = library.ask(view, sort=column, dir=direction, **query)["pairs"]
                shown = [value(p) for p in found]
                down = direction == "desc"
                check("%s %s is in order" % (column, direction),
                      len(shown) == cut and shown == sorted(shown, reverse=down),
                      shown[:5])
                if everything is not None:
                    best = sorted(map(value, everything), reverse=down)[:cut]
                    check("... and is the top of the whole list", shown == best,
                          (shown[:3], best[:3]))


def cut_after_sorting(library) -> None:
    print("\na pair outside the largest sixty is still found")
    tiny = ("/v/z tiny/a", "/v/z tiny/b")
    for query in ({}, {"depth": 3}):
        def holds(**more):
            return tiny in [(p["a"], p["b"])
                            for p in library.ask("shared", **query, **more)["pairs"]]
        check("the many small files are not among the largest %s" % query, not holds())
        first = library.ask("shared", sort="shared_files", dir="desc", **query)["pairs"][0]
        check("but lead by number of files", (first["a"], first["b"]) == tiny,
              (first["a"], first["b"]))


def the_usual_order(library) -> None:
    print("\nwithout a column nothing changes")
    for query in ({}, {"sort": "nonsense"}, {"sort": "", "dir": "asc"}):
        pairs = library.ask("shared", **query)["pairs"]
        keys = [(not p["related"], -p["shared_bytes"]) for p in pairs]
        check("kindred names first, then by size %s" % query,
              keys == sorted(keys) and pairs[0]["related"]
              and not pairs[-1]["related"], keys[:3])
    pairs = library.ask("names")["pairs"]
    sizes = [p["shared_bytes"] for p in pairs]
    check("names: by shared size", sizes == sorted(sizes, reverse=True))

    print("\nsorting by a column does not pull kindred names up")
    pairs = library.ask("shared", sort="shared_bytes", dir="asc")["pairs"]
    sizes = [p["shared_bytes"] for p in pairs]
    check("smallest first", sizes == sorted(sizes))


def main() -> int:
    base = tempfile.mkdtemp(prefix="folder-sort-")
    try:
        library = Library(base)
        for n in range(150):
            library.pair("/v/%s%03d/x" % (RANDOM.choice("aBcÄ"), n),
                         "/v/%s%03d/y" % (RANDOM.choice("dEfÖ"), n),
                         RANDOM.randint(1, 6), RANDOM.randint(1000, 9000),
                         RANDOM.randint(0, 6))
        library.pair("/v/k/Video", "/v/k/Videos", 1, 30000)
        library.pair("/v/z tiny/a", "/v/z tiny/b", 20, 1, 3)
        for n in range(310):
            library.pair("/w/%d/Urlaub" % n, "/w/%d/Urlaub TODO" % n,
                         RANDOM.randint(1, 2) if n % 3 == 0 else 0, RANDOM.randint(10, 90),
                         RANDOM.randint(1, 3))
        # The names view looks below the root of the scan only.
        library.db.execute("UPDATE scans SET root='/' WHERE id=?", (library.scan,))
        the_usual_order(library)
        cut_after_sorting(library)
        every_column(library)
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
