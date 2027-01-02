"""Unified SQLite migration state store (v3.0.0).

Replaces the full-file JSON rewrite on every 25 items with an ACID SQLite
database (WAL mode) keyed per configuration hash:
    ~/.config/synmich/checkpoints/<hash>.sqlite3

Supports multiple sources ('synology', 'takeout'), structured failure and
duplicate tracking, targeted 'retry failed only' runs, CSV export, and
transparent one-time migration from v2.x JSON checkpoints.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

log = logging.getLogger("synmich")

SCHEMA_VERSION = "3"
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(val: Any) -> Any:
    """Neutralize spreadsheet formula injection when exporting CSV cells."""
    if isinstance(val, str) and val and val[0] in _CSV_FORMULA_PREFIXES:
        return "'" + val
    return val


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def classify_error_code(error: str) -> str:
    """Derive a short normalized error code from a raw error message."""
    text = (error or "").strip()
    if not text:
        return "unknown"
    low = text.lower()
    m_http = re.search(r"\bhttp[_\s]?(\d{3})\b", low)
    if m_http:
        return f"http_{m_http.group(1)}"
    m_api = re.search(r"\bapi[_\s]?error[_\s]?(\d+)\b", low)
    if m_api:
        return f"api_error_{m_api.group(1)}"
    head = text.split(":", 1)[0].strip().lower()
    head = re.sub(r"[^a-z0-9_]+", "_", head).strip("_")
    return head[:48] or "unknown"


class MigrationState:
    """Thread-safe SQLite state store for Synology and Google Takeout runs."""

    def __init__(self, db_path: Path, legacy_json_path: Optional[Path] = None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=30.0,
        )
        try:
            os.chmod(self.db_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        if legacy_json_path is not None and legacy_json_path.exists():
            self.import_legacy_json(legacy_json_path)

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS migrated_items (
                    source TEXT NOT NULL DEFAULT 'synology',
                    user TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    immich_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'uploaded',
                    filename TEXT NOT NULL DEFAULT '',
                    scope_key TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (source, user, item_id)
                );

                CREATE INDEX IF NOT EXISTS idx_migrated_status
                    ON migrated_items (source, status, user);

                CREATE TABLE IF NOT EXISTS failed_items (
                    source TEXT NOT NULL DEFAULT 'synology',
                    user TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    filename TEXT NOT NULL DEFAULT '',
                    scope_key TEXT NOT NULL DEFAULT '',
                    error_code TEXT NOT NULL DEFAULT 'unknown',
                    error_detail TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (source, user, item_id)
                );

                CREATE INDEX IF NOT EXISTS idx_failed_scope
                    ON failed_items (source, scope_key);

                CREATE INDEX IF NOT EXISTS idx_failed_code
                    ON failed_items (source, error_code);

                CREATE TABLE IF NOT EXISTS completed_scopes (
                    source TEXT NOT NULL DEFAULT 'synology',
                    scope_type TEXT NOT NULL,
                    scope_key TEXT NOT NULL,
                    completed_at TEXT NOT NULL,
                    PRIMARY KEY (source, scope_type, scope_key)
                );

                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
            for counter in (
                "counter_uploaded",
                "counter_duplicate",
                "counter_linked",
                "counter_failed",
                "counter_skipped_already_done",
            ):
                self._conn.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES (?, '0')",
                    (counter,),
                )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _get_meta(self, key: str, default: str = "") -> str:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row is not None else default

    def _set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (key, value),
        )

    def _bump_counter(self, name: str, delta: int = 1) -> None:
        key = f"counter_{name}"
        cur = int(self._get_meta(key, "0") or "0")
        self._set_meta(key, str(cur + delta))

    def import_legacy_json(self, json_path: Path) -> bool:
        """Import a v2.x JSON checkpoint once and back up the old file."""
        json_path = Path(json_path)
        if not json_path.exists():
            return False
        with self._lock:
            if self._get_meta("migrated_from_v2_json") == "1":
                return False
            # Skip if DB already has items (fresh DB only).
            count = self._conn.execute(
                "SELECT COUNT(*) AS c FROM migrated_items"
            ).fetchone()["c"]
            fail_count = self._conn.execute(
                "SELECT COUNT(*) AS c FROM failed_items"
            ).fetchone()["c"]
            if count > 0 or fail_count > 0:
                self._set_meta("migrated_from_v2_json", "1")
                self._conn.commit()
                return False

            try:
                with open(json_path, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError) as e:
                log.warning("Could not read legacy JSON checkpoint %s: %s", json_path, e)
                return False

            now = _now_iso()
            for user, items in (data.get("syno_to_immich") or {}).items():
                if not isinstance(items, dict):
                    continue
                self._conn.executemany(
                    """
                    INSERT OR REPLACE INTO migrated_items
                    (source, user, item_id, immich_id, status, filename, scope_key, updated_at)
                    VALUES ('synology', ?, ?, ?, 'uploaded', '', '', ?)
                    """,
                    [(user, str(syno_id), str(imm_id), now) for syno_id, imm_id in items.items()],
                )

            for user, failures in (data.get("failed_items") or {}).items():
                if not isinstance(failures, dict):
                    continue
                completed = (data.get("syno_to_immich") or {}).get(user, {}) or {}
                rows = []
                for syno_id, err in failures.items():
                    sid = str(syno_id)
                    if sid in completed:
                        continue
                    err_str = str(err or "")
                    rows.append((
                        user, sid, "", "", classify_error_code(err_str), err_str, 1, now
                    ))
                if rows:
                    self._conn.executemany(
                        """
                        INSERT OR REPLACE INTO failed_items
                        (source, user, item_id, filename, scope_key, error_code, error_detail, attempts, updated_at)
                        VALUES ('synology', ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows,
                    )

            for passphrase in data.get("albums_done") or []:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO completed_scopes (source, scope_type, scope_key, completed_at)
                    VALUES ('synology', 'album', ?, ?)
                    """,
                    (str(passphrase), now),
                )

            for user, done in (data.get("timeline_done") or {}).items():
                if done is True:
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO completed_scopes (source, scope_type, scope_key, completed_at)
                        VALUES ('synology', 'timeline', ?, ?)
                        """,
                        (str(user), now),
                    )

            if data.get("shared_space_done") is True:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO completed_scopes (source, scope_type, scope_key, completed_at)
                    VALUES ('synology', 'shared_space', 'default', ?)
                    """,
                    (now,),
                )

            counters = data.get("counters") or {}
            for name in ("uploaded", "duplicate", "linked", "failed", "skipped_already_done"):
                val = int(counters.get(name, 0) or 0)
                self._set_meta(f"counter_{name}", str(val))

            self._set_meta("migrated_from_v2_json", "1")
            self._conn.commit()

            backup = json_path.with_suffix(".json.v2-backup")
            if not backup.exists():
                try:
                    shutil.copy2(json_path, backup)
                except OSError:
                    pass
            log.info(
                "Migrated v2 JSON checkpoint %s to SQLite %s",
                json_path.name,
                self.db_path.name,
            )
            return True

    # ------------------------------------------------------------------ items
    def get_migrated_id(
        self, user: str, item_id: str, source: str = "synology"
    ) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT immich_id FROM migrated_items
                WHERE source = ? AND user = ? AND item_id = ?
                """,
                (source, user, str(item_id)),
            ).fetchone()
            return str(row["immich_id"]) if row is not None else None

    def record_migrated(
        self,
        user: str,
        item_id: str,
        immich_id: str,
        *,
        status: str = "uploaded",
        filename: str = "",
        scope_key: str = "",
        source: str = "synology",
    ) -> None:
        now = _now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO migrated_items
                (source, user, item_id, immich_id, status, filename, scope_key, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (source, user, str(item_id), str(immich_id), status, filename, scope_key, now),
            )
            self._conn.execute(
                """
                DELETE FROM failed_items
                WHERE source = ? AND user = ? AND item_id = ?
                """,
                (source, user, str(item_id)),
            )
            counter_key = status if status in ("uploaded", "duplicate", "linked") else "uploaded"
            self._bump_counter(counter_key, 1)
            self._conn.commit()

    def record_failed(
        self,
        user: str,
        item_id: str,
        error: str = "",
        *,
        filename: str = "",
        scope_key: str = "",
        error_code: str = "",
        source: str = "synology",
    ) -> None:
        now = _now_iso()
        code = error_code or classify_error_code(error)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO failed_items
                (source, user, item_id, filename, scope_key, error_code, error_detail, attempts, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(source, user, item_id) DO UPDATE SET
                    filename = CASE WHEN excluded.filename != '' THEN excluded.filename ELSE failed_items.filename END,
                    scope_key = CASE WHEN excluded.scope_key != '' THEN excluded.scope_key ELSE failed_items.scope_key END,
                    error_code = excluded.error_code,
                    error_detail = excluded.error_detail,
                    attempts = failed_items.attempts + 1,
                    updated_at = excluded.updated_at
                """,
                (source, user, str(item_id), filename, scope_key, code, error, now),
            )
            self._bump_counter("failed", 1)
            self._conn.commit()

    def bump_skipped(self, delta: int = 1) -> None:
        with self._lock:
            self._bump_counter("skipped_already_done", delta)
            self._conn.commit()

    # ----------------------------------------------------------------- scopes
    def is_scope_done(
        self, scope_type: str, scope_key: str, source: str = "synology"
    ) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM completed_scopes
                WHERE source = ? AND scope_type = ? AND scope_key = ?
                """,
                (source, scope_type, str(scope_key)),
            ).fetchone()
            return row is not None

    def mark_scope_done(
        self, scope_type: str, scope_key: str, source: str = "synology"
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO completed_scopes
                (source, scope_type, scope_key, completed_at)
                VALUES (?, ?, ?, ?)
                """,
                (source, scope_type, str(scope_key), _now_iso()),
            )
            self._conn.commit()

    def clear_scope_done(
        self, scope_type: str, scope_key: str, source: str = "synology"
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                DELETE FROM completed_scopes
                WHERE source = ? AND scope_type = ? AND scope_key = ?
                """,
                (source, scope_type, str(scope_key)),
            )
            self._conn.commit()

    # ---------------------------------------------------------------- queries
    def has_failed_items(
        self,
        item_ids: Optional[Iterable[str]] = None,
        user: Optional[str] = None,
        source: Optional[str] = None,
        scope_key: Optional[str] = None,
    ) -> bool:
        wanted: Optional[Set[str]] = (
            {str(i) for i in item_ids} if item_ids is not None else None
        )
        if wanted is not None and not wanted:
            return False
        clauses = []
        params: List[Any] = []
        if source is not None:
            clauses.append("f.source = ?")
            params.append(source)
        if user is not None:
            clauses.append("f.user = ?")
            params.append(user)
        if scope_key is not None:
            clauses.append("f.scope_key = ?")
            params.append(scope_key)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"""
            SELECT f.item_id
            FROM failed_items f
            LEFT JOIN migrated_items m
              ON m.source = f.source AND m.user = f.user AND m.item_id = f.item_id
            {where}
            {"AND" if where else "WHERE"} m.item_id IS NULL
        """
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        if wanted is None:
            return len(rows) > 0
        return any(str(r["item_id"]) in wanted for r in rows)

    def failed_item_ids(
        self,
        *,
        source: str = "synology",
        user: Optional[str] = None,
        scope_key: Optional[str] = None,
    ) -> Set[str]:
        clauses = ["f.source = ?", "m.item_id IS NULL"]
        params: List[Any] = [source]
        if user is not None:
            clauses.append("f.user = ?")
            params.append(user)
        if scope_key is not None:
            clauses.append("f.scope_key = ?")
            params.append(scope_key)
        sql = f"""
            SELECT f.item_id
            FROM failed_items f
            LEFT JOIN migrated_items m
              ON m.source = f.source AND m.user = f.user AND m.item_id = f.item_id
            WHERE {' AND '.join(clauses)}
        """
        with self._lock:
            return {str(r["item_id"]) for r in self._conn.execute(sql, params).fetchall()}

    def failed_scopes(self, source: str = "synology") -> Set[str]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT f.scope_key
                FROM failed_items f
                LEFT JOIN migrated_items m
                  ON m.source = f.source AND m.user = f.user AND m.item_id = f.item_id
                WHERE f.source = ? AND m.item_id IS NULL AND f.scope_key != ''
                """,
                (source,),
            ).fetchall()
            return {str(r["scope_key"]) for r in rows}

    def unresolved_failed_by_user(
        self, source: Optional[str] = None
    ) -> Dict[str, Dict[str, str]]:
        clauses = ["m.item_id IS NULL"]
        params: List[Any] = []
        if source is not None:
            clauses.append("f.source = ?")
            params.append(source)
        sql = f"""
            SELECT f.user, f.item_id, f.error_detail
            FROM failed_items f
            LEFT JOIN migrated_items m
              ON m.source = f.source AND m.user = f.user AND m.item_id = f.item_id
            WHERE {' AND '.join(clauses)}
            ORDER BY f.updated_at DESC
        """
        out: Dict[str, Dict[str, str]] = {}
        with self._lock:
            for r in self._conn.execute(sql, params).fetchall():
                out.setdefault(r["user"], {})[str(r["item_id"])] = r["error_detail"]
        return out

    def list_failures(
        self,
        *,
        source: Optional[str] = None,
        user: Optional[str] = None,
        error_code: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
    ) -> Dict[str, Any]:
        clauses = ["m.item_id IS NULL"]
        params: List[Any] = []
        if source:
            clauses.append("f.source = ?")
            params.append(source)
        if user:
            clauses.append("f.user = ?")
            params.append(user)
        if error_code:
            clauses.append("f.error_code = ?")
            params.append(error_code)
        if search:
            like = f"%{search}%"
            clauses.append(
                "(f.filename LIKE ? OR f.item_id LIKE ? OR f.error_detail LIKE ? OR f.scope_key LIKE ?)"
            )
            params.extend([like, like, like, like])
        where = "WHERE " + " AND ".join(clauses)
        base = f"""
            FROM failed_items f
            LEFT JOIN migrated_items m
              ON m.source = f.source AND m.user = f.user AND m.item_id = f.item_id
            {where}
        """
        with self._lock:
            total = self._conn.execute(f"SELECT COUNT(*) AS c {base}", params).fetchone()["c"]
            rows = self._conn.execute(
                f"""
                SELECT f.source, f.user, f.item_id, f.filename, f.scope_key,
                       f.error_code, f.error_detail, f.attempts, f.updated_at
                {base}
                ORDER BY f.updated_at DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
        return {
            "total": int(total),
            "items": [dict(r) for r in rows],
        }

    def failure_breakdown(self, source: Optional[str] = None) -> Dict[str, int]:
        clauses = ["m.item_id IS NULL"]
        params: List[Any] = []
        if source:
            clauses.append("f.source = ?")
            params.append(source)
        sql = f"""
            SELECT f.error_code, COUNT(*) AS c
            FROM failed_items f
            LEFT JOIN migrated_items m
              ON m.source = f.source AND m.user = f.user AND m.item_id = f.item_id
            WHERE {' AND '.join(clauses)}
            GROUP BY f.error_code
            ORDER BY c DESC
        """
        with self._lock:
            return {
                str(r["error_code"]): int(r["c"])
                for r in self._conn.execute(sql, params).fetchall()
            }

    def list_duplicates(
        self,
        *,
        source: Optional[str] = None,
        user: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
    ) -> Dict[str, Any]:
        clauses = ["status = 'duplicate'"]
        params: List[Any] = []
        if source:
            clauses.append("source = ?")
            params.append(source)
        if user:
            clauses.append("user = ?")
            params.append(user)
        if search:
            like = f"%{search}%"
            clauses.append("(filename LIKE ? OR item_id LIKE ? OR immich_id LIKE ?)")
            params.extend([like, like, like])
        where = "WHERE " + " AND ".join(clauses)
        with self._lock:
            total = self._conn.execute(
                f"SELECT COUNT(*) AS c FROM migrated_items {where}", params
            ).fetchone()["c"]
            rows = self._conn.execute(
                f"""
                SELECT source, user, item_id, immich_id, filename, scope_key, updated_at
                FROM migrated_items
                {where}
                ORDER BY updated_at DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
        return {
            "total": int(total),
            "items": [dict(r) for r in rows],
        }

    def export_csv(self, kind: str = "failures", source: Optional[str] = None) -> str:
        buf = io.StringIO()
        writer = csv.writer(buf)
        if kind == "duplicates":
            writer.writerow(
                ["source", "user", "item_id", "immich_id", "filename", "scope_key", "updated_at"]
            )
            data = self.list_duplicates(source=source, limit=100_000, offset=0)
            for row in data["items"]:
                writer.writerow([
                    _csv_safe(row["source"]),
                    _csv_safe(row["user"]),
                    _csv_safe(row["item_id"]),
                    _csv_safe(row["immich_id"]),
                    _csv_safe(row["filename"]),
                    _csv_safe(row["scope_key"]),
                    _csv_safe(row["updated_at"]),
                ])
        else:
            writer.writerow([
                "source", "user", "item_id", "filename", "scope_key",
                "error_code", "error_detail", "attempts", "updated_at",
            ])
            data = self.list_failures(source=source, limit=100_000, offset=0)
            for row in data["items"]:
                writer.writerow([
                    _csv_safe(row["source"]),
                    _csv_safe(row["user"]),
                    _csv_safe(row["item_id"]),
                    _csv_safe(row["filename"]),
                    _csv_safe(row["scope_key"]),
                    _csv_safe(row["error_code"]),
                    _csv_safe(row["error_detail"]),
                    row["attempts"],
                    _csv_safe(row["updated_at"]),
                ])
        return buf.getvalue()

    def get_summary(self) -> Dict[str, Any]:
        with self._lock:
            users_rows = self._conn.execute(
                """
                SELECT user, COUNT(*) AS c
                FROM migrated_items
                GROUP BY user
                ORDER BY user
                """
            ).fetchall()
            albums_done = self._conn.execute(
                "SELECT COUNT(*) AS c FROM completed_scopes WHERE scope_type = 'album'"
            ).fetchone()["c"]
            unresolved_failed = self._conn.execute(
                """
                SELECT COUNT(*) AS c
                FROM failed_items f
                LEFT JOIN migrated_items m
                  ON m.source = f.source AND m.user = f.user AND m.item_id = f.item_id
                WHERE m.item_id IS NULL
                """
            ).fetchone()["c"]
            items_per_user = {str(r["user"]): int(r["c"]) for r in users_rows}
            return {
                "uploaded": int(self._get_meta("counter_uploaded", "0") or "0"),
                "duplicate": int(self._get_meta("counter_duplicate", "0") or "0"),
                "linked": int(self._get_meta("counter_linked", "0") or "0"),
                "failed": int(self._get_meta("counter_failed", "0") or "0"),
                "unresolved_failed": int(unresolved_failed),
                "skipped": int(self._get_meta("counter_skipped_already_done", "0") or "0"),
                "albums_done": int(albums_done),
                "users": list(items_per_user.keys()),
                "items_per_user": items_per_user,
            }

    def reset(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                DELETE FROM migrated_items;
                DELETE FROM failed_items;
                DELETE FROM completed_scopes;
                """
            )
            for counter in (
                "counter_uploaded",
                "counter_duplicate",
                "counter_linked",
                "counter_failed",
                "counter_skipped_already_done",
            ):
                self._set_meta(counter, "0")
            self._conn.commit()
