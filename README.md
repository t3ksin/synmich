<div align="center">

<img src="docs/synmich-logo.png" alt="synmich" width="500">

### Migrate Synology Photos & Google Takeout to Immich — or a local backup — properly: albums, sharing and all.

![version](https://img.shields.io/badge/version-3.0.0-1D9E75)
![license](https://img.shields.io/badge/license-MIT-blue)
![python](https://img.shields.io/badge/python-3.9%2B-3776AB)
![platform](https://img.shields.io/badge/Web%20UI%20%2B%20Docker%20%2B%20CLI-1e2a36)
![stars](https://img.shields.io/github/stars/t3ksin/synmich?style=social)

<br>

<img src="docs/screenshots/gui-immich.png" alt="synmich — the graphical app" width="880">

</div>

---

## 🎯 Why synmich

Moving off Synology Photos usually means losing the parts that matter: your **albums**, **who they were shared with**, and the **per-user libraries**. Most tools dump a flat pile of files into one account and call it a day.

Instead, synmich migrates **each Synology user into their own Immich account**, recreates their albums, and preserves shared albums the way Synology had them — mirror the sharing, give everyone their own copy, or skip sharing entirely. Photos are deduplicated by **SHA1**, the run is **resumable**, and your **Synology NAS is never modified** (read-only). Best of all, it ships with a **real graphical app**, not just a CLI.

> Tested in production: **67,844 photos** migrated successfully, every asset validated via SHA1 checksum.

| | immich-go | PhotoMigrator | **synmich** |
| --- | :---: | :---: | :---: |
| Reads the Synology Photos API | ❌ | ✅ | ✅ |
| Multiple Synology users | ❌ | ✅ | ✅ |
| **Shared albums** between users | ❌ | ❌ | ✅ |
| Correct **owner** preserved per photo | ❌ | ❌ | ✅ |
| Synology permissions → Immich roles | ❌ | ❌ | ✅ |
| Synology **Shared Space** | ❌ | ❌ | ✅ |
| **2FA** with remembered device (enter the code once) | ❌ | ❌ | ✅ |
| Graphical interface | ❌ | ✅ web | ✅ web + standalone app |
| License | AGPL-3.0 | GPL-3.0 | MIT |

<sub>Based on each project's README at the time of writing — corrections welcome. Both [immich-go](https://github.com/simulot/immich-go) and [PhotoMigrator](https://github.com/jaimetur/PhotoMigrator) are excellent general-purpose photo movers; synmich is the specialist for multi-user Synology Photos with shared albums.</sub>

---

## 🖥️ The app (start here)

The graphical app is the easiest way to use synmich — dark theme, zero command line required. Run `synmich web` (or `synmich gui`, or double-click the standalone executable) on your computer (`http://127.0.0.1:8765`), or deploy it in **Docker** (`http://<nas>:8080`).

**Six operations, as tabs (top bar):**

| Tab | What it does |
| --- | --- |
| **Synology to Immich** | Migrate your Synology Photos (albums + Shared Space + timeline) into Immich — each user into their own account, **keeping the original owners, shared albums and permissions**, with **Sync new only**, **Scheduled sync**, and **Retry failed only** |
| **Google Takeout** | Stream multiple Google Takeout `.zip` archives (or folders) straight into Immich — cross-ZIP JSON sidecars, dates, GPS, descriptions, favorites, archive status, Live Photos, albums, optional sharing, and **Dry-run preview** |
| **Local Folder / Apple** | Import local directories (Apple Photos exports, external drives, SD cards) with automatic Live Photo pairing, subfolder-to-album creation, and sharing |
| **Synology to local** | Download your Synology albums and timelines to a local folder with SQLite resume and **saved backup presets** (no Immich needed) |
| **Immich & Audit** | Run a per-album Synology ↔ Immich audit (matched / incomplete / missing / empty) with 1-click Repair, and browse or rename Immich albums per user |
| **Failures & Duplicates** | Inspect unresolved errors grouped by error code, browse SHA1 duplicates, export CSV reports, and retry only failed items |

> **No Python?** Download the ready-to-run standalone executable for **macOS**, **Windows**, or **Linux** from [GitHub Releases](https://github.com/t3ksin/synmich/releases), or launch the **Docker Web UI**:
>
> ```bash
> SYNMICH_PASSWORD="choose-a-strong-password" docker compose -f docker/docker-compose.yml up -d
> ```
>
> When listening on a non-localhost address (such as `0.0.0.0` in Docker), authentication is **always enforced** (set `SYNMICH_PASSWORD`, otherwise a random token is printed once in `docker logs synmich`). Optional env vars: `SYNMICH_SYNC_INTERVAL_HOURS` (e.g. `24`) and `SYNMICH_ALLOWED_ROOTS` (Docker default `/data:/takeout:/config`). The legacy Tkinter UI remains available via `pip install -e ".[gui]"` + `synmich gui --legacy-tk`.

**Left panel — Settings (always there):**
- **Servers.** Your Synology and Immich addresses (an IP with a port is fine, e.g. `192.168.0.2:5000`).
- **Users / accounts.** Managed per tab — *Synology to Immich* needs a Synology login **plus** an Immich API key per user; *Synology to local* needs only the Synology login. A **Check NAS users** button lists the real users on your NAS (system accounts hidden).
- **Stats / Doctor** at the bottom, and a scoped **Reset…** (progress / 2FA devices / configuration / everything — *never your photos*).

**Running a migration:**
1. Fill in the **Synology** and **Immich** addresses (left panel), then **Add user** (it tests the connection on the spot; 2FA codes are remembered).
2. Pick your options: **All albums** or **Specific albums**, the **shared-albums** mode (`mirror-syno` = keep Synology's sharing, `separate` = a copy per user, `skip`), and whether to include each user's **full timeline**.
3. In *Specific albums*, the list is split into **one sub-tab per user**, with **Check all / Uncheck all**, a live count, and a *shared with …* badge on shared albums.
4. Hit **START MIGRATION** and watch the live counters (uploaded / duplicate / failed), the progress bar and the log. **Pause** or **Stop** any time — it's fully resumable.

> Tip: the window opens at a comfortable size and adapts to smaller screens. Everything is read-only on the Synology side.

---

## ⚡ Quick start

**Prerequisites** — Linux, macOS or Windows · **Python 3.9+** · a reachable
Synology Photos instance · an Immich server with one API key per user.

```bash
git clone https://github.com/t3ksin/synmich.git
cd synmich
python3 -m venv .venv && source .venv/bin/activate   # Windows: py -m venv .venv && .venv\Scripts\activate
python -m pip install --upgrade pip
pip install -e ".[web]"
synmich web                                          # 👉 launch the Web UI (http://127.0.0.1:8765)
```

**Prefer the terminal?** Run `synmich init` instead — an interactive setup wizard that then starts the migration.

> Re-activate the venv (`source .venv/bin/activate`) in each new terminal. If
> `synmich` isn't found, run **`python -m synmich web`**.

<details>
<summary><b>Troubleshooting</b> — macOS, Windows & common errors</summary>

- **`pip` not found / "externally managed" (macOS):** use a venv (`python3 -m venv .venv`) or Python from [python.org](https://www.python.org/downloads/macos/); inside an activated venv `pip` always works.
- **"neither 'setup.py' nor 'setup.cfg' found":** your pip is too old for editable installs — `python -m pip install --upgrade pip`, then reinstall.
- **`synmich: command not found`:** activate the venv, or use `python -m synmich web` (or `.venv/bin/synmich web`).
- **2FA code never requested:** use the 6-digit code from your authenticator or Secure SignIn; push-only approval and hardware security-key challenges are not supported.
- **Docker asks for a password:** binding `0.0.0.0` always requires authentication. Set `SYNMICH_PASSWORD` in `docker-compose.yml` (or read the generated token from `docker logs synmich`).
- **Legacy Tkinter UI (`--legacy-tk`):** install `pip install -e ".[gui]"` (and `python3-tk` on Linux / Tk 8.6 on macOS).

</details>

---

## ✨ Features

- 🖥️ **Graphical app** — `synmich gui` opens a dark, beginner-friendly window: add your users, pick your options, hit **Start**, and watch live progress. No command line required.
- 👥 **Multi-user migration** — every Synology user is migrated into *their own* Immich account, in a single run.
- 🤝 **Shared albums, your way** — keep Synology's exact sharing (`mirror-syno`), give each user their own copy (`separate`), or skip sharing (`skip`). Owners and members are preserved either way.
- 🗂️ **Albums + timeline** — bring over the full library, just the albums, or hand-pick specific albums per user.
- 💾 **Local backup** — download a user's Synology albums straight to a folder (Synology → local), no Immich needed.
- 📱 **Live Photos** — the HEIC still and the motion MOV are migrated as a real Immich Live Photo, not a broken `.HEIC`.
- 🔐 **2-factor authentication (2FA)** — if an account uses Synology's 2-step verification, synmich asks for the code **once**, then stores a **trusted device token** (exactly like your browser does) so future runs never prompt again. Tokens stay only on your machine and can be wiped from **Reset → 2FA devices**.
- ♻️ **Resumable & deduplicated** — a checkpoint records every item, and photos already in Immich are matched by **SHA1** and skipped. Stop and re-run any time, no duplicates.
- 🩺 **Doctor** — one command checks your servers, accounts, free disk space and config, with a clear ✓ / ✗ for each.
- 🔒 **Safe by design** — the Synology NAS is only ever **read**, never modified.

### Resuming a local export

Choose the same destination and start again. The export records completed items
in `.synmich-backup.sqlite3` inside that destination. Keep this file with your
backup. Changing the album selection, **Owner only / All photos**, or timeline
option preserves progress for files already saved in the same location. The
**Already saved** counter shows files reused without downloading them again.
Missing files, changed sizes/modification times, and incomplete Live Photos are
retried. New destinations get an independent backup.

Photos from other contributors are saved inside the album's
`_contributors/<Synology user ID>/` folder to keep overlapping IDs and filenames
separate. Downloads use the selected account's album permissions, including for
contributors without a configured local-backup account. Immich migration still
requires each contributor's configured destination account.

Exports created before this fix have no completion records and are downloaded
once to establish trusted progress. File existence or size alone cannot prove
that an older shared-album export contains the correct photo (see
[#19](https://github.com/t3ksin/synmich/issues/19)). Previously migrated Immich
assets and migration checkpoints are not automatically repaired: first verify
the affected albums against Synology and use a fresh local export to compare.

---

## ⚙️ Configuration

The wizard writes the config for you (and chains straight into a first migration):

```bash
synmich init
```

Or edit `~/.config/synmich/config.yaml` by hand:

```yaml
synology:
  url: http://192.168.0.2:5000     # IP or host, with port
  verify_ssl: false

immich:
  url: http://192.168.0.2:2283     # IP or host, with port

users:
  - name: jeffrey
    syno_username: jeffrey
    syno_password: "********"
    immich_api_key: "paste-jeffreys-immich-api-key"
  - name: roberta
    syno_username: roberta
    syno_password: "********"
    immich_api_key: "paste-robertas-immich-api-key"

migration:
  include_albums: true
  include_timeline: true
  shared_albums_mode: link         # link (mirror-syno) | duplicate (separate) | ignore (skip)
  external_library_mode: false     # see "External library mode" below
```

> Config and checkpoint files stay on your machine and are git-ignored — no credentials ever leave your computer.

### External library mode

If your photos are **already in Immich through an [external library](https://immich.app/docs/features/libraries/)** (Immich reads them in place from a mounted Synology share rather than storing its own copy), set `external_library_mode: true`.

Without it, synmich uploads each photo, which lands a **second copy** in Immich's upload library: Immich's built-in deduplication compares content checksums, but it gives external-library assets a *dummy* checksum (`sha1('path:' + originalPath)`, [immich-app/immich#7804](https://github.com/immich-app/immich/discussions/7804)) instead of hashing the file — so the duplicate is invisible to that check and slips through.

With the mode on, synmich builds an index of the assets already in Immich and, for each Synology photo, **matches it to the existing asset by filename + capture date** (`exifInfo.dateTimeOriginal`), then just adds that asset to the album — no download, no re-upload. Only the album/metadata is migrated; your media stays external. Photos it cannot confidently match are **not uploaded**: they are reported as failures and their albums remain incomplete so a later run retries them. Check that Immich's external-library scan has finished, the user's API key can see the files, and capture dates agree. This also prevents search/index errors from silently creating duplicates.

To deliberately upload unmatched files, set `migration.external_library_fallback_upload: true` (default: `false`). This can create duplicates when an existing external asset was not found. Earlier versions always uploaded unmatched files; the new default also applies to existing configurations. Existing uploaded duplicates are not automatically deleted.

---

## Live Photo troubleshooting

Synology Live Photos are migrated as an image plus its motion video. synmich
checks the downloaded content rather than assuming thumbnail ids identify
these parts. Missing motion or failed linkage is reported as a retryable error;
the image is not marked complete on its own. Re-running retries failed items,
including failures in albums previously marked complete by older versions.

If a previous migration stored video bytes as an image in Immich, checksum
deduplication may return that incorrectly typed asset. The log reports
`duplicate_type_mismatch` with its Immich asset id for review; synmich does not
delete or rewrite existing media. Images already marked successful by an older
version's still-only fallback are not automatically reprocessed. Back up your
Immich data before reviewing or repairing those older assets.

---

## ⌨️ CLI (for power users)

Prefer the terminal, or scripting / cron? Everything is available on the command line too — including a **full interactive setup wizard** (`synmich init`) that walks you through servers, users and options, plus a **live dashboard** during the migration.

<div align="center">
<img src="docs/screenshots/cli-immich.png" alt="synmich CLI live dashboard" width="860">
</div>

```bash
synmich --help
```

| Command | What it does |
| --- | --- |
| `synmich web` / `synmich gui` | Launch the Web UI (default `127.0.0.1:8765`, Docker `0.0.0.0:8080`) |
| `synmich init` | Setup wizard, then run the first migration |
| `synmich migrate` | Run the Synology → Immich migration (resumable, live dashboard) |
| `synmich migrate --retry-failed` | Retry only unresolved failed items recorded in SQLite |
| `synmich migrate --select` | Pick albums in a per-user picker (one tab per user) |
| `synmich sync` | Incremental Synology → Immich sync (only new photos & albums) |
| `synmich takeout <paths...>` | Stream Google Takeout `.zip` archives or folders into Immich |
| `synmich folder <paths...>` | Import local folders / Apple Photos exports into Immich |
| `synmich verify --audit` | Compare every Synology album against Immich per user |
| `synmich doctor` | Full diagnostic: servers, accounts, disk, config |
| `synmich stats` | Immich + SQLite checkpoint statistics (`--json` supported) |
| `synmich checkpoints list\|show\|delete\|migrate` | Inspect, delete, or migrate checkpoints |
| `synmich users` / `synmich albums` | List configured users and detected Synology albums |
| `synmich logs` / `synmich reset` / `synmich config` | View logs, reset checkpoint, or validate configuration |

```bash
synmich migrate                       # migrate everything (albums + timeline)
synmich migrate --retry-failed        # retry only failed items from SQLite
synmich sync --no-tui -y              # incremental sync (ideal for cron)
synmich takeout ./Takeout --dry-run   # preview Google Takeout without uploading
synmich folder ./AppleExport -u alice # import local folder / Apple Photos export
synmich verify --audit                # per-album Synology ↔ Immich diff
```

> Choosing albums works in both the GUI and the CLI (`--select`). Without it, the CLI migrates everything, optionally filtered by `filters.include_albums_regex` in the config.

---

## Slow migrations and time estimates

The migration runs through the computer running synmich: **NAS → that computer
→ Immich**. A VPN, Wi-Fi, remote relay/reverse proxy, slow temporary disk, or a
busy NAS/Immich server can each limit the speed. A reported ETA alone does not
identify the cause. The current-album ETA now resets for each album instead of
including time spent in previous albums; total elapsed time still covers the run.

- Use local server addresses and wired networking when available. Prefer HTTPS
  with a valid certificate; changing to an IP must not bypass certificate checks.
- Start with `synmich migrate --workers 2`, compare a representative album at
  `--workers 4`, and keep the faster setting. More workers can overload a NAS
  already creating thumbnails, transcoding video or running machine learning.
- The final `Transfer totals` log separates Synology download time from Immich
  upload/checksum time and reports downloaded MiB. These are cumulative worker
  times, including retries; parallel times overlap and are not wall-clock time
  or a measurement of pure network throughput.
- Connections are reused between transfers, with an exclusive HTTP session per
  active request, and downloads use larger streaming chunks. This reduces
  repeated connection setup and small writes without buffering entire videos.

If you want to keep media on the Synology, finish Immich's external-library scan
first, confirm the assets appear in the correct Immich account, then enable
`migration.external_library_mode: true` in synmich. This links albums without
transferring matched media. Immich scans subfolders recursively: a scan that
immediately finds nothing warrants checking the package/service user's read
permissions and the import path, rather than starting a full upload. A native
Synology package uses its filesystem paths; Docker uses the paths mounted inside
the container. See [Immich's external-library documentation](https://docs.immich.app/features/libraries/).

---

## 🧭 Architecture

```mermaid
flowchart LR
    subgraph Source
        S[Synology Photos<br/>read-only]
    end
    subgraph synmich
        L[List albums<br/>+ sharing]
        D[Download<br/>+ SHA1]
        U[Upload<br/>+ dedup]
        CP[(Checkpoint)]
    end
    subgraph Destination
        I[Immich<br/>per-user accounts]
        F[Local folder]
    end

    S --> L --> D --> U --> I
    D -.->|backup mode| F
    U <--> CP
    L <--> CP
```

For each user, synmich logs into Synology, enumerates albums and their sharing, downloads originals to a temp area, checksums them, and uploads only what Immich doesn't already have — recording every step in a checkpoint so an interrupted run picks up exactly where it stopped.

---

## 📊 Real-world results

Built to move a real, messy, decade-old library, synmich is validated against it:

- **67,844 photos** migrated successfully
- Every asset **validated via SHA1** before being counted as done
- **0 photos modified or deleted** on the Synology side
- Shared albums preserved with their original owner and members

---

## 🗺️ Roadmap

- [x] Google Takeout import (bring legacy Google Photos in alongside Synology) — **v3.0.0**
- [x] Scheduled / incremental sync (`synmich sync` + Web UI / Docker scheduler) — **v3.0.0**
- [x] One-click packaged builds of the GUI (no Python needed — macOS / Windows / Linux) — **v3.0.0**
- [x] Selective per-album backup presets — **v3.0.0**
- [x] Local folder / Apple Photos export import + Synology ↔ Immich Audit — **v3.0.0**

Shipped in 3.0: the **Web UI (Docker & local)**, **Google Takeout**, **Local Folder / Apple Photos**, **SQLite checkpoint + Retry failed only**, **Scheduled/incremental sync**, **Audit**, **Backup presets**, and **standalone executables**.

---

## 🤝 Contributing

```bash
git clone https://github.com/t3ksin/synmich.git
cd synmich
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[web,dev]"

synmich doctor      # sanity-check your setup
synmich web         # run the Web UI from source
```

The codebase splits cleanly into `core/` (Synology + Immich clients, SQLite state, migrator, backup, audit), `sources/` (Google Takeout & local folder importers), `web/` (FastAPI backend + zero-build frontend), `ui/` (CLI theming, wizard, album picker), `commands/` (CLI subcommands) and `gui/` (legacy CustomTkinter app). PRs and issues welcome.

---

## 📄 License

[MIT](LICENSE) © synmich contributors
