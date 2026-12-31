"""Configuration handling.

The config lives as JSON next to the database so it survives package upgrades.
Everything has a sane default; the UI can change most of it at runtime.
"""

from __future__ import annotations

import json
import os
import threading

DEFAULT_DATA_DIR = os.environ.get(
    "DUPFINDER_DATA_DIR", "/var/packages/dupfinder/var"
)

# Directories that are always skipped. @eaDir holds Synology thumbnails and
# index sidecars - scanning it produces thousands of meaningless "duplicates".
DEFAULT_EXCLUDES = [
    "@eaDir",
    "#recycle",
    "#snapshot",
    "@tmp",
    "@sharesnap",
    "@sharebin",
    "@S2S",
    "@synologydrive",
    "@synothumb",
    "lost+found",
    ".dupfinder-trash",
    ".git",
    ".svn",
    "node_modules",
    "$RECYCLE.BIN",
    "System Volume Information",
]

# Settings whose value comes from a fixed set.
CHOICES = {
    "keep_prefers": ("oldest", "newest"),
}

DEFAULTS = {
    # --- server ---
    "host": "0.0.0.0",
    "port": 8777,
    # If set, every request must carry this token (Bearer header or ?token=).
    # Strongly recommended when the port is reachable from outside the NAS.
    "auth_token": "",
    # Only paths below one of these roots may be browsed, scanned or deleted.
    "roots_allowlist": [
        "/volume1",
        "/volume2",
        "/volume3",
        "/volume4",
        "/volumeUSB1",
        "/volumeSATA1",
        "/var/services/homes",
    ],
    # --- scanning ---
    "exclude_dirs": list(DEFAULT_EXCLUDES),
    "exclude_globs": ["*.!sync", "*.part", "*.crdownload", "Thumbs.db", ".DS_Store"],
    "min_size": 1,
    "max_size": 0,  # 0 = no limit
    "follow_symlinks": False,
    # What people add to a folder name without meaning another folder. The
    # similar-names view ignores these at either end of a name. A sign counts
    # wherever it stands there; a word only as a word of its own.
    "folder_name_extras": ["!", "TODO"],
    "cross_filesystem": True,
    # Quick rescan. A directory whose mtime has not moved since the last
    # completed scan had nothing added, removed or renamed, so its file list is
    # taken from that scan instead of being stat'ed again.
    #
    # Off by default, and it must stay a deliberate choice: a directory's mtime
    # does NOT change when the *contents* of a file inside it change. Only turn
    # it on for a library where files are added and removed but never edited in
    # place - a photo or media archive. On anything you edit, a changed file
    # would keep its old hash and quietly stay in the wrong group.
    "quick_rescan": False,
    # Byte-for-byte confirmation of every MD5 match. Slower, but turns a
    # "same hash" claim into a proof. On by default because deletion is final.
    "verify_bytes": True,
    # --- near-duplicate (fuzzy) pass ---
    "near_duplicates": True,
    "near_threshold": 70,          # 0-100, minimum score to report a near pair
    "fuzzy_min_size": 4096,
    # Skip the CTPH byte hash below this size. Separate from
    # fuzzy_min_size on purpose: that one gates the whole pass, images
    # included, and photos are a few megabytes - raising it would switch
    # off perceptual matching along with everything else.
    #
    # This is the most effective control there is on a large library, and
    # the numbers are not close. Measured on a 1.77-million-file NAS:
    # every file (0.99 MiB/s across its four cores) takes 41 days, from
    # 10 MB up 40 hours, from 100 MB up 12.6. Below a megabyte or two
    # there is almost no reclaimable space to find, and exact duplicates
    # are unaffected either way.
    #
    # 0 = no separate limit. Left off by default rather than guessed at:
    # a small library loses nothing by hashing everything, and silently
    # dropping files from a comparison is not a default worth having.
    # Which copy a suggestion keeps when the group spans different dates.
    # "oldest" reads as "keep the original"; "newest" as "keep the latest
    # version". Both are legitimate - a photo library wants the first, a
    # folder of working documents the second - and the tool used to decide it
    # silently, in favour of the newest, at a weight too small to notice.
    # Carry an interrupted scan on when the service comes back. Aimed at a
    # NAS that reboots on a schedule: without it a weekly restart means a
    # weekly trip to the browser, and a scan that takes longer than a week
    # between reboots would never finish at all.
    #
    # Only scans the restart interrupted. A scan somebody paused on purpose
    # stays paused - that was a decision, and a reboot is no reason to
    # overrule it.
    "resume_on_start": True,
    "keep_prefers": "oldest",
    "ctph_min_size": 0,
    "fuzzy_max_size": 536870912,   # 512 MiB - ignored while fuzzy_max_bytes > 0
    # Bytes read per file for the fuzzy hash. The CTPH loop is pure Python and
    # runs at a couple of MiB/s, so hashing a whole film takes minutes while
    # hashing its first 16 MiB takes seconds. The trade: two files that only
    # start to differ past this point are reported as similar. That affects the
    # similarity column alone - exact duplicates go through the full MD5 and a
    # byte-for-byte comparison, and are unaffected. 0 = read the whole file.
    # 2 MiB, taken from the middle of the file rather than the start - see
    # hashing.fuzzy_hash for why, and for the measurements. Halving the old
    # 4 MiB budget halves the time, and the window still scores a remux higher
    # than twice as many bytes read from the front did. The fuzzy pass runs at
    # roughly 2.7 MiB/s against MD5's 379 - a factor of 140 - so this number,
    # more than any other setting, decides whether a scan over a film library
    # finishes. (Four to five times faster since hashing._triggers; the order
    # of magnitude of the gap remains.)
    "fuzzy_max_bytes": 2097152,
    # An escape hatch, empty by default. Extensions listed here skip the fuzzy
    # pass entirely - worth setting to the video extensions if you have
    # thousands of films and do not care about finding the same one in two
    # containers. Exact duplicates are unaffected either way.
    "fuzzy_skip_exts": [],
    # Signature windows shared by more than this many files are ignored when
    # building candidate pairs. A window common to thousands of files says
    # nothing about any particular pair and would cost millions of
    # comparisons. This is the only lossy step in the matching.
    "fuzzy_gram_cap": 200,
    # Worker processes for the near-duplicate pass. 0 = one per core less
    # one, so the NAS stays usable while it runs; 1 turns it off. Processes
    # and not threads because the CTPH loop is pure Python and holds the
    # GIL - threads would take just as long on any number of cores.
    "fuzzy_workers": 0,
    # Let another machine help with the byte hash. Off by default and
    # deliberately so: a scan must never end up depending on a desktop
    # that goes to sleep. With it on, the NAS still finishes on its own -
    # a helper only makes it faster, and work a helper does not return
    # within helper_timeout is computed here instead.
    #
    # On the other machine:  python3 -m dupfinder helper --server URL
    "helpers_enabled": False,
    # Seconds a helper may hold a job before the NAS does it anyway.
    "helper_timeout": 60,
    # A helper is a machine we did not write and cannot inspect. Before its
    # results are trusted, a handful of them are recomputed here and compared;
    # after that a small sample of every batch is. The realistic failure is a
    # helper on a different code version, which is wrong on every file, so a
    # handful is plenty - and 2% afterwards costs almost nothing while turning
    # "we trust it" into "we checked".
    "helper_verify_first": 8,
    "helper_verify_fraction": 0.02,
    "image_similarity": True,      # perceptual hash for images (needs Pillow)
    # Perceptual hash of a few video frames, taken at fractions of the
    # running time so two encodes of the same material line up. Needs
    # ffmpeg and ffprobe as well as Pillow, and turns itself off when they
    # are missing. This is the only signal that survives a re-encode -
    # byte-level hashing scores the same film at two bitrates at zero.
    "video_similarity": True,
    # Smallest video worth taking frames from. Every video costs the same
    # three ffmpeg seeks whether it is a four-gigabyte film or a three-
    # megabyte clip - measured on a loaded NAS, about three seconds of CPU
    # per frame, so nine per file. At 98,486 videos that is 246 core-hours,
    # and the great majority of them are short clips with almost no
    # reclaimable space behind them.
    #
    # 0 keeps the old behaviour and hashes every video. It is the default
    # because dropping files from a comparison without being asked is not a
    # default worth having - but on a large library this is the one setting
    # that decides whether the video pass finishes this week or this month.
    "video_min_size": 0,
    # --- deletion ---
    # quarantine  -> move into <root>/.dupfinder-trash/<scan-id>/ (reversible)
    # recycle     -> move into the DSM share recycle bin (#recycle)
    # permanent   -> unlink immediately
    "delete_mode": "quarantine",
    "protect_last_copy": True,     # never let a group reach zero surviving files
    # Rehearsal mode. Every check runs and the log fills up, but no file is
    # touched. Sticky on purpose: it is the setting you want to leave on while
    # you learn to trust the suggestions, not one to re-tick every time.
    "dry_run": False,
    # --- AI suggestions ---
    "ai_enabled": True,
    "ai_model": "claude-opus-5",
    "ai_effort": "high",
    "ai_batch_size": 12,
    "ai_max_groups": 300,
    # Read from the environment if empty. Never returned to the browser.
    "anthropic_api_key": "",
}

_LOCK = threading.Lock()


class Config:
    def __init__(self, data_dir: str | None = None):
        self.data_dir = data_dir or DEFAULT_DATA_DIR
        self.path = os.path.join(self.data_dir, "config.json")
        self._values = dict(DEFAULTS)
        os.makedirs(self.data_dir, exist_ok=True)
        self.load()

    # -- persistence ---------------------------------------------------
    def load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                stored = json.load(fh)
            if isinstance(stored, dict):
                for key, value in stored.items():
                    if key in DEFAULTS:
                        self._values[key] = value
        except FileNotFoundError:
            self.save()
        except (OSError, ValueError):
            # A corrupt config must not stop the service from booting.
            pass

    def save(self) -> None:
        """Write the config, readable only by the account that runs the service.

        It holds the Anthropic API key and the auth token in clear text. A
        NAS is a shared machine - other packages, other accounts, a home
        directory somebody syncs - and the default mode here is whatever the
        umask says, usually 0644. The permissions are set on the temporary
        file before it is moved into place, so the key is never readable
        even for the instant between creating the file and tightening it.
        """
        with _LOCK:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._values, fh, indent=2, sort_keys=True)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                # Windows, or a filesystem with no permission bits. The
                # config is still written; it is simply not protected here.
                pass
            os.replace(tmp, self.path)

    # -- access --------------------------------------------------------
    def __getitem__(self, key):
        return self._values[key]

    def get(self, key, default=None):
        return self._values.get(key, default)

    def update(self, values: dict) -> dict:
        changed = {}
        for key, value in values.items():
            if key not in DEFAULTS:
                continue
            expected = type(DEFAULTS[key])
            if expected is bool and not isinstance(value, bool):
                value = str(value).lower() in ("1", "true", "yes", "on")
            elif expected is int and not isinstance(value, bool):
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    continue
            elif expected is list and not isinstance(value, list):
                continue
            # Values that are a choice, not free text. An unknown one is
            # dropped rather than stored: a setting nobody can spell is worse
            # than the default it replaced.
            if key in CHOICES and str(value) not in CHOICES[key]:
                continue
            elif expected is str and not isinstance(value, str):
                value = str(value)
            self._values[key] = value
            changed[key] = value
        if changed:
            self.save()
        return changed

    def public(self) -> dict:
        """Config safe to hand to the browser (no secrets)."""
        out = dict(self._values)
        out["anthropic_api_key"] = "set" if self.api_key() else ""
        out["auth_token"] = "set" if self._values.get("auth_token") else ""
        return out

    def api_key(self) -> str:
        return (
            self._values.get("anthropic_api_key")
            or os.environ.get("ANTHROPIC_API_KEY", "")
        ).strip()

    @property
    def db_path(self) -> str:
        return os.path.join(self.data_dir, "dupfinder.db")
