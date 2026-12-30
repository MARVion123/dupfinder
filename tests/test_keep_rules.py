"""Two ways the wrong copy used to be kept.

    python3 tests/test_keep_rules.py

The AI was told to keep a backup and delete the other copy instead, which is
the original. And a scan started from the command line ignored the "which copy
to keep" setting. No API call is made here and no key is needed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "tests"))

from dupfinder import ai                                 # noqa: E402
from dupfinder.db import Database                        # noqa: E402
from test_suggestions import make_scan, verdicts_of      # noqa: E402

FAILURES: list[str] = []

# Needs pydantic, which a bare CI runner lacks. The fake answers with plain
# objects, so the model class is never used.
ai._schema_models = lambda: object


def check(label: str, ok: bool, detail: str = "") -> None:
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "  <- " + detail))
    if not ok:
        FAILURES.append(label)


def ai_verdicts(db, answer):
    """Feed one exact group and the model's `answer` {path: action} through
    the AI engine; return what ends up in the database."""
    now = time.time()
    scan = make_scan(db, [[(path, 5000, now) for path in answer]])
    config = {"keep_prefers": "oldest", "ai_model": "claude-opus-5",
              "ai_effort": "high", "ai_batch_size": 12, "ai_max_groups": 300}
    engine = ai.AIEngine(db, config)
    groups = engine._collect(scan, None)
    keep = next((p for p, a in answer.items() if a == "keep"), "")
    suggestion = SimpleNamespace(
        group_id=groups[0]["group_id"], keep_path=keep, confidence=90,
        summary="s", merge_plan="m",
        verdicts=[SimpleNamespace(path=p, action=a, reason="r")
                  for p, a in answer.items()])

    def parse(**request):
        return SimpleNamespace(stop_reason="end_turn", parsed_output=SimpleNamespace(
            suggestions=[suggestion]))

    engine._client = lambda: SimpleNamespace(
        messages=SimpleNamespace(parse=parse),
        beta=SimpleNamespace(messages=SimpleNamespace(parse=parse)))
    engine._run(scan, groups)
    check("the batch went through", engine._status["error"] is None,
          str(engine._status["error"]))
    return verdicts_of(db, scan)


def cli_scan(tmp, prefer):
    """A real `dupfinder scan` over two identical files. Returns the kept path."""
    base = os.path.join(tmp, prefer)
    data, root = os.path.join(base, "data"), os.path.join(base, "root")
    now = time.time()
    for name, when in (("alt", now - 3 * 365 * 86400), ("neu", now)):
        folder = os.path.join(root, name)
        os.makedirs(folder)
        path = os.path.join(folder, "doc.bin")
        with open(path, "wb") as fh:
            fh.write(b"same bytes " * 2000)
        os.utime(path, (when, when))
    os.makedirs(data)
    with open(os.path.join(data, "config.json"), "w", encoding="utf-8") as fh:
        json.dump({"keep_prefers": prefer, "roots_allowlist": [root]}, fh)
    out = subprocess.run(
        [sys.executable, "-m", "dupfinder", "--data-dir", data, "scan", root],
        cwd=REPO, capture_output=True, text=True, timeout=60)
    check("the scan ran", out.returncode == 0, out.stdout + out.stderr)
    db = Database(os.path.join(data, "dupfinder.db"))
    scan = db.one("SELECT id FROM scans ORDER BY id DESC LIMIT 1")["id"]
    return [os.path.basename(os.path.dirname(p))
            for p, action in verdicts_of(db, scan).items() if action == "keep"]


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="keep-test-")
    try:
        db = Database(os.path.join(tmp, "t.db"))
        original, backup = "/volume1/downloads/a.jpg", "/volume1/backup/a.jpg"
        other = "/volume1/photo/a.jpg"

        print("\nthe instructions protect the original, not the backup")
        check("no order to delete the other copy",
              "delete the other" not in ai.SYSTEM_PROMPT)
        check("a backup is never the kept copy while an original exists",
              "Never choose it as keep_path while the group has a copy outside"
              in ai.SYSTEM_PROMPT)

        print("\nand an answer that ignores them is held back")
        v = ai_verdicts(db, {backup: "keep", original: "delete"})
        check("the original is not offered for deletion",
              v[original] == "review", str(v))
        v = ai_verdicts(db, {original: "keep", backup: "delete"})
        check("nor is the backup", v == {original: "keep", backup: "review"}, str(v))

        print("\neverything else passes through")
        v = ai_verdicts(db, {other: "keep", original: "delete", backup: "review"})
        check("a second original may go when the first is kept",
              v == {other: "keep", original: "delete", backup: "review"}, str(v))
        v = ai_verdicts(db, {other: "keep", original: "delete"})
        check("a group without backups is untouched",
              v == {other: "keep", original: "delete"}, str(v))

        print("\na scan from the command line follows the setting")
        for prefer, folder in (("oldest", "alt"), ("newest", "neu")):
            kept = cli_scan(tmp, prefer)
            check("%s keeps %s" % (prefer, folder), kept == [folder], str(kept))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILURES:
        print("%d check(s) failed: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
