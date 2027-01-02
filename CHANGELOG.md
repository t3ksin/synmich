# Changelog

## [Unreleased]

## [3.0.0] - 2027-01-02

### Added

- **Web UI (Docker & local desktop).** New FastAPI + zero-build browser
  interface (`synmich web`, now also launched by `synmich gui`) faithfully
  preserving Synmich's dark technical layout while adding live SSE progress,
  an interactive 2FA OTP prompt, a server-side folder/ZIP browser for Docker,
  a workers slider, and automatic password protection (`SYNMICH_PASSWORD`,
  always enforced when exposed on a LAN / `0.0.0.0`, with CSRF protection,
  login rate-limiting, and optional `SYNMICH_ALLOWED_ROOTS` confinement).
  The legacy Tkinter UI remains accessible via `synmich gui --legacy-tk`.
- **Google Takeout → Immich (`synmich takeout` & Web UI tab).** Stream
  multiple split Google Takeout `.zip` archives or Safari-extracted folders
  (`Takeout`, `Takeout-2`, `Takeout-3`) straight into Immich without
  decompressing everything upfront. Handles cross-ZIP JSON sidecars,
  `.supplemental-metadata.json`, localized album metadata (`métadonnées.json`,
  `metadaten.json`, …), French `Google\xa0Photos` non-breaking spaces, macOS
  Unicode NFD accents, 46-character truncation, `(1)` numbered duplicates,
  CRC32 deduplication, multilingual `-edited` suffixes and year folders,
  Trash filtering, metadata restoration (`PUT`/`PATCH` Immich v1 & v2),
  Live Photo pairing, optional album sharing (`--share-with`), multi-folder
  selection in Web UI, and Dry-run preview.
- **Local Folder / Apple Photos Export (`synmich folder` & Web UI tab).**
  Import local directories (Apple Photos exports, external drives, SD cards)
  with optional subfolder-to-album creation, Live Photo pairing, sharing,
  SQLite resume, and Dry-run preview.
- **Incremental Sync mode (`synmich sync` & Web UI button).** Re-scan
  Synology albums and timelines while skipping already-migrated items in
  SQLite to upload only newly added photos and albums.
- **Synology ↔ Immich Audit (`synmich verify --audit` & Web UI tab).**
  Compare Synology albums against Immich per user (matched, incomplete,
  missing, empty, unresolved failures) with 1-click Repair via Sync.
- **NAS adaptive auto-throttling & Synology metadata sync.** Automatically
  paces workers on Synology `HTTP 429/502/503/504` bursts with shared
  cooldown and gradual recovery; syncs Synology descriptions and favorites
  to Immich.
- **Unified SQLite checkpoint & "Retry failed only".** Replaced full-file JSON
  checkpoint rewrites with a WAL-mode SQLite database per config hash
  (`~/.config/synmich/checkpoints/<hash>.sqlite3`) with automatic one-time
  migration from v2.x JSON checkpoints (`.json.v2-backup` preserved). Added
  `synmich migrate --retry-failed`, `synmich takeout --retry-failed`, a
  dedicated **Failures & Duplicates** view with error-code breakdown, and CSV
  export.
- **Standalone executables (no Python required).** Added `synmich/launcher.py`,
  `packaging/synmich.spec`, and `.github/workflows/release.yml` to build and
  publish ready-to-run macOS (`arm64`), Windows (`x64`), and Linux (`x64`)
  bundles plus Python wheels and `SHA256SUMS.txt` on every `v*` tag.
- **Docker Web UI by default.** Updated `docker/Dockerfile` and
  `docker/docker-compose.yml` to serve the Web UI on port `8080` with
  `/config`, `/data`, and `/takeout` mounts.

### Changed

- Removed the duplicate `stats2` CLI alias (use `synmich stats`).

## [2.4.3] - 2026-12-29

### Fixed

- **Timeline and Shared Space failures not retried (#23).** Previously,
  `run_timeline()` and `run_shared_space()` marked the timeline and Shared
  Space as done even when items failed during the run, so re-running
  `synmich migrate` without `--reset` skipped them entirely. They now stay
  incomplete when any item fails, matching album behavior, and previously
  completed timelines and Shared Space runs in existing checkpoints are
  reopened automatically when unresolved failures remain.
- **Stale failure records in checkpoints (#23).** Successful retries now clear
  resolved items from `failed_items`, and `synmich checkpoints show` filters
  out already-recovered failures.
- **Duplicates missing from `migration.log` (#23).** Assets reported as
  duplicates by Immich (already present via SHA1 checksum) are now logged to
  `migration.log` with filename, user, Synology ID and Immich asset ID.
- **Transient Synology HTTP 502/503/504 overload retries (#23).** Download
  retries on HTTP 429/502/503/504 now use exponential backoff with jitter
  (honoring `Retry-After` when present, capped at 60s) instead of a short
  linear delay across parallel workers.

## [2.4.2] - 2026-12-05

### Fixed

- **External-library mode: photos taken outside UTC not linked.** Synology
  Photos reports an item's `time` as the local wall-clock time at the capture
  location encoded as if it were UTC, while Immich's `dateTimeOriginal` is true
  UTC. When a filename was not unique (e.g. `IMG_1234.JPG` across several
  phones/years), the capture-date check was off by the timezone offset (2h in
  CEST, 9h in Japan) and failed with "No confident external match". The matcher
  now also compares against Immich's `localDateTime`, which uses the same
  convention as Synology.
- **External-library mode: same photo stored twice.** When a filename exists
  more than once in Immich (e.g. a delivered photo reportage copied into the
  photo library) and the capture date can't tell the copies apart, the item's
  Synology folder (`folder_id` → `SYNO.Foto.Browse.Folder`) is now matched
  against the end of Immich's `originalPath` to link the exact copy. Names
  that differ only in case are resolved by their exact spelling.

## [2.4.1] - 2026-11-17

### Fixed

- **Shared albums with multiple contributors (#19).** Keep the album context
  on original, fallback and Live Photo downloads, using the account that listed
  the album. Migration still uploads to each contributor's Immich account.
  This prevents IDs from being resolved in an unrelated personal library.
  Contributors' local files are stored separately to avoid ID/name collisions.
- **Folder export resume (#20).** Persist each completed photo (both files for
  Live Photos) in the destination. Restarting after stopping or changing the
  album/timeline options reuses recorded files whose size and modification time
  still match. Missing, changed and incomplete files are retried. Partial
  downloads are staged before publication, and the GUI counts reused files and
  distinguishes stopped runs from completed ones. Exports made before this fix
  have no completion records and must be downloaded once to establish them.
- Pin CI to Ubuntu 24.04 so the supported Python 3.9–3.14 matrix remains
  available after `ubuntu-latest` moved to Ubuntu 26.04.

## [2.4.0] - 2026-10-27

### Performance

- Reuse TCP/TLS connections for Immich API calls and Synology downloads via
  exclusively leased sessions; parallel workers never share a Session at the
  same time. Close migration connections on completion/error and refresh
  download cookies from the current authenticated session.
- Increase download chunks from 8 KiB to 1 MiB while keeping disk streaming.
- Log cumulative download and upload/checksum worker time and downloaded MiB
  to help investigate slow runs; no speed multiplier is promised.
- Reset ETA and transfer rate per album/timeline batch. Previously the entire
  run's elapsed time was divided by the current album's reset item count,
  which could produce wildly inflated time estimates late in a migration.

### Fixed

- **Missing 2FA prompt.** Accept standard DSM code-403/406 OTP challenges
  without requiring optional JWT/type metadata. Use the documented v6 flow
  when no challenge token is supplied, and remember devices returned as `did`.
  Show the actual login error and explain unsupported push-only challenges.
  Nested OTP dialogs appear above the account form and restore its modal grab;
  an OTP dialog exception no longer leaves its login worker waiting forever.

- **Live Photos and Synology error 117 (#13).** Prefer the logical-item ZIP
  even when thumbnail and item ids differ, validate image/video contents, and
  handle reversed unit roles. When a regular unit download returns error 117,
  retry via the item endpoint while streaming to disk. Link motion explicitly
  if the still already exists in Immich; check duplicate motion assets really
  are videos before linking. Missing/invalid motion stays a retryable failure
  instead of silently completing as a still. Previously completed albums with
  unresolved failures are reopened automatically. No existing media is deleted.

- **External-library duplicates (#12).** External-library mode now links only:
  unmatched/ambiguous photos and lookup failures are reported for retry instead
  of silently uploaded. Incomplete albums stay retryable. Set
  `migration.external_library_fallback_upload: true` to opt into the previous
  upload fallback; existing configurations use the new safe default.

## [2.3.2] - 2026-08-27

### Fixed

- **Uploads larger than ~2 GB no longer OOM (issue #10).** `requests`
  `files=` + `data=` built the whole multipart body in RAM before sending.
  Immich uploads now stream from disk via `requests-toolbelt`
  `MultipartEncoder`. `x-immich-checksum`, Live Photo fields, and retries
  are unchanged. The upload read timeout is no longer capped at 300s.

## [2.3.1] - 2026-08-25

### Fixed

- **Live Photos on Photos 1.9+.** When `thumbnail.unit_id` equals the item
  id, a `unit_id` download is only the HEIC. synmich now also downloads by
  `item_id`, which returns a zip of the HEIC plus the motion MOV, and links
  both in Immich. The older two-unit layout is unchanged.
- **Immich duplicate album names.** Current Immich accepts two albums with
  the same name (HTTP 201) instead of HTTP 400. `create_album` now looks up
  an existing album first (preferring the one with more assets) so a second
  empty album is not created.

## [2.3.0] - 2026-08-25

### Added

- **Live Photos.** iPhone Live Photos (`type == live`) are now downloaded as
  the still HEIC plus the motion MOV, then linked in Immich via
  `livePhotoVideoId`. Previously the motion clip was uploaded as a broken
  `.HEIC`. Local backup writes both files too. Duplicate-linked JPEGs that
  share storage with another item are left on the existing download path so
  they do not get mistaken for Live Photos.
- **Shared Space is actually migrated.** When `include_shared_space` is set,
  Shared Space items are downloaded and uploaded. The wizard flag was stored
  and previously ignored.
- **Date filters.** `filters.min_date` / `filters.max_date` (`YYYY-MM-DD`) are
  applied during migration.
- **pytest in CI.** Unit tests run on every push / pull request.

### Changed

- **Immich `deviceAssetId` is unique per Synology item.** The upload key is
  now `{user}_synoid{synology_item_id}` instead of filename + size, so two
  different photos with the same name and byte size no longer collide in
  Immich and land in the wrong album.
- **Checkpoint path is always the hashed per-config file.** CLI, GUI, doctor
  and `synmich checkpoints` all use `Checkpoint(config=…)`. A leftover
  `~/.config/synmich/checkpoint.json` is still migrated on first run.

### Fixed

- **Empty albums / 0 photos on Synology Photos 1.9 (issues #4, #7).** Synology
  Photos APIs always answer HTTP 200 and signal failure with `success: false`.
  Listing ignored that flag and requested `SYNO.Foto.Browse.Item` at version
  7, which most DSM 7.x / Photos 1.9 boxes cap at 6 — so list/count came back
  empty. synmich now queries `SYNO.API.Info` for the highest supported version
  and raises on API errors instead of treating them as an empty library.
- **Missing photos were not counted as failed (issue #6).** A download that
  returned `None` was written to the checkpoint with an empty error but never
  incremented the Failed counter or logged a line.
- **Duplicate-linked downloads failed with Synology error 117 (issue #6).**
  Items that share storage with another indexed photo must be downloaded with
  `additional.thumbnail.unit_id` / `cache_key`, not the item's own id.
- **Creating an album crashed on a duplicate Immich name (issue #4).** Immich
  rejects a second album of the same name with HTTP 400 (sometimes as a list
  body). synmich now reuses the existing album instead of raising
  `list indices must be integers or slices, not str`.
- **`synmich stats` crashed.** The CLI redefined `cmd_stats` and called the
  non-existent `Checkpoint.stats()`. It now uses the detailed Immich +
  checkpoint stats command (`--json` supported).
- **Keepalive re-login dropped cookies.** Re-login now replaces the
  `requests.Session` as well as the SID, so a session that expired mid-run
  can continue.
- **`load_config` ignored new default keys.** Older YAML files now pick up
  keys added in later versions instead of raising `KeyError`.
- **Capture timestamps in milliseconds.** Synology sometimes reports `time`
  in ms. That value is now converted before matching an external-library
  asset and before sending `fileCreatedAt` to Immich.

## [2.2.0] - 2026-06-15

### Added

- **External library mode** (`migration.external_library_mode`). For setups
  where the photos already live in Immich via an *external library*, synmich
  now matches each Synology photo to the existing Immich asset by filename +
  capture date and adds it straight to the album — no download, no re-upload —
  instead of creating a duplicate copy in the upload library. Unmatched photos
  still upload normally so nothing is dropped, and matched photos are counted
  under a new **Linked (external)** stat in the summaries and checkpoint.
  Resolves the duplication reported with external libraries (#1, #2): Immich
  can't dedup external assets because it stores a dummy path-based checksum for
  them ([immich-app/immich#7804](https://github.com/immich-app/immich/discussions/7804)),
  so a content-checksum skip could never catch them.

### Fixed

- **External library mode: photos already in Immich were still re-uploaded.**
  On large libraries the bulk asset index built from `POST /search/metadata`
  could silently drop assets at page boundaries (offset pagination over a
  non-unique sort key), so a photo that really lived in an external library got
  no match and was re-uploaded as a duplicate. When the bulk index misses a
  name, synmich now does a targeted exact-name lookup before deciding to upload
  (#1).
- **Link to the external asset, not a leftover upload copy.** When a filename
  resolves to both an external-library asset and an upload-library copy (e.g.
  left over from an earlier run), matching now prefers the external one via
  `libraryId` instead of picking arbitrarily by capture date (#1).
- **External-library tie-breaks now handle duplicate external paths better.**
  When the same filename and capture date exist in multiple external
  libraries, synmich now uses the Immich `originalPath` to prefer the asset
  under the current Synology user's home folder before falling back to the
  previous date-based choice (#1).
- **The GUI now writes `~/.config/synmich/migration.log`.** CLI runs already
  configured that file, but GUI-only runs did not install the file logger, so
  fallback tracebacks were missing when testing from the desktop app (#1).
- **`Linked (external)` was missing from the GUI/CLI run summaries.** The count
  is now shown in both, and each linked photo is logged as it happens, so
  external-library runs report what was linked instead of only what was
  uploaded.

## [2.1.0] - 2026-05-21

### Added

- **Synology to local: full-timeline backup.** A checkbox (on by default, same
  style as the migration tab) downloads each account's entire timeline - every
  photo, including those in no album - into `<destination>/<user>/timeline/`,
  after the albums.
- **App icon.** The window / taskbar icon is now the brand "S" gradient instead
  of the default Python icon.
- **Colour-coded top tabs.** The three main tabs each have their own colour
  (green = Synology to Immich, blue = Synology to local, amber = Immich Album
  Manager) so the modes read as distinct at a glance.
- **Reliable long migrations.** Each user's Synology session is now kept alive
  for the whole run — a background thread pings every 30 min and silently
  re-logs in (via the saved device token) if the session expires — so
  multi-hour migrations don't fail on a Synology session timeout.

### Changed

- **Account dialog is now per-mode.** *Synology to Immich* adds a **user to
  migrate** (Synology login + that same user's Immich API key); the **Immich
  Album Manager** adds an **Immich user** (Immich API key only - no Synology
  login); *Synology to local* adds a **Synology account**. Wording and fields
  are tailored to each, and the Immich API key is clearly described as belonging
  to that same user's Immich account.
- **Docs.** Simplified cross-platform install (Linux/macOS/Windows) with a
  collapsible troubleshooting section; the tagline now mentions local backup.

### Fixed

- **Account changes are saved immediately.** Adding, editing or removing a
  user/account now writes to the config right away, so a removed user no longer
  reappears after restarting the app (previously it needed a manual "Save
  settings"). Applies to every tab.

## [2.0.4] - 2026-05-20

### Fixed

- GUI: the 2FA code field now grabs focus on the **first** prompt, so the code
  can be typed immediately (previously it only worked on a second prompt).

## [2.0.3] - 2026-05-20

### Changed

- GUI: the top-left brand is now the blue->cyan gradient logo (same design as
  the README and CLI banner), with a large text fallback.

### Fixed

- Packaging: include the `synmich.gui` and `synmich.commands` packages and the
  GUI logo asset (a pip install previously shipped without the GUI). Declare a
  `gui` extra (`customtkinter`, `Pillow`) and fix the repository URLs.

## [2.0.2] - 2026-05-20

### Changed

- GUI now uses the **Inter** font for better readability (configurable via
  `FONT_FAMILY` in `widgets.py`, with a Tk-default fallback).

### Docs

- README logo is now a blue->cyan gradient image matching the CLI banner.

## [2.0.1] - 2026-05-20

### Changed

- GUI: the three main tabs are now spaced apart and use a distinct colour, so
  they clearly read as the app's primary navigation.

### Docs

- README: richer Features with a fuller 2FA explanation, PhotoMigrator added to
  the comparison, centered logo, and capitalization/wording polish.

## [2.0.0] - 2026-05-20

### Major release: graphical app + local backup

synmich 2.0 adds a full graphical application alongside the CLI, plus a
local-backup mode. The GUI is now the primary tool for choosing which albums
to migrate.

### Added

#### Graphical app (`synmich gui`)

A CustomTkinter desktop app, dark-themed and beginner-friendly:

- Three operations as top tabs — **Synology to Immich**, **Synology to local**,
  **Immich Album Manager** — each with a short description.
- One **sub-tab per user** for album lists, so albums are never mixed; shared
  albums show **who they are shared with** (in colour).
- **Check all / Uncheck all** and a live **selected count**.
- Live panel: counters, progress bar, ETA, throughput and a clean log
  (durations formatted like the CLI).
- **Settings** with separate account lists — Immich-migration users (with API
  key) vs local-backup accounts (Synology only) — a configured-users counter
  and a **Check NAS users** helper that hides system accounts.
- **Stats** (last run + saved cumulative), **Doctor** (servers, accounts, disk,
  config for both lists) and a scoped **Reset** (progress / 2FA device tokens /
  configuration / everything), reachable from Settings and Doctor.
- Opens maximized for readability; addresses accept a bare IP or host (with
  port).

#### Synology to local backup

Download a user's Synology Photos albums to a folder on the computer (no Immich
needed), with an "all photos" / "owner only" mode for shared albums.

### Changed

- The CLI no longer has an interactive album picker — choosing albums lives in
  the GUI. The CLI migrates everything (optionally filtered by
  `filters.include_albums_regex`) and still honours a GUI-made selection.
- The Immich Album Manager talks to Immich with each user's API key only (no
  Synology login) and shows which Immich account each key maps to.

### Fixed

- `user_id` was not populated after a 2FA login, which could mark an album done
  with 0 items uploaded.
- `synmich reset` could hang on a lock/save deadlock.

### Notes

- The Synology NAS is still only ever read, never written.
- Config and checkpoint files stay local and are git-ignored.

## [1.1.0] - 2026-05-20

### Major improvements: Multi-checkpoint + CLI relooked

This release fixes a critical design flaw where all configurations shared a single checkpoint file. It also adds a polished CLI with new commands.

### Added

#### Config-aware checkpoints (CRITICAL fix)

Each unique configuration (Synology URL + Immich URL + users) now has its own checkpoint:

```
~/.config/synmich/checkpoints/
├── d4a3b2.json   ← config for Jeffrey/Roberta
├── f8e7c1.json   ← config for testtest
└── index.json    ← metadata
```

This prevents the situation where running with a test config would pollute or overwrite the checkpoint of a production migration.

**Auto-migration**: any existing `~/.config/synmich/checkpoint.json` is automatically moved to the new format on the first run.

#### Config/checkpoint mismatch detection

Before starting a migration, synmich now checks if the checkpoint matches the current config. If a mismatch is detected (e.g. checkpoint has more users than config), the user is warned and given three options:
- Continue anyway
- Start fresh with an empty checkpoint
- Abort to check the config

#### Clean migration output

Resumed migrations no longer spam "already done" for thousands of items. Instead, a clean summary is shown:

```
ℹ Resume from checkpoint
  Already migrated   67,844 items
  Albums done        96 albums
  Users              Jeffrey, Roberta

ℹ Items already migrated will be skipped silently.
ℹ Only new or failed items will be processed.
```

#### New CLI commands

- `synmich doctor` — Full system diagnostic (Python, OS, disk, config, connections, queues)
- `synmich stats` — Detailed Immich + checkpoint statistics
- `synmich checkpoints list/show/delete/migrate` — Manage checkpoints
- `synmich albums list/delete-empty` — Manage Immich albums with filters

#### CLI relooked with Rich

- Colored tables for albums, users, stats, checkpoints
- Clear error panels instead of Python tracebacks
- Help organized by category
- Consistent color palette across all output

### Wizard improvements

- HTTP security warning: when an HTTP URL is provided, the wizard warns about unencrypted credentials and recommends HTTPS
- All v1.0.4 fixes (retry loops, recommendations) preserved

### Internal

- New module: `synmich/core/migrator_helpers.py`
- New module: `synmich/ui/cli_helpers.py`
- New package: `synmich/cli/` with `doctor.py`, `stats.py`, `checkpoints.py`, `albums.py`
- Checkpoint hash: sha256 of `(synology_url, immich_url, sorted_user_names)[:12]`

### Notes

- Backward compatible: legacy single `checkpoint.json` is auto-migrated, never deleted (kept as `.legacy-backup`).
- The `synmich reset` command now only resets the current config's checkpoint, not all of them.
- 2FA device tokens (v1.0.4) are not affected by this change.

## [1.0.4] - 2026-05-20

### Added — Synology 2FA support

Synmich now supports Synology accounts with 2-step verification enabled. Device tokens saved at `~/.config/synmich/device_tokens.json` (chmod 600).

### Added — Session keepalive

Pings Synology every 30 min during long migrations, re-logs in if session expired.

## [1.0.3] - 2026-05-19

### Fixed
- Critical: non-shared personal albums of non-admin users were silently skipped.

## [1.0.2] - 2026-05-19

### Fixed
- Shared album add_to_album retry with owner's API key.

## [1.0.1] - 2026-05-19

### Fixed
- Items in Shared Space silently skipped.
- Log dashboard stopped after 100 messages.

## [1.0.0] - 2026-05-19

Initial release.
