"""SQLite storage.

One connection per thread (the HTTP server is threaded, the scanner runs in
its own worker). WAL mode lets the UI read results while a scan is writing.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
import unicodedata

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS scans (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    root          TEXT NOT NULL,
    state         TEXT NOT NULL,          -- running|cancelled|done|error
    phase         TEXT,
    started_at    REAL NOT NULL,
    finished_at   REAL,
    files_seen    INTEGER DEFAULT 0,
    bytes_seen    INTEGER DEFAULT 0,
    files_hashed  INTEGER DEFAULT 0,
    bytes_hashed  INTEGER DEFAULT 0,
    groups_found  INTEGER DEFAULT 0,
    wasted_bytes  INTEGER DEFAULT 0,
    options       TEXT,
    error         TEXT
);

CREATE TABLE IF NOT EXISTS files (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id   INTEGER NOT NULL,
    path      TEXT NOT NULL,
    parent    TEXT NOT NULL,
    name      TEXT NOT NULL,
    ext       TEXT,
    size      INTEGER NOT NULL,
    mtime     REAL NOT NULL,
    -- When the *content* was created, read from EXIF or a video container.
    -- Survives copying, unlike mtime - see hashing.taken_at.
    taken_at  REAL,
    dev       INTEGER,
    inode     INTEGER,
    quick     TEXT,
    md5       TEXT,
    fuzzy     TEXT,
    dhash     TEXT,
    -- 'linked' means the file is still there and still readable, but its
    -- bytes are now shared with an identical twin instead of duplicated.
    status    TEXT DEFAULT 'present',     -- present|deleted|quarantined|missing|linked
    -- When the walk last saw this path. A resumed scan walks the tree again,
    -- and anything it does not meet this time has gone since - without this
    -- the scan would carry ghosts and offer to delete files that are no
    -- longer there.
    seen_at   REAL,
    UNIQUE(scan_id, path)
);
CREATE INDEX IF NOT EXISTS idx_files_scan_size ON files(scan_id, size);
CREATE INDEX IF NOT EXISTS idx_files_scan_md5  ON files(scan_id, md5);
CREATE INDEX IF NOT EXISTS idx_files_scan_qk   ON files(scan_id, quick);

CREATE TABLE IF NOT EXISTS groups (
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
    label        TEXT,
    -- When a scan first reported this match, see first_found.
    found_at     REAL
);
CREATE INDEX IF NOT EXISTS idx_groups_scan ON groups(scan_id, wasted_bytes DESC);

CREATE TABLE IF NOT EXISTS group_members (
    group_id   INTEGER NOT NULL,
    file_id    INTEGER NOT NULL,
    similarity REAL NOT NULL,
    PRIMARY KEY (group_id, file_id)
);
CREATE INDEX IF NOT EXISTS idx_members_file ON group_members(file_id);

CREATE TABLE IF NOT EXISTS suggestions (
    group_id     INTEGER PRIMARY KEY,
    scan_id      INTEGER NOT NULL,
    source       TEXT NOT NULL,           -- ai|heuristic
    keep_file_id INTEGER,
    confidence   INTEGER,
    summary      TEXT,
    merge_plan   TEXT,
    verdicts     TEXT,                    -- JSON: {file_id: {action, reason}}
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sugg_scan ON suggestions(scan_id);

CREATE TABLE IF NOT EXISTS actions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id      INTEGER,
    file_id      INTEGER,
    action       TEXT NOT NULL,           -- quarantine|recycle|permanent|restore
    src_path     TEXT NOT NULL,
    dst_path     TEXT,
    size         INTEGER,
    ok           INTEGER NOT NULL,
    message      TEXT,
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_actions_scan ON actions(scan_id, id DESC);

-- Survives across scans so a re-run does not re-hash unchanged files.
CREATE TABLE IF NOT EXISTS hash_cache (
    path   TEXT PRIMARY KEY,
    size   INTEGER NOT NULL,
    mtime  REAL NOT NULL,
    quick  TEXT,
    md5    TEXT,
    fuzzy  TEXT,
    dhash  TEXT,
    -- Carried here too: without it a rescan that hits the cache would skip
    -- reading the file and leave files.taken_at empty, so the signal would
    -- exist only on the very first scan.
    taken_at REAL,
    seen_at REAL NOT NULL
);

-- Directory mtimes from the last completed scan, for the quick rescan. A
-- directory's mtime changes whenever an entry is added, removed or renamed -
-- but NOT when a file's contents change, which is exactly the trade the quick
-- rescan makes and why it is opt-in.
CREATE TABLE IF NOT EXISTS dir_cache (
    path    TEXT PRIMARY KEY,
    mtime   REAL NOT NULL,
    scan_id INTEGER NOT NULL,
    seen_at REAL NOT NULL
);

-- The byte-for-byte comparison is the most expensive thing a repeat scan does,
-- and it was the only pass without a cache: on an unchanged tree it re-read
-- every duplicate pair in full, every time. A pair is remembered only together
-- with both files' size and mtime, so any edit to either side invalidates the
-- entry - the same assumption hash_cache already makes.
CREATE TABLE IF NOT EXISTS verify_cache (
    a_path  TEXT NOT NULL,
    a_size  INTEGER NOT NULL,
    a_mtime REAL NOT NULL,
    b_path  TEXT NOT NULL,
    b_size  INTEGER NOT NULL,
    b_mtime REAL NOT NULL,
    same    INTEGER NOT NULL,
    seen_at REAL NOT NULL,
    PRIMARY KEY (a_path, b_path)
);
-- A deleted file is dropped from both sides. Without this, each one deleted
-- read the whole table.
CREATE INDEX IF NOT EXISTS idx_verify_b ON verify_cache(b_path);

-- When each match was first found. Groups are built anew by every scan, so
-- the date has to live outside of them, and outside of the scans as well:
-- those are pruned, and a cancelled one holds only part of the matches.
CREATE TABLE IF NOT EXISTS match_seen (
    kind     TEXT NOT NULL,           -- exact|near
    path     TEXT NOT NULL,
    match_id INTEGER NOT NULL,        -- the group that was first to hold it
    found_at REAL NOT NULL,
    PRIMARY KEY (kind, path)
) WITHOUT ROWID;

-- How far the comparison of all pictures (or videos) of a scan has come. It
-- runs for hours on a large library, and it is the one pass whose work is not
-- already on disk as hashes. Written while it runs, dropped with the scan.
CREATE TABLE IF NOT EXISTS compare_progress (
    scan_id INTEGER NOT NULL,
    kind    TEXT NOT NULL,
    basis   TEXT NOT NULL,            -- digest of everything that was compared
    done    INTEGER NOT NULL,
    roots   BLOB NOT NULL,            -- who belongs together, per distinct hash
    best    BLOB NOT NULL,            -- best score so far, per distinct hash
    files   TEXT NOT NULL,            -- JSON: scores kept per file
    PRIMARY KEY (scan_id, kind)
);
"""


def sort_name(name) -> str:
    """The key names are sorted by: "Äpfel" next to "apfel", not after "Zebra"."""
    text = unicodedata.normalize("NFKD", name or "")
    return "".join(c for c in text if not unicodedata.combining(c)).casefold()


# A value the row already has is kept only while the file is still the one it
# was taken from. Once size or mtime have moved, what is not supplied afresh
# becomes empty: keeping it would put the old content's hash under the new
# content's size and mtime, where every later lookup takes it for valid.
CACHE_UPSERT = """INSERT INTO hash_cache
       (path,size,mtime,quick,md5,fuzzy,dhash,taken_at,seen_at)
   VALUES(?,?,?,?,?,?,?,?,?)
   ON CONFLICT(path) DO UPDATE SET
     size=excluded.size, mtime=excluded.mtime, %s,
     seen_at=excluded.seen_at""" % ", ".join(
    "{0}=COALESCE(excluded.{0}, CASE WHEN hash_cache.size=excluded.size "
    "AND abs(hash_cache.mtime-excluded.mtime) < 0.001 "
    "THEN hash_cache.{0} END)".format(column)
    for column in ("quick", "md5", "fuzzy", "dhash", "taken_at"))


class Database:
    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        self.write_lock = threading.Lock()
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)

    # The fuzzy signature depends on *where* in the file it was taken, and that
    # is not visible from the signature itself: a prefix and a middle window of
    # the same length produce the same block size and compare as though they
    # described the same bytes. So the regime carries a number, and a cache
    # written under an older one has its signatures dropped rather than
    # silently compared against new ones.
    FUZZY_REGIME = 2

    def _migrate(self, conn) -> None:
        # Columns added after a database was first created. CREATE TABLE IF
        # NOT EXISTS above does nothing to an existing table, so each addition
        # needs its own guarded ALTER.
        for table, column, decl in (("files", "taken_at", "REAL"),
                                    ("hash_cache", "taken_at", "REAL"),
                                    ("files", "seen_at", "REAL")):
            have = {row[1] for row in conn.execute("PRAGMA table_info(%s)" % table)}
            if have and column not in have:
                conn.execute("ALTER TABLE %s ADD COLUMN %s %s"
                             % (table, column, decl))
                conn.commit()

        self._migrate_found_at(conn)

        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= self.FUZZY_REGIME:
            return
        # Every database written before this change carries version 0, which is
        # also what a brand new one has. Both are handled by the same update:
        # on a fresh database it touches nothing.
        conn.execute("UPDATE hash_cache SET fuzzy=NULL WHERE fuzzy IS NOT NULL")
        conn.execute("PRAGMA user_version=%d" % self.FUZZY_REGIME)
        conn.commit()

    def _migrate_found_at(self, conn) -> None:
        """Date the groups of a database written before found_at existed.

        The earliest scan still stored that holds a match is the best answer
        there is; the match may be older than that. One transaction, so an
        interrupted start leaves nothing half dated.
        """
        def missing():
            return "found_at" not in {
                row[1] for row in conn.execute("PRAGMA table_info(groups)")}

        if not missing():
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            if missing():           # another process may have been faster
                conn.execute("ALTER TABLE groups ADD COLUMN found_at REAL")
                for scan in conn.execute(
                        "SELECT id, COALESCE(finished_at, started_at) AS at "
                        "FROM scans ORDER BY id").fetchall():
                    for group in conn.execute(
                            "SELECT id, kind FROM groups WHERE scan_id=? "
                            "ORDER BY id", (scan["id"],)).fetchall():
                        conn.execute(
                            "UPDATE groups SET found_at=? WHERE id=?",
                            (self.first_found(conn, group["id"], group["kind"],
                                              scan["at"]), group["id"]))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    @staticmethod
    def first_found(conn, group_id, kind, now) -> float:
        """When the match in this group was first found; `now` if it is new.

        It is the same match while at least two of its files are the same, so
        a further copy does not make it new. Files are told apart by path.

        A near-duplicate group holds one file per set of identical copies, and
        which one may change from scan to scan. Its identical copies therefore
        stand in for it - but count only once, or two copies of one file would
        pass for a match with another.

        Writes without committing, like the group it belongs to.
        """
        member_of = {row["path"]: row["file_id"] for row in conn.execute(
            """SELECT m.file_id, f.path FROM group_members m
               JOIN files f ON f.id=m.file_id WHERE m.group_id=?""",
            (group_id,))}
        if kind == "near":
            for row in conn.execute(
                    """SELECT m.file_id, f.path FROM group_members m
                       JOIN group_members own ON own.file_id=m.file_id
                       JOIN groups g ON g.id=own.group_id AND g.kind='exact'
                       JOIN group_members twin ON twin.group_id=g.id
                       JOIN files f ON f.id=twin.file_id
                       WHERE m.group_id=?""", (group_id,)):
                member_of.setdefault(row["path"], row["file_id"])

        known, dates = {}, {}
        paths = list(member_of)
        for i in range(0, len(paths), 500):
            chunk = paths[i:i + 500]
            for row in conn.execute(
                    "SELECT path, match_id, found_at FROM match_seen "
                    "WHERE kind=? AND path IN (%s)" % ",".join("?" * len(chunk)),
                    [kind] + chunk):
                known.setdefault(row["match_id"], set()).add(member_of[row["path"]])
                dates[row["match_id"]] = row["found_at"]
        same = [(dates[m], m) for m, members in known.items() if len(members) > 1]
        found_at, match_id = min(same) if same else (now, group_id)

        conn.executemany(
            """INSERT INTO match_seen(kind,path,match_id,found_at) VALUES(?,?,?,?)
               ON CONFLICT(kind,path) DO UPDATE SET
                 match_id=excluded.match_id, found_at=excluded.found_at""",
            [(kind, path, match_id, found_at) for path in paths])
        return found_at

    def connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=60.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=60000")
            conn.create_function("sort_name", 1, sort_name, deterministic=True)
            self._local.conn = conn
        return conn

    # -- helpers -------------------------------------------------------
    def query(self, sql: str, params=()) -> list[sqlite3.Row]:
        return self.connect().execute(sql, params).fetchall()

    def one(self, sql: str, params=()):
        return self.connect().execute(sql, params).fetchone()

    def execute(self, sql: str, params=()):
        conn = self.connect()
        with self.write_lock:
            cur = conn.execute(sql, params)
            conn.commit()
        return cur

    def executemany(self, sql: str, seq):
        conn = self.connect()
        with self.write_lock:
            conn.executemany(sql, seq)
            conn.commit()

    # -- hash cache ----------------------------------------------------
    def cache_get(self, path: str, size: int, mtime: float):
        row = self.one(
            "SELECT quick, md5, fuzzy, dhash, taken_at FROM hash_cache "
            "WHERE path=? AND size=? AND abs(mtime-?) < 0.001",
            (path, size, mtime),
        )
        return row

    def cache_put(self, path, size, mtime, quick=None, md5=None, fuzzy=None,
                  dhash=None, taken_at=None):
        conn = self.connect()
        with self.write_lock:
            conn.execute(
                CACHE_UPSERT,
                (path, size, mtime, quick, md5, fuzzy, dhash, taken_at, time.time()),
            )
            conn.commit()

    def cache_put_many(self, rows):
        """Store many cache entries in one transaction.

        rows: (path, size, mtime, quick, md5, fuzzy, dhash, taken_at)

        A row may stop early; the missing fields mean "nothing to say about
        these", which is exactly what the COALESCE below does with a None.
        Three passes write into this cache and each knows about different
        columns - requiring all of them to spell out every field is how adding
        taken_at broke two callers that had no opinion about it.

        cache_put commits once per file. On an SSD that is 16,600 files a
        second and invisible; the cost is one fsync per file, and on a NAS with
        rotating disks an fsync is orders of magnitude dearer than the hash it
        is recording. Measured on 20,000 rows: 1.21 s one at a time against
        0.03 s batched, 37x.
        """
        if not rows:
            return
        width = 8                       # up to and including taken_at
        padded = []
        for row in rows:
            row = tuple(row)
            if len(row) > width:
                raise ValueError("cache row has %d fields, expected at most %d"
                                 % (len(row), width))
            padded.append(row + (None,) * (width - len(row)))
        rows = padded
        conn = self.connect()
        now = time.time()
        with self.write_lock:
            conn.executemany(
                CACHE_UPSERT,
                [tuple(row) + (now,) for row in rows],
            )
            conn.commit()

    def cache_invalidate(self, path: str):
        self.execute("DELETE FROM hash_cache WHERE path=?", (path,))
        self.execute("DELETE FROM verify_cache WHERE a_path=? OR b_path=?",
                     (path, path))

    # -- housekeeping --------------------------------------------------
    def drop_compare_progress(self, scan_id) -> None:
        self.execute("DELETE FROM compare_progress WHERE scan_id=?", (scan_id,))

    def usage(self) -> dict:
        """Row counts per table, plus the size of the database on disk.

        A scan writes one row per file, so a tree of a million files leaves a
        million rows behind - and the next scan of the same tree writes a
        million more. Nothing prunes itself; this is what makes that visible.
        """
        tables = ["scans", "files", "groups", "group_members", "suggestions",
                  "actions", "hash_cache", "verify_cache", "dir_cache"]
        # One statement, so the nine numbers describe one moment. Counting them
        # in a loop let a concurrent commit land between two of the queries, and
        # the caller got a state that never existed - no scans left, but nine
        # thousand file rows belonging to them.
        row = self.one("SELECT %s" % ", ".join(
            "(SELECT COUNT(*) FROM %s) AS %s" % (t, t) for t in tables))
        counts = {t: (row[t] if row else 0) for t in tables}
        total = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                total += os.path.getsize(self.path + suffix)
            except OSError:
                pass
        per_scan = self.query(
            """SELECT s.id, s.root, s.state, s.started_at,
                      (SELECT COUNT(*) FROM files f WHERE f.scan_id=s.id) AS files,
                      (SELECT COUNT(*) FROM groups g WHERE g.scan_id=s.id) AS groups
               FROM scans s ORDER BY s.id DESC""")
        return {"counts": counts, "bytes_on_disk": total,
                "scans": [dict(r) for r in per_scan]}

    def prune(self, keep_scans: int = 3, drop_stale_cache: bool = True) -> dict:
        """Drop old scans and cache entries for files that are gone.

        The caches are deliberately *not* cleared wholesale: they are what makes
        a repeat scan cheap, and they stay valid across scans. Only entries
        whose file no longer exists on disk are worth removing - those can never
        match anything again.
        """
        removed = {"scans": 0, "files": 0, "groups": 0, "cache": 0}
        keep = [r["id"] for r in self.query(
            "SELECT id FROM scans ORDER BY id DESC LIMIT ?", (max(0, keep_scans),))]
        doomed = [r["id"] for r in self.query("SELECT id FROM scans")
                  if r["id"] not in keep]
        for scan_id in doomed:
            self.execute(
                "DELETE FROM group_members WHERE group_id IN "
                "(SELECT id FROM groups WHERE scan_id=?)", (scan_id,))
            cur = self.execute("DELETE FROM groups WHERE scan_id=?", (scan_id,))
            removed["groups"] += cur.rowcount or 0
            self.execute("DELETE FROM suggestions WHERE scan_id=?", (scan_id,))
            cur = self.execute("DELETE FROM files WHERE scan_id=?", (scan_id,))
            removed["files"] += cur.rowcount or 0
            self.execute("DELETE FROM dir_cache WHERE scan_id=?", (scan_id,))
            self.drop_compare_progress(scan_id)
            self.execute("DELETE FROM scans WHERE id=?", (scan_id,))
            removed["scans"] += 1

        if drop_stale_cache:
            gone = [r["path"] for r in self.query("SELECT path FROM hash_cache")
                    if not os.path.exists(r["path"])]
            for i in range(0, len(gone), 400):
                chunk = gone[i:i + 400]
                marks = ",".join("?" * len(chunk))
                self.execute("DELETE FROM hash_cache WHERE path IN (%s)" % marks,
                             tuple(chunk))
                self.execute(
                    "DELETE FROM verify_cache WHERE a_path IN (%s) OR b_path IN (%s)"
                    % (marks, marks), tuple(chunk) * 2)
            removed["cache"] = len(gone)
            gone = [(r["path"],) for r in self.query(
                        "SELECT DISTINCT path FROM match_seen")
                    if not os.path.exists(r["path"])]
            self.executemany("DELETE FROM match_seen WHERE path=?", gone)
        return removed

    def clear(self, keep_cache: bool = False) -> dict:
        """Empty the database of everything the scans produced.

        This deletes records, never files. Anything sitting in a
        `.dupfinder-trash` folder stays exactly where it is - but the action
        log goes, and the Restore buttons work *from* that log, so afterwards
        those files have to be moved back by hand. The dialog says so before
        it calls this.

        Settings live in config.json rather than here, and survive.

        The caches are offered separately because the trade differs: keeping
        them means the next scan is cheap, dropping them means the paths they
        record are gone too, which is usually the point of emptying a database.

        Deliberately does not reset the AUTOINCREMENT counters. Quarantine
        folders are named after the scan that filled them, so restarting the
        numbering would point a fresh scan at a `scan-1` directory that already
        holds someone else's files.
        """
        tables = ["group_members", "groups", "suggestions", "files",
                  "dir_cache", "actions", "scans", "match_seen",
                  "compare_progress"]
        if not keep_cache:
            tables += ["hash_cache", "verify_cache"]

        removed = {}
        conn = self.connect()
        with self.write_lock:
            for table in tables:
                row = conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()
                removed[table] = row[0] if row else 0
                conn.execute("DELETE FROM %s" % table)
            conn.commit()
        return removed

    def vacuum(self) -> None:
        """Hand the freed pages back to the filesystem.

        Deleting rows only marks pages reusable inside the file; without this
        the database never actually shrinks. It rewrites the whole file, so it
        wants roughly the current size free on the volume, and it must not run
        while a scan is writing.
        """
        conn = self.connect()
        with self.write_lock:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.isolation_level = None
            conn.execute("VACUUM")
            conn.isolation_level = ""

    # -- directory cache (quick rescan) --------------------------------
    def dir_mtimes(self, scan_id: int) -> dict:
        """path -> mtime for every directory that scan visited."""
        return {r["path"]: r["mtime"] for r in self.query(
            "SELECT path, mtime FROM dir_cache WHERE scan_id=?", (scan_id,))}

    def dir_put_many(self, rows):
        if not rows:
            return
        conn = self.connect()
        with self.write_lock:
            conn.executemany(
                """INSERT INTO dir_cache(path,mtime,scan_id,seen_at)
                   VALUES(?,?,?,?)
                   ON CONFLICT(path) DO UPDATE SET
                     mtime=excluded.mtime, scan_id=excluded.scan_id,
                     seen_at=excluded.seen_at""",
                rows,
            )
            conn.commit()

    # -- byte-comparison cache -----------------------------------------
    # Pairs are stored with the lexicographically smaller path first, so
    # (a, b) and (b, a) are the same row and one lookup answers both.
    @staticmethod
    def _pair(a_path, a_size, a_mtime, b_path, b_size, b_mtime):
        if a_path <= b_path:
            return (a_path, a_size, a_mtime, b_path, b_size, b_mtime)
        return (b_path, b_size, b_mtime, a_path, a_size, a_mtime)

    def verify_get(self, a_path, a_size, a_mtime, b_path, b_size, b_mtime):
        """True/False if this exact pair was compared before, else None."""
        key = self._pair(a_path, a_size, a_mtime, b_path, b_size, b_mtime)
        row = self.one(
            "SELECT same FROM verify_cache WHERE a_path=? AND a_size=? "
            "AND abs(a_mtime-?) < 0.001 AND b_path=? AND b_size=? "
            "AND abs(b_mtime-?) < 0.001",
            key,
        )
        return None if row is None else bool(row["same"])

    def verify_row(self, a_path, a_size, a_mtime, b_path, b_size, b_mtime, same):
        """One row for verify_put_many, ordered and ready to insert."""
        return self._pair(a_path, a_size, a_mtime, b_path, b_size, b_mtime) + (
            1 if same else 0, time.time())

    def verify_put_many(self, rows):
        """Insert a batch of comparison results in one transaction.

        Written in batches rather than one row at a time: a first scan produces
        one result per compared pair, and committing each of them separately
        cost more than the comparisons it was trying to save.
        """
        if not rows:
            return
        conn = self.connect()
        with self.write_lock:
            conn.executemany(
                """INSERT INTO verify_cache
                       (a_path,a_size,a_mtime,b_path,b_size,b_mtime,same,seen_at)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(a_path,b_path) DO UPDATE SET
                     a_size=excluded.a_size, a_mtime=excluded.a_mtime,
                     b_size=excluded.b_size, b_mtime=excluded.b_mtime,
                     same=excluded.same, seen_at=excluded.seen_at""",
                rows,
            )
            conn.commit()
