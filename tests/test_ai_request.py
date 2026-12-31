"""Checks on what the AI pass sends to Claude.

    python3 tests/test_ai_request.py

No request leaves this machine and no key is needed: the client is a stand-in
that records what it was handed.

The reason this file exists: the "which copy to keep" setting reached the local
rule engine and never the AI. The request carried only a modification time, so
with AI suggestions switched on the setting silently did nothing.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dupfinder import ai                                 # noqa: E402
from dupfinder.db import Database                        # noqa: E402
from test_suggestions import make_scan, verdicts_of      # noqa: E402

FAILURES: list[str] = []

# The response model needs pydantic, which ships with the SDK and is absent on
# a bare CI runner. The request is what is under test, so a placeholder will do.
ai._schema_models = lambda: object


def check(label: str, ok: bool, detail: str = "") -> None:
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "  <- " + detail))
    if not ok:
        FAILURES.append(label)


class FakeClient:
    """Records every request; answers with no suggestions, or raises."""

    def __init__(self, fail=None):
        self.requests = []
        self.fail = fail                    # the error of the first request
        self.messages = SimpleNamespace(parse=self._parse)
        self.beta = SimpleNamespace(messages=SimpleNamespace(parse=self._parse))

    def _parse(self, **request):
        self.requests.append(request)
        if self.fail and len(self.requests) == 1:
            raise self.fail
        return SimpleNamespace(stop_reason="end_turn",
                               parsed_output=SimpleNamespace(suggestions=[]))


def run(db, scan_id, prefer, fail=None):
    """One AI pass, in this thread. Returns the client that saw it."""
    config = {"keep_prefers": prefer, "ai_model": "claude-opus-5",
              "ai_effort": "high", "ai_batch_size": 12, "ai_max_groups": 300}
    engine = ai.AIEngine(db, config)
    client = FakeClient(fail)
    engine._client = lambda: client
    engine._run(scan_id, engine._collect(scan_id, None))
    return client


def payload_of(client):
    text = client.requests[0]["messages"][0]["content"]
    return json.loads(text[text.index("{"):])


def stamp(when):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when))


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="ai-test-")
    try:
        db = Database(os.path.join(tmp, "t.db"))
        now = time.time()
        year = 365 * 86400
        a, b = "/volume1/media/a/img.jpg", "/volume1/media/b/img.jpg"
        # a was re-saved just now, but its EXIF is the older one.
        # b carries no date of its own.
        scan = make_scan(db, [[
            (a, 5000, now, now - 5 * year),
            (b, 5000, now - 2 * year),
        ]], kind="near", similarity=95.0)

        print("\nthe setting reaches the request")
        for prefer, expected in (("oldest", "oldest"), ("newest", "newest"),
                                 ("whatever", "oldest")):
            client = run(db, scan, prefer)
            sent = payload_of(client).get("keep_prefers")
            check("%s is sent as %s" % (prefer, expected), sent == expected, str(sent))
            check("in a single request", len(client.requests) == 1,
                  str(len(client.requests)))

        print("\nand the instructions say what it means")
        system = client.requests[0]["system"]
        for word in ("keep_prefers", '"oldest"', '"newest"', "date_source",
                     '"content"', '"file_timestamp"'):
            check("%s is explained" % word, word in system)

        print("\neach copy carries the date the local rules would use")
        files = {f["path"]: f for f in payload_of(client)["groups"][0]["files"]}
        check("the date inside the file wins over a newer mtime",
              files[a]["date"] == stamp(now - 5 * year), str(files[a]))
        check("and is labelled as such", files[a]["date_source"] == "content",
              str(files[a]))
        check("without one it falls back to mtime",
              files[b]["date"] == stamp(now - 2 * year), str(files[b]))
        check("and says so", files[b]["date_source"] == "file_timestamp",
              str(files[b]))
        check("the file's own timestamp is still there",
              files[a]["modified"] == stamp(now), str(files[a]))

        print("\ncopies made on the same day stay distinguishable")
        noon = time.mktime((2026, 6, 1, 12, 0, 0, 0, 0, -1))
        same_day = make_scan(db, [[(a, 5000, noon), (b, 5000, noon + 60)]])
        files = payload_of(run(db, same_day, "oldest"))["groups"][0]["files"]
        check("a minute apart is two dates", files[0]["date"] != files[1]["date"],
              str(files))

        print("\na failed batch falls back to the rules with the same setting")
        for prefer, kept in (("oldest", a), ("newest", b)):
            run(db, scan, prefer, fail=RuntimeError("no network in this test"))
            v = verdicts_of(db, scan)
            check("%s keeps the right copy" % prefer, v.get(kept) == "keep", str(v))

        print("\na request is sent again only if it was not understood")
        rejected, busy = RuntimeError("bad request"), RuntimeError("rate limit")
        rejected.status_code, busy.status_code = 400, 429
        for error, sent in ((TimeoutError("timed out"), 1), (busy, 1),
                            (ValueError("answer cut off"), 1), (rejected, 2),
                            (TypeError("unexpected keyword 'fallbacks'"), 2)):
            n = len(run(db, scan, "oldest", fail=error).requests)
            check("%s: %d request(s)" % (error, sent), n == sent, str(n))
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
