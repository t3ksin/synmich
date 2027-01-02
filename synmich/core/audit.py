"""Synology <-> Immich per-user and per-album audit (v3.0.0)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from synmich.core.checkpoint import Checkpoint
from synmich.core.migrator import UserSession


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
        syno_albums = session.syno.list_albums()
        try:
            syno_timeline_count = session.syno.count_items()
        except Exception:  # noqa: BLE001
            syno_timeline_count = None

        # Collect owned + shared albums from Immich, keeping fullest match per name.
        immich_by_name: Dict[str, Dict[str, Any]] = {}
        immich_seen = set()
        lists = [session.immich.list_albums()]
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
                name = (a.get("albumName") or "").strip()
                prev = immich_by_name.get(name)
                if prev is None or (a.get("assetCount", 0) > prev.get("assetCount", 0)):
                    immich_by_name[name] = a

        try:
            immich_total = (
                session.immich.search_assets(size=1).get("assets", {}).get("total")
            )
        except Exception:  # noqa: BLE001
            immich_total = None

        empty_immich = [
            a.get("albumName", "")
            for a in immich_by_name.values()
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

        user_fails = len(unresolved_by_user.get(session.name, {}))
        users_report.append({
            "user": session.name,
            "syno_timeline_count": syno_timeline_count,
            "immich_asset_count": immich_total,
            "syno_albums": len(syno_albums),
            "immich_albums": len(immich_by_name),
            "matched_albums": matched,
            "missing_albums": missing,
            "mismatch_albums": mismatch,
            "empty_immich_albums": empty_immich,
            "unresolved_failures": user_fails,
            "albums": album_diffs,
        })

        totals["syno_albums"] += len(syno_albums)
        totals["immich_albums"] += len(immich_by_name)
        totals["matched_albums"] += matched
        totals["missing_albums"] += missing
        totals["mismatch_albums"] += mismatch
        totals["empty_immich_albums"] += len(empty_immich)
        totals["unresolved_failures"] += user_fails

    return {
        "totals": totals,
        "users": users_report,
    }
