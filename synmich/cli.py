"""synmich CLI — main entry point."""

import argparse
from collections import deque
import os
import sys
from pathlib import Path
from typing import List, Optional

from rich.panel import Panel
from rich.table import Table

from synmich import __version__
from synmich.config import (
    get_config_file,
    get_checkpoint_file,
    get_log_file,
    load_config,
    save_config,
    validate_config,
)
from synmich.core.checkpoint import Checkpoint
from synmich.core.immich import ImmichClient
from synmich.core.migrator import (
    Migrator,
    MigrationControl,
    MigrationStats,
    UserSession,
)
from synmich.core.synology import SynologyClient
from synmich.ui.theme import (
    console,
    print_banner,
    print_section,
    success,
    info,
    warn,
    error,
    muted,
    COLOR_PRIMARY,
    COLOR_ACCENT,
    COLOR_MUTED,
)
from synmich.ui.wizard import run_wizard
from synmich.commands.doctor import cmd_doctor
from synmich.commands.stats import cmd_stats
from synmich.commands.checkpoints import add_subcommands as add_checkpoints_subcommands
from synmich.logging_setup import setup_logging


def _normalize_url(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if u and "://" not in u:
        u = "http://" + u
    return u


def _configure_utf8_stdio() -> None:
    """Avoid cp1252 UnicodeEncodeError on Windows consoles and redirected pipes."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass


def _close_sessions(sessions: Optional[List[UserSession]]) -> None:
    for s in sessions or []:
        try:
            s.syno.logout()
        except Exception:  # noqa: BLE001
            pass
        if getattr(s, "immich", None) is not None:
            try:
                s.immich.close()
            except Exception:  # noqa: BLE001
                pass


def _default_migrate_args() -> argparse.Namespace:
    """Default `migrate` options used when chaining from `init`."""
    return argparse.Namespace(
        albums_only=False,
        timeline_only=False,
        sequential=False,
        workers=None,
        reset=False,
        no_tui=False,
        dry_run=False,
        select=False,
        all_albums=False,
        yes=False,
        verbose=False,
        retry_failed=False,
        sync=False,
    )


def cmd_init(args) -> int:
    """synmich init — Interactive wizard, then run the migration."""
    rc = run_wizard()
    if rc != 0:
        return rc
    # Chain straight into the migration so there's no need to re-type
    # `synmich migrate`. The confirmation screen lets you review and back out
    # before anything is uploaded. (Album selection lives in the GUI.)
    return cmd_migrate(_default_migrate_args())


def cmd_web(args) -> int:
    """synmich web — Launch the Synmich Web UI (browser / Docker)."""
    try:
        from synmich.web.server import run_web_server
    except ImportError as e:
        error(f"Could not start the Web UI: {e}")
        muted('  Install the web dependencies: pip install -e ".[web]"')
        return 1
    return run_web_server(
        host=getattr(args, "host", "127.0.0.1"),
        port=int(getattr(args, "port", 8765)),
        open_browser=not getattr(args, "no_browser", False),
        password=getattr(args, "password", None),
    )


def cmd_gui(args) -> int:
    """synmich gui — Launch the Web UI (or legacy Tkinter with --legacy-tk)."""
    if getattr(args, "legacy_tk", False):
        try:
            from synmich.gui.app import run_gui
        except Exception as e:  # noqa: BLE001
            error(f"Could not start the legacy Tkinter GUI: {e}")
            muted("  Install the legacy GUI dependency: pip install customtkinter")
            return 1
        return run_gui()
    return cmd_web(args)


def cmd_takeout(args) -> int:
    """synmich takeout — Migrate Google Takeout ZIPs or folders to Immich."""
    import time as _time
    from synmich.sources.takeout import TakeoutMigrator

    print_banner()
    config = load_config()
    if not config:
        error("No config found. Run 'synmich init' or configure Immich in 'synmich web'.")
        return 1

    immich_url = _normalize_url(config.get("immich", {}).get("url") or "")
    if not immich_url:
        error("immich.url is missing in config.")
        return 1

    users = config.get("users", [])
    target_user = args.user
    if not target_user:
        if len(users) == 1:
            target_user = users[0].get("name") or users[0].get("syno_username")
        else:
            error("Specify --user <name> when multiple users are configured.")
            return 1

    user_entry = next(
        (
            u for u in users
            if (u.get("name") or u.get("syno_username")) == target_user
        ),
        None,
    )
    if not user_entry or not user_entry.get("immich_api_key"):
        error(f"User '{target_user}' not found or missing immich_api_key.")
        return 1

    paths = [Path(p).expanduser() for p in args.paths]
    missing = [str(p) for p in paths if not p.exists()]
    if missing:
        error(f"Path(s) not found: {', '.join(missing)}")
        return 1

    setup_logging(verbose=getattr(args, "verbose", False))
    exec_cfg = config.get("execution", {})
    workers = args.workers or int(exec_cfg.get("workers", 4))
    immich = ImmichClient(
        immich_url,
        user_entry["immich_api_key"],
        max_retries=int(exec_cfg.get("max_retries", 5)),
        retry_backoff_s=int(exec_cfg.get("retry_backoff_seconds", 3)),
    )
    if not args.dry_run:
        try:
            me = immich.me()
            success(f"Connected to Immich as {me.get('email') or target_user}")
        except Exception as e:
            immich.close()
            error(f"Immich connection failed: {e}")
            return 1

    share_targets = []
    for target_name in (getattr(args, "share_with", None) or []):
        if target_name == target_user:
            continue
        tu = next(
            (u for u in users if (u.get("name") or u.get("syno_username")) == target_name),
            None,
        )
        if not tu or not tu.get("immich_api_key"):
            warn(f"Share target '{target_name}' not found or missing Immich API key — skipping.")
            continue
        if not args.dry_run:
            tc = ImmichClient(immich_url, tu["immich_api_key"], max_retries=2)
            try:
                tme = tc.me()
                if tme.get("id"):
                    share_targets.append((target_name, tme["id"]))
            except Exception as e:
                warn(f"Could not resolve share target '{target_name}': {e}")
            finally:
                tc.close()

    share_role = (config.get("migration") or {}).get("share_role", "editor")
    stats = MigrationStats()
    stats.start_time = _time.time()
    control = MigrationControl()
    cp = Checkpoint(config=config)
    interrupted = False
    summary = None
    try:
        mig = TakeoutMigrator(
            paths=paths,
            user_name=target_user,
            immich=immich,
            checkpoint=cp,
            stats=stats,
            control=control,
            workers=workers,
            edited_mode=args.edited_mode,
            include_trash=args.include_trash,
            dry_run=args.dry_run,
            retry_failed_only=args.retry_failed,
            share_with=share_targets,
            share_role=share_role,
        )
        try:
            summary = mig.run()
        except KeyboardInterrupt:
            control.stop()
            interrupted = True
            warn("Interrupted by user — progress saved in SQLite checkpoint.")
    finally:
        immich.close()
        cp.close()

    console.print()
    if args.dry_run and summary is not None:
        console.print(Panel(
            f"[bold]Archives scanned :[/] {summary.archives_scanned}\n"
            f"[bold]Media items      :[/] {summary.total_media}\n"
            f"[bold]Albums detected  :[/] {len(summary.albums)}\n"
            f"[bold]Live Photos      :[/] {summary.live_photos_paired}\n"
            f"[bold]Dates from JSON  :[/] {summary.dates_restored}\n"
            f"[bold]GPS restored     :[/] {summary.gps_restored}\n"
            f"[bold]Trash skipped    :[/] {summary.trashed_skipped}",
            title="[bold magenta]🔎  GOOGLE TAKEOUT DRY RUN[/]",
            border_style="magenta",
            padding=(1, 3),
        ))
    else:
        if interrupted:
            title = "[bold yellow]⏸  TAKEOUT INTERRUPTED (resumable)[/]"
            border = "yellow"
        elif not stats.failed:
            title = "[bold green]✅  GOOGLE TAKEOUT COMPLETE[/]"
            border = "green"
        else:
            title = "[bold yellow]⚠  TAKEOUT COMPLETE (with failures)[/]"
            border = "yellow"
        console.print(Panel(
            f"[bold]Uploaded   :[/] [green]{stats.uploaded}[/]\n"
            f"[bold]Duplicates :[/] {stats.duplicate}\n"
            f"[bold]Skipped    :[/] {stats.skipped}\n"
            f"[bold]Failed     :[/] " + (f"[red]{stats.failed}[/]" if stats.failed else "0") + "\n"
            f"[bold]Albums     :[/] {stats.albums_done}",
            title=title,
            border_style=border,
            padding=(1, 3),
        ))
    console.print()
    if interrupted:
        return 130
    return 1 if stats.failed else 0


def cmd_folder(args) -> int:
    """synmich folder — Import local folders / Apple Photos exports into Immich."""
    import time as _time
    from synmich.sources.folder import FolderMigrator

    print_banner()
    config = load_config()
    if not config:
        error("No config found. Run 'synmich init' or configure Immich in 'synmich web'.")
        return 1
    immich_url = _normalize_url(config.get("immich", {}).get("url") or "")
    if not immich_url:
        error("immich.url is missing in config.")
        return 1
    users = config.get("users", [])
    target_user = args.user or (
        (users[0].get("name") or users[0].get("syno_username")) if len(users) == 1 else None
    )
    if not target_user:
        error("Specify --user <name> when multiple users are configured.")
        return 1
    user_entry = next(
        (u for u in users if (u.get("name") or u.get("syno_username")) == target_user),
        None,
    )
    if not user_entry or not user_entry.get("immich_api_key"):
        error(f"User '{target_user}' not found or missing immich_api_key.")
        return 1
    paths = [Path(p).expanduser() for p in args.paths]
    missing = [str(p) for p in paths if not p.exists()]
    if missing:
        error(f"Path(s) not found: {', '.join(missing)}")
        return 1

    setup_logging(verbose=getattr(args, "verbose", False))
    exec_cfg = config.get("execution", {})
    workers = args.workers or int(exec_cfg.get("workers", 4))
    immich = ImmichClient(
        immich_url,
        user_entry["immich_api_key"],
        max_retries=int(exec_cfg.get("max_retries", 5)),
        retry_backoff_s=int(exec_cfg.get("retry_backoff_seconds", 3)),
    )
    if not args.dry_run:
        try:
            me = immich.me()
            success(f"Connected to Immich as {me.get('email') or target_user}")
        except Exception as e:
            immich.close()
            error(f"Immich connection failed: {e}")
            return 1

    share_targets = []
    for target_name in (getattr(args, "share_with", None) or []):
        if target_name == target_user:
            continue
        tu = next(
            (u for u in users if (u.get("name") or u.get("syno_username")) == target_name),
            None,
        )
        if not tu or not tu.get("immich_api_key"):
            warn(f"Share target '{target_name}' not found or missing Immich API key — skipping.")
            continue
        if not args.dry_run:
            tc = ImmichClient(immich_url, tu["immich_api_key"], max_retries=2)
            try:
                tme = tc.me()
                if tme.get("id"):
                    share_targets.append((target_name, tme["id"]))
            except Exception as e:
                warn(f"Could not resolve share target '{target_name}': {e}")
            finally:
                tc.close()

    share_role = (config.get("migration") or {}).get("share_role", "editor")
    stats = MigrationStats()
    stats.start_time = _time.time()
    control = MigrationControl()
    cp = Checkpoint(config=config)
    interrupted = False
    summary = None
    try:
        mig = FolderMigrator(
            paths=paths,
            user_name=target_user,
            immich=immich,
            checkpoint=cp,
            stats=stats,
            control=control,
            workers=workers,
            albums_from_subfolders=not args.no_subfolder_albums,
            dry_run=args.dry_run,
            retry_failed_only=args.retry_failed,
            share_with=share_targets,
            share_role=share_role,
        )
        try:
            summary = mig.run()
        except KeyboardInterrupt:
            control.stop()
            interrupted = True
            warn("Interrupted by user — progress saved in SQLite checkpoint.")
    finally:
        immich.close()
        cp.close()

    console.print()
    if args.dry_run and summary is not None:
        console.print(Panel(
            f"[bold]Media items :[/] {summary.total_media}\n"
            f"[bold]Videos      :[/] {summary.total_videos}\n"
            f"[bold]Live Photos :[/] {summary.live_photos_paired}\n"
            f"[bold]Albums      :[/] {len(summary.albums)}",
            title="[bold cyan]🔎  LOCAL FOLDER DRY RUN[/]",
            border_style="cyan",
            padding=(1, 3),
        ))
    else:
        title = (
            "[bold yellow]⏸  FOLDER IMPORT INTERRUPTED[/]"
            if interrupted
            else (
                "[bold green]✅  FOLDER IMPORT COMPLETE[/]"
                if not stats.failed
                else "[bold yellow]⚠  FOLDER IMPORT COMPLETE (with failures)[/]"
            )
        )
        console.print(Panel(
            f"[bold]Uploaded   :[/] [green]{stats.uploaded}[/]\n"
            f"[bold]Duplicates :[/] {stats.duplicate}\n"
            f"[bold]Skipped    :[/] {stats.skipped}\n"
            f"[bold]Failed     :[/] " + (f"[red]{stats.failed}[/]" if stats.failed else "0") + "\n"
            f"[bold]Albums     :[/] {stats.albums_done}",
            title=title,
            border_style="green" if not stats.failed and not interrupted else "yellow",
            padding=(1, 3),
        ))
    console.print()
    if interrupted:
        return 130
    return 1 if stats.failed else 0


def cmd_sync(args) -> int:
    """synmich sync — Incremental Synology → Immich sync (only new items/albums)."""
    args.sync = True
    args.reset = False
    return cmd_migrate(args)


def cmd_config(args) -> int:
    """synmich config — Affiche le chemin de la config."""
    print_banner()
    path = get_config_file()
    muted(f"  Config file: {path}")
    if path.exists():
        from synmich.core.checkpoint import get_checkpoint_path_for_config
        cfg = load_config()
        muted(f"  Checkpoint:  {get_checkpoint_path_for_config(cfg)}")
    else:
        muted(f"  Checkpoint:  {get_checkpoint_file()}")
    muted(f"  Log:         {get_log_file()}")
    console.print()
    if not path.exists():
        warn(
            f"Config not found. Run [bold]synmich init[/] to create."
        )
        return 1
    config = load_config()
    errors = validate_config(config)
    if errors:
        error("Config has errors:")
        for e in errors:
            console.print(f"    [red]- {e}[/]")
        return 1
    success("Config valid")
    return 0


def _build_sessions(
    config: dict,
) -> Optional[List[UserSession]]:
    """Login Synology + Immich pour chaque user."""

    syno_url = _normalize_url(config.get("synology", {}).get("url") or "")
    verify_ssl = config.get("synology", {}).get(
        "verify_ssl", False
    )
    immich_url = _normalize_url(config.get("immich", {}).get("url") or "")
    exec_cfg = config.get("execution", {})
    max_retries = int(exec_cfg.get("max_retries", 5))
    backoff = int(
        exec_cfg.get("retry_backoff_seconds", 3)
    )

    sessions: List[UserSession] = []
    for u in config.get("users", []):
        info(f"Login Synology: {u['name']}...")
        syno = SynologyClient(
            syno_url,
            verify_ssl=verify_ssl,
            max_retries=max_retries,
            retry_backoff_s=backoff,
        )
        ok = syno.login(
            u["syno_username"], u["syno_password"]
        )
        if not ok:
            syno.logout()
            _close_sessions(sessions)
            error(f"Synology login failed: {u['name']}")
            return None

        try:
            syno_id = syno.me()
        except Exception as e:
            syno.logout()
            _close_sessions(sessions)
            error(f"syno.me() failed: {e}")
            return None

        if syno_id is None:
            warn(
                f"{u['name']}: syno_user_id unavailable, "
                f"using fallback index"
            )
            syno_id = len(sessions) + 1

        success(
            f"  ✓ {u['name']} → syno_id={syno_id}"
        )

        immich = ImmichClient(
            immich_url,
            u["immich_api_key"],
            max_retries=max_retries,
            retry_backoff_s=backoff,
        )
        try:
            me = immich.me()
        except Exception as e:
            immich.close()
            syno.logout()
            _close_sessions(sessions)
            error(f"Immich /me failed for {u['name']}: {e}")
            return None
        success(
            f"  ✓ Immich {u['name']} → {me.get('email')}"
        )

        sessions.append(
            UserSession(
                name=u["name"],
                syno=syno,
                immich=immich,
                syno_user_id=syno_id,
                immich_user_id=me["id"],
            )
        )

    return sessions


def cmd_migrate(args) -> int:
    """synmich migrate — Run the migration."""

    print_banner()

    config = load_config()
    errs = validate_config(config)
    if errs:
        error("Invalid config:")
        for e in errs:
            console.print(f"    [red]- {e}[/]")
        muted("\n  Run: [bold]synmich init[/] first")
        return 1

    if not getattr(args, "yes", False) and sys.stdin.isatty():
        from synmich.core.migrator_helpers import check_and_warn_config_mismatch
        if not check_and_warn_config_mismatch(config):
            return 0

    # CLI overrides
    if args.albums_only:
        config["migration"]["include_timeline"] = False
    if args.timeline_only:
        config["migration"]["include_albums"] = False
    if args.sequential:
        config["execution"]["mode"] = "sequential"
    if args.workers:
        config["execution"]["workers"] = args.workers

    if args.reset:
        cp_reset = Checkpoint(config=config)
        try:
            cp_reset.reset()
        finally:
            cp_reset.close()
        success("Checkpoint reset")

    print_section("Connection")

    sessions = _build_sessions(config)
    if not sessions:
        return 1

    checkpoint: Optional[Checkpoint] = None
    try:
        albums_mode = config.get("migration", {}).get("albums_mode", "all")
        if args.select:
            albums_mode = "select"
        if args.all_albums:
            albums_mode = "all"
        config.setdefault("migration", {})["albums_mode"] = albums_mode

        if albums_mode == "select":
            from synmich.ui.album_selector import select_albums
            preselected = set(config["migration"].get("selected_albums") or [])
            if args.select or not preselected:
                chosen = select_albums(sessions, preselected=preselected)
                if chosen is None:
                    warn("Selection cancelled - migration aborted.")
                    return 0
                config["migration"]["selected_albums"] = sorted(chosen)
                save_config(config)
                if chosen:
                    success(f"{len(chosen)} album(s) selected - selection saved.")
                else:
                    warn("No album selected - nothing to migrate.")
            else:
                muted(
                    f"  Using the saved selection: {len(preselected)} album(s) "
                    f"(run with --select to change it)."
                )

        if args.dry_run:
            print_section("Migration (DRY RUN)")
            info(
                "Dry run mode: no files will be downloaded, "
                "no albums will be created, no assets will be "
                "uploaded to Immich."
            )
        else:
            print_section("Migration")

        stats = MigrationStats()
        control = MigrationControl()
        checkpoint = Checkpoint(config=config)

        setup_logging(
            verbose=config.get("execution", {}).get(
                "verbose", False
            )
            or args.verbose
        )

        migrator = Migrator(
            config=config,
            sessions=sessions,
            checkpoint=checkpoint,
            stats=stats,
            control=control,
            dry_run=args.dry_run,
            retry_failed_only=getattr(args, "retry_failed", False),
            sync_mode=getattr(args, "sync", False),
        )

        if args.no_tui or args.dry_run:
            import time
            stats.start_time = time.time()
            interrupted = False
            try:
                migrator.run()
            except KeyboardInterrupt:
                control.stop()
                interrupted = True
                warn("Interrupted by user")
            s = stats
            elapsed = int(s.elapsed_seconds())
            console.print()
            if args.dry_run:
                console.print(Panel(
                    f"[bold]Albums concerned:[/] {s.albums_done}\n"
                    f"[bold]Photos that would be migrated:[/] {s.uploaded}",
                    title="[bold yellow]🔎  DRY RUN COMPLETE[/]",
                    subtitle="[dim]nothing downloaded, nothing sent to Immich[/]",
                    border_style="yellow",
                    padding=(1, 3),
                ))
            else:
                ok = s.failed == 0 and not interrupted
                body = (
                    f"[bold]Albums migrated :[/] {s.albums_done}\n"
                    f"[bold]Photos uploaded :[/] [green]{s.uploaded}[/]\n"
                    + (
                        f"[bold]Linked existing :[/] [cyan]{s.linked}[/]\n"
                        if s.linked
                        else ""
                    )
                    + f"[bold]Duplicates      :[/] {s.duplicate}\n"
                    f"[bold]Failed          :[/] "
                    + (f"[red]{s.failed}[/]" if s.failed else "0")
                )
                if elapsed:
                    body += f"\n[bold]Duration        :[/] {elapsed}s"
                if interrupted:
                    title = "[bold yellow]⏸  MIGRATION INTERRUPTED[/]"
                    border = "yellow"
                elif ok:
                    title = "[bold green]✅  MIGRATION COMPLETE[/]"
                    border = "green"
                else:
                    title = "[bold yellow]⚠  MIGRATION COMPLETE (with failures)[/]"
                    border = "yellow"
                console.print(Panel(
                    body, title=title, border_style=border, padding=(1, 3)
                ))
            console.print()
            if interrupted:
                return 130
            return 1 if s.failed else 0

        if not getattr(args, "yes", False) and sys.stdin.isatty():
            from synmich.ui.confirm import (
                confirm_migration,
                build_migration_summary,
            )
            if not confirm_migration(
                build_migration_summary(sessions, config)
            ):
                warn("Migration cancelled.")
                return 0

        from synmich.ui.dashboard import MigrationApp

        app = MigrationApp(
            stats=stats,
            control=control,
            migrate_callable=migrator.run,
        )
        app.run()
        return 1 if stats.failed else 0
    finally:
        _close_sessions(sessions)
        if checkpoint is not None:
            checkpoint.close()


def cmd_users(args) -> int:
    """synmich users — List configured users + status."""
    print_banner()
    config = load_config()
    if not config:
        error("No config. Run synmich init.")
        return 1

    table = Table(
        title="Users",
        title_style=f"bold {COLOR_PRIMARY}",
        border_style="cyan",
    )
    table.add_column("Name", style="bold")
    table.add_column("Synology user")
    table.add_column("Synology status")
    table.add_column("Immich status")

    syno_url = _normalize_url(config.get("synology", {}).get("url") or "")
    verify_ssl = config.get("synology", {}).get(
        "verify_ssl", False
    )
    immich_url = _normalize_url(config.get("immich", {}).get("url") or "")

    for u in config.get("users", []):
        uname = u.get("name") or u.get("syno_username") or "?"
        syno_user = u.get("syno_username", "")
        syno_pass = u.get("syno_password", "")
        if syno_url and syno_user and syno_pass:
            syno = SynologyClient(syno_url, verify_ssl=verify_ssl)
            if syno.login(syno_user, syno_pass):
                syno_status = "[green]✓[/]"
            else:
                syno_status = "[red]✗[/]"
            syno.logout()
        else:
            syno_status = "[dim]n/a[/]"

        api_key = u.get("immich_api_key", "")
        if immich_url and api_key:
            immich = ImmichClient(immich_url, api_key)
            try:
                immich.me()
                imm_status = "[green]✓[/]"
            except Exception:
                imm_status = "[red]✗[/]"
            finally:
                immich.close()
        else:
            imm_status = "[dim]n/a[/]"

        table.add_row(
            uname,
            syno_user or "—",
            syno_status,
            imm_status,
        )

    console.print(table)
    return 0


def cmd_albums(args) -> int:
    """synmich albums — List detected albums."""
    print_banner()
    config = load_config()
    if not config:
        error("No config.")
        return 1

    syno_url = _normalize_url(config.get("synology", {}).get("url") or "")
    if not syno_url:
        error("synology.url is not configured.")
        return 1
    verify_ssl = config.get("synology", {}).get(
        "verify_ssl", False
    )

    all_albums = {}
    for u in config.get("users", []):
        uname = u.get("name") or u.get("syno_username") or "?"
        syno_user = u.get("syno_username", "")
        syno_pass = u.get("syno_password", "")
        if not syno_user or not syno_pass:
            continue
        syno = SynologyClient(syno_url, verify_ssl=verify_ssl)
        if not syno.login(syno_user, syno_pass):
            syno.logout()
            warn(f"Skipped {uname}: login failed")
            continue
        try:
            albums = syno.list_albums()
        except Exception as e:
            warn(f"{uname}: {e}")
            syno.logout()
            continue

        for a in albums:
            pp = (
                a.get("passphrase")
                or f"local-{uname}-{a['id']}"
            )
            if pp not in all_albums:
                all_albums[pp] = {
                    "name": a["name"],
                    "items": a.get("item_count", 0),
                    "shared": a.get("shared", False),
                    "owner": (
                        a.get("additional", {})
                        .get("sharing_info", {})
                        .get("owner", {})
                        .get("name", "?")
                    ),
                    "visible_by": [uname],
                }
            else:
                all_albums[pp]["visible_by"].append(
                    uname
                )
        syno.logout()

    table = Table(
        title=f"Albums ({len(all_albums)} uniques)",
        title_style=f"bold {COLOR_PRIMARY}",
        border_style="cyan",
    )
    table.add_column("Album", style="bold")
    table.add_column("Items", justify="right")
    table.add_column("Shared", justify="center")
    table.add_column("Owner")
    table.add_column("Visible by")

    for pp, a in sorted(
        all_albums.items(), key=lambda x: x[1]["name"]
    ):
        table.add_row(
            a["name"],
            str(a["items"]),
            "🤝" if a["shared"] else "",
            a["owner"],
            ", ".join(a["visible_by"]),
        )

    console.print(table)
    return 0


def cmd_verify(args) -> int:
    """synmich verify — Compare Syno vs Immich (full album diff with --audit)."""
    print_banner()
    config = load_config()
    if not config:
        error("No config.")
        return 1

    if getattr(args, "audit", False):
        from synmich.core.audit import run_audit

        sessions = _build_sessions(config)
        if not sessions:
            return 1
        cp = Checkpoint(config=config)
        try:
            report = run_audit(sessions, checkpoint=cp)
        finally:
            cp.close()
            for s in sessions:
                s.syno.logout()
                s.immich.close()

        for u in report["users"]:
            table = Table(
                title=f"Audit — {u['user']} (Syno albums: {u['syno_albums']} | Immich albums: {u['immich_albums']})",
                title_style=f"bold {COLOR_PRIMARY}",
            )
            table.add_column("Album", style="bold")
            table.add_column("Status")
            table.add_column("Synology", justify="right")
            table.add_column("Immich", justify="right")
            table.add_column("Missing", justify="right")
            for a in u["albums"]:
                st = (
                    "[green]ok[/]"
                    if a["status"] == "ok"
                    else ("[red]missing[/]" if a["status"] == "missing" else "[yellow]incomplete[/]")
                )
                table.add_row(
                    a["name"], st, str(a["syno_count"]), str(a["immich_count"]), str(a["delta"])
                )
            console.print(table)
        t = report["totals"]
        info(
            f"Summary: {t['matched_albums']} ok, {t['mismatch_albums']} incomplete, "
            f"{t['missing_albums']} missing, {t['empty_immich_albums']} empty in Immich, "
            f"{t['unresolved_failures']} unresolved failure(s)."
        )
        return 0

    immich_url = _normalize_url(config.get("immich", {}).get("url") or "")
    if not immich_url:
        error("immich.url is not configured.")
        return 1

    table = Table(
        title="Verification",
        title_style=f"bold {COLOR_PRIMARY}",
    )
    table.add_column("User", style="bold")
    table.add_column("Immich albums", justify="right")
    table.add_column("Immich assets", justify="right")

    for u in config.get("users", []):
        uname = u.get("name") or u.get("syno_username") or "?"
        api_key = u.get("immich_api_key", "")
        if not api_key:
            continue
        immich = ImmichClient(immich_url, api_key)
        try:
            albums = immich.list_albums()
            stats_data = immich.asset_statistics()
            if isinstance(stats_data, dict) and stats_data.get("total") is not None:
                total_assets = int(stats_data["total"])
            else:
                assets = immich.search_assets(size=1)
                total_assets = assets.get("assets", {}).get("total", 0)
        except Exception as e:
            warn(f"{uname}: {e}")
            continue
        finally:
            immich.close()

        total_album_assets = sum(
            a.get("assetCount", 0) for a in albums
        )

        table.add_row(
            uname,
            f"{len(albums)} ({total_album_assets} in albums)",
            str(total_assets),
        )

    console.print(table)
    return 0


def cmd_logs(args) -> int:
    """synmich logs — Affiche le dernier log."""
    log_file = get_log_file()
    if not log_file.exists():
        warn("No log file yet.")
        return 1
    if args.lines <= 0:
        return 0
    with open(log_file, encoding="utf-8", errors="replace") as f:
        tail = deque(f, maxlen=args.lines)
    for ln in tail:
        console.print(ln.rstrip(), markup=False)
    return 0


def cmd_reset(args) -> int:
    """synmich reset — Reset checkpoint."""
    config = load_config()
    cp = Checkpoint(config=config) if config else Checkpoint(path=get_checkpoint_file())
    try:
        cp.reset()
    finally:
        cp.close()
    success("Checkpoint reset")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(
        prog="synmich",
        description=(
            f"synmich v{__version__} — "
            "Synology Photos → Immich migration"
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"synmich {__version__}",
    )

    sub = parser.add_subparsers(
        dest="command", required=True
    )

    # init
    p_init = sub.add_parser(
        "init", help="Interactive setup wizard"
    )
    p_init.set_defaults(func=cmd_init)

    # web
    p_web = sub.add_parser(
        "web", help="Launch the Web UI (Docker or local browser)"
    )
    p_web.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    p_web.add_argument("--port", type=int, default=8765, help="Bind port (default 8765)")
    p_web.add_argument("--no-browser", action="store_true", help="Do not auto-open the browser")
    p_web.add_argument(
        "--password",
        default=None,
        help="Optional access password (prefer SYNMICH_PASSWORD env var to avoid shell/ps exposure)",
    )
    p_web.set_defaults(func=cmd_web)

    # gui (alias to web in v3.0.0; --legacy-tk opens old CustomTkinter UI)
    p_gui = sub.add_parser(
        "gui", help="Launch the graphical interface (Web UI)"
    )
    p_gui.add_argument("--host", default="127.0.0.1")
    p_gui.add_argument("--port", type=int, default=8765)
    p_gui.add_argument("--no-browser", action="store_true")
    p_gui.add_argument("--password", default=None)
    p_gui.add_argument(
        "--legacy-tk",
        action="store_true",
        help="Launch the legacy CustomTkinter desktop UI",
    )
    p_gui.set_defaults(func=cmd_gui)

    # takeout
    p_tk = sub.add_parser(
        "takeout", help="Import Google Takeout ZIP archives or folders into Immich"
    )
    p_tk.add_argument("paths", nargs="+", help="Path(s) to Takeout folder(s) or .zip file(s)")
    p_tk.add_argument("--user", "-u", help="Target Immich user name from config")
    p_tk.add_argument("--workers", type=int, help="Parallel upload workers")
    p_tk.add_argument(
        "--edited-mode",
        choices=["both", "edited-only", "original-only"],
        default="both",
        help="How to handle Google Photos -edited variants",
    )
    p_tk.add_argument("--include-trash", action="store_true", help="Include Trash/Corbeille items")
    p_tk.add_argument("--dry-run", action="store_true", help="Scan & preview without uploading")
    p_tk.add_argument("--retry-failed", action="store_true", help="Retry only previously failed Takeout items")
    p_tk.add_argument("--share-with", action="append", default=[], help="Share imported albums with another configured Immich user (repeatable)")
    p_tk.add_argument("-v", "--verbose", action="store_true")
    p_tk.set_defaults(func=cmd_takeout)

    # folder (local folder / Apple Photos export)
    p_fld = sub.add_parser(
        "folder", help="Import local folders or Apple Photos exports into Immich"
    )
    p_fld.add_argument("paths", nargs="+", help="Path(s) to local media folder(s)")
    p_fld.add_argument("--user", "-u", help="Target Immich user name from config")
    p_fld.add_argument("--workers", type=int, help="Parallel upload workers")
    p_fld.add_argument("--no-subfolder-albums", action="store_true", help="Do not create albums from subfolder names")
    p_fld.add_argument("--share-with", action="append", default=[], help="Share imported albums with another configured Immich user (repeatable)")
    p_fld.add_argument("--dry-run", action="store_true", help="Scan & preview without uploading")
    p_fld.add_argument("--retry-failed", action="store_true", help="Retry only previously failed items")
    p_fld.add_argument("-v", "--verbose", action="store_true")
    p_fld.set_defaults(func=cmd_folder)

    # sync (incremental Synology -> Immich)
    p_sync = sub.add_parser(
        "sync", help="Incremental Synology → Immich sync (only new photos & albums)"
    )
    p_sync.add_argument("--albums-only", action="store_true")
    p_sync.add_argument("--timeline-only", action="store_true")
    p_sync.add_argument("--sequential", action="store_true")
    p_sync.add_argument("--workers", type=int)
    p_sync.add_argument("--no-tui", action="store_true")
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.add_argument("--select", action="store_true")
    p_sync.add_argument("--all-albums", action="store_true")
    p_sync.add_argument("-y", "--yes", action="store_true")
    p_sync.add_argument("-v", "--verbose", action="store_true")
    p_sync.set_defaults(func=cmd_sync)

    # config
    p_cfg = sub.add_parser(
        "config", help="Show config paths and validate"
    )
    p_cfg.set_defaults(func=cmd_config)

    # migrate
    p_mig = sub.add_parser(
        "migrate", help="Run migration"
    )
    p_mig.add_argument(
        "--albums-only", action="store_true"
    )
    p_mig.add_argument(
        "--timeline-only", action="store_true"
    )
    p_mig.add_argument(
        "--sequential", action="store_true"
    )
    p_mig.add_argument("--workers", type=int)
    p_mig.add_argument(
        "--reset",
        action="store_true",
        help="Reset checkpoint",
    )
    p_mig.add_argument(
        "--no-tui",
        action="store_true",
        help="Don't show Textual dashboard",
    )
    p_mig.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Simulate the migration without "
            "downloading or uploading anything"
        ),
    )
    p_mig.add_argument(
        "--select",
        action="store_true",
        help=(
            "Choose which albums to migrate, grouped by user (one tab per "
            "user), and remember the selection"
        ),
    )
    p_mig.add_argument(
        "--all-albums",
        action="store_true",
        help="Migrate all albums (override a saved selection for this run)",
    )
    p_mig.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip the confirmation screen and start migrating right away",
    )
    p_mig.add_argument(
        "--retry-failed",
        action="store_true",
        help="Retry only unresolved failed items recorded in the checkpoint",
    )
    p_mig.add_argument(
        "--sync",
        action="store_true",
        help="Incremental sync: scan all albums & timelines and upload only new items",
    )
    p_mig.add_argument(
        "-v", "--verbose", action="store_true"
    )
    p_mig.set_defaults(func=cmd_migrate)

    # users
    p_usr = sub.add_parser(
        "users", help="List configured users + status"
    )
    p_usr.set_defaults(func=cmd_users)

    # albums
    p_alb = sub.add_parser(
        "albums", help="List detected albums"
    )
    p_alb.set_defaults(func=cmd_albums)

    # verify
    p_ver = sub.add_parser(
        "verify", help="Verify Immich state (use --audit for Synology ↔ Immich album diff)"
    )
    p_ver.add_argument(
        "--audit",
        action="store_true",
        help="Compare Synology albums against Immich per user and report missing/incomplete albums",
    )
    p_ver.set_defaults(func=cmd_verify)

    # logs
    p_log = sub.add_parser(
        "logs", help="Show recent log lines"
    )
    p_log.add_argument(
        "-n", "--lines", type=int, default=50
    )
    p_log.set_defaults(func=cmd_logs)

    # stats
    p_st = sub.add_parser(
        "stats", help="Show Immich + checkpoint stats"
    )
    p_st.add_argument("--json", action="store_true", help="JSON output")
    p_st.set_defaults(func=cmd_stats)

    # reset
    p_rs = sub.add_parser(
        "reset", help="Reset checkpoint"
    )
    p_rs.set_defaults(func=cmd_reset)


    # v1.1.0 commands
    p_doc = sub.add_parser("doctor", help="Run system diagnostic")
    p_doc.set_defaults(func=cmd_doctor)

    add_checkpoints_subcommands(sub)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
