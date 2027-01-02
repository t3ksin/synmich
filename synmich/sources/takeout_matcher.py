"""Google Takeout multi-ZIP indexer, JSON sidecar matcher, and Live Photo pairer.

Handles real-world Google Takeout exports:
- Multiple split .zip archives (e.g. takeout-001.zip .. takeout-050.zip) or
  already-extracted folders, without decompressing everything upfront.
- Cached ZipFile handles during scan/extraction (O(N) instead of O(N^2)).
- Cross-ZIP sidecar matching (a media file in zip #2 matched to its JSON in zip #7).
- Both legacy `.json` and newer `.supplemental-metadata.json` sidecars.
- Google's 46-character filename truncation on sidecars.
- Numbered duplicate patterns: `IMG_001(1).jpg` <-> `IMG_001.jpg(1).json`.
- Multilingual edited suffixes (`-edited`, `-modifié`, `-bearbeitet`, ...).
- Multilingual year folders (`Photos from 2023`, `Photos de 2023`, `Fotos aus 2023`, ...) vs real albums.
- Trash filtering, Archive status, Favorites, GPS, descriptions, and Live Photo pairing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

log = logging.getLogger("synmich")

IMAGE_EXTS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif",
    ".bmp", ".tif", ".tiff", ".dng", ".raw", ".arw", ".cr2", ".nef", ".avif",
}
VIDEO_EXTS = {
    ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp", ".webm", ".mts", ".m2ts",
}
MEDIA_EXTS = IMAGE_EXTS | VIDEO_EXTS
LIVE_STILL_EXTS = {".heic", ".heif", ".jpg", ".jpeg"}
LIVE_VIDEO_EXTS = {".mp4", ".mov"}
MAX_LIVE_MOTION_BYTES = 25 * 1024 * 1024  # 25 MiB cap to avoid pairing real movies
MAX_SIDECAR_JSON_BYTES = 5 * 1024 * 1024  # 5 MiB cap against malformed/corrupt JSON entries

# Multilingual chronological folder patterns (NOT user albums).
_YEAR_FOLDER_RE = re.compile(
    r"^(?:"
    r"photos?\s+(?:from|de|du|del|da|van|aus)\s+\d{4}"
    r"|fotos?\s+(?:von|aus|de|del|da|uit)\s+\d{4}"
    r"|foto(?:'s)?\s+(?:uit|del|di)\s+\d{4}"
    r"|zdj[eę]cia\s+z\s+roku\s+\d{4}"
    r"|bilder\s+aus\s+\d{4}"
    r"|foton\s+fr[åa]n\s+\d{4}"
    r"|fotky\s+z\s+roku\s+\d{4}"
    r"|фото\s+за\s+\d{4}(?:\s+год)?"
    r"|\d{4}\s*年の写真"
    r"|\d{4}年的照片"
    r"|\d{4}년\s*사진"
    r"|\d{4}\s+yılına\s+ait\s+fotoğraflar"
    r"|\d{4}"
    r")$",
    re.IGNORECASE,
)

_TRASH_FOLDERS = {
    "trash", "bin", "corbeille", "papierkorb", "cestino", "papelera",
    "lixeira", "prullenbak", "kosz", "корзина", "ゴミ箱", "回收站", "垃圾桶",
    "çöp kutusu", "papperskorg", "koš",
}
_ARCHIVE_FOLDERS = {
    "archive", "archives", "archiv", "archivio", "archivo", "archief",
    "arquivo", "archiwum", "архив", "アーカイブ", "归档", "보관함",
}
_SYSTEM_FOLDERS = _TRASH_FOLDERS | _ARCHIVE_FOLDERS | {
    "google photos", "google fotos", "google photo", "zdjęcia google",
    "google фото", "google フォト", "google 相册", "google 포토",
    "photos", "takeout", "print subscriptions", "failed videos",
}

# Multilingual edited suffixes appended by Google Photos before extension (optionally before (1)).
_EDITED_RE = re.compile(
    r"^(?P<stem>.+?)"
    r"(?:-edited|-modifi[eé]|-bearbeitet|-modificato|-editado|-bewerkt|"
    r"-edytowane|-измен[её]нный|-編集済み|-已编辑|-수정됨|-düzenlendi|"
    r"-redigerad|-upraveno)"
    r"(?P<num>\(\d+\))?$",
    re.IGNORECASE,
)

# Numbered duplicate pattern: IMG_001(1).jpg -> base=IMG_001, num=(1), ext=.jpg
_NUMBERED_MEDIA_RE = re.compile(r"^(?P<stem>.+?)(?P<num>\(\d+\))(?P<ext>\.[^.]+)$")
_NUMBERED_JSON_END_RE = re.compile(r"\(\d+\)\.json$", re.IGNORECASE)


def _get_cached_zip(
    container: Path, zf_cache: Optional[Dict[Path, zipfile.ZipFile]]
) -> Tuple[zipfile.ZipFile, bool]:
    """Return (ZipFile, should_close). Reuses handle from zf_cache when provided."""
    if zf_cache is not None:
        zf = zf_cache.get(container)
        if zf is None:
            zf = zipfile.ZipFile(container, "r")
            zf_cache[container] = zf
        return zf, False
    return zipfile.ZipFile(container, "r"), True


@dataclass(frozen=True)
class ArchiveEntry:
    """Reference to a single file inside a ZIP archive or on disk."""

    container: Path
    member: str          # path inside zip, or relative path from root folder
    size: int
    is_zip: bool
    crc32: Optional[int] = None

    def read_bytes(
        self,
        *,
        zf_cache: Optional[Dict[Path, zipfile.ZipFile]] = None,
        max_bytes: Optional[int] = None,
    ) -> bytes:
        if max_bytes is not None and self.size > max_bytes:
            raise ValueError(f"Entry exceeds max_bytes ({self.size} > {max_bytes})")
        if self.is_zip:
            zf, should_close = _get_cached_zip(self.container, zf_cache)
            try:
                with zf.open(self.member, "r") as src:
                    if max_bytes is not None:
                        data = src.read(max_bytes + 1)
                        if len(data) > max_bytes:
                            raise ValueError(f"Entry exceeds max_bytes ({max_bytes})")
                        return data
                    return src.read()
            finally:
                if should_close:
                    zf.close()
        p = self.container / self.member
        if max_bytes is not None:
            with open(p, "rb") as src:
                data = src.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ValueError(f"File exceeds max_bytes ({max_bytes})")
                return data
        return p.read_bytes()

    def extract_to(
        self,
        target: Path,
        *,
        zf_cache: Optional[Dict[Path, zipfile.ZipFile]] = None,
    ) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        if self.is_zip:
            zf, should_close = _get_cached_zip(self.container, zf_cache)
            try:
                with zf.open(self.member, "r") as src, open(target, "wb") as dst:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        dst.write(chunk)
            finally:
                if should_close:
                    zf.close()
        else:
            src_path = self.container / self.member
            with open(src_path, "rb") as src, open(target, "wb") as dst:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    dst.write(chunk)
        return target


@dataclass
class TakeoutMetadata:
    taken_timestamp: Optional[float] = None
    description: str = ""
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    is_favorite: bool = False
    is_archived: bool = False
    is_trashed: bool = False
    has_json: bool = False


@dataclass
class TakeoutMediaItem:
    item_id: str
    filename: str
    entry: ArchiveEntry
    motion_entry: Optional[ArchiveEntry] = None
    metadata: TakeoutMetadata = field(default_factory=TakeoutMetadata)
    albums: Set[str] = field(default_factory=set)
    is_edited: bool = False
    logical_folder: str = ""


@dataclass
class TakeoutScanSummary:
    items: List[TakeoutMediaItem]
    archives_scanned: int
    total_media: int
    total_videos: int
    live_photos_paired: int
    albums: Dict[str, int]
    json_matched: int
    json_missing: int
    dates_restored: int
    gps_restored: int
    favorites_count: int
    archived_count: int
    trashed_skipped: int
    edited_skipped: int
    total_bytes: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "archives_scanned": self.archives_scanned,
            "total_media": self.total_media,
            "total_videos": self.total_videos,
            "live_photos_paired": self.live_photos_paired,
            "albums_count": len(self.albums),
            "albums": [
                {"name": name, "count": count}
                for name, count in sorted(self.albums.items(), key=lambda kv: kv[0].lower())
            ],
            "json_matched": self.json_matched,
            "json_missing": self.json_missing,
            "dates_restored": self.dates_restored,
            "gps_restored": self.gps_restored,
            "favorites_count": self.favorites_count,
            "archived_count": self.archived_count,
            "trashed_skipped": self.trashed_skipped,
            "edited_skipped": self.edited_skipped,
            "total_bytes": self.total_bytes,
        }


# Matches `Takeout`, `Takeout-2`, `Takeout 3`, and standard Google archive roots
# like `takeout-20240101T120000Z-001`.
_TAKEOUT_ROOT_RE = re.compile(r"^takeout(?:[-_\s][0-9A-Za-z]+)*$", re.IGNORECASE)
_GOOGLE_PHOTOS_ROOTS = {
    "google photos", "google fotos", "google photo", "zdjęcia google",
    "google фото", "google フォト", "google 相册", "google 포토",
}
_ALBUM_METADATA_FILES = {
    "metadata.json",
    "métadonnées.json",
    "metadaten.json",
    "metadati.json",
    "metadatos.json",
    "metadados.json",
    "metadane.json",
    "метаданные.json",
    "メタデータ.json",
    "元数据.json",
    "中繼資料.json",
    "메타데이터.json",
    "meta veriler.json",
}


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _clean_space(text: str) -> str:
    return re.sub(r"\s+", " ", _nfc(text)).strip()


def _normalize_member_path(raw: str) -> str:
    p = _nfc(raw).replace("\\", "/").lstrip("/")
    # Strip up to two leading Takeout roots (e.g. `takeout-20240101T120000Z-001/Takeout/`
    # or Safari auto-extracted `Takeout-2/`) and localized `Google Photos/`.
    parts = [seg for seg in p.split("/") if seg and seg != "."]
    for _ in range(2):
        if parts and _TAKEOUT_ROOT_RE.match(_clean_space(parts[0])):
            parts = parts[1:]
        else:
            break
    if parts and _clean_space(parts[0]).lower() in _GOOGLE_PHOTOS_ROOTS:
        parts = parts[1:]
    return "/".join(parts)


def _folder_classification(folder_name: str) -> Tuple[str, Optional[str]]:
    """Classify a Takeout subfolder as ('trash'|'archive'|'year'|'album'|'root', album_name)."""
    if not folder_name:
        return "root", None
    low = _clean_space(folder_name).lower()
    if low in _TRASH_FOLDERS:
        return "trash", None
    if low in _ARCHIVE_FOLDERS:
        return "archive", None
    if low in _SYSTEM_FOLDERS or _YEAR_FOLDER_RE.match(low):
        return "year", None
    return "album", _nfc(folder_name).strip()


def _parse_sidecar_json(raw_bytes: bytes) -> TakeoutMetadata:
    meta = TakeoutMetadata(has_json=True)
    try:
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return TakeoutMetadata(has_json=False)
    if not isinstance(data, dict):
        return TakeoutMetadata(has_json=False)

    taken = (data.get("photoTakenTime") or {}).get("timestamp")
    created = (data.get("creationTime") or {}).get("timestamp")
    for raw_ts in (taken, created):
        if raw_ts is not None:
            try:
                ts = float(raw_ts)
                if ts > 0:
                    meta.taken_timestamp = ts
                    break
            except (TypeError, ValueError):
                pass

    desc = data.get("description")
    if isinstance(desc, str) and desc.strip():
        meta.description = desc.strip()

    for geo_key in ("geoData", "geoDataExif"):
        geo = data.get(geo_key) or {}
        if isinstance(geo, dict):
            lat = geo.get("latitude")
            lon = geo.get("longitude")
            try:
                lat_f, lon_f = float(lat), float(lon)
                if not (lat_f == 0.0 and lon_f == 0.0):
                    meta.latitude = lat_f
                    meta.longitude = lon_f
                    break
            except (TypeError, ValueError):
                pass

    meta.is_favorite = bool(data.get("favorited", False))
    meta.is_archived = bool(data.get("archived", False))
    meta.is_trashed = bool(data.get("trashed", False))
    return meta


def _collect_entries(
    paths: Sequence[Path],
    zf_cache: Optional[Dict[Path, zipfile.ZipFile]] = None,
) -> Tuple[List[Tuple[str, ArchiveEntry]], int]:
    """Walk all ZIP files and/or directories and return (normalized_path, ArchiveEntry) list."""
    entries: List[Tuple[str, ArchiveEntry]] = []
    archives_count = 0

    zip_files: List[Path] = []
    plain_dirs: List[Path] = []

    for p in paths:
        p = Path(p)
        try:
            if not p.exists():
                continue
            is_file = p.is_file()
            is_dir = p.is_dir()
        except OSError:
            continue
        if is_file and p.suffix.lower() == ".zip":
            zip_files.append(p.resolve())
        elif is_dir:
            zips_inside: List[Path] = []
            subdirs_inside: List[Path] = []
            try:
                for child in sorted(p.iterdir()):
                    if child.name.startswith(".") or child.name == "__MACOSX":
                        continue
                    try:
                        if child.is_file() and child.suffix.lower() == ".zip":
                            zips_inside.append(child.resolve())
                        elif child.is_dir():
                            subdirs_inside.append(child.resolve())
                    except OSError:
                        continue
            except OSError:
                continue
            if zips_inside:
                zip_files.extend(zips_inside)
                # Also scan extracted Takeout subdirectories sitting alongside ZIPs.
                for sd in subdirs_inside:
                    if _TAKEOUT_ROOT_RE.match(_clean_space(sd.name)) or _clean_space(sd.name).lower() in _GOOGLE_PHOTOS_ROOTS:
                        plain_dirs.append(sd)
            else:
                plain_dirs.append(p.resolve())

    for zp in sorted(set(zip_files)):
        archives_count += 1
        try:
            zf, should_close = _get_cached_zip(zp, zf_cache)
            try:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    name = Path(info.filename).name
                    if not name or name.startswith(".") or "__MACOSX" in info.filename:
                        continue
                    norm = _normalize_member_path(info.filename)
                    entries.append((
                        norm,
                        ArchiveEntry(
                            container=zp,
                            member=info.filename,
                            size=info.file_size,
                            is_zip=True,
                            crc32=info.CRC,
                        ),
                    ))
            finally:
                if should_close:
                    zf.close()
        except (zipfile.BadZipFile, OSError) as e:
            log.warning("Skipping corrupt/unreadable zip %s: %s", zp, e)

    seen_files: Set[Path] = set()
    for root in sorted(set(plain_dirs)):
        archives_count += 1
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and d != "__MACOSX"
            )
            base = Path(dirpath)
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                fp = base / fname
                try:
                    if not fp.is_file():
                        continue
                    resolved_fp = fp.resolve()
                    if resolved_fp in seen_files:
                        continue
                    seen_files.add(resolved_fp)
                    size = fp.stat().st_size
                except OSError:
                    continue
                rel = fp.relative_to(root).as_posix()
                norm = _normalize_member_path(rel)
                entries.append((
                    norm,
                    ArchiveEntry(container=root, member=rel, size=size, is_zip=False),
                ))

    return entries, archives_count


def _find_sidecar(
    filename: str,
    folder_jsons: Dict[str, ArchiveEntry],
) -> Optional[ArchiveEntry]:
    """Match a media filename against JSON sidecars in the same logical folder."""
    if not folder_jsons:
        return None

    low = _nfc(filename).lower()

    # 1) Direct exact patterns (legacy + new supplemental-metadata).
    for cand in (
        f"{low}.json",
        f"{low}.supplemental-metadata.json",
        f"{low}.supplemental-metadat.json",
    ):
        if cand in folder_jsons:
            return folder_jsons[cand]

    # 2) Numbered duplicates: IMG_001(1).jpg -> IMG_001.jpg(1).json / .supplemental-metadata(1).json
    # Also handles combined 46-char truncation + (1) suffix (e.g. long_name_....j(1).json).
    m_num = _NUMBERED_MEDIA_RE.match(low)
    if m_num:
        base_with_ext = f"{m_num.group('stem')}{m_num.group('ext')}"
        num = m_num.group("num")
        for cand in (
            f"{base_with_ext}{num}.json",
            f"{base_with_ext}.supplemental-metadata{num}.json",
            f"{base_with_ext}.suppl{num}.json",
        ):
            if cand in folder_jsons:
                return folder_jsons[cand]
        for full in (f"{base_with_ext}.supplemental-metadata", base_with_ext):
            if len(full) > 46:
                trunc_num = f"{full[:46]}{num}.json"
                if trunc_num in folder_jsons:
                    return folder_jsons[trunc_num]
                trunc_short = f"{full[: 46 - len(num)]}{num}.json"
                if trunc_short in folder_jsons:
                    return folder_jsons[trunc_short]
        prefix_len = min(len(base_with_ext), 36)
        for jname, jentry in folder_jsons.items():
            if jname.endswith(f"{num}.json") and jname.startswith(base_with_ext[:prefix_len]):
                return jentry

    # 3) Google 46-character truncation rule (both filename.json and supplemental-metadata).
    for full in (f"{low}.supplemental-metadata", low):
        if len(full) > 46:
            trunc = f"{full[:46]}.json"
            if trunc in folder_jsons:
                return folder_jsons[trunc]

    # Prefix match for partial supplemental suffixes (.suppl.json, .s.json, etc.)
    # Guard against stealing a numbered duplicate's sidecar (e.g. img.jpg.suppl(1).json).
    prefix_suppl = f"{low}.s"
    for jname, jentry in folder_jsons.items():
        if (
            jname.startswith(prefix_suppl)
            and jname.endswith(".json")
            and not _NUMBERED_JSON_END_RE.search(jname)
        ):
            return jentry

    # 4) Edited variant: inherit original's JSON if present.
    stem = Path(low).stem
    ext = Path(low).suffix
    m_ed = _EDITED_RE.match(stem)
    if m_ed:
        num = m_ed.group("num") or ""
        orig_name = f"{m_ed.group('stem')}{num}{ext}"
        found = _find_sidecar(orig_name, folder_jsons)
        if found is not None:
            return found

    # 5) Cross-extension fallback (e.g. IMG_1234.HEIC paired with IMG_1234.JPG.json
    #    or IMG_1234.PNG paired with IMG_1234.JPG.supplemental-metadata.json).
    stem_dot = f"{stem}."
    for jname, jentry in folder_jsons.items():
        if (
            not jname.startswith(stem_dot)
            or not jname.endswith(".json")
            or _NUMBERED_JSON_END_RE.search(jname)
        ):
            continue
        rest = jname[len(stem_dot):]
        alt_ext = "." + rest.split(".", 1)[0]
        if alt_ext in MEDIA_EXTS and alt_ext != ext:
            return jentry

    return None


def _is_edited_filename(filename: str) -> Tuple[bool, str]:
    """Return (is_edited, canonical_original_filename_lower)."""
    p = Path(_nfc(filename))
    m = _EDITED_RE.match(p.stem)
    if not m:
        return False, _nfc(filename).lower()
    num = m.group("num") or ""
    return True, f"{m.group('stem')}{num}{p.suffix}".lower()


def _safe_read_sidecar(
    sidecar: ArchiveEntry,
    zf_cache: Dict[Path, zipfile.ZipFile],
) -> TakeoutMetadata:
    try:
        raw = sidecar.read_bytes(zf_cache=zf_cache, max_bytes=MAX_SIDECAR_JSON_BYTES)
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, OSError, ValueError) as e:
        log.warning("Skipping unreadable Takeout JSON sidecar %s: %s", sidecar.member, e)
        return TakeoutMetadata(has_json=False)
    return _parse_sidecar_json(raw)


def scan_takeout(
    paths: Sequence[Path],
    *,
    edited_mode: str = "both",  # "both" | "edited-only" | "original-only"
    include_trash: bool = False,
) -> TakeoutScanSummary:
    """Index Google Takeout archives/folders and return a complete scan summary."""
    zf_cache: Dict[Path, zipfile.ZipFile] = {}
    try:
        return _scan_takeout_with_cache(
            paths,
            zf_cache=zf_cache,
            edited_mode=edited_mode,
            include_trash=include_trash,
        )
    finally:
        for zf in zf_cache.values():
            try:
                zf.close()
            except Exception:  # noqa: BLE001
                pass


def _scan_takeout_with_cache(
    paths: Sequence[Path],
    *,
    zf_cache: Dict[Path, zipfile.ZipFile],
    edited_mode: str,
    include_trash: bool,
) -> TakeoutScanSummary:
    raw_entries, archives_scanned = _collect_entries(paths, zf_cache=zf_cache)

    # Group JSON sidecars and media by logical parent folder.
    jsons_by_folder: Dict[str, Dict[str, ArchiveEntry]] = {}
    album_titles_by_folder: Dict[str, str] = {}
    media_by_folder: Dict[str, List[Tuple[str, ArchiveEntry]]] = {}

    for norm_path, entry in raw_entries:
        parts = norm_path.split("/")
        folder = "/".join(parts[:-1])
        fname = parts[-1]
        ext = Path(fname).suffix.lower()

        if ext == ".json":
            low_name = _nfc(fname).lower()
            if low_name in _ALBUM_METADATA_FILES and folder:
                try:
                    raw = entry.read_bytes(zf_cache=zf_cache, max_bytes=MAX_SIDECAR_JSON_BYTES)
                    adata = json.loads(raw.decode("utf-8", errors="replace"))
                    title = (adata.get("title") or "").strip() if isinstance(adata, dict) else ""
                    if title:
                        album_titles_by_folder[folder] = title
                except Exception:  # noqa: BLE001
                    pass
            else:
                jsons_by_folder.setdefault(folder, {})[low_name] = entry
        elif ext in MEDIA_EXTS:
            media_by_folder.setdefault(folder, []).append((fname, entry))

    trashed_skipped = 0
    edited_skipped = 0

    buckets: Dict[Tuple[str, int], List[TakeoutMediaItem]] = {}

    for folder, media_list in sorted(media_by_folder.items()):
        top_folder = folder.split("/")[-1] if folder else ""
        kind, inferred_album = _folder_classification(top_folder)
        if kind == "trash" and not include_trash:
            trashed_skipped += len(media_list)
            continue
        album_name = album_titles_by_folder.get(folder) if kind == "album" else None
        if kind == "album" and not album_name:
            album_name = inferred_album

        folder_jsons = jsons_by_folder.get(folder, {})

        # Pre-filter by edited_mode and trash metadata before Live Photo pairing so
        # edited-only still keeps its motion companion and trashed stills don't swallow videos.
        edited_originals: Set[str] = set()
        for fname, _ in media_list:
            is_ed, orig_low = _is_edited_filename(fname)
            if is_ed:
                edited_originals.add(orig_low)

        kept_entries: List[Tuple[str, ArchiveEntry, bool, TakeoutMetadata]] = []
        stills_by_stem: Dict[str, List[str]] = {}
        videos_by_stem: Dict[str, List[Tuple[str, ArchiveEntry]]] = {}

        for fname, entry in media_list:
            is_ed, orig_low = _is_edited_filename(fname)
            if edited_mode == "original-only" and is_ed:
                edited_skipped += 1
                continue
            if edited_mode == "edited-only" and not is_ed and fname.lower() in edited_originals:
                edited_skipped += 1
                continue

            sidecar = _find_sidecar(fname, folder_jsons)
            meta = _safe_read_sidecar(sidecar, zf_cache) if sidecar else TakeoutMetadata()
            if kind == "archive":
                meta.is_archived = True
            if meta.is_trashed and not include_trash:
                trashed_skipped += 1
                continue

            kept_entries.append((fname, entry, is_ed, meta))
            ext = Path(fname).suffix.lower()
            stem_low = Path(_nfc(fname)).stem.lower()
            orig_stem_low = Path(orig_low).stem.lower()
            if ext in LIVE_STILL_EXTS:
                stills_by_stem.setdefault(stem_low, []).append(fname.lower())
                if is_ed and orig_stem_low != stem_low:
                    stills_by_stem.setdefault(orig_stem_low, []).append(fname.lower())
            elif ext in LIVE_VIDEO_EXTS:
                videos_by_stem.setdefault(stem_low, []).append((fname, entry))

        # Pair motion videos only with kept stills.
        paired_video_names: Set[str] = set()
        motion_for_still: Dict[str, ArchiveEntry] = {}
        for stem_low, still_names in stills_by_stem.items():
            vids = videos_by_stem.get(stem_low)
            if not vids:
                continue
            small_vids = [(vn, ve) for vn, ve in vids if 0 < ve.size <= MAX_LIVE_MOTION_BYTES]
            if not small_vids:
                continue
            motion_name, motion_entry = small_vids[0]
            target_still = next((sn for sn in still_names if sn not in motion_for_still), None)
            if target_still is not None:
                paired_video_names.add(motion_name.lower())
                motion_for_still[target_still] = motion_entry

        for fname, entry, is_ed, meta in kept_entries:
            if fname.lower() in paired_video_names:
                continue

            motion_entry = motion_for_still.get(fname.lower())
            bkey = (fname.lower(), entry.size)
            bucket = buckets.setdefault(bkey, [])
            matched_existing: Optional[TakeoutMediaItem] = None
            for cand in bucket:
                if (
                    cand.entry.crc32 is not None
                    and entry.crc32 is not None
                    and cand.entry.crc32 != entry.crc32
                ):
                    continue
                t1 = cand.metadata.taken_timestamp
                t2 = meta.taken_timestamp
                if t1 is None or t2 is None or abs(t1 - t2) <= 2.0:
                    matched_existing = cand
                    break

            if matched_existing is not None:
                if album_name:
                    matched_existing.albums.add(album_name)
                was_archived = matched_existing.metadata.is_archived or meta.is_archived
                was_fav = matched_existing.metadata.is_favorite or meta.is_favorite
                if not matched_existing.metadata.has_json and meta.has_json:
                    matched_existing.metadata = meta
                matched_existing.metadata.is_archived = was_archived
                matched_existing.metadata.is_favorite = was_fav
                if matched_existing.motion_entry is None and motion_entry is not None:
                    matched_existing.motion_entry = motion_entry
                continue

            ts_bucket = int(meta.taken_timestamp) if meta.taken_timestamp else 0
            crc_part = entry.crc32 if entry.crc32 is not None else 0
            dedup_raw = f"{fname.lower()}|{entry.size}|{crc_part}|{ts_bucket}|{len(bucket)}"
            item_id = hashlib.sha1(
                dedup_raw.encode("utf-8", errors="surrogateescape")
            ).hexdigest()[:20]
            albums_set: Set[str] = {album_name} if album_name else set()
            bucket.append(
                TakeoutMediaItem(
                    item_id=item_id,
                    filename=fname,
                    entry=entry,
                    motion_entry=motion_entry,
                    metadata=meta,
                    albums=albums_set,
                    is_edited=is_ed,
                    logical_folder=folder,
                )
            )

    items = [it for bucket in buckets.values() for it in bucket]
    albums_counts: Dict[str, int] = {}
    total_videos = 0
    live_photos_paired = 0
    json_matched = 0
    json_missing = 0
    dates_restored = 0
    gps_restored = 0
    favorites_count = 0
    archived_count = 0
    total_bytes = 0

    for it in items:
        ext = Path(it.filename).suffix.lower()
        if ext in VIDEO_EXTS:
            total_videos += 1
        if it.motion_entry is not None:
            live_photos_paired += 1
        if it.metadata.has_json:
            json_matched += 1
        else:
            json_missing += 1
        if it.metadata.taken_timestamp is not None:
            dates_restored += 1
        if it.metadata.latitude is not None and it.metadata.longitude is not None:
            gps_restored += 1
        if it.metadata.is_favorite:
            favorites_count += 1
        if it.metadata.is_archived:
            archived_count += 1
        total_bytes += it.entry.size + (it.motion_entry.size if it.motion_entry else 0)
        for alb in it.albums:
            albums_counts[alb] = albums_counts.get(alb, 0) + 1

    return TakeoutScanSummary(
        items=items,
        archives_scanned=archives_scanned,
        total_media=len(items),
        total_videos=total_videos,
        live_photos_paired=live_photos_paired,
        albums=albums_counts,
        json_matched=json_matched,
        json_missing=json_missing,
        dates_restored=dates_restored,
        gps_restored=gps_restored,
        favorites_count=favorites_count,
        archived_count=archived_count,
        trashed_skipped=trashed_skipped,
        edited_skipped=edited_skipped,
        total_bytes=total_bytes,
    )
