"""Checks on finding folders whose names differ only by an addition.

    python3 tests/test_folder_names.py

Two ways to be wrong here, and both look like an answer. Too strict, and
"Urlaub TODO" never meets "Urlaub". Too loose, and "Mastodo" loses its end and
meets "Mas" - a pair somebody might act on. The counts beside a pair carry the
same weight: they are what a person decides by, so they are checked against a
real scan and not only against rows written by hand.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dupfinder.config import Config                       # noqa: E402
from dupfinder.foldernames import name_key, similar_folders                # noqa: E402
from dupfinder.server import App                          # noqa: E402

FAILURES: list[str] = []
EXTRAS = ["!", "TODO"]


def check(label: str, ok: bool, detail: str = "") -> None:
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "  <- " + detail))
    if not ok:
        FAILURES.append(label)


def names() -> None:
    print("\nan addition at either end is ignored")
    for name in ("Urlaub", "!Urlaub", "! Urlaub", "!!!Urlaub", "Urlaub!",
                 "Urlaub TODO", "Urlaub todo", "Urlaub_TODO", "Urlaub-TODO",
                 "Urlaub (TODO)", "Urlaub [todo]", "UrlaubTODO", "TODO Urlaub",
                 "TODO: Urlaub", "[TODO] Urlaub", "TODOUrlaub", "!Urlaub TODO",
                 "Urlaub TODO!", "!_Urlaub", "  Urlaub  "):
        check(repr(name), name_key(name, EXTRAS) == "urlaub",
              repr(name_key(name, EXTRAS)))

    print("\na word that merely contains the letters is left alone")
    for name in ("Mastodo", "METODO", "Todos", "TODOS", "Todoist",
                 "Urlaub TODOS", "Wow! Urlaub", "Urlaub TODO Liste"):
        check(repr(name), name_key(name, EXTRAS) == name.casefold(),
              repr(name_key(name, EXTRAS)))

    print("\nother differences stay differences")
    for a, b in (("Urlaub", "Urlaub 2"), ("Urlaub 2023", "Urlaub 2024"),
                 ("C", "C++"), (".git", "git"), ("Urlaub", "Urlaube"),
                 ("_Urlaub", "Urlaub")):
        check("%r is not %r" % (a, b), name_key(a, EXTRAS) != name_key(b, EXTRAS))

    print("\na name is never dissolved into nothing")
    check("TODO keeps its name", name_key("TODO", EXTRAS) == "todo")
    check("!TODO is TODO", name_key("!TODO", EXTRAS) == "todo")
    check("! keeps its name", name_key("!", EXTRAS) == "!")
    check("!!! does not become !", name_key("!!!", EXTRAS) == "!!!")

    print("\numlauts count, however they are encoded")
    check("composed and decomposed are one name",
          name_key("!Gem\u00e4lde", EXTRAS) == name_key("Gema\u0308lde", EXTRAS))
    check("but an umlaut is not its bare vowel",
          name_key("B\u00e4r", EXTRAS) != name_key("Bar", EXTRAS))

    print("\nthe list is the user's")
    check("a word of their own", name_key("Urlaub fertig", ["fertig"]) == "urlaub")
    check("a sign of their own", name_key("_Urlaub", ["_"]) == "urlaub")
    check("regex characters are literal",
          name_key("Urlaub (1)", ["(1)"]) == "urlaub"
          and name_key("Urlaub 1", ["(1)"]) == "urlaub 1")
    check("an empty list changes nothing", name_key("!Urlaub", []) == "!urlaub")
    check("blank entries are harmless", name_key("!Urlaub", ["", " "]) == "!urlaub")


def write(root: str, rel: str, content: bytes) -> None:
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(content)


def pairs_in_a_scan() -> None:
    tmp = tempfile.mkdtemp(prefix="names-test-")
    try:
        root = os.path.join(tmp, "tree")
        one, two, three = (os.urandom(5000) for _ in range(3))
        # Three identical files, one of them a level down, plus one of its own.
        write(root, "Urlaub/1.bin", one)
        write(root, "Urlaub/2.bin", two)
        write(root, "Urlaub/tag1/3.bin", three)
        write(root, "Urlaub/own.bin", os.urandom(4000))
        write(root, "!Urlaub/1 renamed.bin", one)
        write(root, "!Urlaub/2.bin", two)
        write(root, "!Urlaub/tag1/3.bin", three)
        # The same name, and not one file in common.
        write(root, "Steuer/a.bin", os.urandom(3000))
        write(root, "Steuer TODO/b.bin", os.urandom(3100))
        # Only sub-folders inside, and somewhere else entirely.
        film = os.urandom(6000)
        write(root, "Filme/alt/f.bin", film)
        write(root, "archiv/!Filme/neu/f.bin", film)
        # One inside the other. x is in both; twin exists twice, but only
        # within the inner folder, which is no overlap between the two.
        x, twin = os.urandom(7000), os.urandom(7100)
        write(root, "Bilder/x.bin", x)
        write(root, "Bilder/Bilder TODO/x.bin", x)
        write(root, "Bilder/Bilder TODO/t1.bin", twin)
        write(root, "Bilder/Bilder TODO/t2.bin", twin)
        # Identical names are ordinary, not a finding.
        write(root, "2023/Januar/a.bin", os.urandom(2000))
        write(root, "2024/Januar/b.bin", os.urandom(2100))

        app = App(Config(os.path.join(tmp, "data")))
        app.config.update({"roots_allowlist": [root], "near_duplicates": False})
        scan = app.scanner.start(root, {"near_duplicates": False})
        for _ in range(300):
            if not app.scanner.is_running():
                break
            time.sleep(0.1)

        def ask():
            return app.handle("GET", "/api/folders/names",
                              {"scan_id": [str(scan)]}, {})

        def rel(path):
            return os.path.relpath(path, root).replace(os.sep, "/")

        before = sorted(os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs)
        result = ask()
        found = {(rel(p["a"]), rel(p["b"])): p for p in result["pairs"]}

        print("\nin a real scan, exactly the pairs that belong")
        check("four pairs", set(found) == {
            ("!Urlaub", "Urlaub"), ("Steuer", "Steuer TODO"),
            ("Filme", "archiv/!Filme"), ("Bilder", "Bilder/Bilder TODO"),
        }, str(sorted(found)))
        check("the total says the same", result["total"] == 4, str(result["total"]))
        check("a finished scan is reported as complete", result["complete"])
        if len(found) != 4:
            return

        def numbers(a, b):
            p = found[(a, b)]
            return (p["a_files"], p["a_shared"], p["b_files"], p["b_shared"],
                    p["overlap"], p["shared_bytes"])

        print("\nand the counts are what lies on disk")
        got = numbers("!Urlaub", "Urlaub")
        check("three of three, three of four", got == (3, 3, 4, 3, 100, 15000), str(got))
        got = numbers("Steuer", "Steuer TODO")
        check("nothing in common is listed, with a zero",
              got == (1, 0, 1, 0, 0, 0), str(got))
        got = numbers("Filme", "archiv/!Filme")
        check("files further down are counted", got == (1, 1, 1, 1, 100, 6000), str(got))
        check("and the pair is marked as lying in different places",
              not found[("Filme", "archiv/!Filme")]["same_place"]
              and found[("!Urlaub", "Urlaub")]["same_place"])
        got = numbers("Bilder", "Bilder/Bilder TODO")
        check("a nested folder is not a duplicate of itself",
              got == (1, 1, 3, 1, 100, 7000), str(got))

        print("\nthe comparison behind a pair opens the same files")
        p = found[("!Urlaub", "Urlaub")]
        groups = app.api_groups({"scan_id": [str(scan)], "a": [p["a"]], "b": [p["b"]]})
        check("three groups", groups["total"] == 3, str(groups["total"]))

        print("\na file that is gone no longer counts")
        app.db.execute("UPDATE files SET status='quarantined' WHERE scan_id=? AND path=?",
                       (scan, os.path.join(root, "!Urlaub", "2.bin")))
        p = {(rel(q["a"]), rel(q["b"])): q for q in ask()["pairs"]}[("!Urlaub", "Urlaub")]
        check("two of two, two of four",
              (p["a_files"], p["a_shared"], p["b_files"], p["b_shared"]) == (2, 2, 4, 2),
              str(p))

        print("\nthe setting takes effect without a new scan")
        app.config.update({"folder_name_extras": ["!"]})
        check("without TODO only the exclamation marks are left", ask()["total"] == 2,
              str(ask()["total"]))
        app.config.update({"folder_name_extras": []})
        check("with an empty list nothing is", ask()["total"] == 0)

        print("\nan unfinished scan says so")
        app.db.execute("UPDATE scans SET state='cancelled' WHERE id=?", (scan,))
        check("complete is false", ask()["complete"] is False)

        after = sorted(os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs)
        check("and not one file was moved or deleted", before == after)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def many_folders_of_one_name() -> None:
    """Twenty thousand folders called "sub" are 200 million pairs of nothing."""
    print("\na name that is everywhere does not cost a comparison each")
    tmp = tempfile.mkdtemp(prefix="names-test-")
    try:
        db = App(Config(tmp)).db
        scan = db.execute("INSERT INTO scans(root,state,started_at) VALUES(?,?,?)",
                          ("/v", "done", time.time())).lastrowid
        parents = ["/v/%d/sub" % i for i in range(20000)] + ["/v/x/!sub"]
        db.executemany(
            "INSERT INTO files(scan_id,path,parent,name,size,mtime) VALUES(?,?,?,?,?,?)",
            [(scan, p + "/f", p, "f", 5, 0) for p in parents])
        started = time.time()
        result = similar_folders(db, scan, EXTRAS)
        took = time.time() - started
        check("only the pairs with the one that differs", result["total"] == 20000,
              str(result["total"]))
        check("the list is cut and the total still says how many",
              len(result["pairs"]) == 300, str(len(result["pairs"])))
        check("in seconds", took < 5, "%.1f s" % took)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    names()
    many_folders_of_one_name()
    pairs_in_a_scan()
    print()
    if FAILURES:
        print("%d check(s) failed: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
