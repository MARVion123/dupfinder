"""The scan engine.

Five escalating passes, each one cheaper than the next is expensive:

  1. walk      - collect every file, skip excludes and hardlink twins
  2. size      - only sizes that occur more than once can be duplicates
  3. quick     - md5 of head+tail+size, 128 KiB per file
  4. md5       - full content hash of whatever survived
  5. verify    - byte-for-byte proof of every md5 match (optional, on by default);
                 mostly done by pass 4, which compares what it reads anyway
  6. fuzzy     - CTPH + perceptual hashing to rate *near* duplicates

There is no time limit and no file-count limit. A scan can run for days; it
reports progress continuously, can be cancelled at any point, and can be
started again - the hash cache means a re-run only pays for what changed.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import random
import re
import sqlite3
import sys
import threading
import time
import traceback
from array import array
from collections import defaultdict

from . import hashing, nearest
from .hashing import Cancelled
from .helpers import HelperPool
from .safety import check_allowed

BATCH = 400

# How many candidates are resolved against the cache before the misses among
# them are handed to the workers. Big enough that dispatch overhead disappears,
# small enough that progress keeps moving and a cancel is noticed promptly.
FUZZY_CHUNK = 256

# How many byte-hashed files one perceptual hash is worth when deciding whether
# worker processes pay off. 32 pictures are enough to start them.
PERCEPTUAL_WEIGHT = 8

# Finished hashes are written out at least this often. Counting files alone is
# not enough: 400 films are hours of reading, and a power cut or a stopped
# service gets no chance to save what is still in memory.
SAVE_SECONDS = 15

# The same for the comparison of all pictures or videos. One save is about five
# bytes per picture, so 8 MB for 1.6 million of them.
COMPARE_SAVE_SECONDS = 60


def _cpu_count() -> int:
    """Cores this process may actually use, not what the box advertises."""
    try:
        return max(1, len(os.sched_getaffinity(0)))     # honours cgroup pinning
    except AttributeError:
        return max(1, os.cpu_count() or 1)


def _chunks(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _fuzzy_jobs(jobs):
    """Several candidates in one trip to a worker."""
    return [_fuzzy_job(job) for job in jobs]


def _fuzzy_job(job):
    """Hash one candidate. Runs in a worker process.

    Lives at module level because that is what a worker can import. On Linux
    the pool forks and this is academic; on Windows each worker starts a fresh
    interpreter and re-imports the main module, which is why `python -m
    dupfinder` guards its entry point - without that guard every worker would
    start the whole program again.

    Plain tuples in and out, on purpose: this crosses a process boundary, so
    there is no database handle, no cancel event and no scanner state in here -
    none of that would pickle, and sharing it would be wrong even if it did.
    Cancellation is handled by the parent, which stops handing out jobs.
    """
    path, size, max_bytes, need_fz, need_dh = job
    fz = dh = taken = None
    if need_fz:
        try:
            fz = hashing.fuzzy_hash(path, size, None, max_bytes)
        except OSError:
            fz = None
    if need_dh:
        # The creation time rides along here because the file is open anyway.
        # For video, duration and creation_time come out of the single ffprobe
        # call video_dhash needed regardless.
        ext = os.path.splitext(path)[1].lower()
        if ext in hashing.VIDEO_EXTS:
            duration, taken = hashing.video_probe(path)
            dh = hashing.video_dhash(path, duration)
        else:
            dh = hashing.image_dhash(path)
            taken = hashing.taken_at(path, ext)
    return fz, dh, taken


PHASES = [
    ("walk", "Indexing files"),
    ("size", "Grouping by size"),
    ("quick", "Partial hashing"),
    ("md5", "Full MD5 hashing"),
    ("verify", "Byte-for-byte verification"),
    ("fuzzy", "Near-duplicate analysis"),
    ("group", "Building result groups"),
]


def _unchanged(row) -> bool:
    """Is this still the file the index describes?"""
    try:
        st = os.stat(row["path"])
    except OSError:
        return False
    return st.st_size == row["size"] and abs(st.st_mtime - row["mtime"]) < 0.001


class _Pending:
    """Finished work on its way to the database, written in batches.

    One commit per file would cost more than the hashing on rotating disks, so
    results are collected - up to BATCH files or SAVE_SECONDS, whichever comes
    first. Leaving the `with` block writes the rest, also when a pause or an
    error is what ended it.
    """

    def __init__(self, db, column):
        self.db = db
        self.sql = "UPDATE files SET %s=? WHERE id=?" % column
        self.updates = []       # (value, file id)
        self.cached = []        # rows for Database.cache_put_many
        self.proofs = []        # rows for Database.verify_put_many
        self._saved = time.time()

    def save_if_due(self):
        if (len(self.updates) >= BATCH
                or time.time() - self._saved >= SAVE_SECONDS):
            self.save()

    def save(self):
        self.db.cache_put_many(self.cached)
        self.cached = []
        self.db.verify_put_many(self.proofs)
        self.proofs = []
        if self.updates:
            self.db.executemany(self.sql, self.updates)
            self.updates = []
        self._saved = time.time()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.save()
            return
        try:
            self.save()
        except Exception:       # noqa: BLE001 - must not mask the real error
            pass


class _UnionFind:
    def __init__(self):
        self.parent = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:      # path compression
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra

    def groups(self):
        out = defaultdict(list)
        for node in list(self.parent):
            out[self.find(node)].append(node)
        return out


class _ComparePosition:
    """Where the comparison of one kind of file stands, and what it has found.

    Found pairs are not listed - there can be billions. What the pass needs of
    them is who belongs together and the best score of each hash, and that is
    five bytes per hash however many pairs there were.

    It is carried on only if the same hashes are compared in the same way. A
    picture added or removed in between shifts every position, and the
    comparison starts over.
    """

    def __init__(self, db, scan_id, kind, values, files, frames, floor, links):
        self.db, self.key = db, (scan_id, kind)
        self.links = links
        self.done = 0
        self.best = bytearray(len(values))
        self.roots = array("I", range(len(values)))
        # The few files that have a byte-hash match too. Their score depends on
        # who the partners are, so with any of them around those count as well.
        self.special = [f for ids in files for f in ids if f in links.partners]
        digest = hashlib.sha256(repr(
            (1, nearest.BLOCK, frames, floor, len(values))).encode())
        for chunk in _chunks(values, 10000):
            digest.update(b"".join([v.to_bytes(frames * 8, "big") for v in chunk]))
        if self.special:
            digest.update(repr((files, [
                (f, sorted(links.partners[f])) for f in self.special])).encode())
        self.basis = digest.hexdigest()

    def load(self):
        row = self.db.one(
            "SELECT * FROM compare_progress WHERE scan_id=? AND kind=?", self.key)
        if (not row or row["basis"] != self.basis
                or len(row["best"]) != len(self.best)
                or len(row["roots"]) != len(self.roots) * self.roots.itemsize):
            return
        self.done = row["done"]
        self.best = bytearray(row["best"])
        self.roots = array("I", row["roots"])
        for fid, score in json.loads(row["files"]):
            self.links.raise_best(fid, score)

    def save(self, done):
        """Never raises: a position that cannot be written costs time later,
        and that is no reason to lose the scan now."""
        try:
            self.db.execute(
                "INSERT OR REPLACE INTO compare_progress"
                "(scan_id,kind,basis,done,roots,best,files) VALUES(?,?,?,?,?,?,?)",
                self.key + (self.basis, done, self.roots.tobytes(),
                            bytes(self.best), json.dumps(
                                [(f, self.links.best[f]) for f in self.special])))
        except sqlite3.Error:
            self.db.connect().rollback()

    def find(self, i):
        roots = self.roots
        while roots[i] != i:
            roots[i] = i = roots[roots[i]]
        return i

    def join(self, i, j):
        i, j = self.find(i), self.find(j)
        if i != j:
            self.roots[j] = i


class _Links:
    """What connects the near-duplicates: who belongs together, and how closely.

    Holds the byte-hash pairs as they are, but not the perceptual ones. A
    thousand films opening on the same black frames are half a million pairs,
    and with the whole library compared that number has no ceiling. Nothing
    downstream needs the list: a group needs to know its members, the score of
    a member against the representative - recomputed from the two hashes when
    asked - and the best score each file reached against anybody.
    """

    def __init__(self, pairs):
        self.pairs = pairs
        self.partners = defaultdict(set)    # byte-hash matches of each file
        self.best = {}
        self.hashes = {}                    # file id -> (hash, frames, floor)
        self._uf = _UnionFind()
        for (a, b), score in pairs.items():
            self.partners[a].add(b)
            self.partners[b].add(a)
            self.join(a, b)
            self.raise_best(a, score)
            self.raise_best(b, score)

    def join(self, a, b):
        self._uf.union(a, b)

    def raise_best(self, fid, score):
        if score > self.best.get(fid, 0):
            self.best[fid] = score

    def score(self, a, b):
        """The score of this pair, 0 if it did not match directly."""
        known = self.pairs.get((a, b) if a < b else (b, a))
        if known:
            return known
        one, two = self.hashes.get(a), self.hashes.get(b)
        if not one or not two or one[1:] != two[1:]:
            return 0
        value, frames, floor = one
        score = nearest.score(value, two[0], frames)
        return score if score >= floor else 0

    def indirect(self, a, b):
        """Best known score linking two members that were joined transitively."""
        return max(self.best.get(a, 0), self.best.get(b, 0)) * 0.9

    def groups(self):
        return self._uf.groups().values()


def name_similarity(a: str, b: str) -> float:
    """0..1 similarity of two file names, ignoring case and copy markers."""
    import difflib
    import re

    def clean(s):
        s = os.path.splitext(s)[0].lower()
        s = re.sub(r"[\s_\-]*\(?\b(copy|kopie|copia|\d{1,3})\)?$", "", s)
        return re.sub(r"[^a-z0-9]+", "", s)

    ca, cb = clean(a), clean(b)
    if not ca or not cb:
        return 0.0
    return difflib.SequenceMatcher(None, ca, cb).ratio()


# Folder names that mean the same thing. Two folders called "Video" and
# "Videos" holding the same files are almost always one folder that got split,
# and that is worth flagging louder than a coincidental overlap.
_FOLDER_SYNONYMS = [
    {"pic", "pics", "picture", "pictures", "photo", "photos", "img", "imgs",
     "image", "images", "bild", "bilder", "foto", "fotos"},
    {"video", "videos", "vid", "vids", "movie", "movies", "film", "filme",
     "clip", "clips"},
    {"doc", "docs", "document", "documents", "dokument", "dokumente"},
    {"backup", "backups", "sicherung", "sicherungen", "bak"},
    {"download", "downloads", "dl"},
    {"music", "musik", "audio", "songs", "song", "sound", "sounds"},
    {"archive", "archives", "archiv", "archive alt", "old", "alt"},
    {"new", "neu", "neue"},
    {"tmp", "temp", "temporary"},
]


def _normalise_folder(name: str) -> str:
    lowered = re.sub(r"[^a-z0-9]+", "", name.lower())
    return re.sub(r"(e?s)$", "", lowered) or lowered


def folder_kinship(a: str, b: str) -> tuple[bool, str]:
    """Do these two folder names mean the same thing?

    Returns (related, why). Used to lift a pair like Video/Videos above a pair
    that merely happens to share files - the first is one folder that got
    split, the second may be a deliberate copy.
    """
    name_a, name_b = os.path.basename(a), os.path.basename(b)
    if not name_a or not name_b:
        return False, ""
    low_a, low_b = name_a.lower(), name_b.lower()
    if low_a == low_b:
        return True, "same name, different case or location"
    norm_a, norm_b = _normalise_folder(name_a), _normalise_folder(name_b)
    if norm_a and norm_a == norm_b:
        return True, "singular and plural of the same word"
    for group in _FOLDER_SYNONYMS:
        if low_a in group and low_b in group:
            return True, "two words for the same thing"
        if norm_a in group and norm_b in group:
            return True, "two words for the same thing"
    if norm_a and norm_b and (norm_a.startswith(norm_b) or norm_b.startswith(norm_a)):
        if abs(len(norm_a) - len(norm_b)) <= 4:
            return True, "one name is the other with a suffix"
    if name_similarity(name_a, name_b) >= 0.85:
        return True, "near-identical names"
    return False, ""


class ScanEngine:
    """Owns the single active scan. Thread-safe."""

    def __init__(self, db, config):
        self.db = db
        self.config = config
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        # Always present so the HTTP endpoints have somewhere to route a
        # claim, even between scans. Whether anything is ever offered to it is
        # decided per chunk by the helpers_enabled setting, so the switch takes
        # effect without restarting anything.
        self.helpers = HelperPool(timeout=float(config["helper_timeout"]))
        # Per-scan trust in whatever machine is helping. A helper has not
        # proved itself until some of its answers have been recomputed here
        # and matched; once it is caught out it is not asked again this scan.
        self._helper_trusted = True
        self._helper_proved = False
        # Files the full-hash pass of this scan has already compared.
        self._proven = set()
        # Whether the interrupt now in flight is a pause or a stop. Set by
        # whoever asks for it; read once, in the Cancelled branch.
        self._paused = False
        self._status = self._blank_status()

    @staticmethod
    def _blank_status() -> dict:
        """The status of an engine that has not scanned anything yet."""
        return {
            "state": "idle",
            "scan_id": None,
            "root": None,
            "phase": None,
            "phase_label": None,
            "phase_index": 0,
            "phase_total": len(PHASES),
            "current": "",
            "files_seen": 0,
            "bytes_seen": 0,
            "files_hashed": 0,
            "bytes_hashed": 0,
            "todo": 0,
            "done": 0,
            "groups_found": 0,
            "wasted_bytes": 0,
            "started_at": None,
            "finished_at": None,
            "error": None,
            "resumed": False,
            "cache_hits": 0,
            "reused_dirs": 0,
            "note": "",
        }

    # -- public API ----------------------------------------------------
    def forget(self) -> bool:
        """Drop what the last scan left in memory. False while one is running.

        The status outlives the rows it describes. Emptying the database
        removes every scan, and the header went on reading "Ready ·
        /volume1/photo · 2h 21m" from this dictionary - naming a folder whose
        scan no longer exists anywhere. Someone emptying the database is
        usually doing it so that nothing points at those paths any more, and
        a line in the header that still does is the one place they cannot
        reach.
        """
        if self.is_running():
            return False
        with self._lock:
            self._status = self._blank_status()
        return True

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict:
        with self._lock:
            st = dict(self._status)
        started = st.get("started_at")
        st["elapsed"] = (time.time() - started) if started and st["state"] == "running" else (
            (st.get("finished_at") or 0) - started if started else 0
        )
        todo, done = st.get("todo") or 0, st.get("done") or 0
        st["phase_progress"] = round(done * 100.0 / todo, 1) if todo else None
        # What another machine actually contributed. These numbers existed
        # only to size the next offer, which meant the one question a helper
        # raises - is it doing anything, and is it being believed - had no
        # answer anywhere.
        helpers = self.helpers.stats()
        helpers["trusted"] = self._helper_trusted
        helpers["enabled"] = bool(self.config["helpers_enabled"])
        st["helpers"] = helpers
        return st

    def start(self, root: str, options: dict | None = None) -> int:
        if self.is_running():
            raise RuntimeError("A scan is already running")
        root = check_allowed(root, self.config["roots_allowlist"])
        if not os.path.isdir(root):
            raise ValueError("%s is not a directory" % root)

        opts = {
            "verify_bytes": self.config["verify_bytes"],
            "near_duplicates": self.config["near_duplicates"],
            "near_threshold": self.config["near_threshold"],
            "image_similarity": self.config["image_similarity"],
            "min_size": self.config["min_size"],
            "max_size": self.config["max_size"],
            "follow_symlinks": self.config["follow_symlinks"],
            "quick_rescan": self.config["quick_rescan"],
        }
        opts.update(options or {})

        cur = self.db.execute(
            "INSERT INTO scans(root,state,phase,started_at,options) VALUES(?,?,?,?,?)",
            (root, "running", "walk", time.time(), json.dumps(opts)),
        )
        scan_id = cur.lastrowid

        self._cancel.clear()
        self._paused = False
        self._helper_trusted = True
        self._helper_proved = False
        with self._lock:
            self._status.update(
                state="running", scan_id=scan_id, root=root, phase="walk",
                phase_label=PHASES[0][1], phase_index=1, current="",
                files_seen=0, bytes_seen=0, files_hashed=0, bytes_hashed=0,
                todo=0, done=0, groups_found=0, wasted_bytes=0,
                started_at=time.time(), finished_at=None, error=None,
                cache_hits=0, reused_dirs=0, resumed=False,
            )
        self._thread = threading.Thread(
            target=self._run, args=(scan_id, root, opts), daemon=True,
            name="dupfinder-scan",
        )
        self._thread.start()
        return scan_id

    def cancel(self) -> bool:
        if not self.is_running():
            return False
        self._paused = False
        self._cancel.set()
        return True

    def pause(self) -> bool:
        """Stop where we are, and mark the scan as resumable.

        The same interrupt as cancel - the difference is only what the scan is
        called afterwards, and therefore whether it is offered for resuming.
        Everything a cancelled scan keeps, a paused one keeps too; the hashes
        are in the cache either way.
        """
        if not self.is_running():
            return False
        self._paused = True
        self._cancel.set()
        return True

    def resumable(self, scan_id=None):
        """The paused scan, or None. Without an id: the most recent one."""
        if scan_id is None:
            return self.db.one(
                "SELECT * FROM scans WHERE state='paused' ORDER BY id DESC LIMIT 1")
        return self.db.one(
            "SELECT * FROM scans WHERE id=? AND state='paused'", (scan_id,))

    def resume(self, scan_id=None) -> int:
        """Carry a paused scan on, in the same scan row.

        It does not re-enter the phase it stopped in. It does not need to:
        everything expensive is already on disk - the file index in `files`,
        every hash in `hash_cache` - so running the chain again walks past all
        of it. What a resume actually costs is one more pass over the
        directory tree and the arithmetic of grouping, both minutes rather
        than the hours the hashing took.

        The derived rows are cleared first. Groups are inserted, not upserted,
        so a second pass over the same scan would otherwise report every
        duplicate twice. They are rebuilt within the same run, from data that
        never left the database.

        The comparison of all pictures with each other is the exception: it
        takes hours on a large library and leaves no hashes behind. It saves
        its own position, see _ComparePosition.
        """
        if self.is_running():
            raise RuntimeError("A scan is already running")
        row = self.resumable(scan_id)
        if row is None:
            raise ValueError("No paused scan to resume")

        scan_id = row["id"]
        root = row["root"]
        try:
            opts = json.loads(row["options"] or "{}")
        except ValueError:
            opts = {}
        if not os.path.isdir(root):
            raise ValueError("%s is no longer there" % root)

        self.db.execute(
            "DELETE FROM group_members WHERE group_id IN "
            "(SELECT id FROM groups WHERE scan_id=?)", (scan_id,))
        self.db.execute("DELETE FROM groups WHERE scan_id=?", (scan_id,))
        self.db.execute("DELETE FROM suggestions WHERE scan_id=?", (scan_id,))
        self.db.execute(
            "UPDATE scans SET state='running', finished_at=NULL, error=NULL, "
            "groups_found=0, wasted_bytes=0 WHERE id=?", (scan_id,))

        self._cancel.clear()
        self._paused = False
        self._helper_trusted = True
        self._helper_proved = False
        with self._lock:
            self._status.update(
                state="running", scan_id=scan_id, root=root, phase="walk",
                phase_label=PHASES[0][1], phase_index=1, current="",
                files_seen=0, bytes_seen=0, files_hashed=0, bytes_hashed=0,
                todo=0, done=0, groups_found=0, wasted_bytes=0,
                started_at=time.time(), finished_at=None, error=None,
                cache_hits=0, reused_dirs=0, resumed=True,
            )
        self._thread = threading.Thread(
            target=self._run, args=(scan_id, root, opts), daemon=True,
            name="dupfinder-scan",
        )
        self._thread.start()
        return scan_id

    # -- internals -----------------------------------------------------
    def _set(self, **kw):
        with self._lock:
            self._status.update(kw)

    def _bump(self, key, amount=1):
        with self._lock:
            self._status[key] = (self._status.get(key) or 0) + amount

    def _phase(self, name, todo=0):
        idx = next((i for i, (n, _) in enumerate(PHASES) if n == name), 0)
        self._set(phase=name, phase_label=PHASES[idx][1], phase_index=idx + 1,
                  todo=todo, done=0, current="")
        self.db.execute("UPDATE scans SET phase=? WHERE id=?", (name, self._status["scan_id"]))

    def _abort_if_cancelled(self):
        if self._cancel.is_set():
            raise Cancelled()

    # -- parallel hashing ----------------------------------------------
    def _open_pool(self, work_items):
        """A process pool for the fuzzy pass, or None to stay on one core.

        Not worth starting for a handful of files: on Windows and on DSM each
        worker is a fresh interpreter, and that costs more than it saves until
        there is real work to spread. Returns None on any failure - a NAS that
        cannot fork should still finish the scan, just slower.
        """
        workers = int(self.config["fuzzy_workers"])
        if workers <= 0:
            # Leave a core for the rest of the NAS; this pass runs for hours
            # and the box is usually also serving files while it does.
            workers = max(1, _cpu_count() - 1)
        if workers < 2 or work_items < FUZZY_CHUNK:
            return None
        try:
            from concurrent.futures import ProcessPoolExecutor

            pool = ProcessPoolExecutor(max_workers=workers)
        except Exception as exc:                        # noqa: BLE001
            self._log_note("could not start workers (%s); hashing on one core" % exc)
            return None
        self._log_note("near-duplicate hashing across %d processes" % workers)
        return pool

    def _run_jobs(self, pool, jobs, progress=None):
        """Hash a batch: partly on a helper machine if one is there, the rest here.

        Whatever a helper does not return in time is computed locally before
        this returns, so the caller cannot tell the difference except in how
        long it took. That is the entire contract - see dupfinder.helpers.

        `progress` is called with (index, result) once per job, when it is done.
        """
        if not jobs:
            return []

        results: list = [None] * len(jobs)
        mine = list(range(len(jobs)))

        helpers = (self.helpers if self.config["helpers_enabled"]
                   and self._helper_trusted else None)
        if helpers is not None and helpers.active():
            # Only the byte hash travels. A job that also needs a perceptual
            # hash stays here: images are fast compiled code, and video frames
            # need ffmpeg on the machine holding the file.
            offerable = [i for i in mine
                         if jobs[i][3] and not jobs[i][4]]
            share = self._helper_share(len(offerable))
            offerable = offerable[:share]
            if offerable:
                ids = helpers.offer([
                    {"path": jobs[i][0], "size": jobs[i][1], "max_bytes": jobs[i][2]}
                    for i in offerable])
                by_id = dict(zip(ids, offerable))
                got = helpers.collect(ids, time.time() + helpers.timeout,
                                      self._cancel)
                returned = {by_id[job_id]: sig for job_id, sig in got.items()}
                checked = self._check_helper(pool, jobs, returned)
                for index, value in checked.items():
                    results[index] = value
                    # A helper's answer is a finished file like any other.
                    # Counting only what we hashed ourselves would make the
                    # bar crawl exactly when a helper is doing the most.
                    if progress:
                        progress(index, value)
                mine = [i for i in mine if results[i] is None]

        if mine:
            batch = [jobs[i] for i in mine]
            computed = self._run_locally(
                pool, batch,
                progress and (lambda at, value: progress(mine[at], value)))
            for index, value in zip(mine, computed):
                results[index] = value
        return results

    def _check_helper(self, pool, jobs, returned):
        """Recompute some of a helper's answers here, and compare.

        A helper is a machine we did not write and cannot inspect, and nothing
        else in this pass would ever notice a wrong answer: the scan would run
        to the end, report groups, and be quietly wrong. So a handful of its
        answers are recomputed here before any of them are believed, and a
        small sample of every batch after that.

        The realistic failure is a helper running different code, which is
        wrong on every file - a handful catches that with certainty, and the
        sample afterwards costs about two percent of what was offered.

        Returns the results to accept. On a mismatch that is nothing at all:
        the whole batch is left to the caller to compute here, and no further
        work is offered for the rest of this scan.
        """
        if not returned:
            return {}

        indices = sorted(returned)
        if self._helper_proved:
            fraction = max(0.0, float(self.config["helper_verify_fraction"]))
            sample_size = int(len(indices) * fraction + 0.5)
        else:
            sample_size = max(1, int(self.config["helper_verify_first"]))
        sample = indices if sample_size >= len(indices) else random.sample(
            indices, sample_size)

        if not sample:
            return {i: (returned[i], None, None) for i in indices}

        ours = dict(zip(sample, self._run_locally(pool, [jobs[i] for i in sample])))
        bad = [i for i in sample if ours[i][0] != returned[i]]

        if bad:
            self._helper_trusted = False
            self._log_note(
                "a helper returned %d of %d sample signatures wrong; "
                "its answers are discarded and the rest of this scan runs here"
                % (len(bad), len(sample)))
            return {}

        self._helper_proved = True
        # The sample was computed here anyway; that is the answer to keep.
        # Three slots like a local result: a helper only ever computes the
        # byte hash, so the other two are empty.
        accepted = {i: (returned[i], None, None) for i in indices}
        accepted.update({i: ours[i] for i in sample})
        return accepted

    def _helper_share(self, count):  # noqa: D401
        """How many of this chunk to offer.

        Everything, once a helper has proved itself: it is dramatically faster
        at this than the NAS, so holding work back to "share fairly" would only
        make the scan longer. The first chunk offers half, because a helper
        that is about to disappear should not take the whole chunk with it.
        """
        if self.helpers is None:
            return 0
        stats = self.helpers.stats()
        if stats["done_by_helpers"] < 1:
            return max(1, count // 2)
        return count

    def _run_locally(self, pool, jobs, progress=None):
        """Hash a batch here, in the pool when there is one.

        `progress` is called with (index, result) as each one arrives. Without
        it this pass goes silent for a whole batch of 256 files. On images that
        is seconds and nobody notices. On video each file is an ffprobe plus
        three ffmpeg seeks, and the screen sat on one filename, with a
        motionless bar, for half an hour - which reads as a hung scan rather
        than a working one.

        A pause or cancel ends it by raising Cancelled. What was finished until
        then has been handed to `progress`.
        """
        out = [None] * len(jobs)

        def finished(index, result):
            out[index] = result
            if progress:
                progress(index, result)

        if pool is not None:
            try:
                self._run_in_pool(pool, jobs, finished)
            except Cancelled:
                raise
            except Exception as exc:                    # noqa: BLE001
                # A broken pool must not lose the scan. Finish this batch here
                # and let the caller carry on; the pool is shut down by the
                # finally.
                self._log_note("workers failed (%s); continuing on one core" % exc)
        for index, job in enumerate(jobs):
            if out[index] is None:
                self._abort_if_cancelled()
                finished(index, _fuzzy_job(job))
        return out

    def _run_in_pool(self, pool, jobs, finished):
        """Spread jobs over the workers, a few at a time.

        Handing out only what keeps the workers busy is what lets a pause take
        effect: nothing has to be waited for but the files being read.
        """
        from concurrent.futures import FIRST_COMPLETED, wait

        # Four per trip, because a small file is hashed faster than it is
        # dispatched. A perceptual hash is slow enough to travel alone.
        trips, light = [], []
        for index, job in enumerate(jobs):
            if job[4]:
                trips.append([index])
            else:
                light.append(index)
        trips.extend(_chunks(light, 4))
        trips.reverse()

        ahead = 2 * getattr(pool, "_max_workers", 4)
        running = {}
        try:
            while trips or running:
                self._abort_if_cancelled()
                while trips and len(running) < ahead:
                    trip = trips.pop()
                    running[pool.submit(_fuzzy_jobs, [jobs[i] for i in trip])] = trip
                for future in wait(running, 0.5, FIRST_COMPLETED).done:
                    for index, result in zip(running.pop(future), future.result()):
                        finished(index, result)
        finally:
            for future in running:
                future.cancel()

    def _log_note(self, message):
        with self._lock:
            self._status["note"] = message

    def _run(self, scan_id, root, opts):
        try:
            self._walk(scan_id, root, opts)
            self._recognise_moved(scan_id)
            candidates = self._by_size(scan_id, opts)
            candidates = self._quick_pass(scan_id, candidates)
            md5_groups = self._md5_pass(
                scan_id, candidates, verify=bool(opts.get("verify_bytes")))
            exact = self._verify_pass(scan_id, md5_groups, opts)
            # Publish the exact groups now rather than at the end. They are
            # already proven byte for byte, and the near-duplicate pass that
            # follows can run for minutes - during which the table would
            # otherwise sit empty even though the answer is largely known.
            # Written without switching the phase display, which still belongs
            # to whatever runs next.
            self._build_groups(scan_id, exact, [], phase=False)
            self._suggest(scan_id)

            near = []
            if opts.get("near_duplicates"):
                near = self._fuzzy_pass(scan_id, exact, opts)
                self._build_groups(scan_id, [], near)
                self._suggest(scan_id)
            self._finish(scan_id, "done")
        except Cancelled:
            # A cancelled scan keeps its partial results, and results nobody
            # can act on are only half kept: without this the near-duplicate
            # groups a stopped run had already built stayed unsuggested
            # forever, so their "select suggested deletions" checkbox did
            # nothing and said only that there was nothing to select.
            #
            # Affordable only since the rule engine became two queries and a
            # batched write; one round-trip per group would have made cancel
            # take minutes.
            self._suggest(scan_id)
            self._finish(scan_id, "paused" if self._paused else "cancelled")
        except Exception as exc:  # noqa: BLE001 - surface anything to the UI
            msg = "%s: %s" % (type(exc).__name__, exc)
            self.db.execute(
                "UPDATE scans SET error=? WHERE id=?",
                (msg + "\n" + traceback.format_exc(limit=6), scan_id),
            )
            self._set(error=msg)
            self._finish(scan_id, "error")

    def _suggest(self, scan_id):
        """Fill the suggestion column with the local rule engine.

        Without this a scan started from the web UI leaves every group
        unsuggested, which also makes the per-group "select suggested
        deletions" checkbox and the confidence sort inert. Idempotent: the
        insert upserts on group_id, so running it again after the
        near-duplicate groups arrive only adds the new ones.
        """
        try:
            from .ai import heuristic_suggestions

            heuristic_suggestions(self.db, scan_id,
                                  prefer=self.config["keep_prefers"])
        except Exception:  # noqa: BLE001 - a suggestion must never fail a scan
            pass

    def _finish(self, scan_id, state):
        st = self.status()
        self.db.execute(
            """UPDATE scans SET state=?, finished_at=?, files_seen=?, bytes_seen=?,
                   files_hashed=?, bytes_hashed=?, groups_found=?, wasted_bytes=?
               WHERE id=?""",
            (state, time.time(), st["files_seen"], st["bytes_seen"],
             st["files_hashed"], st["bytes_hashed"], st["groups_found"],
             st["wasted_bytes"], scan_id),
        )
        if state != "paused":
            self.db.drop_compare_progress(scan_id)
        self._set(state=state, finished_at=time.time(), current="")

    # ---- phase 1: walk ----------------------------------------------
    def _walk(self, scan_id, root, opts):
        self._phase("walk")
        # Everything written by this walk is stamped with a time at or after
        # this one. What still carries an older stamp was not met this time.
        walk_started = time.time()
        excludes = set(self.config["exclude_dirs"])
        # One compiled pattern instead of a loop of fnmatch calls. The loop ran
        # five times per file and cost more than reading the directory did.
        globs = [g for g in self.config["exclude_globs"] if g]
        excluded_name = re.compile(
            "|".join("(?:%s)" % fnmatch.translate(g) for g in globs)).match if globs else None
        min_size = int(opts.get("min_size") or 0)
        max_size = int(opts.get("max_size") or 0)
        follow = bool(opts.get("follow_symlinks"))

        # Quick rescan: a directory whose mtime is unchanged since the last
        # completed scan of this root had nothing added, removed or renamed, so
        # its file list is taken from that scan instead of being stat'ed again.
        # Off unless asked for, because an mtime says nothing about the
        # *contents* of the files inside - see _previous_scan.
        prev_scan = self._previous_scan(scan_id, root) if opts.get("quick_rescan") else None
        known = self.db.dir_mtimes(prev_scan) if prev_scan else {}
        reused_dirs = 0

        seen_inodes = set()
        batch = []
        dir_rows = []
        reuse: list[str] = []
        stack = [root]
        visited_dirs = set()

        while stack:
            self._abort_if_cancelled()
            current = stack.pop()
            try:
                # Loop protection by (device, inode) rather than realpath.
                # realpath resolves every component of every path and was the
                # second most expensive thing in this pass; a directory's
                # identity is one stat away.
                st = os.stat(current)
                key = (st.st_dev, st.st_ino)
                if key in visited_dirs:
                    continue
                visited_dirs.add(key)
                entries = list(os.scandir(current))
            except (OSError, PermissionError):
                continue

            dir_rows.append((current, st.st_mtime, scan_id, time.time()))
            if len(dir_rows) >= BATCH:
                self.db.dir_put_many(dir_rows)
                dir_rows = []

            unchanged = (prev_scan is not None
                         and abs(known.get(current, -1) - st.st_mtime) < 0.001)
            if unchanged:
                # Remember it and copy the files forward in bulk after the walk.
                # Doing it per directory meant two statements and a commit for
                # each one, which cost more than the stat calls it was saving.
                # The sub-directories are still walked either way: a change
                # three levels down does not touch this directory's mtime.
                reuse.append(current)
                reused_dirs += 1

            self._set(current=current)
            for entry in entries:
                self._abort_if_cancelled()
                try:
                    if entry.is_symlink() and not follow:
                        continue
                    if entry.is_dir(follow_symlinks=follow):
                        if entry.name in excludes:
                            continue
                        stack.append(entry.path)
                        continue
                    if unchanged:
                        continue          # already carried over, no stat needed
                    if not entry.is_file(follow_symlinks=follow):
                        continue
                    if excluded_name is not None and excluded_name(entry.name):
                        continue
                    stat = entry.stat(follow_symlinks=follow)
                except (OSError, PermissionError):
                    continue

                size = stat.st_size
                if size < min_size or (max_size and size > max_size):
                    continue
                # Hardlinks are the same bytes on disk - counting them as
                # duplicates would invite the user to "free" space that
                # does not exist.
                key = (stat.st_dev, stat.st_ino)
                if stat.st_nlink > 1:
                    if key in seen_inodes:
                        continue
                    seen_inodes.add(key)

                name = entry.name
                batch.append((
                    scan_id, entry.path, os.path.dirname(entry.path), name,
                    os.path.splitext(name)[1].lower(), size, stat.st_mtime,
                    stat.st_dev, stat.st_ino,
                ))
                self._bump("files_seen")
                self._bump("bytes_seen", size)

                if len(batch) >= BATCH:
                    self._flush_files(batch)
                    batch = []
        if batch:
            self._flush_files(batch)
        self.db.dir_put_many(dir_rows)
        self._mark_vanished(scan_id, walk_started)
        if prev_scan is not None:
            self._carry_over(scan_id, prev_scan, reuse)
            self._set(reused_dirs=reused_dirs)

    def _mark_vanished(self, scan_id, walk_started):
        """Flag rows for paths this walk did not meet.

        Only a re-walk can produce any: on a first pass every row was just
        written. It matters for a resumed scan, where the tree has had time to
        change - without it the results would keep offering files that are no
        longer there, and a deletion would fail on a path that moved.

        'deleted' and 'quarantined' are left alone. They already say the file
        is not at this path and why, which is more than 'missing' says.
        """
        cur = self.db.execute(
            """UPDATE files SET status='missing'
               WHERE scan_id=? AND status IN ('present','linked')
                 AND (seen_at IS NULL OR seen_at < ?)""",
            (scan_id, walk_started),
        )
        gone = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        if gone:
            self._log_note("%d file(s) have gone since the last pass" % gone)
        return gone

    def _recognise_moved(self, scan_id):
        """Give renamed and moved files the signatures of their old path.

        The cache is keyed on the path, so renaming a folder made every film in
        it unknown, and frames and byte hash of each were computed again. The
        index of earlier scans also holds the inode, which a rename keeps.

        In doubt a file is computed again. It is recognised only if

          - inode, size, mtime and extension are those of an indexed file,
          - the device is the same as well, or the file name is (Btrfs numbers
            its devices anew at every boot, so the device alone would forget
            everything on a NAS that restarts),
          - nothing exists at the old path any more,
          - no second file claims the same old path, and no second old path
            says something different,
          - and the quick hash agrees, where one is known.

        Only what the near-duplicate pass uses is taken over; it never leads
        to a suggested deletion. MD5 and byte comparison are not: a duplicate
        is offered for deletion only after it was read under its present path.
        """
        conn = self.db.connect()
        with self.db.write_lock:
            conn.execute("DROP TABLE IF EXISTS moved")
            conn.execute(
                """CREATE TEMP TABLE moved AS
                   SELECT f.id, f.path, f.name, f.ext, f.size, f.mtime,
                          f.dev, f.inode
                   FROM files f LEFT JOIN hash_cache h
                     ON h.path=f.path AND h.size=f.size
                        AND abs(h.mtime-f.mtime) < 0.001
                        AND (h.fuzzy IS NOT NULL OR h.dhash IS NOT NULL)
                   WHERE f.scan_id=? AND f.status='present' AND f.inode>0
                     AND f.size>=? AND h.path IS NULL""",
                (scan_id, int(self.config["fuzzy_min_size"])))
            conn.execute("CREATE INDEX temp.idx_moved ON moved(inode, size)")
            conn.commit()
        try:
            # CROSS JOIN fixes the order: one pass over the index of all scans,
            # looking each file up among the unknown ones.
            rows = [] if not self.db.one("SELECT 1 FROM moved LIMIT 1") else (
                self.db.query(
                    """SELECT DISTINCT m.id, m.path, m.size, m.mtime,
                              o.path AS old, h.quick, h.fuzzy, h.dhash, h.taken_at
                       FROM files o CROSS JOIN moved m
                         ON m.inode=o.inode AND m.size=o.size
                            AND m.mtime=o.mtime AND m.ext=o.ext
                            AND (m.dev=o.dev OR m.name=o.name)
                       JOIN hash_cache h
                         ON h.path=o.path AND h.size=o.size
                            AND abs(h.mtime-o.mtime) < 0.001
                            AND (h.fuzzy IS NOT NULL OR h.dhash IS NOT NULL)
                       WHERE o.path<>m.path"""))
        finally:
            with self.db.write_lock:
                conn.execute("DROP TABLE IF EXISTS moved")
                conn.commit()

        claims = defaultdict(set)
        options = defaultdict(list)
        for row in rows:
            claims[row["old"]].add(row["id"])
            options[row["id"]].append(row)

        known = 0
        batch = []
        for found in options.values():
            self._abort_if_cancelled()
            found = [r for r in found if not os.path.lexists(r["old"])]
            if (not found or any(len(claims[r["old"]]) > 1 for r in found)
                    or len({(r["fuzzy"], r["dhash"], r["taken_at"])
                            for r in found}) > 1):
                continue
            row = found[0]
            quick = {r["quick"] for r in found if r["quick"]}
            fresh = None
            if quick:
                try:
                    fresh = hashing.quick_hash(row["path"], row["size"])
                except OSError:
                    continue
                if quick != {fresh}:
                    continue
            batch.append((row["path"], row["size"], row["mtime"], fresh, None,
                          row["fuzzy"], row["dhash"], row["taken_at"]))
            known += 1
            if len(batch) >= BATCH:
                self.db.cache_put_many(batch)
                batch = []
        self.db.cache_put_many(batch)
        if known:
            self._log_note("%s renamed or moved file(s) recognised"
                           % "{:,}".format(known))
        return known

    def _previous_scan(self, scan_id, root):
        """The last scan of this exact root that ran to completion.

        Only 'done' counts: a cancelled scan holds a partial index, and
        carrying that forward would silently drop files.
        """
        row = self.db.one(
            "SELECT id FROM scans WHERE root=? AND state='done' AND id<? "
            "ORDER BY id DESC LIMIT 1", (root, scan_id))
        return row["id"] if row else None

    def _carry_over(self, scan_id, prev_scan, parents):
        """Copy the file rows of every unchanged directory in one go.

        Chunked only to stay under SQLite's limit on bound parameters; the
        point is that this is a handful of statements rather than two per
        directory.
        """
        if not parents:
            return
        for i in range(0, len(parents), 400):
            self._abort_if_cancelled()
            chunk = parents[i:i + 400]
            marks = ",".join("?" * len(chunk))
            self.db.execute(
                """INSERT OR IGNORE INTO files
                       (scan_id,path,parent,name,ext,size,mtime,dev,inode)
                   SELECT ?,path,parent,name,ext,size,mtime,dev,inode
                   FROM files
                   WHERE scan_id=? AND status='present' AND parent IN (%s)""" % marks,
                (scan_id, prev_scan, *chunk),
            )
        row = self.db.one(
            "SELECT COUNT(*) c, COALESCE(SUM(size),0) b FROM files WHERE scan_id=?",
            (scan_id,))
        if row:
            self._set(files_seen=row["c"], bytes_seen=row["b"])

    def _flush_files(self, batch):
        """Record what the walk saw, updating a path it has seen before.

        It used to be INSERT OR IGNORE, which is right for one walk and wrong
        for the second: a resumed scan re-walks the tree, and a file edited in
        the meantime kept the size and mtime of the first pass. The hash cache
        is keyed on exactly those three values, so the stale row found the
        stale hash and the change went unnoticed. Writing the current values
        turns that into a cache miss, which is what a changed file deserves.

        `seen_at` is how the walk afterwards tells which paths are gone. The
        status is only lifted back out of 'missing'; 'linked', 'deleted' and
        'quarantined' say something this pass has no business overwriting.
        """
        now = time.time()
        self.db.executemany(
            """INSERT INTO files
               (scan_id,path,parent,name,ext,size,mtime,dev,inode,seen_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(scan_id,path) DO UPDATE SET
                 size=excluded.size, mtime=excluded.mtime,
                 dev=excluded.dev, inode=excluded.inode,
                 seen_at=excluded.seen_at,
                 -- Hashes describe the bytes that were there. When the size
                 -- or the mtime has moved they describe bytes that are gone,
                 -- and a row claiming a hash for content it no longer holds
                 -- is worse than a row claiming nothing. Dropping them is
                 -- also what makes a changed file a candidate again if it
                 -- later gains a twin.
                 quick=CASE WHEN %(ch)s THEN NULL ELSE files.quick END,
                 md5=CASE WHEN %(ch)s THEN NULL ELSE files.md5 END,
                 fuzzy=CASE WHEN %(ch)s THEN NULL ELSE files.fuzzy END,
                 dhash=CASE WHEN %(ch)s THEN NULL ELSE files.dhash END,
                 taken_at=CASE WHEN %(ch)s THEN NULL ELSE files.taken_at END,
                 status=CASE WHEN files.status='missing'
                             THEN 'present' ELSE files.status END"""
            % {"ch": "files.size <> excluded.size "
                     "OR abs(files.mtime - excluded.mtime) >= 0.001"},
            [tuple(row) + (now,) for row in batch],
        )

    # ---- phase 2: size ----------------------------------------------
    def _by_size(self, scan_id, opts):
        self._phase("size")
        rows = self.db.query(
            """SELECT size FROM files WHERE scan_id=? AND size>0
               GROUP BY size HAVING COUNT(*)>1""",
            (scan_id,),
        )
        sizes = [r["size"] for r in rows]
        self._set(todo=len(sizes), done=len(sizes))
        if not sizes:
            return []
        ids = []
        for i in range(0, len(sizes), 400):
            self._abort_if_cancelled()
            chunk = sizes[i:i + 400]
            marks = ",".join("?" * len(chunk))
            ids.extend(
                r["id"] for r in self.db.query(
                    "SELECT id FROM files WHERE scan_id=? AND size IN (%s)" % marks,
                    (scan_id, *chunk),
                )
            )
        return ids

    # ---- phase 3: quick hash ----------------------------------------
    def _quick_pass(self, scan_id, file_ids):
        self._phase("quick", len(file_ids))
        if not file_ids:
            return []
        with _Pending(self.db, "quick") as pending:
            for row in self._iter_files(file_ids, "id,path,size,mtime"):
                self._abort_if_cancelled()
                self._set(current=row["path"])
                cached = self.db.cache_get(row["path"], row["size"], row["mtime"])
                value = cached["quick"] if cached and cached["quick"] else None
                if value:
                    self._bump("cache_hits")
                else:
                    try:
                        value = hashing.quick_hash(row["path"], row["size"])
                    except OSError:
                        value = None
                    else:
                        pending.cached.append(
                            (row["path"], row["size"], row["mtime"], value))
                if value:
                    pending.updates.append((value, row["id"]))
                self._bump("done")
                pending.save_if_due()

        rows = self.db.query(
            """SELECT id FROM files WHERE scan_id=? AND quick IS NOT NULL
               AND (size, quick) IN (
                   SELECT size, quick FROM files
                   WHERE scan_id=? AND quick IS NOT NULL
                   GROUP BY size, quick HAVING COUNT(*)>1)
               ORDER BY size DESC, quick, id""",
            (scan_id, scan_id),
        )
        return [r["id"] for r in rows]

    # ---- phase 4: full md5 ------------------------------------------
    def _md5_pass(self, scan_id, file_ids, verify=False):
        """Hash what the quick pass could not tell apart.

        With `verify` the files of one candidate group are read side by side
        and compared with the first of them on the way. The verify pass asks
        for exactly those pairs next and finds them proven, instead of reading
        both files a second time.
        """
        self._phase("md5", len(file_ids))
        self._proven = set()
        if not file_ids:
            return {}
        with _Pending(self.db, "md5") as pending:
            for rows in self._candidate_groups(file_ids):
                self._abort_if_cancelled()
                self._hash_group(rows, verify, pending)

        rows = self.db.query(
            """SELECT md5, size, GROUP_CONCAT(id) AS ids FROM files
               WHERE scan_id=? AND md5 IS NOT NULL
               GROUP BY md5, size HAVING COUNT(*)>1""",
            (scan_id,),
        )
        return {
            (r["md5"], r["size"]): sorted(int(x) for x in r["ids"].split(","))
            for r in rows
        }

    def _candidate_groups(self, file_ids):
        """Lists of rows sharing size and quick hash, from ids in that order."""
        columns = "id,path,size,mtime,quick"
        group = []
        for chunk in _chunks(file_ids, 500):
            rows = {row["id"]: row for row in self._iter_files(chunk, columns)}
            for fid in chunk:
                row = rows.get(fid)
                if row is None:
                    continue
                if group and (row["size"], row["quick"]) != (
                        group[0]["size"], group[0]["quick"]):
                    yield group
                    group = []
                group.append(row)
        if group:
            yield group

    def _hash_group(self, rows, verify, pending):
        def done(row, value):
            if value:
                pending.updates.append((value, row["id"]))
                self._bump("files_hashed")
            self._bump("done")

        def progress(n):
            self._bump("bytes_hashed", n)

        todo = []
        for row in rows:
            cached = self.db.cache_get(row["path"], row["size"], row["mtime"])
            if cached and cached["md5"]:
                self._bump("cache_hits")
                self._bump("bytes_hashed", row["size"])
                done(row, cached["md5"])
            else:
                todo.append(row)

        def hashed(row, value):
            if value:
                pending.cached.append(
                    (row["path"], row["size"], row["mtime"], None, value))
            done(row, value)
            pending.save_if_due()

        if not verify or len(rows) < 2:
            for row in todo:
                self._abort_if_cancelled()
                self._set(current=row["path"])
                try:
                    value = hashing.full_md5(row["path"], self._cancel, progress)
                except OSError:
                    value = None
                hashed(row, value)
            return

        if not todo:
            return
        # The first row is the one with the lowest id, which is also the one
        # the verify pass measures the others against. If it is new, it has to
        # be compared with every other file, hashed before or not.
        first = rows[0]
        wanted = {row["id"] for row in todo}
        others = rows[1:] if first["id"] in wanted else todo
        for part in _chunks(others, hashing.SIDE_BY_SIDE - 1):
            batch = [first] + part
            self._set(current=part[0]["path"])
            results = hashing.hash_and_compare(
                [row["path"] for row in batch], first["size"],
                [row["id"] in wanted for row in batch], self._cancel, progress)
            kept = _unchanged(first)
            for row, (_digest, same) in zip(part, results[1:]):
                if same and kept and _unchanged(row):
                    pending.proofs.append(self.db.verify_row(
                        first["path"], first["size"], first["mtime"],
                        row["path"], row["size"], row["mtime"], True))
                    self._proven.add(row["id"])
            for row, (digest, _same) in zip(batch, results):
                if row["id"] in wanted:
                    wanted.discard(row["id"])
                    hashed(row, digest)

    # ---- phase 5: byte verification ---------------------------------
    def _verify_pass(self, scan_id, md5_groups, opts):
        """Return a list of (signature, verified, [file_ids])."""
        total = sum(len(v) for v in md5_groups.values())
        verify = bool(opts.get("verify_bytes"))
        self._phase("verify", total if verify else 0)
        result = []
        if not verify:
            for (digest, size), ids in md5_groups.items():
                result.append((digest, False, ids))
            return result

        meta = self._verify_meta([i for ids in md5_groups.values() for i in ids])
        pending: list = []
        saved = time.time()
        try:
            for (digest, size), ids in md5_groups.items():
                self._abort_if_cancelled()
                # Split into byte-identical clusters. Almost always one cluster.
                clusters: list[list[int]] = []
                for fid in ids:
                    self._abort_if_cancelled()
                    info = meta.get(fid)
                    path = info["path"] if info else None
                    self._set(current=path or "")
                    self._bump("done")
                    if not path or not os.path.exists(path):
                        continue
                    placed = False
                    for cluster in clusters:
                        ref = meta.get(cluster[0])
                        if not ref:
                            continue
                        if self._same_bytes(ref, info, pending):
                            cluster.append(fid)
                            placed = True
                            break
                    if not placed:
                        clusters.append([fid])
                    if (len(pending) >= BATCH
                            or time.time() - saved >= SAVE_SECONDS):
                        self.db.verify_put_many(pending)
                        pending = []
                        saved = time.time()
                for i, cluster in enumerate(clusters):
                    if len(cluster) > 1:
                        sig = digest if i == 0 else "%s#%d" % (digest, i)
                        result.append((sig, True, cluster))
        finally:
            # A proof is two complete reads; a pause must not cost the ones
            # that are done.
            self.db.verify_put_many(pending)
        return result

    def _verify_meta(self, ids):
        """path, size and mtime per file id - the key material for the cache."""
        out = {}
        for row in self._iter_files(ids, "id,path,size,mtime"):
            out[row["id"]] = {"id": row["id"], "path": row["path"], "size": row["size"],
                              "mtime": row["mtime"]}
        return out

    def _same_bytes(self, a, b, pending) -> bool:
        """Byte-for-byte comparison, remembered across scans.

        The proof itself is not weakened: a cached answer is only reused while
        both files still carry the size and mtime they had when it was taken.
        Any edit to either side changes one of those and the pair is compared
        again - exactly the assumption the hash cache already rests on.
        """
        cached = self.db.verify_get(a["path"], a["size"], a["mtime"],
                                    b["path"], b["size"], b["mtime"])
        if cached is not None:
            # Compared minutes ago by the pass before is not "from the cache".
            if b["id"] not in self._proven:
                self._bump("cache_hits")
            return cached
        same = hashing.files_identical(a["path"], b["path"], self._cancel)
        pending.append(self.db.verify_row(
            a["path"], a["size"], a["mtime"],
            b["path"], b["size"], b["mtime"], same))
        return same

    # ---- phase 6: fuzzy / near duplicates ---------------------------
    def _pick_fuzzy_candidates(self, rows, redundant, want_images, unlimited,
                               max_size, max_bytes):
        """Decide, per file, whether to spend a read on it.

        Returns (row, is_image, wants_ctph) triples. Three rules, each of which
        exists because the pass was otherwise paying for nothing:

        1. An image with Pillow present gets the perceptual hash and *not* the
           CTPH one. Measured on the same picture saved at two JPEG qualities:
           CTPH scores 0%, the perceptual hash 100%, and CTPH costs 24x more.
        2. Extensions in fuzzy_skip_exts are left to the exact passes.
        3. With a byte budget in force every large file ends up with the same
           CTPH block size, so the block size no longer separates a 20 MB file
           from a 4 GB one. Bucket by size instead, and skip anything with no
           possible partner within a 4x size window.
        """
        skip_exts = {str(e).lower() for e in self.config["fuzzy_skip_exts"]}
        ctph_min = max(0, int(self.config["ctph_min_size"]))
        video_min = max(0, int(self.config["video_min_size"]))
        want_video = bool(self.config["video_similarity"])
        if want_video and not hashing.ffmpeg_available():
            # The one case worth interrupting the progress line for. Every
            # other reason a film finds no partner is a fact about the
            # library; this one is a fact about the machine, and it costs a
            # whole scan to discover by looking at the result.
            self._log_note(
                "video matching is off: %s missing - re-encodes will not be found"
                % ", ".join(hashing.video_support()["missing"]))
            want_video = False
        picked = []
        for row in rows:
            if row["id"] in redundant:
                continue
            ext = (row["ext"] or "").lower()
            is_image = want_images and ext in hashing.IMAGE_EXTS
            is_video = (want_video and ext in hashing.VIDEO_EXTS
                        and row["size"] >= video_min)
            # Video gets both signals, because they answer different questions:
            # CTPH recognises the same file remuxed, frame hashes recognise the
            # same film re-encoded, and neither sees what the other sees.
            wants_perceptual = is_image or is_video
            wants_ctph = (not is_image and ext not in skip_exts
                          and row["size"] >= ctph_min
                          and (unlimited or row["size"] <= max_size))
            if wants_perceptual or wants_ctph:
                picked.append((row, wants_perceptual, wants_ctph))

        if max_bytes <= 0:
            return picked

        bands: dict[int, int] = defaultdict(int)
        for row, _img, wants_ctph in picked:
            if wants_ctph:
                bands[int(row["size"]).bit_length()] += 1

        out = []
        for row, is_image, wants_ctph in picked:
            if wants_ctph:
                band = int(row["size"]).bit_length()
                # Counts include this file, so "< 2" means nothing else is
                # anywhere near its size.
                if bands[band] + bands[band - 1] + bands[band + 1] < 2:
                    wants_ctph = False
            if is_image or wants_ctph:
                out.append((row, is_image, wants_ctph))

        # Biggest first. This pass is the one people stop early - it is orders
        # of magnitude slower per byte than the others - and the order decides
        # what they are left holding. Working down from the largest files means
        # an hour of it has already found most of the reclaimable space.
        out.sort(key=lambda item: item[0]["size"], reverse=True)
        return out

    def _fuzzy_pass(self, scan_id, exact, opts):
        threshold = int(opts.get("near_threshold") or 70)
        min_size = max(int(self.config["fuzzy_min_size"]), hashing.MIN_BLOCKSIZE * 64)
        max_size = int(self.config["fuzzy_max_size"])
        max_bytes = int(self.config["fuzzy_max_bytes"])
        # With a byte budget in force a 6 GiB film costs exactly what a 16 MiB
        # one costs, so the "too big to fuzzy hash" cutoff loses its reason to
        # exist - and dropping it is the whole point for video collections.
        unlimited = max_bytes > 0
        want_images = bool(opts.get("image_similarity")) and hashing.pillow_available()

        # One representative per exact group is enough; the rest are identical.
        redundant = set()
        for _sig, _v, ids in exact:
            redundant.update(ids[1:])

        rows = self.db.query(
            "SELECT id,path,name,ext,size,mtime FROM files "
            "WHERE scan_id=? AND size>=? ORDER BY size",
            (scan_id, min_size),
        )
        candidates = self._pick_fuzzy_candidates(
            rows, redundant, want_images, unlimited, max_size, max_bytes)
        self._phase("fuzzy", len(candidates))
        if len(candidates) < 2:
            return []

        info = {}
        updates = []
        cached_rows = []
        saved = time.time()

        def keep(row, fz, dh, fresh_fz, fresh_dh, tk):
            if fresh_fz or fresh_dh or tk:
                cached_rows.append((row["path"], row["size"], row["mtime"],
                                    None, None, fresh_fz, fresh_dh, tk))
            if fz or dh or tk:
                updates.append((fz, dh, tk, row["id"]))
            # No path: nothing downstream reads it, and it is the largest
            # field. One of these exists per candidate for the whole pass - at
            # 300,000 candidates the difference is hundreds of megabytes on a
            # box that has a few gigabytes in total. `ext` is interned because
            # a library has a handful of distinct extensions and no reason to
            # hold 300,000 copies of ".mp4".
            info[row["id"]] = {
                "name": row["name"], "ext": sys.intern(row["ext"] or ""),
                "size": row["size"], "fuzzy": fz, "dhash": dh,
            }
            if len(updates) >= BATCH or time.time() - saved >= SAVE_SECONDS:
                save()

        def save():
            nonlocal saved
            saved = time.time()
            if updates:
                self.db.executemany(
                    "UPDATE files SET fuzzy=?, dhash=?, "
                    "taken_at=COALESCE(?, taken_at) WHERE id=?", updates)
                updates.clear()
            self.db.cache_put_many(cached_rows)
            cached_rows.clear()

        # Byte hashing is Python code, so it holds the GIL and threads buy
        # nothing here - this is the one pass that needs separate processes.
        # Pictures and films count for more: decoding one takes far longer than
        # starting a worker. They used not to count at all, and a photo library
        # was read on one core.
        pool = self._open_pool(sum(PERCEPTUAL_WEIGHT if image else 1
                                   for _r, image, _w in candidates))
        try:
            for chunk in _chunks(candidates, FUZZY_CHUNK):
                self._abort_if_cancelled()
                todo, done_now = [], []
                for row, is_image, wants_ctph in chunk:
                    cached = self.db.cache_get(row["path"], row["size"], row["mtime"])
                    fz = cached["fuzzy"] if cached else None
                    dh = cached["dhash"] if cached else None
                    tk = cached["taken_at"] if cached else None

                    # A signature cached under a larger byte budget carries a
                    # larger block size and would never bucket with freshly
                    # hashed files. Rehash rather than quietly compare across
                    # two regimes.
                    if fz and (hashing.fuzzy_blocksize(fz)
                               > hashing.fuzzy_blocksize_for(row["size"], max_bytes)):
                        fz = None
                    if not wants_ctph:
                        fz = None

                    need_fz = bool(wants_ctph and fz is None)
                    need_dh = bool(is_image and dh is None)
                    if need_fz or need_dh:
                        todo.append((row, fz, dh, need_fz, need_dh))
                    else:
                        done_now.append((row, fz, dh, None, None, tk))

                # Cache hits are counted up front: they cost nothing and
                # reporting them one by one would make the bar jump before
                # any work has happened. The hashed ones are counted as they
                # come back, which is what makes the bar move during a batch
                # instead of once at the end of it.
                if done_now:
                    self._bump("done", len(done_now))
                for item in done_now:
                    keep(*item)

                def arrived(index, result):
                    # Kept right away: a batch of films is half an hour, and
                    # neither a pause nor a power cut should cost that much.
                    row, fz, dh, _need_fz, _need_dh = todo[index]
                    fresh_fz, fresh_dh, fresh_tk = result
                    self._set(current=row["path"])
                    self._bump("done")
                    keep(row, fresh_fz or fz, fresh_dh or dh,
                         fresh_fz, fresh_dh, fresh_tk)

                self._run_jobs(
                    pool,
                    [(row["path"], row["size"], max_bytes, need_fz, need_dh)
                     for row, _fz, _dh, need_fz, need_dh in todo],
                    arrived)
        finally:
            self.helpers.withdraw()
            if pool is not None:
                try:
                    pool.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    pool.shutdown(wait=False)   # cancel_futures is 3.9+
            # Keep what was already computed, including when this pass is
            # being torn down by a pause. The flush used to sit after the
            # try, so a pause threw away the batch in progress - up to 399
            # signatures that had already been paid for. For a video that is
            # three ffmpeg seeks each, and a resume computed them all again.
            try:
                save()
            except Exception:       # noqa: BLE001 - must not mask the real error
                pass

        # Reading is over, comparing starts. Left alone, the screen kept the last
        # file read and a full bar through all of it, which on 1.6 million
        # pictures is hours of looking hung.
        self._set(current="", todo=0)
        pairs = {}
        self._compare_fuzzy_buckets(info, threshold, pairs)
        links = _Links(pairs)
        if want_images:
            self._compare_perceptual(info, threshold, links)

        groups = []
        exact_ids = {i for _s, _v, ids in exact for i in ids}
        for members in links.groups():
            if len(members) < 2:
                continue
            # A cluster that is entirely inside one exact group adds nothing.
            if all(m in exact_ids for m in members):
                continue
            groups.append((members, links))
        return groups

    def _compare_fuzzy_buckets(self, info, threshold, pairs):
        """Score every pair that could possibly match, and no others.

        This used to compare everything in a block-size bucket against
        everything else. That is quadratic, so it was capped at
        `fuzzy_bucket_cap` files - and under a byte budget every file above the
        budget gets the *same* block size, which made "a bucket" the whole
        library. The cap then kept the 600 smallest files in it and silently
        dropped the rest, which on a film collection is precisely the files
        worth finding.

        The index replaces both. A comparison returns 0 unless the two
        signatures share a seven-character window, so indexing those windows
        yields exactly the pairs worth scoring - no cap, nothing dropped, and
        near-linear instead of quadratic.

        Windows shared by more than `fuzzy_gram_cap` files are dropped first.
        That part is not lossless: a window common to thousands of files
        carries no information about any particular pair, and keeping it would
        generate millions of pairs to score for nothing.
        """
        candidates = self._fuzzy_candidate_pairs(info)
        for a, b in candidates:
            self._abort_if_cancelled()
            key = (a, b) if a < b else (b, a)
            if key in pairs:
                continue
            score = self._pair_score(info[a], info[b])
            if score >= threshold:
                pairs[key] = score

    def _fuzzy_candidate_pairs(self, info):
        """Pairs sharing at least one signature window, via a temporary index.

        Kept in SQLite rather than a dictionary: a library of a million files
        produces tens of millions of windows, and a Python dict of those would
        cost more memory than a NAS has. The table is temporary, so it lives on
        the scan's connection and disappears with it.
        """
        conn = self.db.connect()
        with self.db.write_lock:
            conn.execute("DROP TABLE IF EXISTS fuzzy_gram")
            conn.execute(
                "CREATE TEMP TABLE fuzzy_gram(level INTEGER, gram INTEGER, fid INTEGER)")

            rows = []
            indexed = 0
            for fid, meta in info.items():
                if not meta["fuzzy"]:
                    continue
                for level, gram in hashing.fuzzy_grams(meta["fuzzy"]):
                    rows.append((level, gram, fid))
                if len(rows) >= 20000:
                    conn.executemany("INSERT INTO fuzzy_gram VALUES(?,?,?)", rows)
                    rows = []
                indexed += 1
            if rows:
                conn.executemany("INSERT INTO fuzzy_gram VALUES(?,?,?)", rows)
            if indexed < 2:
                conn.execute("DROP TABLE IF EXISTS fuzzy_gram")
                conn.commit()
                return

            cap = max(2, int(self.config["fuzzy_gram_cap"]))
            conn.execute(
                """DELETE FROM fuzzy_gram WHERE EXISTS (
                       SELECT 1 FROM (SELECT level, gram FROM fuzzy_gram
                                      GROUP BY level, gram HAVING COUNT(*) > ?) common
                       WHERE common.level = fuzzy_gram.level
                         AND common.gram  = fuzzy_gram.gram)""", (cap,))
            conn.execute("CREATE INDEX idx_fuzzy_gram ON fuzzy_gram(level, gram)")
            conn.commit()

        # Streamed rather than collected: a library can produce millions of
        # candidate pairs and a Python list of those is 120 bytes each. The
        # table is dropped once the cursor is exhausted, not before - dropping
        # a table out from under an open cursor is not something to try.
        cursor = conn.execute(
            """SELECT DISTINCT a.fid, b.fid FROM fuzzy_gram a
               JOIN fuzzy_gram b ON a.level = b.level AND a.gram = b.gram
                                AND a.fid < b.fid""")
        seen = 0
        try:
            while True:
                batch = cursor.fetchmany(10000)
                if not batch:
                    break
                seen += len(batch)
                for row in batch:
                    yield row[0], row[1]
        finally:
            cursor.close()
            with self.db.write_lock:
                conn.execute("DROP TABLE IF EXISTS fuzzy_gram")
                conn.commit()
            self._log_note("compared %s candidate pairs from %s signatures"
                           % ("{:,}".format(seen), "{:,}".format(indexed)))

    def _compare_perceptual(self, info, threshold, links):
        """Compare every image with every image and every video with every video.

        This used to look at the first `fuzzy_bucket_cap * 4` files - 2,400,
        the largest ones - and say nothing about the rest. nearest.py makes the
        full comparison affordable, so there is no limit any more.

        Files sharing one hash are compared as one. They match each other by
        definition, and whatever one of them matches they all match.
        """
        kinds = {}
        for fid, meta in info.items():
            sig = meta["dhash"]
            if not sig:
                continue
            video = hashing.is_video_signature(sig)
            parts = str(sig).split(":")[1:] if video else [sig]
            try:
                value = int("".join(["%016x" % int(p, 16) for p in parts]), 16)
            except ValueError:
                continue
            # Several frames averaged, so the bar can sit lower than for a
            # single still without inviting coincidences.
            floor = max(threshold, 80 if video else 88)
            links.hashes[fid] = (value, len(parts), floor)
            kinds.setdefault((video, len(parts), floor), {}).setdefault(
                value, []).append(fid)

        for (video, frames, floor), by_value in kinds.items():
            if floor <= 100:
                self._link_similar("videos" if video else "images",
                                   by_value, frames, floor, links)

    def _link_similar(self, what, by_value, frames, floor, links):
        # In a fixed order, because a saved position means nothing without one.
        # The files arrive in whatever order the workers finished them.
        values = sorted(by_value)
        files = [sorted(by_value[value]) for value in values]
        # Almost no file has a byte-hash match as well. The ones that do keep
        # that score for the pair, so they need a look at who the partner was.
        both = [[f for f in ids if f in links.partners] for ids in files]
        scan_id = self._status["scan_id"]
        position = _ComparePosition(self.db, scan_id, what, values, files,
                                    frames, floor, links)
        if scan_id is not None:
            position.load()
        best = position.best

        def meet(i, j, score):
            for fid in both[i]:
                if score > links.best.get(fid, 0):
                    partners = links.partners[fid]
                    if any(f != fid and f not in partners for f in files[j]):
                        links.raise_best(fid, score)
            if score > best[i]:
                best[i] = score

        for i, ids in enumerate(files):
            if len(ids) > 1:
                for fid in ids[1:]:
                    links.join(ids[0], fid)
                meet(i, i, 100)

        note = self.status().get("note")
        shown = None
        saved = time.time()
        end = None

        def tick(done, total):
            nonlocal shown, saved, end
            end = total
            if self._cancel.is_set() and self._paused and scan_id is not None:
                position.save(done)
            self._abort_if_cancelled()
            if shown is None or (not done % 256 and time.time() - shown >= 1):
                shown = time.time()
                if scan_id is not None and shown - saved >= COMPARE_SAVE_SECONDS:
                    saved = shown
                    position.save(done)
                self._set(todo=total, done=done)
                # One decimal: a whole percent can take minutes.
                self._log_note("comparing {:,} {}: {:.1f}%".format(
                    len(values), what, 100.0 * done / total))

        for i, j, score in nearest.similar_pairs(values, frames, floor, tick,
                                                 position.done):
            position.join(i, j)
            meet(i, j, score)
            meet(j, i, score)
        if end is not None and scan_id is not None:
            position.save(end)      # the videos may still be to come

        for i, ids in enumerate(files):
            root = position.find(i)
            if root != i:
                links.join(files[root][0], ids[0])
        for i, score in enumerate(best):
            if score:
                for fid in files[i]:
                    if fid not in links.partners:
                        links.raise_best(fid, score)
        self._set(todo=0)
        self._log_note(note)

    def _pair_score(self, a, b) -> int:
        fz = hashing.fuzzy_compare(a["fuzzy"], b["fuzzy"])
        if fz <= 0:
            return 0
        big = max(a["size"], b["size"]) or 1
        size_ratio = min(a["size"], b["size"]) / big
        name = name_similarity(a["name"], b["name"])
        # Content dominates; name and size are tie-breakers that push an
        # already-similar pair over the line rather than creating a match.
        score = 0.80 * fz + 0.12 * (size_ratio * 100) + 0.08 * (name * 100)
        if a["ext"] != b["ext"]:
            score -= 5
        return int(min(98, max(0, round(score))))

    # ---- write groups -----------------------------------------------
    def _build_groups(self, scan_id, exact, near, phase=True):
        """Write groups to the database.

        Called twice per scan: once with the exact groups the moment they are
        proven, once with the near-duplicate ones afterwards. The counters
        accumulate through _bump rather than being assigned, so the second call
        cannot erase what the first reported.
        """
        if phase:
            self._phase("group", len(exact) + len(near))
        conn = self.db.connect()

        for sig, verified, ids in exact:
            self._abort_if_cancelled()
            gid = self._insert_group(
                conn, scan_id, "exact", sig, 100.0 if verified else 99.0,
                verified, ids, {i: (100.0 if verified else 99.0) for i in ids},
            )
            if gid:
                self._bump("groups_found")
                self._bump("wasted_bytes", self._group_waste(conn, gid))
            if phase:
                self._bump("done")

        for members, links in near:
            self._abort_if_cancelled()
            meta = self._meta(conn, members)
            if len(meta) < 2:
                if phase:
                    self._bump("done")
                continue
            # Representative = largest, then oldest: the copy most likely to be
            # the original rather than a re-export.
            rep = max(meta, key=lambda m: (m["size"], -m["mtime"]))["id"]
            sims = {rep: 100.0}
            for m in meta:
                if m["id"] == rep:
                    continue
                sims[m["id"]] = float(links.score(rep, m["id"])
                                      or links.indirect(rep, m["id"]))
            avg = sum(v for k, v in sims.items() if k != rep) / max(1, len(sims) - 1)
            gid = self._insert_group(
                conn, scan_id, "near", None, round(avg, 1), False,
                [m["id"] for m in meta], sims,
            )
            if gid:
                self._bump("groups_found")
                self._bump("wasted_bytes", self._group_waste(conn, gid))
            if phase:
                self._bump("done")

        # Commit here and not per group: the UI reads through WAL while this
        # runs, and one commit at the end of each call is what makes the whole
        # batch appear at once rather than half-built.
        conn.commit()

    def _meta(self, conn, ids):
        # In portions: SQLite takes 32,766 parameters per statement, 999 in
        # older builds, and a group has no upper size.
        ids = sorted(ids)
        rows = []
        for chunk in _chunks(ids, 500):
            marks = ",".join("?" * len(chunk))
            rows += conn.execute(
                "SELECT id,path,parent,name,size,mtime FROM files WHERE id IN (%s)"
                " ORDER BY id" % marks, tuple(chunk)).fetchall()
        return rows

    def _insert_group(self, conn, scan_id, kind, signature, similarity, verified, ids, sims):
        rows = self._meta(conn, ids)
        if len(rows) < 2:
            return None
        sizes = [r["size"] for r in rows]
        total = sum(sizes)
        biggest = max(sizes)
        parents = {r["parent"] for r in rows}
        label = os.path.basename(rows[0]["name"])
        with self.db.write_lock:
            cur = conn.execute(
                """INSERT INTO groups(scan_id,kind,signature,similarity,verified,
                       file_count,total_bytes,wasted_bytes,max_size,folder_span,label)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (scan_id, kind, signature, similarity, 1 if verified else 0,
                 len(rows), total, total - biggest, biggest, len(parents), label),
            )
            gid = cur.lastrowid
            conn.executemany(
                "INSERT OR REPLACE INTO group_members(group_id,file_id,similarity) VALUES(?,?,?)",
                [(gid, r["id"], float(sims.get(r["id"], similarity))) for r in rows],
            )
            conn.execute("UPDATE groups SET found_at=? WHERE id=?",
                         (self.db.first_found(conn, gid, kind, time.time()), gid))
        return gid

    @staticmethod
    def _group_waste(conn, gid):
        row = conn.execute("SELECT wasted_bytes FROM groups WHERE id=?", (gid,)).fetchone()
        return row["wasted_bytes"] if row else 0

    # ---- misc --------------------------------------------------------
    def _iter_files(self, ids, columns):
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            for row in self.db.query(
                "SELECT %s FROM files WHERE id IN (%s)" % (columns, marks), tuple(chunk)
            ):
                yield row

