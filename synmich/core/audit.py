"""Synology <-> Immich per-user and per-album audit (v3.0.0)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from synmich.core.checkpoint import Checkpoint
from synmich.core.migrator import UserSession
from synmich.logging_setup import redact_secrets


def run_audit(
    sessions: List[UserSession],
    checkpoint: Optional[Checkpoint] = None,
) -> Dict[str, Any]:
    """Compare Synology Photos albums & counts against Immich for every user."""
    users_report: List[Dict[str, Any]] = []
    totals = {
        "syno_albums": 0,
        "immich_albums": 0,
        "matched_albums": 0,
        "missing_albums": 0,
        "mismatch_albums": 0,
        "empty_immich_albums": 0,
        "unresolved_failures": 0,
    }

    unresolved_by_user = (
        checkpoint.unresolved_failed_items() if checkpoint is not None else {}
    )

    for session in sessions:
        user_fails = len(unresolved_by_user.get(session.name, {}))
        try:
            syno_albums = session.syno.list_albums()
        except Exception as e:  # noqa: BLE001
            users_report.append({
                "user": session.name,
                "error": f"Synology list_albums failed: {redact_secrets(str(e))}",
                "syno_timeline_count": None,
                "immich_asset_count": None,
                "syno_albums": 0,
                "immich_albums": 0,
                "matched_albums": 0,
                "missing_albums": 0,
                "mismatch_albums": 0,
                "empty_immich_albums": [],
                "unresolved_failures": user_fails,
                "albums": [],
            })
            totals["unresolved_failures"] += user_fails
            continue

        try:
            syno_timeline_count = session.syno.count_items()
        except Exception:  # noqa: BLE001
            syno_timeline_count = None

        # Collect owned + shared albums from Immich.
        # Keep every unique album by id for accurate counts & empty-album
        # detection, and keep the fullest album per name for Synology matching.
        all_immich_albums: List[Dict[str, Any]] = []
        immich_by_name: Dict[str, Dict[str, Any]] = {}
        immich_seen = set()
        try:
            lists = [session.immich.list_albums()]
        except Exception as e:  # noqa: BLE001
            users_report.append({
                "user": session.name,
                "error": f"Immich list_albums failed: {redact_secrets(str(e))}",
                "syno_timeline_count": syno_timeline_count,
                "immich_asset_count": None,
                "syno_albums": len(syno_albums),
                "immich_albums": 0,
                "matched_albums": 0,
                "missing_albums": 0,
                "mismatch_albums": 0,
                "empty_immich_albums": [],
                "unresolved_failures": user_fails,
                "albums": [],
            })
            totals["syno_albums"] += len(syno_albums)
            totals["unresolved_failures"] += user_fails
            continue

        try:
            lists.append(session.immich.list_albums(shared=True))
        except Exception:  # noqa: BLE001
            pass
        for lst in lists:
            for a in lst or []:
                aid = a.get("id")
                if not aid or aid in immich_seen:
                    continue
                immich_seen.add(aid)
                all_immich_albums.append(a)
                name = (a.get("albumName") or "").strip()
                prev = immich_by_name.get(name)
                if prev is None or (a.get("assetCount", 0) > prev.get("assetCount", 0)):
                    immich_by_name[name] = a

        immich_total: Optional[int] = None
        try:
            stats_fn = getattr(session.immich, "asset_statistics", None)
            stats_data = stats_fn() if callable(stats_fn) else None
            if isinstance(stats_data, dict) and stats_data.get("total") is not None:
                immich_total = int(stats_data["total"])
        except Exception:  # noqa: BLE001
            immich_total = None

        empty_immich = [
            a.get("albumName", "")
            for a in all_immich_albums
            if a.get("assetCount", 0) == 0
        ]

        album_diffs: List[Dict[str, Any]] = []
        matched = 0
        missing = 0
        mismatch = 0

        for sa in sorted(syno_albums, key=lambda x: (x.get("name") or "").lower()):
            name = (sa.get("name") or "").strip()
            syno_cnt = int(sa.get("item_count", 0) or 0)
            ia = immich_by_name.get(name)
            if ia is None:
                missing += 1
                album_diffs.append({
                    "name": name,
                    "status": "missing",
                    "syno_count": syno_cnt,
                    "immich_count": 0,
                    "delta": syno_cnt,
                })
            else:
                imm_cnt = int(ia.get("assetCount", 0) or 0)
                if imm_cnt < syno_cnt:
                    mismatch += 1
                    album_diffs.append({
                        "name": name,
                        "status": "incomplete",
                        "syno_count": syno_cnt,
                        "immich_count": imm_cnt,
                        "delta": syno_cnt - imm_cnt,
                    })
                else:
                    matched += 1
                    album_diffs.append({
                        "name": name,
                        "status": "ok",
                        "syno_count": syno_cnt,
                        "immich_count": imm_cnt,
                        "delta": 0,
                    })

        users_report.append({
            "user": session.name,
            "syno_timeline_count": syno_timeline_count,
            "immich_asset_count": immich_total,
            "syno_albums": len(syno_albums),
            "immich_albums": len(all_immich_albums),
            "matched_albums": matched,
            "missing_albums": missing,
            "mismatch_albums": mismatch,
            "empty_immich_albums": empty_immich,
            "unresolved_failures": user_fails,
            "albums": album_diffs,
        })

        totals["syno_albums"] += len(syno_albums)
        totals["immich_albums"] += len(all_immich_albums)
        totals["matched_albums"] += matched
        totals["missing_albums"] += missing
        totals["mismatch_albums"] += mismatch
        totals["empty_immich_albums"] += len(empty_immich)
        totals["unresolved_failures"] += user_fails

    return {
        "totals": totals,
        "users": users_report,
    }
