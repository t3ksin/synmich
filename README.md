<div align="center">

<img src="docs/synmich-logo.png" alt="synmich" width="500">

### Migrate Synology Photos, Google Takeout & Local Folders to Immich — or back up locally — properly: albums, sharing, Live Photos and all.

![version](https://img.shields.io/badge/version-3.0.0-1D9E75)
![license](https://img.shields.io/badge/license-MIT-blue)
![python](https://img.shields.io/badge/python-3.9%2B-3776AB)
![platforms](https://img.shields.io/badge/macOS%20Notarized%20%C2%B7%20Windows%20%C2%B7%20Linux%20%C2%B7%20Docker-1e2a36)
![stars](https://img.shields.io/github/stars/t3ksin/synmich?style=social)

<br>

<img src="docs/screenshots/webui-synology.png" alt="Synmich v3.0.0 Web UI — Synology to Immich" width="900">

</div>

---

## 🎯 Why synmich

Moving off Synology Photos or Google Photos usually means losing what matters most: your **albums**, **who they were shared with**, **Live Photos**, **descriptions/GPS/dates**, and **per-user libraries**. Most tools dump a flat pile of files into one account and call it a day.

**synmich** migrates **each user into their own Immich account**, recreates albums with exact owners and sharing permissions, streams multi-ZIP **Google Takeout** archives straight into Immich, imports **local folders / Apple Photos exports**, and runs **incremental scheduled syncs** — all backed by an ACID **SQLite** state store with **1-click Retry Failed Only**. Your NAS is **never modified** (strictly read-only).

> Tested in production: **67,844 Synology Photos** migrated cleanly + real multi-part **Google Takeout** exports (887 media, 71 Live Photos, 100 % JSON matched, 0 failures, instant SQLite resume).

| | immich-go | PhotoMigrator | **synmich v3.0** |
| --- | :---: | :---: | :---: |
| Reads the Synology Photos API | ❌ | ✅ | ✅ |
| Multiple Synology users → own Immich accounts | ❌ | ✅ | ✅ |
| **Shared albums** & owner/permission mirroring | ❌ | ❌ | ✅ |
| Synology **Shared Space** (Team library) + descriptions/favorites | ❌ | ❌ | ✅ |
| **2FA** with remembered trusted device token | ❌ | ❌ | ✅ |
| **Google Takeout** multi-ZIP streaming + cross-ZIP JSONs | ✅ | ✅ | ✅ |
| **Local Folder / Apple Photos** importer with Live Photos | ✅ | ✅ | ✅ |
| **Incremental & Scheduled Sync** + Synology ↔ Immich Audit | ❌ | ❌ | ✅ |
| **SQLite state** + targeted **Retry failed only** + CSV reports | ❌ | ❌ | ✅ |
| Interface | CLI | Web | **Web UI + Docker + Standalone Apps + CLI** |
| License | AGPL-3.0 | GPL-3.0 | **MIT** |

<sub>Based on each project's public documentation at the time of writing — corrections welcome. [immich-go](https://github.com/simulot/immich-go) and [PhotoMigrator](https://github.com/jaimetur/PhotoMigrator) are great general-purpose tools; synmich is built to preserve multi-user Synology Photos sharing, Google Takeout metadata, and resumable day-to-day sync cleanly.</sub>

---

## ⚡ Quick start (3 ways to run)

### Option 1 — Standalone App (no Python required)

Download the ready-to-run build for your OS from **[GitHub Releases](https://github.com/t3ksin/synmich/releases)**:

- **macOS (Apple Silicon):** `Synmich-macos-arm64.zip` — **Developer ID signed & Apple notarized** (double-click `Synmich.app`, opens the Web UI automatically with zero Gatekeeper warning).
- **Windows (x64):** `synmich-windows-x64.zip` — unzip and double-click `synmich.exe`.
- **Linux (x64):** `synmich-linux-x64.tar.gz` — extract and run `./synmich/synmich`.

Double-clicking starts the local Web UI on `http://127.0.0.1:8765` and opens your browser. Passing CLI arguments (`synmich --help`, `synmich sync`, `synmich takeout`, …) runs the full CLI from the same binary.

### Option 2 — Docker Web UI (recommended for NAS / homeserver)

Run synmich right next to your NAS or Immich server on port `8080`:

```bash
git clone https://github.com/t3ksin/synmich.git
cd synmich
SYNMICH_PASSWORD="choose-a-strong-password" docker compose -f docker/docker-compose.yml up -d
```

Then open **`http://<your-server>:8080`**.

- **Security built-in:** binding `0.0.0.0` **always enforces authentication** (set `SYNMICH_PASSWORD`; if left empty, a random token is printed once in `docker logs synmich`), runs as non-root user `synmich` (`1000:1000`), and confines the server-side folder browser via `SYNMICH_ALLOWED_ROOTS` (`/data:/takeout:/config`).
- **Persistent volumes:** `/config` (config, SQLite checkpoints, 2FA device tokens, rotating logs), `/data` (local backups), `/takeout:ro` (Google Takeout ZIPs or extracted folders, read-only).
- **Auto-sync in Docker:** set `SYNMICH_SYNC_INTERVAL_HOURS: "24"` in `docker/docker-compose.yml` (or enable it from the Web UI) to automatically sync newly added Synology photos every day.

### Option 3 — From source (Python 3.9+)

```bash
git clone https://github.com/t3ksin/synmich.git
cd synmich
python3 -m venv .venv && source .venv/bin/activate   # Windows: py -m venv .venv && .venv\Scripts\activate
python -m pip install --upgrade pip
pip install -e ".[web]"
synmich web                                          # launches the Web UI on http://127.0.0.1:8765
```

Prefer the terminal? Run `synmich init` for the interactive CLI setup wizard.

> If `synmich` isn't on your PATH, use `python -m synmich web`. The legacy CustomTkinter desktop UI remains available via `pip install -e ".[gui]"` + `synmich gui --legacy-tk`.

---

## 🖥️ Inside the Web UI (6 tabs)

One dark, zero-build interface shared across the standalone app, local Python install, and Docker — with live **SSE** progress, interactive **2FA OTP modal**, server-side **folder/ZIP browser**, **Pause/Resume/Stop**, and **Stats / Doctor / Reset**.

| Tab | What it does |
| --- | --- |
| **Synology to Immich** | Multi-user Synology Photos migration (albums + Shared Space + full timelines), shared album modes (`mirror-syno` / `separate` / `skip`), descriptions & favorites sync, **Sync new only**, **Scheduled sync**, and **Retry failed only** |
| **Google Takeout** | Multi-ZIP & multi-folder streaming into Immich with cross-ZIP JSON sidecar matching, dates/GPS/descriptions/favorites/archive restoration, Live Photo pairing, optional album sharing, and **Dry-run preview** |
| **Local Folder / Apple** | Import any local directory (Apple Photos export, external drive, SD card) with Live Photo pairing, subfolder-to-album creation (collision-safe), and optional sharing |
| **Synology to local** | Resumable local folder backup (`.synmich-backup.sqlite3`) with **saved per-album backup presets** — no Immich required |
| **Immich & Audit** | Per-user & per-album **Synology ↔ Immich Audit** (matched, incomplete, missing, empty duplicates, unresolved failures) with 1-click **Repair via Sync**, plus Immich album browser/renamer |
| **Failures & Duplicates** | Inspect unresolved errors grouped by error code (`http_502`, `api_error_117`, …), browse SHA1 duplicates, search/filter by source, and export CSV reports |

### Google Takeout → Immich (with Dry-Run Preview)

Drop split Takeout `.zip` archives (`takeout-*-001.zip` … `takeout-*-050.zip`) or extracted folders (`Takeout`, `Takeout-2`, `Takeout-3`, or `takeout-YYYYMMDDTHHMMSSZ-NNN/`) into a folder — **no manual unzipping or merging required**.

<div align="center">
<img src="docs/screenshots/webui-takeout.png" alt="Synmich v3.0.0 — Google Takeout Dry-Run Preview" width="900">
</div>

- **Cached ZIP streaming (`O(N)`):** scales smoothly to 50,000+ photos without re-parsing ZIP central directories or extracting everything to disk upfront.
- **Real-world Google Takeout quirks handled:** cross-ZIP sidecars, `.supplemental-metadata.json`, 46-character truncation, `(1)` numbered duplicates, CRC32 deduplication, macOS Unicode NFD accents, French `Google\xa0Photos` NBSP, localized album metadata (`metadata.json`, `métadonnées.json`, `metadaten.json`, …), multilingual year folders (`Photos from 2024`, `Photos de 2024`, `Fotos aus 2024`, JA/ZH/KO/RU/PL/TR…), `-edited` / `-modifié` modes (`Keep both` / `Edited only` / `Original only`), Trash filtering, Archive status, GPS, descriptions, favorites, Live Photos (`.MOV` & `.MP4`), and Immich v1/v2/v4 `PUT`/`PATCH` metadata updates.

### SQLite State, Targeted Retry & Diagnostics

Every migration writes atomically to a per-config WAL-mode SQLite database (`~/.config/synmich/checkpoints/<hash>.sqlite3`), automatically migrating any existing v2.x JSON checkpoint on first run (preserving a `.json.v2-backup`).

<div align="center">
<img src="docs/screenshots/webui-failures.png" alt="Synmich v3.0.0 — Failures & Duplicates Inspector" width="900">
</div>

- **Retry failed only:** if your NAS hiccups with `HTTP 502` on 12 out of 50,000 photos, click **RETRY FAILED ONLY** (or `synmich migrate --retry-failed`) to re-process *only* those 12 items — never resetting your progress.
- **Adaptive NAS throttling:** automatically paces workers with shared cooldown and gradual recovery when DSM returns `HTTP 429/502/503/504`, plus mid-stream retry and `Content-Length` integrity checks on downloads.

---

## ✨ Key features

- 👥 **True multi-user Synology → Immich** — each Synology user lands in their own Immich account, keeping original photo owners and shared album roles (`mirror-syno`, `separate`, or `skip`).
- 🔄 **Incremental & scheduled sync** — `synmich sync` or the Web UI / Docker scheduler scans albums & timelines and uploads only newly added photos.
- 🩺 **Synology ↔ Immich Audit** — compare every Synology album against Immich per user (`synmich verify --audit` or **Immich & Audit** tab) and repair missing/incomplete albums in one click.
- 📱 **Live Photos end-to-end** — HEIC/JPG still + MOV/MP4 motion video paired and linked as real Immich Live Photos (Synology, Google Takeout, and Local Folder / Apple Photos exports).
- 🔐 **2FA with trusted device tokens** — enter your 6-digit OTP once (in browser or CLI); the trusted token is saved in `0600` mode (inside `/config` in Docker) so scheduled syncs and keepalives run silently.
- 🛡️ **Hardened security** — `0600` permissions on config, 2FA tokens, SQLite state, and rotating logs; automatic redaction of Synology `_sid` and API keys from logs/errors; CSRF `Origin` checks and login rate-limiting on the Web UI; strict read-only access to your Synology NAS.
- 💾 **Resumable local backup & presets** — export selected albums and/or timelines to any local drive with `.synmich-backup.sqlite3` per-file verification and reusable presets.

---

## ⌨️ CLI Reference (for power users & cron)

Everything in the Web UI is also available from the terminal — including an interactive setup wizard (`synmich init`) and a full-screen Textual live dashboard (`synmich migrate`).

<div align="center">
<img src="docs/screenshots/cli-immich.png" alt="synmich CLI live dashboard" width="860">
</div>

| Command | What it does |
| --- | --- |
| `synmich web` / `synmich gui` | Launch the Web UI (default `127.0.0.1:8765`, Docker `0.0.0.0:8080`) |
| `synmich init` | Interactive setup wizard, then launch the first migration |
| `synmich migrate` | Run Synology → Immich migration (resumable, live dashboard) |
| `synmich migrate --retry-failed` | Retry only unresolved failed items recorded in SQLite |
| `synmich migrate --select` | Pick specific albums per user (one tab per user) |
| `synmich sync` | Incremental Synology → Immich sync (only new photos & albums) |
| `synmich takeout <paths...>` | Stream Google Takeout `.zip` archives or folders into Immich |
| `synmich folder <paths...>` | Import local folders / Apple Photos exports into Immich |
| `synmich verify --audit` | Per-album Synology ↔ Immich diff per user |
| `synmich doctor` | Full diagnostic: servers, accounts, 2FA tokens, disk, checkpoints |
| `synmich stats [--json]` | Immich server + SQLite checkpoint statistics |
| `synmich checkpoints list\|show\|delete\|migrate` | Inspect, delete, or migrate checkpoints |
| `synmich users` / `synmich albums` | Check configured accounts or list detected Synology albums |
| `synmich logs [-n N]` / `synmich reset` / `synmich config` | Tail logs, reset checkpoint, or validate config |

```bash
synmich migrate                                    # full Synology -> Immich migration
synmich migrate --retry-failed                     # retry only failed items from SQLite
synmich sync --no-tui -y                           # unattended incremental sync (cron-friendly)
synmich takeout ./Takeout --dry-run                # preview Google Takeout without uploading
synmich takeout ./takeout-*.zip -u alice --share-with bob
synmich folder ./AppleExport -u alice              # import Apple Photos export / local folder
synmich verify --audit                             # compare every Synology album vs Immich
```

---

## ⚙️ Configuration & Environment Variables

Run `synmich init` or configure via the Web UI sidebar. Settings are stored atomically (`0600`) in `~/.config/synmich/config.yaml` (Linux/macOS), `%APPDATA%\synmich\config.yaml` (Windows), or `/config/synmich/config.yaml` (Docker):

```yaml
synology:
  url: http://192.168.1.50:5000     # IP or hostname with port
  verify_ssl: false

immich:
  url: http://192.168.1.50:2283

users:
  - name: alice
    syno_username: alice            # optional for Takeout/Folder-only users
    syno_password: "********"
    immich_api_key: "paste-alices-immich-api-key"
  - name: bob
    syno_username: bob
    syno_password: "********"
    immich_api_key: "paste-bobs-immich-api-key"

migration:
  include_albums: true
  include_timeline: true
  include_shared_space: true
  sync_metadata: true               # sync Synology descriptions & favorites
  shared_albums_mode: link          # link (mirror-syno) | duplicate (separate) | ignore (skip)
  external_library_mode: false      # see "External library mode" below

schedule:
  enabled: false
  interval_hours: 24
```

| Environment Variable | Purpose |
| --- | --- |
| `SYNMICH_PASSWORD` | Web UI access password (strongly recommended for Docker / `--host 0.0.0.0`; auto-generated if unset) |
| `SYNMICH_SYNC_INTERVAL_HOURS` | Enable automatic periodic incremental sync (e.g. `24`) |
| `SYNMICH_ALLOWED_ROOTS` | Optional path-separator-delimited whitelist for the Web UI folder browser & import/backup paths (Docker default: `/data:/takeout:/config`) |
| `XDG_CONFIG_HOME` | Override config, SQLite checkpoints, 2FA device tokens, and log directory (Docker default: `/config`) |

<details>
<summary><b>External library mode, Live Photos, local backups & troubleshooting</b></summary>

### External library mode
If your photos are **already in Immich through an [external library](https://immich.app/docs/features/libraries/)**, set `external_library_mode: true` (or check the box in the Web UI). Immich stores a path-based dummy checksum for external assets ([immich-app/immich#7804](https://github.com/immich-app/immich/discussions/7804)), so normal uploads would create duplicates. In external-library mode, synmich matches each Synology photo by filename + capture date + folder path and links the existing Immich asset directly into the album without re-uploading. Unmatched photos are recorded as retryable failures unless `migration.external_library_fallback_upload: true` is explicitly enabled.

### Live Photo troubleshooting
Synology, Takeout, and Local Folder Live Photos are uploaded as a hidden motion video (`MOV`/`MP4`) linked via `livePhotoVideoId` to the still image (with `PUT` → `PATCH` compatibility across Immich v1/v2/v4). Synology bytes are verified by container header (`ftyp` brands) rather than trusting NAS filenames; incomplete Live Photos remain retryable failures rather than being marked complete as still-only.

### Resuming a local backup
Local backups store per-item completion records (path, size, mtime) in `.synmich-backup.sqlite3` inside the destination folder. Contributors' photos in shared albums are isolated under `_contributors/<Synology user ID>/` to prevent filename/ID collisions. Re-running against the same folder skips intact files and retries anything missing or modified.

### Performance tips
- Use wired LAN addresses directly instead of remote relays/VPNs.
- Start with `--workers 2` to `4`; if your NAS returns HTTP 502 while generating thumbnails or running Immich ML, synmich's adaptive throttle slows down automatically, or lower the workers slider.
- **2FA note:** use the 6-digit verification code from your authenticator app or Secure SignIn; push-only approval and hardware security-key challenges are not supported by DSM's login API.

</details>

---

## 🧭 Architecture

```mermaid
flowchart LR
    subgraph Sources
        S[Synology Photos<br/>read-only API]
        T[Google Takeout<br/>multi-ZIP / folders]
        L[Local Folder /<br/>Apple Photos]
    end
    subgraph synmich
        W[Web UI / Docker /<br/>Standalone App / CLI]
        E[Streaming Engine<br/>+ Adaptive Throttle]
        DB[(SQLite State<br/>WAL + Retry Failed)]
    end
    subgraph Destinations
        I[Immich<br/>per-user accounts +<br/>shared albums]
        B[Local Backup<br/>+ Presets]
    end

    S & T & L --> E
    W <--> E
    E <--> DB
    E --> I
    S -.->|backup mode| B
```

---

## 🗺️ Roadmap

- [x] **Google Takeout import** (multi-ZIP streaming, cross-ZIP JSONs, Live Photos, sharing) — **v3.0.0**
- [x] **Scheduled & incremental sync** (`synmich sync` + Web UI / Docker scheduler) — **v3.0.0**
- [x] **One-click packaged builds** (macOS Developer ID signed & notarized, Windows, Linux) — **v3.0.0**
- [x] **Selective per-album backup presets** — **v3.0.0**
- [x] **Local folder / Apple Photos import & Synology ↔ Immich Audit** — **v3.0.0**
- [x] **Unified SQLite checkpoint & Retry Failed Only** — **v3.0.0**

---

## 🤝 Contributing

```bash
git clone https://github.com/t3ksin/synmich.git
cd synmich
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[web,dev]"

pytest -q           # run full test suite (181+ tests)
synmich doctor      # sanity-check your setup
synmich web         # run the Web UI from source
```

The codebase splits cleanly into `core/` (Synology + Immich clients, SQLite state, migrator, backup, audit, adaptive throttle), `sources/` (Google Takeout & local folder importers), `web/` (FastAPI backend + zero-build frontend), `ui/` (CLI theming, wizard, album picker), `commands/` (CLI subcommands), `packaging/` (PyInstaller spec, macOS notarization & icons), and `gui/` (legacy CustomTkinter app). PRs and issues welcome!

---

## 📄 License

[MIT](LICENSE) © synmich contributors
