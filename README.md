# Duplicate File Finder for Synology NAS

A self-hosted web app that finds duplicate and near-duplicate files anywhere
under a directory you choose, rates how similar they are, explains which copies
are safe to remove, and deletes the ones you tick.

The scanner is **pure Python standard library** — no compiled extensions, no
web framework — because installing wheels on a NAS is a chore. The AI
suggestion layer and perceptual image matching are optional extras; everything
else works without them.

---

## What it does

**Pick any directory.** A folder browser in the UI walks the volumes you allow.
Nothing outside those roots can be browsed, scanned or deleted.

**Find duplicates in six escalating passes**, each cheap enough to make the next
one affordable:

| Pass | What it does | Cost per file |
|---|---|---|
| 1. Index | Walk the tree, skip `@eaDir`/`#recycle`/snapshots, collapse hardlinks | a `stat` |
| 2. Size | Only sizes that occur more than once can be duplicates | free |
| 3. Quick hash | MD5 of first 64 KiB + last 64 KiB + size | 128 KiB read |
| 4. Full MD5 | Whole-file content hash of whatever survived | full read |
| 5. Verify | **Byte-for-byte** comparison of every MD5 match | mostly free: done while pass 4 reads |
| 6. Fuzzy | CTPH (ssdeep-style), perceptual image hashing, video frame hashing | 2 MiB from the middle |

Pass 5 is the "if not sure, go deeper" step. MD5 collisions are astronomically
unlikely, but deletion is irreversible, so a match is proven rather than
assumed. Groups that pass it are marked **✔ verified**.

New duplicates are read once for both. Pass 4 opens the files that share a size
and a quick hash side by side, hashes each and compares every byte with the
first of them on the way; pass 5 finds those pairs proven. A pair counts only if
both files were read to their end, held the indexed number of bytes, and still
carry the indexed size and mtime afterwards. Anything else — a third variant, a
file that changed or could not be read — is compared by pass 5 as before.

Pass 6 is what produces a *rating* rather than a yes/no. A pure-Python
context-triggered piecewise hash scores content similarity 0–100, reading a
2 MiB window from the **middle** of each file — the start of a media file is
the container header, which is what two unrelated recordings from one camera
share and what a remux rewrites. Measured against reading the first 2 MiB, on a
payload wrapped in two different headers: 100% instead of 71%, and 91% instead
of 72% when the header length differs too. Half the bytes, and above the
threshold rather than below it. That score is blended with the size ratio and
filename similarity, and — if Pillow is installed —
a 64-bit perceptual hash catches re-encoded or resized photos that share no
bytes at all.

**The floor that decides whether it finishes.** *Settings → skip the byte hash
below N MB*. On a large library this matters more than every other setting put
together, because the CTPH loop is pure Python and a NAS is slow at it —
measured on a four-core DS: 0.99 MiB/s across all of them, two seconds per
file. Against a real 1.77-million-file library:

| floor | candidates | on the NAS |
|---|---|---|
| off | 1,771,948 | 41 days |
| 1 MB | 861,961 | 20 days |
| 10 MB | 72,118 | 40 hours |
| 100 MB | 22,454 | **12.6 hours** |

These times are from before the loop was replaced by arithmetic on whole blocks:
the same signatures, four to five times faster on a 2 MiB window in tests on a
PC-class processor, not yet measured on a NAS. `tests/test_fast_hash.py` compares the two.
Files under 48 KB still go byte by byte.

Photos are unaffected — they go through the perceptual hash, not this one — and
so are exact duplicates, which is where most reclaimable space is anyway. It is
off by default rather than guessed at: a small library loses nothing by hashing
everything.

**Every candidate is compared, not the first few hundred.** Scoring every pair
against every other is quadratic, so it used to be capped — and with a byte
budget in force *every* file above the budget gets the same CTPH block size, so
the "bucket" being capped was the entire library. It kept the 600 smallest
files and never looked at the rest, which on a film collection is exactly the
files worth finding.

A comparison returns 0 unless the two signatures share a seven-character
window, so an index over those windows yields exactly the pairs worth scoring.
Nothing is dropped and nothing is capped. Measured on a population of 340
signatures with 40 real matches: the index finds **all 40** while scoring 40
candidate pairs out of 57,630 possible — 0.1% of the work. The old cap found
**none** of them. Windows shared by more than `fuzzy_gram_cap` files are
ignored, which is the one lossy step: a window common to thousands of files
says nothing about any particular pair.

**The same goes for images and video.** The perceptual comparison kept its own
cap for longer: it looked at the 2,400 largest files and said nothing about the
rest. It now compares every image with every image and every video with every
video. An index does not help here — two encodes may differ in 40 of 192 bits,
which is too far apart for one that is not allowed to miss anything — so the
comparison is still complete, only much cheaper: the hashes are laid out as one
big integer per bit position, and one hash is measured against 32,768 others
with a few hundred `^` and `&`. Same scores as the pair-by-pair loop, nothing
approximated. Measured on one core of a 2.1 GHz Xeon, on random hashes with 10%
near-copies:

| files | before | now | extra memory |
|---|---|---|---|
| 2,400 videos | 10.1 s | 0.1 s | 3 MB |
| 25,000 videos | 2,400 compared | 4.2 s | 31 MB |
| 100,000 videos | 2,400 compared | 44 s | 108 MB |
| 100,000 images | 2,400 compared | 12 s | 63 MB |

A NAS core is slower; going by the byte hash, which runs at 2.3 MiB/s on that
Xeon and 0.33 on the NAS, by a factor of about seven. It stays quadratic: twice
the files take up to four times as long.

Together with the worker processes this compounds — the comparison stage was
what the parallel hashing was waiting on. The same benchmark went from 2.3× to
**7.0×**.

**Video that was re-encoded.** Byte-level hashing cannot see through a
re-encode: the same film at two bitrates shares no bytes and scores 0. If
`ffmpeg` and `ffprobe` are present, three frames are decoded at fixed fractions
of the running time — 15%, 45%, 75% — and perceptually hashed, so two encodes
of the same material line up regardless of size or container. The frames are
averaged rather than taking the best one: a single matching still is a
coincidence, three at the same points of the running time are the same film.
Video gets this *and* CTPH, because they answer different questions — CTPH
recognises a remux, frames recognise a re-encode, and neither sees what the
other sees.

*Video: skip frame analysis below N MB* is the control that decides whether
this pass finishes. Frame analysis costs the same three ffmpeg seeks whether
the file is a four-gigabyte film or a three-megabyte clip — measured on a
Synology NAS, about three seconds of CPU per frame, so nine per video. At
98,486 videos that is 246 core-hours. Most of those are short clips with
almost nothing to reclaim behind them. The default is 0, hashing every video,
because dropping files from a comparison unasked is not a default worth
having. Exact duplicates and the byte signature are unaffected: a short clip
sitting on the disk twice is still found. What a floor gives up is the same
*short* clip at two bitrates.

Both tools are held to one thread. ffmpeg's default is one per core, and the
fuzzy pass runs several workers each starting one — on a four-core NAS that
is twelve decode threads competing for four cores to produce three single
images. Thread startup cannot pay for itself on one frame, so the only thing
that buys is contention, and a NAS has other work: the box this was measured
on was at load 8.7 while also running two Plex transcodes and a full
antivirus sweep.

Which ffmpeg gets used is decided by what it can do, not by where it is.
Package directories are searched before `PATH`, and each candidate is asked
whether it can write a PNG to a pipe before it is accepted. On DSM that is
the whole ball game: Synology's own `/bin/ffmpeg` sits on `PATH` with no
`image2pipe` muxer compiled in, so every frame grab returns nothing, while
the complete SynoCommunity build lies in `/var/packages/ffmpeg/target/bin`
and used to be passed over. Anything missing or unusable turns the feature
off rather than failing, the scan says so in its progress line, and the
settings panel names the piece - including the build it turned down and
why. A video pass that quietly does nothing is indistinguishable from a
library that holds no re-encodes, and the two call for opposite reactions.

**Another machine can take the slow pass** — *Settings → Use another machine
when one offers*, off by default. A desktop is about forty times faster at the
byte hash than a NAS: measured on a four-core DS, 0.33 MiB/s per core against
2.7 on a desktop. The 2 MiB window a helper needs costs 0.018 s over gigabit
against 0.049 s to hash it, so the network is nowhere near the limit.

On the other machine:

```sh
python3 -m dupfinder helper --server http://<nas>:8777
```

**The NAS still finishes on its own.** A helper only makes it faster; work it
does not return within `helper_timeout` is computed on the NAS instead, and a
helper that goes to sleep mid-scan costs time and nothing else. That is why the
switch exists rather than the feature turning itself on: people start a scan and
go on holiday, and a scan that quietly depended on a desktop would waste the
week instead of the night.

A helper never names a file. It asks for work and is handed the bytes the
server chose, so it can only read what the scan was going to hash anyway — an
endpoint taking a path and a byte range would have been less code and a
general-purpose read primitive on every allowed volume. Only the byte hash
travels: image hashing is fast compiled code, and video frames need ffmpeg on
the machine holding the file.

Verified end to end on one tree, scanned twice: **28 groups with a helper, 28
without**. `tests/test_helper.py` covers the rest — that both routes produce the
same signature, that a helper which never answers loses nothing, that a job held
past its deadline goes back on offer, and that eight threads claiming at once
never get the same job twice.

**The slow pass runs on every core.** The CTPH loop is pure Python, so it holds
the GIL and threads would buy nothing; it runs in worker processes instead, one
per core less one so the NAS stays usable. Measured on 400 candidates:
**176 s → 75 s, 2.3×**, same groups found. Not the full core count, because the
pairwise comparison after it is still serial. It falls back to a single core if
the pool cannot start, and says so in the progress panel.

**No abort limit.** A scan runs until it finishes. It reports live progress
(phase, current path, bytes hashed, cache reuse), can be **stopped at any
moment** with partial results kept, and can be **run again**.

"Live" is meant literally, and was not until build 0028. The near-duplicate
pass hands 256 files to the pool and used to drain the result in one go, so
the name and the counter were written once before the batch and once after
it. On images that is seconds. On video — an ffprobe and three ffmpeg seeks
per file — it was half an hour on one filename with a motionless bar, which
is exactly what a hung scan looks like. Results are now collected as they
arrive, and a file hashed by a helper machine counts like any other.

**Pause, and carry on later — including after a restart.** *Pause* parks the
scan instead of writing it off. A resume does not re-enter the phase it
stopped in and does not need to: the file index is in `files` and every hash
in `hash_cache`, both on disk, so the chain runs again and walks straight past
all of it. What a resume actually costs is one more pass over the directory
tree and the arithmetic of grouping — minutes, against the hours the hashing
took.

The comparison of all images and videos is the exception. It leaves no hashes
behind and takes hours on a very large library, so it saves its own position:
on a pause, and once a minute while it runs. A resume carries on from there.
That holds only for the same set of images: if some were added or removed in
the meantime, their comparison starts over, and the videos keep theirs.
Up to build 0038 a pause always sent it back to zero.

Hashes reach the disk as they are computed, in batches of 400 or every fifteen
seconds, whichever comes first, and the database runs in WAL mode. A pause or
a cancel writes out the batch in progress on the way down; a power cut costs
the last seconds, and in the near-duplicate pass the few files that are in the
workers' hands. Up to build 0035 that was a batch of 256, and a pause waited for
all of them — on films, more than ten minutes. Up to build 0034 only the near-duplicate pass did that: a pause
during full hashing threw away up to 399 finished files, which for films is
hours of reading. `tests/test_saved_work.py` pauses every pass and counts.

**A restart on a schedule is the case this was built for.** A NAS that
reboots every Sunday night would otherwise need a trip to the browser every
Monday, and a scan needing longer than the gap between reboots would never
finish at all. *Settings → Carry an interrupted scan on when the service
restarts* (on by default) starts it again by itself. Only scans a restart cut
short: one paused by hand stays paused, because that was a decision.

**What a resumed walk re-reads.** The tree has had time to change, so the walk
records what it finds now rather than keeping what it found before. A file
whose size or mtime moved loses its stored hashes — they describe bytes that
are gone, and a row claiming a hash for content it no longer holds is worse
than a row claiming nothing — and is read again. A file that has disappeared
is marked *missing* instead of being offered for deletion at a path that no
longer exists. A file that appeared is picked up. Everything untouched comes
from the cache.

That last part used to be wrong in a way nothing would have shown: the walk
inserted with `INSERT OR IGNORE`, which is right for one pass and silently
wrong for the second. An edited file kept the size and mtime of the first
walk, the hash cache is keyed on exactly those, so the stale row found the
stale hash and the change went unnoticed.

A scan interrupted by a service restart is parked the same way. It used to be
recorded as *cancelled*, which was true about the process and wrong about the
data: hours of hashing looked like a dead end. The interface offers it back by
name, with its root and how far it got, because a bare "Resume" is a button
nobody dares press. *Discard* withdraws only the offer — the files, hashes and
groups stay exactly where a cancelled scan would leave them.

The one thing a resume must get right is that groups are INSERTed, not
upserted: running the chain twice over one scan would report every duplicate
twice and nothing would complain. The derived rows are cleared first and
rebuilt from data that never left the database. `tests/test_pause_resume.py`
compares a resumed scan against an uninterrupted one over the same tree — with
the clearing removed it finds 588 groups where there are 400.

**A re-run only pays for what changed.** Hashes *and* byte-comparison results
are cached on path + size + mtime, so an unchanged tree is answered from the
database. Measured on 20,000 files: **148 s** cold, **4 s** warm. Edit one file
and only the pairs it belongs to are compared again.

**Renaming a folder does not start over.** The cache is keyed on the path, so
`Urlaub` renamed to `!Urlaub` used to be a folder full of unknown films. The
index also holds each file's inode, which a rename and a move within one shared
folder keep. A file with the inode, size, mtime and extension of an indexed one
whose old path is gone keeps its near-duplicate signatures: frame hashes, byte
hash and recording date. If anything is ambiguous it is computed again, and so
is everything after moving a file to another shared folder, which copies it.
MD5 and byte comparison are never taken over: what is offered for deletion was
read under the path it has now. The old path has to be in a scan the database
still holds, so prune or empty it after the rescan rather than before.

**Results appear while the scan runs.** Exact groups are published the moment
pass 5 proves them, complete with suggestions, rather than at the very end.
The near-duplicate pass that follows is the slow one, and there is no reason to
stare at an empty table while it works. The UI refreshes every three seconds.

**Sortable results.** Every column sorts (similarity, copies, file size,
reclaimable bytes, folders spanned, date found, suggestion confidence), with filters for
type, minimum similarity, minimum file size, and a path search. The sorted
column is coloured and underlined rather than only carrying a small arrow,
because on a list of duplicate *pairs* the reclaimable space equals the file
size — so sorting by one gives the identical order as the other, and without
a visible mark the click reads as ignored.

**Found** is when a scan first reported the match, and later scans keep that
date - so sorted by it, the newest finds are on top. A match stays the same one
while at least two of its files do, which means a further copy does not make it
new, but renaming or moving the files does. For scans made before this column
existed it shows the oldest one still stored that has the match.

**How many rows a page holds** is a picker next to the pager: 25 to 1000,
remembered per browser. A laptop and a 4K monitor want different answers, and
neither wants to set it again tomorrow. It is deliberately not a server
setting — it says nothing about the scan.

**One tree against another.** Grouping ignores folder structure already -
groups come from content, and paths play no part in forming them. What the
path search cannot express is the question people actually have: *what under A
also exists under B*. It matches a single member; the comparison needs a group
that reaches into both trees at once.

It lives on its own row rather than as two more boxes in the filter line —
three path fields side by side read as peers, and this asks a different
question from the search above. Both folders are **chosen with the same picker
as a scan**, not typed, and shown in full: a NAS path does not fit in a
filter-sized box, and a truncated path is exactly as convincing as a correct
one. Both sides are needed; one alone would silently return everything, so a
half comparison is ignored rather than half applied.

The prefix is anchored with a separator, so `/volume1/photo` does not also
match `/volume1/photos`, and it is escaped, so a folder called `100%_raw` stays
a literal instead of two wildcards. Both would quietly widen a comparison you
asked to narrow, and the extra rows look exactly like real answers.

**AI suggestions.** Claude reads the group metadata — never file contents — and
proposes which single copy to keep, which are safe to delete, which need a
human look, and what a **merge across folders** would look like. It is told to
be conservative: never propose deleting a whole group, always flag anything
under a `backup`/`archive`/`snapshot` path, and mark sub-100% matches as
*review* when the paths suggest deliberately different versions. It also gets
your *Which copy to keep* setting and the date of each copy, described below.

Near-duplicates are only ever marked *review*, even at 100% and whatever the
model answers: that score says two files look alike, not that they are the same.
Only byte-identical copies are offered for deletion.

When no API key is configured the same UI is filled by a local rule engine
(path depth, folder quality, `copy`/`(1)`/`~` markers, age), so the app is fully
usable offline.

**Which copy counts as the original.** *Settings → Which copy to keep* decides:
the **oldest** (default — "keep the original") or the **newest** ("keep the
latest version"), for the rule engine and for the AI suggestions alike. Both are
legitimate; a photo library wants the first, a folder of working documents the
second.

The date comes from inside the file wherever there is one — EXIF for photos,
the container date for video — because that survives copying. A file's own
mtime does not: `cp -p`, rsync and Syno Drive carry the original timestamp
across, while a plain copy or a browser download set it to now. So mtime
answers "which file was written last", which is not the question being asked.
It is still used where nothing better exists.

Age is compared *within* a group, never as an absolute. An absolute term makes
every copy in an old library score alike and the signal vanish; in a young one
it swamps everything else. The weight sits deliberately between the other
signals: being the oldest copy outranks a merely good-looking folder name, and
loses to `(1)` in the filename and to a backup path — those say something about
the file's role, age only about the clock.

For an **exact** duplicate the content date cannot separate the copies at all:
identical bytes carry identical embedded dates. There the decision falls back
to mtime, path and filename. (Up to build 0035 the embedded date of whichever
copy was indexed first was set against the timestamps of the others, so that
copy usually won.) The content date earns its keep on re-saved
copies, which is also where the perceptual hash finds the pair.

**Deletion is opt-in and reversible.** Tick individual files, or use
*Select suggested deletions* per group / for the whole page. Three modes:

- **Quarantine** (default) — moved to `<scan-root>/.dupfinder-trash/scan-N/`,
  restorable with one click from the action log.
- **Recycle** — moved to the DSM share recycle bin (`#recycle`).
- **Permanent** — unlinked.
- **Cross-reference** — replaced by a hard link to an identical copy. The space
  is reclaimed, **every path keeps working**, and nothing disappears from any
  folder. Only ever applied to files proven byte-identical, on the same volume,
  and never to the last remaining copy.

**Folders holding the same files.** The per-file view hides the shape of the
problem: two hundred rows saying "this clip is in two places" are often one
fact, that `.../Video` and `.../Videos` are the same folder twice. The
**Folders** view aggregates the groups back up to folder pairs, and lifts pairs
whose names *mean* the same thing — singular/plural, `pic`/`pictures`,
`Bilder`/`Pics`, `backup`/`Sicherung` — above pairs that merely happen to
overlap.

Immediate parents are the right grain for `/a/Video` against `/a/Videos` and
the wrong one for two libraries copied across: deep trees split one fact into
hundreds of leaf pairs. A depth control rolls the pairs up, so `/old/a/b`
against `/new/x/y` is reported once as `/old` against `/new`. Pairs that land
on the same ancestor are dropped — duplicates inside one tree are what the main
grid already answers.

**Folders with nearly the same name.** `Urlaub`, `!Urlaub` and `Urlaub TODO`
are one name with something added. The same dialog lists such pairs when *Show*
is set to names, whether or not they share a file, with how many files on each
side have an identical copy on the other. Sub-folders are counted in. It is a
listing: nothing is deleted or moved, and a click opens the shared files in the
folder comparison.

Both lists sort by a click on a column heading, and a second click turns the
order round. The whole list is sorted before it is cut to the pairs shown.
Opening the window again brings the usual order back.

The additions are ignored at the start and the end of a name, whatever the
case. A word has to stand on its own, so `Mastodo` stays `Mastodo`, while
`Urlaub_TODO`, `Urlaub (todo)` and `UrlaubTODO` are all recognised. Which ones
count is the setting `folder_name_extras`. Folders with exactly the same name
in different places are not listed here, since every year has a `January`, and
neither are folders without a file in the scan.

A group can never be emptied: if you select every copy, the last one is kept
and reported as skipped. Every move and delete is logged with source,
destination and outcome.

---

## Install

### Recommended: Package Center (`.spk`)

This gets you a tile in Package Center with **Start**, **Stop** and **Open**,
plus an icon in the DSM main menu that you can drag onto the desktop. Both open
the web UI on whatever address you reached DSM at, so the shortcut keeps working
over LAN, VPN and QuickConnect.

Build the package on any machine with Python 3:

```sh
python3 install/spk/build_spk.py     # -> install/spk/dist/dupfinder-<version>.spk
python3 tests/test_spk.py            # optional, but see "A word on the payload"
```

In DSM: **Package Center → Settings → Trust Level → Any publisher**, then
**Manual Install** and upload the `.spk`. Requires **Python 3** from Package
Center — the install refuses early with a message if it is missing.

If the main-menu icon does not appear, sign out of DSM and back in; the menu is
cached per session.

Config and database live in `/var/packages/dupfinder/var`; the log is
`/var/packages/dupfinder/var/dupfinder.log`. To keep a database that already
exists somewhere else — say from a previous systemd install — point the package
at it instead of starting over:

```sh
echo /volume1/dupfinder/dupfinder-data > /var/packages/dupfinder/var/datadir
```

#### Installing over SSH instead

Package Center's Manual Install reports failures as "failed to install" and
nothing more. `install/spk/install-spk.sh` does the same job and prints what DSM
actually says at each step:

```sh
curl -fLO https://raw.githubusercontent.com/MARVion123/dupfinder/main/install/spk/install-spk.sh
sudo sh install-spk.sh --latest                # fetch the newest release and install it
sudo sh install-spk.sh --latest --force        # ... cancelling a running scan first
sudo sh install-spk.sh dupfinder-*.spk         # a file you built yourself
sudo sh install-spk.sh --status                # what DSM currently thinks
sudo sh install-spk.sh --clean                 # remove leftovers, keep the database
```

`--latest` verifies the download against the checksum published with the
release, so a truncated transfer is reported as a truncated transfer rather
than surfacing later as "package.tgz is corrupt", which blames the build.

Without `--force` it refuses to run while a scan is in progress. Installing
uninstalls first, and that would throw the scan away mid-pass — on a library of
this size, days of it. `--force` cancels the scan properly, which writes its
progress out, waits for it to actually stop, and only then installs.

`--clean` matters more than it sounds. A half-failed install leaves DSM
contradicting itself — `synopkg list` shows the package while `synopkg status`
answers `non_installed` — and from then on *every* further install fails,
because DSM believes the package is already there. Nothing fixes it but removing
the directories, which is what `--clean` does. It keeps `@appdata`, so your
database and scan history survive.

It also stops the systemd service first if you have one, since both want
port 8777.

#### Permissions

DSM 7 refuses to install third-party packages that ask to run as `root` unless
Synology signed them, so the service runs as its own package user. That user has
no access to your shares until you grant it: *Control Panel → Shared Folder →
\<share\> → Edit → Permissions*, switch the dropdown from *Local users* to
**System internal user**, find `dupfinder` and tick **Read/Write**. Do this for
every share you want to scan — the scan silently skips what it cannot read, and
deletion fails on what it cannot write.

Granting the share is not always enough. If you point a scan at a *subfolder*,
the package user also needs to get there, and a folder it cannot traverse stops
it before the target: in *File Station → right-click the folder → Properties →
Permissions*, add `dupfinder` on each parent folder with at least **Traverse
folders / List folders**, applied to *This folder*.

Or skip the clicking. `install/spk/grant-shares.sh` does the same thing through
`synoshare`, and — the part that matters — asks the service user afterwards
whether it worked:

```sh
sudo sh install/spk/grant-shares.sh --list           # what it can reach today
sudo sh install/spk/grant-shares.sh photo video      # show what would change
sudo sh install/spk/grant-shares.sh --apply photo video
sudo sh install/spk/grant-shares.sh --check /volume1/photo/2019
```

It prints the state before and after and changes nothing without `--apply`.
`synoshare --setuser` also takes an `=` operator that *replaces* a share's whole
access list, which would drop every other user from it; the script never uses
it. `--revoke` removes the user from the read/write and read-only lists rather
than adding it to the no-access one — those are different edits, and only the
first actually takes the access away.

Whichever route you take, check the result rather than assuming it:

```sh
sudo -u dupfinder ls "/volume1/<share>" >/dev/null && echo readable || echo denied
sudo -u dupfinder test -w "/volume1/<share>" && echo writable || echo "read-only"
```

If `ls` says denied, the permission did not take. The usual cause is a parent
folder without traverse rights, or an ACL on the share that overrides the simple
Read/Write tick — `synoshare --list_acl <share>` shows the latter.

That restriction is the whole reason the systemd install below still exists. It
runs as `root` and sees everything, at the cost of the Package Center tile.
Which one you want depends on whether you would rather click through a
permissions dialog once per share, or give the tool the run of the NAS.

#### Publishing a build

The `.spk` is a build output, not source — `install/spk/dist/` is ignored by git
on purpose, because committing a binary would grow the history by another copy
on every rebuild. Releases are where it goes instead:

```sh
python3 install/spk/build_spk.py
cd install/spk/dist
cp dupfinder-*.spk dupfinder.spk               # the stable name
sha256sum dupfinder-*.spk
```

Then on GitHub: **Releases → Draft a new release**, tag `v<version>` against
`main` — the tag has to match the version in the built `INFO`, and the
workflow below refuses the release if the two disagree. Attach **both** files.

The second, unversioned copy is the point. GitHub serves the newest release's
asset from a fixed address, but only if the filename stays the same between
releases:

```
https://github.com/MARVion123/dupfinder/releases/latest/download/dupfinder.spk
```

With `gh` installed the whole thing is one command:

```sh
gh release create v1.0.0-0011 \
    install/spk/dist/dupfinder-*.spk \
    install/spk/dist/dupfinder.spk \
    --title "1.0.0 build 0011" --generate-notes
```

Simpler, and the one worth using: push the tag and let
`.github/workflows/release.yml` build it. The tests gate that path, so a
package that cannot be unpacked never reaches anyone.

```sh
git tag -a v1.0.0-0011 -m "..." && git push origin v1.0.0-0011
```

#### A word on the payload

Builds 0004 through 0009 shipped a corrupt `package.tgz` and could not be
installed at all. The build helper that strips Windows line endings from the
shell scripts was also being applied to the compressed payload, which quietly
destroyed the gzip stream. DSM's only response was `failed to acquire postinst
worker`, which points nowhere near the cause, and the fault came and went
between builds because it depends on whether the compressed bytes happen to
contain the pair `0D 0A`.

`build_spk.py` now decompresses and checksums its own output before reporting
success, and `tests/test_spk.py` feeds it four kinds of damaged package to
confirm it says no. If you ever hand-edit a `.spk`, run that test.

### Alternative: systemd service

Copy the project to the NAS (File Station, `scp`, or a git clone), then over SSH:

```sh
sudo sh install/install-dsm.sh
```

The script checks for Python 3.8+, copies the package to
`/volume1/apps/dupfinder`, installs the optional extras if `pip` is available,
writes `/etc/systemd/system/dupfinder.service`, and starts it.

Open `http://<nas-ip>:8777`.

```sh
journalctl -u dupfinder -f        # logs
sudo sh install/install-dsm.sh uninstall
```

### Keeping the NAS up to date from git

This updates the **service**, not the package. The two do not update each
other: the package runs from `/var/packages/dupfinder/target`, the service from
its own checkout, and a `deploy.sh` that reports success can leave a package
installation completely untouched. For the package, use `install-spk.sh
--latest` above.

`install/deploy.sh` pulls this repository on the NAS and rolls the new version
into the running service. One-time setup over SSH as root:

```sh
mkdir -p /volume1/apps/src
git clone https://github.com/MARVion123/dupfinder.git /volume1/apps/src/dupfinder
chmod +x /volume1/apps/src/dupfinder/install/deploy.sh
/volume1/apps/src/dupfinder/install/deploy.sh --force
```

From then on:

```sh
/volume1/apps/src/dupfinder/install/deploy.sh          # deploy if the remote moved
/volume1/apps/src/dupfinder/install/deploy.sh --check  # show what would change
/volume1/apps/src/dupfinder/install/deploy.sh --force  # redeploy the current commit
```

The script does nothing when the remote has not moved, so it is safe to run on
a schedule. Before it stops the service it runs `compileall` over the new
checkout, and if the new version does not answer within 15 seconds it puts the
previous copy back and restarts. It reads the interpreter and the port out of
the existing unit file, so switching to a virtualenv or another port needs no
change here.

To have it check nightly:

```sh
cp /volume1/apps/src/dupfinder/install/dupfinder-deploy.{service,timer} \
   /etc/systemd/system/
systemctl daemon-reload
systemctl enable dupfinder-deploy.timer
systemctl start  dupfinder-deploy.timer
systemctl list-timers dupfinder-deploy --no-pager
```

`git` has to be on the NAS — Package Center → Git Server, or Entware. The
script says so plainly if it is missing.

### Alternative: Container Manager

```sh
docker compose -f install/docker-compose.yml up -d
```

Mount every volume you want to scan **at the same path inside the container**,
otherwise the paths in the UI will not match the paths on the NAS.

### Alternative: DSM Task Scheduler

If you would rather not touch systemd, create a *Triggered Task → Boot-up*
running as `root`:

```sh
cd /volume1/apps/dupfinder && /bin/env python3 -m dupfinder serve >> /var/log/dupfinder.log 2>&1
```

### Without installing anything

```sh
python3 -m dupfinder serve --port 8777
python3 -m dupfinder scan /volume1/photo      # headless
python3 -m dupfinder report --top 25
```

---

## Configure

Settings live in `<data-dir>/config.json` and are editable from the ⚙ dialog,
which also names the running version and build at the top.
The defaults that matter:

| Key | Default | Notes |
|---|---|---|
| `roots_allowlist` | volumes + homes | **The security boundary.** Nothing outside these paths is reachable. |
| `auth_token` | *empty* | Set it if the port is reachable beyond your LAN. |
| `verify_bytes` | `true` | Byte-for-byte proof of every match. |
| `near_duplicates` | `true` | The fuzzy pass. Turn off for a pure exact-duplicate scan. |
| `near_threshold` | `70` | Similarity cutoff for reporting a near pair. |
| `fuzzy_max_bytes` | `2097152` | Bytes read from the middle of each file for the fuzzy hash; `0` reads every file in full. CTPH is pure Python at a few MiB/s, so this single number decides whether a scan over films takes minutes or hours. Measured on ten films present twice in different containers: every pair is still found at 1 MiB, because a remux shares its payload from just past the header onward. Halve it to halve the time. Exact duplicates go through the full MD5 plus a byte-for-byte comparison and are unaffected. |
| `fuzzy_skip_exts` | *empty* | Extensions that skip the fuzzy pass entirely. Worth filling in with your video extensions if you have thousands of films and do not care about finding the same one in two containers. |
| `quick_rescan` | `false` | Reuse the file list of any folder whose mtime has not moved since the last completed scan of that root. **Only for libraries where files are added and removed but never edited in place** — a folder's mtime does not change when the contents of a file inside it change, so an edited file would keep its old hash. Toggled per scan in the scan dialog, or set as the default in Settings. |
| `folder_name_extras` | `["!", "TODO"]` | Additions ignored when looking for folders with nearly the same name. Takes effect without a new scan. |
| `delete_mode` | `quarantine` | `quarantine` \| `recycle` \| `permanent`. |
| `protect_last_copy` | `true` | Refuse any selection that would empty a group. |
| `dry_run` | `false` | Rehearsal mode. Every check runs and the log fills up, but no file is touched. Toggled from the action bar with *Simulate only*, and it sticks. |
| `ai_model` | `claude-opus-5` | |
| `ai_effort` | `high` | `low` … `max`. |
| `anthropic_api_key` | *empty* | Falls back to `ANTHROPIC_API_KEY`. Never sent to the browser, and `config.json` is written mode 0600 because this and `auth_token` sit in it in clear text. |

### Security

The service has no user accounts — it is a single-admin tool. Before exposing
it beyond your LAN:

1. Set `auth_token` (or `--token`); every API call then needs it. Without one,
   commands are accepted only with `Content-Type: application/json`, which keeps
   a web page you happen to visit from sending them through your browser. Anyone
   on the network can still send them directly.
2. Put it behind the DSM reverse proxy with HTTPS.
3. Keep `roots_allowlist` as narrow as the job needs.

Path handling is defensive: every path from the browser or the model is
`realpath`-resolved and checked against the allowlist before any filesystem
call, which defeats `..`, symlink escapes and encoded traversal.

### Permissions

The service must read the shares you scan and write to delete. Running as
`root` is simplest and is what the unit file does. To run as a normal user
instead, set `User=`/`Group=` in `install/dupfinder.service` and give that
account access to the shares — the scan will silently skip anything it cannot
read.

### AI suggestions

```sh
python3 -m pip install anthropic          # the official SDK, and pydantic with it
chmod -R a+rX /path/to/the/venv           # if pip ran as root; see below
export ANTHROPIC_API_KEY=sk-ant-...       # or paste it into Settings
```

That `chmod` is not boilerplate. The service runs as its own package user,
and pip run as root leaves the package mode 700 root:root. Python then sees
the directory, cannot read `__init__.py` inside it, and imports it as a
*namespace package*: the import succeeds, `__file__` is None, and not one
name is there. The first request dies with `module 'anthropic' has no
attribute 'Anthropic'` about an installation that is complete and correct.
Availability says which of the two it is — a real `__file__` means the wrong
module and calls for pip, `None` means unreadable and calls for chmod — so
that nobody reinstalls over a package that was never broken.

Declared as an extra rather than a dependency: `pip install .[ai]`, or
`.[full]` for this and Pillow together. It stays optional on purpose. The SDK
pulls in `pydantic-core` and `jiter`, both compiled per platform, and the
package ships as `arch="noarch"` precisely because nothing in it has to match
a CPU. Putting the SDK inside the payload would mean one build per
architecture to gain a feature most scans never use.

**Install it into the interpreter the package actually runs**, not whichever
`python3` your shell finds. A NAS usually has several, and installing into the
wrong one looks identical to installing into the right one until nothing
changes. The package prefers the interpreter that can import the most optional
packages and prints which one it chose at startup:

```sh
grep 'python  :' /var/packages/dupfinder/var/dupfinder.log | tail -1
```

Settings also names it: with the SDK missing, the reason line gives the exact
path and the exact command to run.

Groups are sent in batches with `claude-opus-5`, adaptive thinking, and a typed
JSON schema, so the response is validated before it reaches the database. If a
batch fails for any reason the local rule engine fills that batch in, so the
suggestion column is never empty. Only **metadata** leaves the NAS — paths,
sizes, timestamps, similarity scores. File contents are never sent.

### Perceptual image matching

```sh
python3 -m pip install Pillow
```

Without it, images are still compared by fuzzy content hash; with it, resized
and re-encoded copies of the same photo are matched too. Pillow also supplies
the previews and the EXIF line described below.

With Pillow present, images skip the CTPH hash entirely and use only the
perceptual one. Measured on the same picture saved at two JPEG qualities: CTPH
scores **0%** where the perceptual hash scores **100%**, and CTPH costs 24×
more. Paying for both was paying for nothing.

### Previews and file details

Expanding a group shows a thumbnail of every image in it, next to the
dimensions, the EXIF capture date and the camera that took it — the things you
actually need to tell two similar photos apart. Previews are generated on
demand by `/api/thumb`, honour the EXIF orientation flag, and go through the
same path allowlist as everything else. A file whose preview cannot be
rendered simply shows no thumbnail.

Reading EXIF means opening the file, so it happens once per group when you
expand it, never while listing results.

### Rehearsing a deletion

Tick **Simulate only** in the action bar. The button turns into *Simulate
deletion*, and pressing it runs the whole thing — allowlist check, last-copy
protection, destination arithmetic — and stops just short of the filesystem
call. The action log fills with entries marked `simulated`, which carry no
Restore button because nothing ever moved.

It is the same code path as a real deletion, not a separate one, so what it
reports is what a real run would do. The setting is stored in `config.json`, so
it survives a reload: leave it on until you trust the suggestions.

---

## Testing the UI

A headless-browser smoke test drives the real interface end to end — folder
picker, scan, filters, sorting, expanding a group, selecting, quarantine
delete, restore from the log, settings, dark mode and a 420px viewport. It
builds its own throwaway tree of duplicates and starts its own server, so it
touches nothing outside a temp directory.

```sh
cd tests/ui
npm install
npx playwright install chromium
npm test                 # 83 checks; screenshots land in tests/ui/screenshots/
```

It fails the run on any uncaught JS exception, `console.error`, or HTTP 4xx/5xx
the page triggers, not just on a failed assertion. GitHub runs it on every push
and pull request; when it fails, the screenshots are attached to the run.

The DSM package has its own test, which needs nothing but Python:

```sh
python3 tests/test_spk.py             # builds the .spk and takes it apart again
python3 tests/test_fuzzy_index.py     # the index finds what exhaustive comparison finds
python3 tests/test_perceptual_compare.py # images and video: all compared, same answers
python3 tests/test_compare_resume.py  # a paused comparison carries on, with the same result
python3 tests/test_folder_names.py    # "Urlaub" and "!Urlaub", and what they share
python3 tests/test_folder_sort.py     # the folder pairs sort by what they show, before the cut
python3 tests/test_found_at.py        # when a match was found, and every column sorts
python3 tests/test_helper.py          # helper machines: same answers, no dependency
python3 tests/test_video_signature.py # frame hashing, no ffmpeg needed
python3 tools/check_docs.py           # do the docs still describe this repository?
```

All of these run on every push. `check_docs.py` exists because the product page lives
in this repository and rots quietly while the code moves — it has happened
twice already, once describing a package that could not be installed and once
naming a build number in every install command. It catches the mechanical
drift: a frozen build number, a path the docs tell you to run that no longer
exists, a section present in one language but not the other, a missing image.

It cannot tell whether the prose is still true. For that, CI raises a warning
when a push touches `install/`, `dupfinder/`, the licence or the README without
touching `docs/` — a question, not a failure, since most commits do not change
anything the site claims.

## Performance notes

- The scanner is deliberately single-threaded. On a NAS the disk is the
  bottleneck, and the unit file runs it at `Nice=10` with idle I/O priority so
  Samba and DSM services stay responsive.
- Pass 3 kills the overwhelming majority of candidates after 128 KiB, so full
  hashing usually touches a small fraction of the library.
- The fuzzy pass is the expensive one, and nearly all of it is hashing. Byte
  signatures are compared through an index, perceptual hashes in full but at a
  few nanoseconds per pair. Turn it off for a fast exact-only run.
- Re-running a scan on a mostly-unchanged tree is dominated by the walk, not by
  hashing, thanks to the hash cache.

---

## Layout

```
dupfinder/
  config.py     settings + defaults
  db.py         SQLite schema, per-thread connections, hash cache
  safety.py     path allowlist - every filesystem call goes through here
  hashing.py    quick hash, MD5, byte compare, CTPH fuzzy hash, image dHash
  nearest.py    all pairs of perceptual hashes within a given distance
  foldernames.py  folders whose names differ only by an addition
  scanner.py    the six-pass engine, cancellation, grouping
  ai.py         Claude suggestions + local heuristic fallback
  actions.py    quarantine / recycle / delete / restore, all logged
  server.py     JSON API + static file serving
  static/       the UI (no build step)
LICENSE         PolyForm Noncommercial 1.0.0
install/        systemd unit, DSM installer, Dockerfile, compose file
  deploy.sh     git pull -> verify -> swap -> health check -> roll back
  spk/          Synology package sources + build_spk.py
    ui/         DSM main-menu shortcut + firewall port description
    install-spk.sh  install over SSH, and clean up after a failed one
tests/ui/       headless-browser smoke test (Playwright)
tests/test_spk.py  DSM package integrity checks
```

---

## Housekeeping

Nothing prunes itself. A scan writes **one row per file**, so re-scanning the
same tree writes the whole index again — and on a real library the paths *are*
the data. Measured on a tree with realistic path lengths, scanned four times:
`files` is 64% of the database, `verify_cache` 15%, `hash_cache` 10%.

```sh
python3 -m dupfinder usage                    # what is in there, and which scan put it there
python3 -m dupfinder prune --keep 3 --vacuum  # drop older scans, hand the space back
```

`prune` keeps the most recent scans and drops the rest with their groups and
suggestions. It also drops cache entries whose file no longer exists — never the
whole cache, which is what makes a repeat scan cheap and stays valid across
scans.

`--vacuum` is what actually shrinks the file: deleting rows only marks pages
reusable inside it. It rewrites the database, so it wants roughly the current
size free on the volume and must not run during a scan. Measured: four scans of
the same tree, 17.6 MB → **10.2 MB** with `--keep 1 --vacuum`.

### Starting over

*Settings → Database* shows what the database is holding and offers **Empty the
database**: every scan, its results, and the action log, followed by a vacuum.
There is a checkbox to keep the hash cache, which is the difference between the
next scan being fast and the recorded paths being gone — usually the point of
emptying it.

It deletes no files. Anything already moved into a `.dupfinder-trash` folder
stays on disk, but the Restore buttons work *from* the action log, so once that
is gone those files have to be moved back by hand. Restore what you want first.
Settings live in `config.json` and survive.

The button refuses while a scan or a suggestion run is in progress, rather than
pulling the tables out from under it.

---

## If it saved you an afternoon

One person wrote this and gave it away. There is nothing to buy, no account,
no telemetry — but there is a tip jar:
**[buymeacoffee.com/marvion](https://buymeacoffee.com/marvion)**.

---

## License

**PolyForm Noncommercial 1.0.0** — see [LICENSE](LICENSE).

Free for any noncommercial purpose: personal use, hobby projects, study,
research, and use inside charities, schools, public research bodies and
government. You may modify it and pass your changes on, as long as the licence
travels with them.

What it does **not** allow is commercial use or selling it, in any form,
without written permission from the copyright holder. Ask if you want that.

Note that this makes the project source-available rather than open source: a
restriction on the field of use is incompatible with the Open Source
Definition, so GitHub will not recognise it as an OSS licence.

No warranty, as before: the first scan belongs on a folder whose loss would not
hurt.
