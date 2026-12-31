"""Deletion suggestions.

Two engines, same output shape:

  * heuristic - always available, runs at the end of every scan. Ranks copies
    by path depth, folder quality, name markers ("copy", "(1)", "~") and age.
  * ai        - Claude reads the group metadata and proposes which copy to
    keep, which to delete, and how a merge across folders would look.

Neither engine ever touches the filesystem. They only write suggestions; the
user still has to tick the boxes and press delete.
"""

from __future__ import annotations

import json
import os
import re
import threading
import sys
import time
from typing import List, Literal, Optional

SYSTEM_PROMPT = """You are helping a Synology NAS owner clean up duplicate files.

For each group of duplicate or near-duplicate files you receive metadata only \
(paths, sizes, dates, similarity scores). You never see file \
contents and you must never assume anything about content beyond what the \
similarity score states.

For every group decide:
  - keep_path: exactly one path to keep. Prefer the copy in the best-organised \
location: a curated library folder over Downloads/Temp/Recovered, a shallow \
canonical path over a deeply nested one, an original filename over one marked \
"copy", "(1)", "- Kopie", "duplicate" or a trailing "~". Weigh age as \
described under "Which copy counts as the original".
  - verdicts: one entry per path. action is "keep" for the kept copy, "delete" \
for a copy that is safe to remove, or "review" when you are not confident.
  - merge_plan: if the copies are spread across folders that look like they \
should be consolidated, describe in one or two sentences what a merge would \
look like (which folder becomes canonical, what moves where). Otherwise say \
"No merge needed".
  - confidence: 0-100.

Which copy counts as the original:
  - keep_prefers in the input is the owner's setting: "oldest" means keep the \
original, "newest" means keep the latest version.
  - Compare the copies by "date", and only within their own group. date_source \
says where it comes from: "content" is the date inside the file (EXIF or video \
container), which survives copying; "file_timestamp" is the modification time, \
used where the file carries no date of its own. "modified" is context only; do \
not rank by it.
  - The copy at the preferred end outranks one that merely sits in a \
better-looking or shallower folder. It loses to a copy marker in its own \
filename and to sitting in Downloads/Temp/Recovered, and it never overrides the rules below, including the one about \
backup and archive paths.
  - When the dates in a group are equal, age says nothing: decide by location \
and filename.
  - When age decided, say so in the reason for the kept copy.

Be conservative. Rules you must follow:
  - Mark "review", never "delete", when similarity is below 100 and the paths \
suggest the files may be intentionally different versions (different resolution, \
draft vs final, per-year archives, backups of a live folder).
  - Never propose deleting every copy in a group.
  - Treat anything under a path containing "backup", "archive", "snapshot", \
"time machine", "versions" as intentional redundancy. Never mark it "delete"; \
mark it "review". Never choose it as keep_path while the group has a copy \
outside such a path: that copy is the original, and keeping the backup instead \
would delete it.
  - A group of exact duplicates (similarity 100) that differ only in folder is \
usually safe to deduplicate.

Return concise reasons; the user reads them in a table."""


# --------------------------------------------------------------------------
# Heuristic engine
# --------------------------------------------------------------------------
JUNK_MARKERS = re.compile(
    r"(\bcopy\b|\bkopie\b|\bcopia\b|\(\d+\)|\bduplicate\b|~$|\bconflicted\b|"
    r"\bconflict\b|\bold\b|_\d{1,2}$)",
    re.IGNORECASE,
)
BAD_DIRS = re.compile(
    r"(downloads?|temp|tmp|recovered|unsorted|inbox|import|desktop|to.?sort|"
    r"neuer ordner|new folder)", re.IGNORECASE
)
GOOD_DIRS = re.compile(
    r"(photo|foto|music|musik|video|documents?|dokumente|library|archive|"
    r"media|shared|projects?)", re.IGNORECASE
)
# How many suggestion rows go into one transaction.
SUGGEST_CHUNK = 2000

PROTECTED_DIRS = re.compile(
    r"(backup|archiv|snapshot|time.?machine|versions?|\.history)", re.IGNORECASE
)


# How much being the oldest (or newest) copy is worth, in the same units as
# the path signals above. Deliberately placed between them: age overturns a
# merely good-looking folder name, and loses to "copy (1)" in the filename
# (-25) and to a backup path (-30). Those two say something about the file's
# role; age only says something about the clock.
AGE_WEIGHT = 12.0


def score_keep(path: str, size: int) -> float:
    """Higher = better candidate to keep."""
    score = 0.0
    lower = path.lower()
    depth = path.count(os.sep)
    score -= depth * 1.5                       # shallow paths look canonical
    name = os.path.basename(path)
    if JUNK_MARKERS.search(os.path.splitext(name)[0]):
        score -= 25
    if BAD_DIRS.search(lower):
        score -= 15
    if GOOD_DIRS.search(lower):
        score += 10
    # Backup/archive copies are deliberately never *deleted* (see the verdict
    # loop), but they must not win "keep" either - promoting a backup would
    # delete the curated original and leave only the redundant copy.
    #
    # This comment described the rule for a long time without the code
    # implementing it, and the result was the worst outcome this tool can
    # produce: with the original under a path that scores badly - a download
    # folder, say - the backup won, and the only real copy was the one offered
    # for deletion. The penalty alone does not settle it, because a copy marker
    # and a download folder together outweigh it - so the ranking puts every
    # non-backup copy first and only then looks at this score.
    if PROTECTED_DIRS.search(lower):
        score -= 30
    score -= len(name) * 0.05
    score += min(size, 1 << 30) / (1 << 34)    # tiny nudge toward the larger copy
    # No time term here on purpose. It used to be `-= age_in_days * 0.01`,
    # which did two things nobody decided: it preferred the *newer* copy, and
    # at a hundredth of a point per day a file had to be seven years older to
    # outweigh a single "(1)" in its name. Age is compared within the group
    # now, where it belongs - see age_bonus.
    return score


def age_bonus(when: float, oldest: float, newest: float, prefer: str) -> float:
    """Where this copy sits between the oldest and newest of its group.

    Relative, not absolute. An absolute term would make every copy in an old
    library score alike and the signal vanish, while in a young library it
    would swamp everything else. What matters is which of *these* copies came
    first.
    """
    span = newest - oldest
    if span <= 0:
        return 0.0                      # same instant: no evidence either way
    position = (when - oldest) / span   # 0.0 = oldest, 1.0 = newest
    # Only the explicit "newest" flips the direction. Anything else - an old
    # config, a typo, a value from a future version - falls back to the
    # documented default instead of silently reversing what the tool keeps.
    return AGE_WEIGHT * (position if prefer == "newest" else (1.0 - position))


def copy_date(row, exact: bool) -> float:
    """When this copy came into being, for both engines.

    taken_at is read from EXIF or a video container and survives copying;
    mtime is the file's own timestamp and says only when it was last written,
    which copy tools set as they please. So the content date wins wherever it
    exists.

    Except between identical files. They carry the same date inside, so it
    separates nothing - and it is read from only one file of such a group,
    which would set that one's content date against the others' timestamps.
    """
    return (None if exact else row["taken_at"]) or row["mtime"]


def heuristic_suggestions(db, scan_id: int, group_ids=None, prefer="oldest") -> int:
    """Write a suggestion row for every group. Returns the number written.

    Two queries and a handful of batched writes, not three per group. The
    first shape of this ran one SELECT and one committed INSERT per group,
    which is fine for the few hundred groups a test scan produces and
    hopeless for a real library: a run over 45,000 groups became 45,000
    round-trips and 45,000 separate transactions, inside the HTTP request
    that the button fires. The button looked dead for minutes.

    The same lesson is already written down one file over, in cache_put_many.
    This one never got it.
    """
    where = "WHERE g.scan_id=?"
    params: list = [scan_id]
    if group_ids:
        where += " AND g.id IN (%s)" % ",".join("?" * len(group_ids))
        params.extend(group_ids)
    groups = db.query("SELECT g.* FROM groups g %s" % where, tuple(params))
    if not groups:
        return 0

    # Every member of every group in one pass. Ordering by group keeps the
    # buckets contiguous, which matters only for locality - the grouping below
    # does not depend on it.
    members_by_group: dict = {}
    for row in db.query(
            """SELECT m.group_id, f.id, f.path, f.size, f.mtime, f.taken_at,
                      m.similarity
               FROM group_members m
               JOIN files f ON f.id = m.file_id
               JOIN groups g ON g.id = m.group_id
               %s AND f.status='present'
               ORDER BY m.group_id""" % where, tuple(params)):
        members_by_group.setdefault(row["group_id"], []).append(row)

    now = time.time()
    pending = []
    for group in groups:
        members = members_by_group.get(group["id"], [])
        if len(members) < 2:
            continue
        exact = group["kind"] == "exact"
        when = {r["id"]: copy_date(r, exact) for r in members}
        oldest, newest = min(when.values()), max(when.values())
        score = {r["id"]: (score_keep(r["path"], r["size"])
                           + age_bonus(when[r["id"]], oldest, newest, prefer))
                 for r in members}
        # Outside a backup path first, whatever the scores say.
        ranked = sorted(
            members,
            key=lambda r: (not PROTECTED_DIRS.search(r["path"].lower()),
                           score[r["id"]]),
            reverse=True,
        )
        keeper = ranked[0]
        over_backup = score[keeper["id"]] < max(score.values())

        wanted_end = newest if prefer == "newest" else oldest
        by_age = newest > oldest and when[keeper["id"]] == wanted_end
        dated = not exact and any(r["taken_at"] for r in members)
        if over_backup:
            keep_reason = ("The other copy is a backup - this one is kept even "
                           "though its name or folder looks worse.")
        elif by_age:
            keep_reason = ("The %s copy of the group, by %s."
                           % ("newest" if prefer == "newest" else "oldest",
                              "the date in the file itself" if dated
                              else "file timestamp"))
        elif newest > oldest:
            keep_reason = ("Best location and filename - enough to outweigh "
                           "another copy being %s."
                           % ("newer" if prefer == "newest" else "older"))
        else:
            keep_reason = ("Best location and filename; the copies carry the "
                           "same date.")

        verdicts = {}
        for row in ranked:
            if row["id"] == keeper["id"]:
                verdicts[str(row["id"])] = {
                    "action": "keep",
                    "reason": keep_reason,
                }
            elif not exact:
                # Never "delete", whatever the score says. 100 here means the
                # perceptual hashes are equal, which any two films opening on
                # black frames manage - and the largest file of the group
                # carries 100 merely because the others were measured against
                # it, so for that one the kept copy's score is the real one.
                score = min(row["similarity"], keeper["similarity"])
                verdicts[str(row["id"])] = {
                    "action": "review",
                    "reason": ("Only %.0f%% similar - confirm it is not a "
                               "different version." % score) if score < 100 else
                              ("Looks the same, but the bytes differ - confirm "
                               "it is the same content."),
                }
            elif PROTECTED_DIRS.search(row["path"].lower()):
                verdicts[str(row["id"])] = {
                    "action": "review",
                    "reason": "Lives under a backup/archive path - redundancy may be intentional.",
                }
            else:
                verdicts[str(row["id"])] = {
                    "action": "delete",
                    "reason": "Identical to the kept copy.",
                }

        folders = {os.path.dirname(r["path"]) for r in members}
        if len(folders) > 1:
            merge_plan = ("Consolidate into %s; the other %d folder(s) hold the "
                          "same content." % (os.path.dirname(keeper["path"]), len(folders) - 1))
        else:
            merge_plan = "No merge needed - all copies are in the same folder."

        pending.append((
            group["id"], scan_id, "heuristic", keeper["id"],
            90 if exact else 55,
            "Keep %s" % os.path.basename(keeper["path"]),
            merge_plan, json.dumps(verdicts), now,
        ))

    sql = """INSERT INTO suggestions(group_id,scan_id,source,keep_file_id,
                 confidence,summary,merge_plan,verdicts,created_at)
             VALUES(?,?,?,?,?,?,?,?,?)
             ON CONFLICT(group_id) DO UPDATE SET
                 source=excluded.source, keep_file_id=excluded.keep_file_id,
                 confidence=excluded.confidence, summary=excluded.summary,
                 merge_plan=excluded.merge_plan, verdicts=excluded.verdicts,
                 created_at=excluded.created_at"""
    # Chunked rather than one giant statement: the verdict JSON of a very
    # large scan would otherwise sit in memory twice, once here and once in
    # sqlite's bound-parameter buffer.
    for i in range(0, len(pending), SUGGEST_CHUNK):
        db.executemany(sql, pending[i:i + SUGGEST_CHUNK])
    return len(pending)


def _guard_backups(files, verdicts, keep_id):
    """Hold the model to the backup rule the local engine follows.

    A backup copy is never offered for deletion. And if only backup copies
    would be kept while the group has a copy outside them, that copy is not
    offered either: it would delete the original and leave the redundant one.
    Everything becomes "review" then, so the decision stays with the user. The
    prompt asks for this; a prompt is not a guarantee.

    Returns (keep_id, overruled). overruled means the model's advice was for
    a backup, so its summary and merge plan must not be shown either.
    """
    backups = {str(f["id"]) for f in files if PROTECTED_DIRS.search(f["path"].lower())}
    kept = [fid for fid, v in verdicts.items()
            if v["action"] == "keep" and fid not in backups]
    overruled = 0 < len(backups) < len(files) and bool(
        str(keep_id) in backups or (verdicts and not kept))
    for fid, verdict in verdicts.items():
        if fid in backups:
            if verdict["action"] == "delete" or (overruled and not kept):
                verdict.update(action="review", reason=(
                    "Lives under a backup/archive path - redundancy may be intentional."))
        elif overruled and not kept:
            verdict.update(action="review", reason=(
                "The only copy suggested to keep is a backup - confirm this is "
                "not the original."))
    if overruled:
        keep_id = int(kept[0]) if kept else None
    return keep_id, overruled


# --------------------------------------------------------------------------
# Claude engine
# --------------------------------------------------------------------------
def _schema_models():
    """Build the pydantic response models lazily (pydantic ships with anthropic)."""
    from pydantic import BaseModel, Field

    class FileVerdict(BaseModel):
        path: str = Field(description="Absolute path exactly as given in the input")
        action: Literal["keep", "delete", "review"]
        reason: str = Field(description="One short sentence the user will read in a table")

    class GroupSuggestion(BaseModel):
        group_id: int
        keep_path: str
        verdicts: List[FileVerdict]
        merge_plan: str
        confidence: int = Field(ge=0, le=100)
        summary: str = Field(description="Under 90 characters")

    class SuggestionBatch(BaseModel):
        suggestions: List[GroupSuggestion]

    return SuggestionBatch


def _stamp(when: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when))


class AIEngine:
    """Runs Claude over the scan's groups in a background thread."""

    def __init__(self, db, config):
        self.db = db
        self.config = config
        self._thread: Optional[threading.Thread] = None
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._status = {
            "state": "idle", "scan_id": None, "done": 0, "todo": 0,
            "error": None, "model": None, "started_at": None, "finished_at": None,
        }

    def forget(self) -> bool:
        """Drop the last run's status. False while one is in flight.

        It names a scan_id, and after the database is emptied that scan no
        longer exists - including the error from a run against it, which
        would otherwise keep being reported about nothing.
        """
        if self.is_running():
            return False
        with self._lock:
            self._status = {
                "state": "idle", "scan_id": None, "done": 0, "todo": 0,
                "error": None, "model": None, "started_at": None,
                "finished_at": None,
            }
        return True

    # -- availability ---------------------------------------------------
    def availability(self) -> dict:
        try:
            import anthropic  # noqa: F401
        except ImportError:
            # Name the interpreter that is actually running. On a NAS there are
            # usually several, and installing into the wrong one looks exactly
            # like installing into the right one until nothing changes.
            return {"ok": False, "reason":
                    "The 'anthropic' package is not installed for %s. Install it "
                    "with: %s -m pip install anthropic"
                    % (sys.executable or "this interpreter",
                       sys.executable or "python3")}
        # Importing it is not the same as having it, and the way this fails
        # is genuinely confusing. If the package directory cannot be read -
        # pip run as root leaves it mode 700 root:root, and the service runs
        # as the package user - then Python still sees the directory entry,
        # fails to find __init__.py inside it, and imports it as a *namespace
        # package*: the import succeeds, __file__ is None, and not one name
        # is there. Until this check existed, availability() said ready and
        # the first request died with AttributeError.
        #
        # So say which of the two it is. __file__ is None for the unreadable
        # case and a real path for a genuinely wrong module, and the fix is
        # completely different either way - one is chmod, the other pip.
        if not hasattr(anthropic, "Anthropic"):
            where = getattr(anthropic, "__file__", None)
            if where:
                fix = ("The 'anthropic' module at %s has no Anthropic class, so "
                       "it is not the SDK. Reinstall with: %s -m pip install "
                       "--force-reinstall anthropic" % (where, sys.executable
                                                        or "python3"))
            else:
                paths = list(getattr(anthropic, "__path__", None) or [])
                fix = ("'anthropic' was found at %s but could not be read, so "
                       "Python imported an empty namespace package. This is a "
                       "permission problem, not a missing install: the service "
                       "runs as its own user and pip was probably run as root. "
                       "Fix it with: chmod -R a+rX %s"
                       % (paths[0] if paths else "an unknown path",
                          os.path.dirname(os.path.dirname(sys.executable))
                          if sys.executable else "<the venv>"))
            return {"ok": False, "reason": fix}
        if not self.config.api_key():
            return {"ok": False, "reason": "No Anthropic API key configured. Set it in "
                                           "Settings or export ANTHROPIC_API_KEY."}
        if not self.config["ai_enabled"]:
            return {"ok": False, "reason": "AI suggestions are disabled in settings."}
        return {"ok": True, "reason": "", "model": self.config["ai_model"]}

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict:
        with self._lock:
            st = dict(self._status)
        st["available"] = self.availability()
        return st

    def cancel(self) -> bool:
        if not self.is_running():
            return False
        self._cancel.set()
        return True

    def start(self, scan_id: int, group_ids=None) -> int:
        if self.is_running():
            raise RuntimeError("Suggestions are already being generated")
        avail = self.availability()
        if not avail["ok"]:
            raise RuntimeError(avail["reason"])

        groups = self._collect(scan_id, group_ids)
        if not groups:
            raise ValueError("No groups to analyse")

        self._cancel.clear()
        with self._lock:
            self._status.update(
                state="running", scan_id=scan_id, done=0, todo=len(groups),
                error=None, model=self.config["ai_model"],
                started_at=time.time(), finished_at=None,
            )
        self._thread = threading.Thread(
            target=self._run, args=(scan_id, groups), daemon=True, name="dupfinder-ai"
        )
        self._thread.start()
        return len(groups)

    # -- internals ------------------------------------------------------
    def _collect(self, scan_id, group_ids):
        where = "WHERE g.scan_id=?"
        params: list = [scan_id]
        if group_ids:
            where += " AND g.id IN (%s)" % ",".join("?" * len(group_ids))
            params.extend(group_ids)
        rows = self.db.query(
            "SELECT * FROM groups g %s ORDER BY g.wasted_bytes DESC LIMIT ?" % where,
            tuple(params) + (int(self.config["ai_max_groups"]),),
        )
        out = []
        for group in rows:
            members = self.db.query(
                """SELECT f.id, f.path, f.size, f.mtime, f.taken_at,
                          m.similarity
                   FROM group_members m JOIN files f ON f.id=m.file_id
                   WHERE m.group_id=? AND f.status='present'""",
                (group["id"],),
            )
            if len(members) < 2:
                continue
            exact = group["kind"] == "exact"
            out.append({
                "group_id": group["id"],
                "kind": group["kind"],
                "similarity": group["similarity"],
                "byte_verified": bool(group["verified"]),
                "files": [
                    {
                        "id": m["id"],
                        "path": m["path"],
                        "size_bytes": m["size"],
                        # To the second: copies made on the same day are
                        # common, and a bare day would make them look tied.
                        "date": _stamp(copy_date(m, exact)),
                        "date_source": ("content" if m["taken_at"] and not exact
                                        else "file_timestamp"),
                        "modified": _stamp(m["mtime"]),
                        "similarity_to_group": round(m["similarity"], 1),
                    }
                    for m in members
                ],
            })
        return out

    def _run(self, scan_id, groups):
        try:
            client = self._client()
            batch_size = max(1, int(self.config["ai_batch_size"]))
            for i in range(0, len(groups), batch_size):
                if self._cancel.is_set():
                    break
                batch = groups[i:i + batch_size]
                try:
                    self._process(client, scan_id, batch)
                except Exception as exc:  # noqa: BLE001
                    # One bad batch must not lose the rest; fall back locally.
                    with self._lock:
                        self._status["error"] = "%s: %s" % (type(exc).__name__, exc)
                    heuristic_suggestions(
                        self.db, scan_id, [g["group_id"] for g in batch],
                        prefer=self.config["keep_prefers"])
                with self._lock:
                    self._status["done"] += len(batch)
            state = "cancelled" if self._cancel.is_set() else "done"
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._status["error"] = "%s: %s" % (type(exc).__name__, exc)
            state = "error"
        with self._lock:
            self._status["state"] = state
            self._status["finished_at"] = time.time()

    def _client(self):
        import anthropic

        return anthropic.Anthropic(api_key=self.config.api_key())

    def _process(self, client, scan_id, batch):
        SuggestionBatch = _schema_models()
        # Only the explicit "newest" flips the direction, as in age_bonus.
        prefer = "newest" if self.config["keep_prefers"] == "newest" else "oldest"
        payload = json.dumps({"keep_prefers": prefer, "groups": batch}, indent=1)
        user_text = (
            "Here are %d duplicate groups from a NAS scan. Decide what to keep, "
            "what is safe to delete, and how a merge would look.\n\n%s"
            % (len(batch), payload)
        )

        request = dict(
            model=self.config["ai_model"],
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            thinking={"type": "adaptive"},
            output_config={"effort": self.config["ai_effort"]},
            messages=[{"role": "user", "content": user_text}],
            output_format=SuggestionBatch,
        )

        try:
            # Server-side refusal fallbacks keep the batch working even if a
            # safety classifier declines; drop back to the stable endpoint on
            # SDK versions that do not expose them yet.
            response = client.beta.messages.parse(
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                **request,
            )
        except Exception as exc:                        # noqa: BLE001
            # Only where the call itself was not understood: an older SDK
            # (AttributeError, TypeError) or an endpoint that turned the
            # request down. After a timeout or an unusable answer the request
            # may have been worked on already, and sending it again pays twice.
            if not (isinstance(exc, (AttributeError, TypeError))
                    or getattr(exc, "status_code", None) in (400, 404)):
                raise
            response = client.messages.parse(**request)

        if getattr(response, "stop_reason", None) == "refusal":
            raise RuntimeError("The model declined to analyse this batch")

        parsed = getattr(response, "parsed_output", None)
        if parsed is None:
            raise RuntimeError("No structured output returned")

        by_group = {g["group_id"]: g for g in batch}
        now = time.time()
        for suggestion in parsed.suggestions:
            group = by_group.get(suggestion.group_id)
            if not group:
                continue
            path_to_id = {f["path"]: f["id"] for f in group["files"]}
            verdicts = {}
            for verdict in suggestion.verdicts:
                fid = path_to_id.get(verdict.path)
                if fid is None:
                    continue
                action = verdict.action
                # The model is asked to be careful with these; this makes sure.
                # Only byte-identical files may be offered for deletion.
                if action == "delete" and group["kind"] != "exact":
                    action = "review"
                verdicts[str(fid)] = {"action": action, "reason": verdict.reason}
            # Safety net: the UI must never be told to delete an entire group.
            actions = [v["action"] for v in verdicts.values()]
            if verdicts and "keep" not in actions:
                keep_id = path_to_id.get(suggestion.keep_path)
                if keep_id is None:
                    keep_id = group["files"][0]["id"]
                verdicts[str(keep_id)] = {
                    "action": "keep",
                    "reason": "Kept automatically - a group must retain one copy.",
                }
            keep_file_id, overruled = _guard_backups(
                group["files"], verdicts, path_to_id.get(suggestion.keep_path))
            confidence = int(suggestion.confidence)
            summary, merge_plan = suggestion.summary[:200], suggestion.merge_plan
            if overruled:
                # All three describe the advice that was just set aside.
                confidence = None
                summary = "Check by hand - the AI favoured a backup copy"
                merge_plan = ("None. The AI's plan was built around a backup copy "
                              "and is not shown; decide which copy to keep first.")
            self.db.execute(
                """INSERT INTO suggestions(group_id,scan_id,source,keep_file_id,
                       confidence,summary,merge_plan,verdicts,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(group_id) DO UPDATE SET
                       source=excluded.source, keep_file_id=excluded.keep_file_id,
                       confidence=excluded.confidence, summary=excluded.summary,
                       merge_plan=excluded.merge_plan, verdicts=excluded.verdicts,
                       created_at=excluded.created_at""",
                (suggestion.group_id, scan_id, "ai", keep_file_id,
                 confidence, summary, merge_plan, json.dumps(verdicts), now),
            )
