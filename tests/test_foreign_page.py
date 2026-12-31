"""A web page open in the same browser must not be able to give commands.

    python3 tests/test_foreign_page.py

Without a token the server took any POST. A page anywhere on the web can make
a browser send one to an address on the local network, as long as it is sent
as a form or as plain text. JSON it can only send after the server agreed.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dupfinder.config import Config                       # noqa: E402
from dupfinder.server import serve                        # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "  <- " + detail))
    if not ok:
        FAILURES.append(label)


def main() -> int:
    base = tempfile.mkdtemp(prefix="foreign-")
    try:
        for token in ("", "secret"):
            print("\n%s" % ("with a token" if token else "without a token"))
            config = Config(os.path.join(base, token or "open"))
            config.update({"host": "127.0.0.1", "port": 0, "auth_token": token,
                           "roots_allowlist": [base]})
            _app, httpd = serve(config)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()

            def send(method, path, ctype=None, body=None, bearer=""):
                conn = http.client.HTTPConnection(*httpd.server_address[:2], timeout=10)
                headers = {"Content-Type": ctype} if ctype else {}
                if bearer:
                    headers["Authorization"] = "Bearer " + bearer
                conn.request(method, path, body, headers)
                answer = conn.getresponse()
                answer.read()
                allows = answer.getheader("Access-Control-Allow-Origin")
                conn.close()
                return answer.status, allows

            on = json.dumps({"dry_run": True})
            if token:
                check("the token decides, whatever the type",
                      send("POST", "/api/config", "text/plain", on)[0] == 401
                      and send("POST", "/api/config", "text/plain", on, token)[0] == 200)
            else:
                for ctype in ("text/plain", "application/x-www-form-urlencoded",
                              "multipart/form-data; boundary=x",
                              "text/plain; application/json", None):
                    status = send("POST", "/api/config", ctype, on)[0]
                    check("%s is refused" % ctype, status == 415, str(status))
                check("and nothing was changed", config["dry_run"] is False)
                status, allows = send("OPTIONS", "/api/config")
                check("the browser's question gets no permission",
                      status >= 400 and allows is None, "%s %s" % (status, allows))
                status = send("POST", "/api/config",
                              "application/json; charset=utf-8", on)[0]
                check("the interface's own requests work",
                      status == 200 and config["dry_run"] is True, str(status))
                check("also without a body",
                      send("POST", "/api/scan/cancel", "application/json")[0] == 200)
                check("reading is unaffected", send("GET", "/api/status")[0] == 200)
            httpd.shutdown()
            httpd.server_close()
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
