# Duplio architecture

Duplio is layered so that each layer only knows the one below it. Comparison,
planning and backup code never touch `os`, `smbclient` or `adb` directly. They
talk to a `Backend`, which is why a phone, a NAS and a local SSD can all take part
in one scan.

```
            ┌───────────────┐   ┌────────────────┐
            │  cli (click)  │   │ tui (textual) │ gui (tk)   presentation: no business logic
            └──────┬────────┘   └───────┬───────┴────┬───┘
                   └─────────┬──────────┴────────────┘
      ┌──────────────┬───────┴──────┬──────────────────┐
      │   compare    │     plan     │      backup      │  engines: pure logic + progress events
      │ engine       │ rules        │ repository       │
      │ scheduler    │ planner      │ retention        │
      │ similar      │ executor     │ mirror / ingest  │
      │ session      │ journal/undo │ merge / sync     │
      │ diff         │              │ snapshots        │
      └──────┬───────┴──────┬───────┴────────┬─────────┘
             │       scan (filters, roots, inventory)  │
             │     hashing (algorithms, core, cache)   │  shared services
             │     transfer.copy_verified              │
      ┌──────┴─────────────────────────────────────────┴───┐
      │ vfs: Backend ── LocalBackend (+ mount profiles)    │  storage
      │              ── SMBBackend (smbprotocol)           │
      │              ── SftpBackend (ssh -s sftp)          │
      │              ── DavBackend (http.client)           │
      │              ── FtpBackend (ftplib)                │
      │              ── ADBBackend (adb shell / exec-out)  │
      └────────────────────────────────────────────────────┘
      preview: embedded thumbnails, decoders, cache        pictures for the UI, never for decisions
```

## Storage: `duplio.vfs`

`Backend` (in `vfs/base.py`) is the whole storage contract:

- **identity**: `id`, `uri(path)`, `display(path)`, `device_key(path)`;
- **capabilities**: `capabilities(path) -> Capabilities`;
- **reading**: `walk`, `stat`, `open_read`, `read_range`, `remote_hash`, `listdir`, `free_space`;
- **writing**: `open_write` (atomic, no clobber), `rename` (no clobber), `remove`, `makedirs`, `set_mtime`, `hardlink`, `reflink`, `trash`;
- **path algebra**: `join`, `parent`, `basename`, `normalize`, `is_within`, `same_file`.

Backend-native paths are opaque strings: POSIX for local, ADB, SFTP, WebDAV and FTP, UNC for SMB.
Paths relative to a scan root are always POSIX, so results compare across
backends.

`Capabilities` describes *behaviour*:

- the media kind;
- whether inodes can be trusted;
- timestamp resolution;
- sampling (random / sequential / none);
- the parallel-read budget;
- which hashes the far side can compute;
- whether rename is atomic;
- hard-link, reflink and trash support;
- `virtual` (a cloud or virtual drive whose files may download when read) and the derived `read_cost` (0 internal disk, 1 USB or
  spinning disk, 2 network, phone or cloud). The picture cache and the similar-image fingerprinting use `read_cost`, not the
  backend type, to decide what is worth saving.

Engines decide everything from these properties, never from the backend type.
A new backend is therefore usually just a class plus a `Capabilities` profile.

`vfs/mounts.py` turns mounted storage into such profiles. It reads
`/proc/self/mountinfo`, the output of `mount` on macOS/BSD, or `GetDriveTypeW` on
Windows. A GVFS MTP path, a jmtpfs mount, a `cifs` share, a FAT card or a spinning
disk each get the right profile automatically.

### Network protocols: `vfs/remote.py`

SFTP, WebDAV and FTP share `ListingBackend`: a backend that can list one folder (`_list`) gets the walker, `listdir`, the
POSIX path algebra, the depth limit and the check that refuses names a server must not send (`..`, a path separator). It
also provides `RangedReader`, a seekable file built from "open a stream at this offset", which is how a thumbnail or a
sample of a big file costs one small request on every protocol, and `climb_removing` for emptying folders upward.

- `vfs/sftp_protocol.py` is a small SFTP version 3 client over any pair of byte streams. Requests carry numbers and answers
  repeat them, so reads keep a window of requests in flight. `vfs/sftp.py` runs it over the system `ssh` program
  (`ssh -s host sftp`), which brings the user's keys, agent, `~/.ssh/config`, jump hosts and `known_hosts` for free, and
  keeps the whole backend free of compiled dependencies.
- `vfs/webdav.py` uses `http.client` with a small pool of connections, `PROPFIND` for listings (parsed as it arrives),
  ranged `GET`, and `PUT` + `MOVE` for atomic writes; Basic and Digest authentication.
- `vfs/ftp.py` uses `ftplib` with a bounded pool of logged-in connections, `MLSD` where there is one and `LIST` + `MDTM`
  otherwise, `REST` for ranged reads, and an explicit binary-mode step after every listing.

All three use one source of size and time for both listing and `stat`, because the executor compares a scan's facts with a
fresh look.

### Adding a backend

1. Subclass `Backend` (or `ListingBackend` for a protocol that lists one folder at a time) and implement `id`, `capabilities`, `uri`, `walk` (or `_list`), `stat` and `open_read`. Writing methods are optional; the defaults raise `UnsupportedOperation`.
2. Teach `vfs/location.py` the location syntax (`location_kind` and `BackendRegistry.open`).
3. If the far side can hash, implement `remote_hash` and list the algorithms in `Capabilities.remote_hash_algorithms`. The engine negotiates one algorithm per group.
4. Test it against a real server where one can run in the test process (`tests/remotekit.py` starts WsgiDAV, pyftpdlib and paramiko's SFTP server) and add it to the `remote` fixture of `tests/test_remote_contract.py`, which runs the same walk, read, write, delete, rename, probe and backup-repository checks on every protocol. Otherwise add a fake to `tests/fakes.py`, as `test_remote_backends.py` does for ADB and SMB.

### Cross-cutting services for network storage

- `vfs/guards.py`: checks run before anything is written to a destination: a really mounted file system (not the empty mount point), a sentinel marker file, a hung server (the probe runs in a daemon thread with a timeout), and free space with a reserve.
- `vfs/retry.py` and `transfer.copy_verified`: transient errors (stale handle, dropped session, timeout) are retried with backoff and `Backend.recover()` (SMB drops its connection cache); each retry restarts the file, so partial copies are never kept.
- `backup/lockfile.py`: the lock used by repositories and snapshot folders, held as a lease: exclusive create with an owner token, a heartbeat that rewrites it every minute, staleness judged by the share's own clock, `Lease.check()` while working and `Lease.verify()` right before an irreversible step (a lost lease raises `LockLostError`), and a stale lock is renamed away and checked rather than deleted.
- `util/faults.py`: crash and error injection points. Durable steps call `crashpoint(name)`; a test can kill the process or raise `EIO` at the n-th one. Free when unused.
- `util/throttle.py`: one token bucket shared by all workers (copies, read-back verification, repository uploads).
- `util/names.py`: Windows/SMB/exFAT name rules (illegal characters, trailing dots, reserved names, 255-unit limit) as `rel_issues` / `fix_rel`; `Capabilities.windows_names` says when they apply.
- `util/timecmp.py`: modification-time equality within the coarser drive's resolution, plus the single exact one-hour DST offset.
- `vfs/probe.py`: measures a drive's real behaviour instead of trusting its file-system name.

## Pictures: `duplio.preview`

The review screens and `duplio preview` show pictures without paying for them twice.

- `exif.py` finds the cheapest picture inside a file by reading ranges: the thumbnail in a JPEG's EXIF block (the first
  ~64 KiB), or the thumbnail and larger previews of a TIFF-based RAW file (DNG, CR2, NEF, ARW…). It works through a
  byte-budgeted reader, so a hostile file cannot make it read without limit.
- `jpeg.py` and `png.py` decode and encode thumbnails in pure Python (baseline JPEG matches Pillow within rounding), so the
  picture pane needs nothing installed. `render.py` turns a picture into half-block characters, applying EXIF orientation.
- `memory.py` holds the pictures of remote drives in memory (`MemoryTier`: byte-limited, thread-safe, least recently used first
  out, the folder on screen last) and knows which of them are not on disk yet. `store.py` keeps them on disk: a persistent store
  in the cache folder, or a session store in a temporary folder, indexed in SQLite by a hash of drive, path, size and
  modification time, with no file names, trimmed least-recently-used to `limit`: the chosen size (4 GiB by default) or a quarter
  of the free space, whichever is less.
- `service.py` is the cheapest-first ladder: cache, then a ranged read of the photo's own thumbnail, then a bounded whole read
  only when the file is small or the caller asked, otherwise `Unavailable` with a reason. One `_Reader` per picture opens the
  file once and times the drive; `_Speeds` turns those times into a verdict, so a cloud drive that presents itself as a local
  disk is found out. `PreviewService.is_remote` (not `Capabilities.internal`, or measured to be slow) decides everything about
  keeping: pictures of the computer's own disk go into neither tier (mode `always` overrides that). A fetched picture goes into
  memory at once and a saver thread writes it to the store about a second later, in batches, so a killed program loses next to
  nothing; with `keep = session` the store only takes what memory has no room for (`Spilled`). `BufferView` shows the two as one
  buffer to the background fetch and the status line. Reads of one drive go through a `_Lane`: a few at a time, what is on screen
  first, read-ahead never in the last free place, and a read-ahead that somebody starts looking at moves up.
- `gui/prefetch.py` (`FolderPrefetcher`) fetches a remote folder with one cursor: the next picture is the first missing one at or
  after the place the viewer is at, else the first missing one from the beginning. `move_to` moves the cursor and lets go of long
  reads for places left behind; failures are retried in rounds after the rest, and a drive that stops answering is waited for.
  `gui/thumbs.py` (`Thumbnailer`) serves the screen: rows on screen from the top (`VirtualList.urgency`), then just ahead; rows just
  behind wait until they are seen, unless they cost nothing. It retries transient failures, never evicts an image that Tk says
  is in use, and splits the memory budget: a quarter (at most 512 MiB) for the decoded Tk images, the rest for the memory tier
  (`PreviewService.set_memory_limit`). The window's key chords Ctrl+Shift+M and Ctrl+Shift+D (`DuplioWindow.clear_memory_buffer`,
  `clear_disk_buffer`) empty each tier, asking first.
- `pick_source` chooses the cheapest member of a group of identical files, and `PreviewService.prefetch` fetches the next groups of
  the review screen in the background (two workers).
- `vfs/mounts.py` decides whether a drive is slow or virtual (Windows placeholder attributes, macOS dataless files, volume
  labels such as Tresorit/OneDrive, FUSE file systems that are not known to be local, WebDAV redirector paths), and `duplio drives` explains each verdict.

`vfs/listing.py` is a short-lived memory of folder listings for the folder browser (`tui/picker.py`); scans never use it.

## Launchers and bundled libraries

`Duplio.bat`, `Duplio.command` and `duplio.sh` find a Python 3.11 or newer, put `src/` and `vendor/` on its path and run
`python -m duplio`. `vendor/` holds the pure-Python libraries (click, rich, textual and their dependencies) as unpacked
wheels with their licences; `tools/refresh_vendor.py` rebuilds it and refuses anything compiled. A bare `duplio` at a
terminal opens the guided screen.

## File names: `duplio.util.text`

File names are untrusted bytes, not text. Every persistence path goes through
`json_dumps` (ASCII-escaped, so lone surrogates round-trip) or `fs_bytes`
(SQLite keys). Every display path goes through `printable` (the CLI's
`SafeConsole` applies it to all output; the TUI uses `ptext`). Comparisons that
use names use `name_key` (NFC, optionally case-folded) and always try the exact
spelling first.

## Discovery: `duplio.scan`

- `ScanFilter` implements the backend `WalkFilter` protocol (exclude / include, size limits, hidden files) and decides *protection*.
- `make_roots` validates locations, resolves symlinked roots, and refuses overlaps: nested paths, symlinks, bind mounts, and one phone reached through ADB and MTP at once.
- `scan` walks all roots concurrently into an `Inventory` of `FileEntry` records.

## Comparison: `duplio.compare`

`Engine` (in `compare/engine.py`) runs these stages: size buckets → alias collapse
→ sample → full digest → byte verification. After each stage, `_split` partitions
the buckets and `_settle` applies the mode predicate (`_keep` / `_drop`). Unique
mode is implemented entirely through `_drop`: a bucket that loses its last
reference member hands its source files to `unique`, or to `unverified` if a
reference member failed to read.

`scheduler.run_jobs` runs I/O jobs with **per-device** concurrency. The device key
comes from the backend, for example `local:/mount/point` or `adb:SERIAL`.

`session.py` serialises results, so review and apply can happen later or in
another process.

`diff.py` classifies every file of two locations (same / moved / changed / only / unreadable) by running the
engine in `all` mode over the pair, after a free pass that recognises hard links between the two sides. The
non-content bases decide by path, size and time first and only hand the leftovers to the engine, to find
moves. `merge` and `sync` are built on it.

## Planning and applying: `duplio.plan`

- `rules.py`: ordered keep rules, used as a lexicographic sort.
- `planner.py`: turns groups into `PlanItem`s. It applies the hard constraints first (reference, protected, read-only, capability), then the rules or the user's own choices, then runs an independent invariant check.
- `model.py`: `Plan` / `PlanItem` / `FileRef`, versioned JSON.
- `executor.py`: the last-moment verification and action protocol (see `docs/SAFETY.md`), with a write-ahead `journal.py`.
- `undo.py`: reverses journals and lists and purges quarantines.
- `reconcile.py`: settles operations that a crash left without an outcome, from the files their journal intent names (finished, not started, or rolled back by a rename); `record_failure` journals an error as done when the change had in fact taken effect.

## Backups: `duplio.backup`

- `repository.py`: a content-addressed chunk store on any backend, with a snapshot/tree split for cheap listing (every file list embeds a copy of its summary), a leased lock, check, repair, diff and restore.
- `repo_gc.py`: pruning. References are read from every file list; unused data goes to `trash/` and is deleted by a later run; data younger than a safety margin is never touched.
- `chunker.py`: fixed blocks, or keyed FastCDC-style content-defined chunks (numpy, optional), chosen per repository.
- `retention.py`: restic-style keep policies with extra safety rules.
- `mirror.py`: a plan/run split, so the mass-change brake and previews work.
- `ingest.py` and `media.py`: phone import with a local SQLite ledger.
- `merge.py`: plan from a `DiffResult` (conflict policy, name rewriting, layout, copy-once for identical sources), then run with the shared `execute_action` (verify, archive, no-clobber). `--move` builds a normal quarantine `Plan` with the destination as a reference root and runs the existing `Executor` under the same journal, so one `undo` reverses everything.
- `sync.py` and `syncstate.py`: a per-pair SQLite history of the last identical state; the decision table, safety brakes, and the journaled steps (copy, replace, quarantine, conflict rename).
- `snapshots.py`: hard-link snapshot folders with sidecar records, built in a hidden folder and renamed into place.
- `crypto.py`: AES-256-GCM sealing with the object identity as associated data, HMAC object ids, scrypt-wrapped master key; `repository.py` seals objects, file lists and summaries through it.
- `manifest.py`, `versions.py`, `export.py`: checksum manifests, `.duplio-versions` housekeeping, snapshot export to archives.

Journal operations understood by `undo`: `quarantine`, `trash`, `delete`, `hardlink`, `reflink`, `merge-copy`,
`merge-replace`, `sync-rename`. Undoing a sync also deletes the pair's history.

## Automation

`notify.py` delivers webhook, command and e-mail notifications and never raises; `watch.py` is a polling loop over a
folder fingerprint with a settle period; `cli/hooks.py` runs a profile's `pre`/`post`/`on_failure` commands and applies
its notification policy around `duplio run`.

## Presentation

The CLI (`cli/`), the TUI (`tui/`) and the window (`gui/`) only gather input, call engines and render
results. Engines report progress through the `ProgressSink` protocol
(`events.py`):

- the CLI uses `RichProgress`;
- the TUI uses `PolledProgress`: worker threads update counters, and the UI polls them ten times a second, so a fast scan never floods the event loop;
- the window uses `GuiProgress` (`gui/jobs.py`): each action runs as a `Job` on a worker thread, a progress dialog polls its
  counters, and the result or the error comes back to the window's thread;
- tests use `RecordingProgress`.

### The window (`gui/`)

Tk is not thread-safe, so the rule is: **worker threads never call Tk.** `jobs.py` runs engines on threads; the thumbnailer
(`thumbs.py`) decodes pictures on workers into plain PPM bytes and the window's own timer turns them into images; a worker that
must ask a question (a password) goes through `Context.call_in_ui`.

- `model.py` is everything that needs no screen: `Tile` (one file as shown), `PairRow` (A on the left, B on the right, what lies
  between), `GroupRow` (every copy of one duplicate, with keep/remove/locked marks), `backup_verdict`, `sync_rows`,
  `ingest_rows`. It is what the tests exercise on any Python.
- `compare/diff.py: swap_sides` turns a comparison into the view from the other folder without reading anything again, so
  "copy B → A" uses the same planner as "copy A → B".
- `widgets.py: VirtualList` is a canvas that draws only the rows in view, so a folder of 100,000 files scrolls; `paint.py`
  draws the cards; `pages/pairpage.py` is the template for every two-folder screen (Compare, Is it backed up?, Keep in sync,
  Import), which only say how the answer is worded and what the buttons do.
- `listing.py` reads one folder (one trip to a remote drive, sizes and times included) for the folder browser; `prefetch.py`
  fills the picture buffer with a whole folder in the background, with its failsafes; `thumbs.py` turns buffered pictures into
  Tk images within a byte budget (`memory.py` knows how much memory there is and how much is free); `preview/store.py` is the
  buffer itself (running totals, batched use times, pinned pictures, a damaged index started again).
- `style.py` sets one monospace family for every font (the first of `MONO_FAMILIES` that is installed) and the ttk look from the
  palette. `widgets.py: Btn` is the flat button with a rule above and below; `FlowFrame` lays a toolbar out by measuring, so it
  wraps onto more lines in a narrow window instead of cutting a button off; `autowrap` wraps a label at the width it is given
  and always leaves room for its border, because wrapping at the full width makes the label ask for more than it has and the
  window keeps growing. `tests/test_gui_flows.py: test_no_button_label_or_box_is_ever_cut_off` walks every screen at three window
  widths and fails if any label or button needs more room than it was given.
- `preview/` makes a picture of a file as cheaply as it can: the cache, the file's own small preview, then the whole file (when
  allowed) turned into a thumbnail by Pillow, else by `decoders.py` (BMP, GIF, PNM, TGA; PNG in every layout and baseline or
  progressive JPEG via `png.py` and `jpeg.py`, all sampling rather than decoding big pictures in full), else by `ffmpeg.py`
  (any other format, and a frame of a movie; `video.py` reads an MP4/MOV cover with a few ranged reads). Pure-Python decoding
  goes through one lock so it never competes with itself for the window's thread. The store (`store.py`) keeps pictures between
  runs, forgets those unused for `keep_days`, and `pinned_bytes()` tells the background fetch whether the open folder alone has
  filled it. The background fetch (`gui/prefetch.py`) orders a folder as "from the viewer onward, then back round", and its reads
  never take a drive's last free slot (`PreviewService._slot(background=True)`), so what is on screen is not queued behind it.
- `favorites.py` is the list of starred files (a reference and the size and time they had; written whole and swapped into place).
  `backup/album.py` makes an album from it with the same `execute_action` and journal as a merge, so its copies are verified and
  `undo` can take them away; it plans first (`plan_album`: names made safe and unique, unreachable favorites named and left out)
  and runs after the person has seen the list. `gui/pages/favorites.py` is the page; stars are drawn by `Painter._star` and
  clicked through the `star:` tag each page's click handler checks first.
- `scan/inventory.py: Root.recursive` lets a scan stay in a root's top folder (`_TopFolderOnly` wraps the walk filter, and
  `Inventory.unvisited` remembers the sub-folders it did not enter), which "Is it backed up?" uses so its answer can say exactly
  what it looked at. `foldertree.py` is the folder tree of the Browse page. Nodes open lazily: opening one reads its sub-folders on a worker thread
  (`_load`), results come back through a queue polled with `after`, and the tree never touches a drive on the window's thread.
  The page tells it where it is (`reveal` opens the path down to that folder from the best matching root and highlights it; a
  highlight the tree made itself is not mistaken for a click) and what it has already read (`learn`), so a folder is not read
  twice. Nodes are matched by `(drive id, normalised path)`, so the same folder shown under Home and under a drive is one key.
- `places.py` knows where a person can start from (folders, the top of every drive, phones) with no window code. Looking for
  phones can take seconds (the Android bridge starting, a stale phone mount stalling a listing), so `PlacesService` scans on a
  worker thread and `snapshot()` answers at once from the last scan. `dialogs.py` follows the same rule: no dialog searches or
  reads a drive on the window's thread, and every dialog's close button, Esc and Cancel all work (`_modal` takes the close
  action; an earlier version switched the close button off, which left a stuck dialog impossible to dismiss).
- `palette.py` holds the colours in two themes, chosen once at start (`DUPLIO_THEME`, or the choice saved by Settings); the
  pixel mark is `assets/logo_data.py` with its own transparency, blended onto whatever it is shown on.
- A Python without Tk is detected before anything is imported (`gui/__init__.py: tk_problem`), and `duplio` falls back to the text screen.

Cancellation is cooperative (`CancelToken`): workers check it between files and
inside read loops, and journaled work is always left consistent.
