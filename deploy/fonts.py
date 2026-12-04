"""User-uploaded fonts, installed where fontconfig expects system fonts.

Every uploaded file is written to ``FONT_DIR`` (``/usr/local/share/fonts`` by
default), which ``/etc/fonts/fonts.conf`` already lists as a system font
directory. fontconfig scans that tree *recursively*, so a folder upload keeps
its directory structure and every file in it still takes effect. ``fc-cache``
is refreshed afterwards so that

* Chrome (the PNG rasterizer) picks the fonts up for the next render,
* fontconfig resolves the PSD's PostScript name to them, which is what psd2svg's
  text conversion and font embedding rely on.

A JSON index next to the fonts records the metadata the UI shows. The index is
the source of truth for "what did we import", so a container restart keeps the
list as long as the font directory is on a volume.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath

from fontTools.ttLib import TTCollection, TTFont

from psd2svg.core.font_weights import opentype_to_fontconfig_weight

logger = logging.getLogger("psd2svg.fonts")

# fontconfig reads system fonts from here (see /etc/fonts/fonts.conf).
FONT_DIR = Path(os.environ.get("PSD2SVG_FONT_DIR", "/usr/local/share/fonts"))
INDEX_PATH = FONT_DIR / "psd2svg-fonts.json"

ALLOWED_SUFFIXES = {".ttf", ".otf", ".ttc", ".otc", ".woff", ".woff2"}
MAX_FONT_BYTES = int(float(os.environ.get("PSD2SVG_MAX_FONT_MB", "64")) * 1024 * 1024)
# A folder upload is many files in one request; keep the batch bounded.
MAX_BATCH_FILES = int(os.environ.get("PSD2SVG_MAX_FONT_BATCH", "500"))

# Keep unicode letters (Chinese folder/font names are common); only strip
# path separators, control characters and shell-hostile symbols.
_FONT_NAME_RE = re.compile(r"[^\w.\-\u4e00-\u9fff]+", re.UNICODE)
# Segments we never allow in an uploaded relative path.
_BAD_SEGMENTS = {"", ".", ".."}

# name table ids: 1 = family, 2 = subfamily, 4 = full name, 6 = PostScript name
_NAME_FAMILY = 1
_NAME_SUBFAMILY = 2
_NAME_FULL = 4
_NAME_POSTSCRIPT = 6


def font_dir_writable() -> bool:
    try:
        FONT_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=FONT_DIR, prefix=".wtest"):
            return True
    except OSError:
        return False


def _read_index() -> list[dict]:
    try:
        raw = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return raw if isinstance(raw, list) else []


def _write_index(entries: list[dict]) -> None:
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = INDEX_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(INDEX_PATH)


def _decode_name(record) -> str:
    try:
        return str(record.toUnicode()).strip()
    except Exception:  # noqa: BLE001 - broken name records are common
        return ""


def _describe_face(ttfont) -> dict:
    """Pull the names a user recognises out of one font face."""
    names: dict[int, str] = {}
    try:
        table = ttfont["name"]
    except KeyError:
        table = None
    if table is not None:
        # Prefer the Windows/Unicode English record, then any Unicode record.
        for preferred in ((3, 1, 0x409), (1, 0, 0)):
            for name_id in (
                _NAME_FAMILY,
                _NAME_SUBFAMILY,
                _NAME_FULL,
                _NAME_POSTSCRIPT,
            ):
                if name_id in names:
                    continue
                for rec in table.names:
                    if rec.nameID != name_id:
                        continue
                    if (rec.platformID, rec.platEncID, rec.langID) != preferred:
                        continue
                    value = _decode_name(rec)
                    if value:
                        names[name_id] = value
                        break
        for name_id in (_NAME_FAMILY, _NAME_SUBFAMILY, _NAME_FULL, _NAME_POSTSCRIPT):
            if name_id in names:
                continue
            for rec in table.names:
                if rec.nameID == name_id:
                    value = _decode_name(rec)
                    if value:
                        names[name_id] = value
                        break

    weight = 400
    try:
        os2 = ttfont["OS/2"]
        weight = int(getattr(os2, "usWeightClass", 400) or 400)
    except KeyError:
        pass
    italic = False
    try:
        italic = bool(ttfont["head"].macStyle & 0b10)
    except (KeyError, AttributeError):
        pass

    return {
        "family": names.get(_NAME_FAMILY, ""),
        "subfamily": names.get(_NAME_SUBFAMILY, ""),
        "full_name": names.get(_NAME_FULL, ""),
        "postscript_name": names.get(_NAME_POSTSCRIPT, ""),
        "weight": weight,
        "italic": italic,
    }


def _read_font_metadata(path: Path) -> list[dict]:
    """Describe every face in a font file (a .ttc holds several)."""
    faces: list[dict] = []
    try:
        if path.suffix.lower() in {".ttc", ".otc"}:
            collection = TTCollection(str(path), lazy=True)
            try:
                for font in collection.fonts:
                    faces.append(_describe_face(font))
            finally:
                collection.close()
        else:
            font = TTFont(str(path), lazy=True, fontNumber=0)
            try:
                faces.append(_describe_face(font))
            finally:
                font.close()
    except Exception as exc:  # noqa: BLE001 - report, don't crash the import
        raise ValueError(f"无法解析字体文件（{exc}）") from exc
    return faces


def refresh_cache() -> None:
    """Rebuild fontconfig's cache so new files take effect immediately."""
    try:
        subprocess.run(
            ["fc-cache", "-f", str(FONT_DIR)],
            check=False,
            capture_output=True,
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError):
        logger.warning("fc-cache failed; new fonts may not be picked up", exc_info=True)


def sanitize_relative_path(relative_path: str) -> str:
    """Normalise an upload's relative path, keeping its folder structure.

    A browser folder upload sends ``sub/dir/file.ttf``; anything absolute, with
    ``..``, with a backslash or with characters that are awkward in a shell are
    rejected outright instead of being silently rewritten.
    """
    raw = (relative_path or "").replace("\\", "/").strip()
    if not raw:
        raise ValueError("缺少文件名")
    if raw.startswith("/"):
        raise ValueError(f"不接受绝对路径：{relative_path}")

    parts = PurePosixPath(raw).parts
    if any(part in _BAD_SEGMENTS or part.startswith(".") for part in parts):
        raise ValueError(f"路径不合法：{relative_path}")

    safe_parts: list[str] = []
    for part in parts:
        cleaned = _FONT_NAME_RE.sub("_", part).strip("._-")
        if not cleaned:
            raise ValueError(f"路径不合法：{relative_path}")
        safe_parts.append(cleaned[:120])
    return "/".join(safe_parts)


def _existing_by_hash(entries: list[dict]) -> dict[str, dict]:
    return {entry.get("sha256", ""): entry for entry in entries if entry.get("sha256")}


def _unique_target(relative_path: str, digest: str) -> Path:
    """Pick a destination that never overwrites a *different* existing file."""
    target = FONT_DIR / relative_path
    if target.exists():
        target = target.with_name(f"{target.stem}-{digest[:8]}{target.suffix}")
    return target


def install_font(data: bytes, relative_path: str) -> dict:
    """Validate, store and register one uploaded font file.

    ``relative_path`` may contain folders; they are created under ``FONT_DIR``
    so a folder upload keeps its structure (fontconfig scans recursively).

    Raises:
        ValueError: the file is not a usable font, or the path is rejected.
    """
    safe_path = sanitize_relative_path(relative_path)
    suffix = PurePosixPath(safe_path).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise ValueError(
            f"不支持的字体格式 {suffix or '(无扩展名)'}；"
            f"支持 {', '.join(sorted(ALLOWED_SUFFIXES))}"
        )
    if len(data) == 0:
        raise ValueError("文件是空的")
    if MAX_FONT_BYTES and len(data) > MAX_FONT_BYTES:
        raise ValueError(f"字体文件超过上限 {MAX_FONT_BYTES // (1024 * 1024)} MB")

    digest = hashlib.sha256(data).hexdigest()
    entries = _read_index()
    known = _existing_by_hash(entries)
    if digest in known:
        existing = dict(known[digest])
        existing["duplicate"] = True
        return existing

    FONT_DIR.mkdir(parents=True, exist_ok=True)
    target = _unique_target(safe_path, digest)
    target.parent.mkdir(parents=True, exist_ok=True)

    tmp = target.with_name(f".{target.name}.part")
    tmp.write_bytes(data)
    tmp.replace(target)

    def _fail(message: str) -> ValueError:
        target.unlink(missing_ok=True)
        return ValueError(message)

    try:
        faces = _read_font_metadata(target)
    except ValueError:
        raise _fail("无法解析字体文件") from None
    if not faces:
        raise _fail("字体文件里没有可用的字形")

    primary = faces[0]
    entry = {
        "id": digest[:16],
        "sha256": digest,
        "filename": target.relative_to(FONT_DIR).as_posix(),
        "original_name": relative_path,
        "folder": str(PurePosixPath(target.relative_to(FONT_DIR)).parent),
        "size": len(data),
        "uploaded": time.time(),
        "family": primary["family"] or Path(target).stem,
        "postscript_names": sorted(
            {f["postscript_name"] for f in faces if f.get("postscript_name")}
        ),
        "faces": faces,
    }
    entries.append(entry)
    _write_index(entries)
    # fc-cache is batched by the caller for multi-file uploads.
    logger.info(
        "Installed font %s (%s, %d face(s)) as %s",
        entry["family"],
        ", ".join(entry["postscript_names"]) or "no PS name",
        len(faces),
        target,
    )
    return entry


def install_batch(files: list[tuple[str, bytes]]) -> tuple[list[dict], list[dict]]:
    """Install many fonts, refreshing the font cache only once at the end.

    Returns ``(installed, errors)``; each error is ``{"name", "error"}``.
    """
    installed: list[dict] = []
    errors: list[dict] = []
    for name, data in files:
        try:
            installed.append(install_font(data, name))
        except ValueError as exc:
            errors.append({"name": name, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - report, don't abort the batch
            logger.exception("Font install failed for %s", name)
            errors.append({"name": name, "error": str(exc)})
    if installed:
        refresh_cache()
    return installed, errors


def list_fonts() -> list[dict]:
    """Imported fonts, newest first, with files that vanished dropped."""
    entries = _read_index()
    alive = []
    for entry in entries:
        name = entry.get("filename")
        if name and (FONT_DIR / name).is_file():
            alive.append(entry)
    if len(alive) != len(entries):
        _write_index(alive)
    return sorted(alive, key=lambda e: e.get("uploaded", 0), reverse=True)


def folders() -> list[dict]:
    """Imported fonts grouped by the folder they were uploaded into."""
    groups: dict[str, dict] = {}
    for entry in list_fonts():
        folder = entry.get("folder") or "."
        group = groups.setdefault(
            folder, {"folder": folder, "count": 0, "size": 0, "ids": []}
        )
        group["count"] += 1
        group["size"] += int(entry.get("size") or 0)
        group["ids"].append(entry["id"])
    return sorted(groups.values(), key=lambda g: (g["folder"] != ".", g["folder"]))


def _prune_empty_dirs(start: Path) -> None:
    """Remove directories left empty by a deletion, never touching FONT_DIR."""
    current = start
    while True:
        try:
            if current == FONT_DIR or FONT_DIR not in current.parents:
                return
            current.rmdir()  # raises OSError when not empty
        except OSError:
            return
        current = current.parent


def delete_font(font_id: str) -> bool:
    """Remove one imported font and drop it from the cache."""
    entries = _read_index()
    kept, removed = [], None
    for entry in entries:
        if entry.get("id") == font_id:
            removed = entry
        else:
            kept.append(entry)
    if removed is None:
        return False
    path = FONT_DIR / removed.get("filename", "")
    try:
        path.unlink(missing_ok=True)
        _prune_empty_dirs(path.parent)
    except OSError:
        logger.warning("Could not delete %s", path, exc_info=True)
    _write_index(kept)
    refresh_cache()
    return True


def delete_folder(folder: str) -> int:
    """Remove every font imported into one folder; returns how many were deleted."""
    entries = _read_index()
    keep, doomed = [], []
    for entry in entries:
        (doomed if (entry.get("folder") or ".") == folder else keep).append(entry)
    if not doomed:
        return 0
    parents = set()
    for entry in doomed:
        path = FONT_DIR / entry.get("filename", "")
        parents.add(path.parent)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not delete %s", path, exc_info=True)
    for parent in parents:
        _prune_empty_dirs(parent)
    _write_index(keep)
    refresh_cache()
    return len(doomed)


def font_mapping() -> dict[str, dict]:
    """PostScript name -> family, for psd2svg's ``font_mapping`` parameter.

    A PSD stores PostScript names; when fontconfig knows the font it will find
    it by itself, but installing it here also makes the mapping explicit so the
    SVG keeps the real family name instead of the PostScript one.

    ``weight`` must be on psd2svg's fontconfig scale (0-215, 80 = Regular), while
    ``OS/2.usWeightClass`` is the OpenType 1-1000 scale.
    """
    mapping: dict[str, dict] = {}
    for entry in list_fonts():
        for face in entry.get("faces", []):
            ps = face.get("postscript_name")
            family = face.get("family")
            if not ps or not family:
                continue
            try:
                weight = float(
                    opentype_to_fontconfig_weight(int(face.get("weight") or 400))
                )
            except Exception:  # noqa: BLE001 - never fail a conversion over this
                weight = 80.0
            mapping[ps] = {
                "family": family,
                "style": face.get("subfamily") or "Regular",
                "weight": weight,
            }
    return mapping


def stats() -> dict:
    entries = list_fonts()
    return {
        "font_dir": str(FONT_DIR),
        "writable": font_dir_writable(),
        "count": len(entries),
        "families": len({e.get("family") for e in entries if e.get("family")}),
        "total_size": sum(int(e.get("size") or 0) for e in entries),
        "max_font_mb": MAX_FONT_BYTES / (1024 * 1024) if MAX_FONT_BYTES else None,
        "max_batch_files": MAX_BATCH_FILES,
    }


def system_font_count() -> int:
    """How many fonts fontconfig can see right now."""
    try:
        out = subprocess.run(
            ["fc-list"], check=False, capture_output=True, timeout=60
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    return len({line.split(b":", 1)[0] for line in out.splitlines() if line.strip()})


def installed_postscript_names() -> set[str]:
    """Every PostScript name fontconfig currently knows about."""
    try:
        out = subprocess.run(
            ["fc-list", "--format", "%{postscriptname}\n"],
            check=False,
            capture_output=True,
            timeout=120,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {
        line.strip()
        for line in out.decode("utf-8", "replace").splitlines()
        if line.strip()
    }


def family_for(postscript_name: str) -> str:
    """Best-effort family name for a PostScript name (for display only)."""
    try:
        out = subprocess.run(
            ["fc-match", "--format", "%{family[0]}", postscript_name],
            check=False,
            capture_output=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.decode("utf-8", "replace").strip()


def resolve_families(postscript_names: list[str]) -> dict[str, dict]:
    """Tell the UI which of the PSD's fonts this server can actually draw.

    ``fc-list --format %{postscriptname}`` lists what is installed, so a match
    is an exact answer instead of a guess about fontconfig substitutions.
    """
    names = sorted({name for name in postscript_names if name})
    if not names:
        return {}
    installed = installed_postscript_names()
    imported = {
        name: entry
        for entry in list_fonts()
        for name in entry.get("postscript_names", [])
    }
    result: dict[str, dict] = {}
    for name in names:
        entry = imported.get(name)
        result[name] = {
            "family": (entry or {}).get("family") or family_for(name),
            "available": name in installed,
            "imported": bool(entry),
        }
    return result
