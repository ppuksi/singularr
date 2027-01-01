"""Ledger records: the shape a tracker publishes and the client stores."""
from __future__ import annotations

import re

SCHEMA = "singularr/1"

MEDIA_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".m2ts", ".mov", ".wmv", ".mpg", ".mpeg", ".webm"}
AUDIO_EXT = {".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".ac3", ".dts", ".mka"}
SUB_EXT = {".srt", ".ass", ".ssa", ".sub", ".vtt", ".idx", ".sup"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
PAD_PREFIX = ".pad/"

SE_RE = re.compile(r"[Ss](\d{1,2})[Ee](\d{1,3})")
X_RE = re.compile(r"\b(\d{1,2})x(\d{1,2})\b")
ANIME_RE = re.compile(r"(?:^|[\s\-–]) (\d{2,3})(?:[\s\[])")
SEASON_DIR_RE = re.compile(r"^(?:[Ss]eason[ .]?)?(\d{1,2})$|^S(\d{1,2})$", re.I)
CAT_PARENT = ("2", "3", "4", "5", "7")


def is_pad(path: str) -> bool:
    """BEP-47 zero-fill padding. Not payload: it never counts as a file or as a byte."""
    return path.startswith(PAD_PREFIX)


def classify(path: str) -> tuple[str, str]:
    lower = path.lower()
    ext = "." + lower.rsplit(".", 1)[-1] if "." in lower.rsplit("/", 1)[-1] else ""
    if ext in MEDIA_EXT:
        kind = "video"
    elif ext in AUDIO_EXT:
        kind = "audio"
    elif ext in SUB_EXT:
        kind = "subtitle"
    elif ext == ".nfo":
        kind = "nfo"
    elif ext in IMAGE_EXT:
        kind = "image"
    else:
        kind = "other"
    base = lower.rsplit("/", 1)[-1]
    # a whole word only: "Samples.mkv" / "high-sample-rate.mkv" are not samples
    stem_tokens = [tok for tok in base.rsplit(".", 1)[0].replace("_", ".").replace("-", ".").split(".")]
    if "sample" in stem_tokens or "/sample/" in lower:
        kind = "sample"
    return ext, kind


def episodes_of(path: str, title: str = "") -> list[tuple[int, int]]:
    """(season, episode) a file name implies — S01E02, 1x02, or anime '- 07'."""
    base = path.rsplit("/", 1)[-1]
    out: list[tuple[int, int]] = []
    for m in SE_RE.finditer(base):
        out.append((int(m.group(1)), int(m.group(2))))
    if not out:
        for m in X_RE.finditer(base):
            out.append((int(m.group(1)), int(m.group(2))))
    if not out:
        m = ANIME_RE.search(base)
        if m:
            season = None
            if "/" in path:
                parent = path.rsplit("/", 2)[-2].strip()
                sm = SEASON_DIR_RE.match(parent)
                if sm:
                    season = int(sm.group(1) or sm.group(2))
            if season is None:
                tm = re.search(r"[Ss](\d{1,2})(?:\b|E)", title or "")
                season = int(tm.group(1)) if tm else 1
            out.append((season, int(m.group(1))))
    return sorted(set(out))


def normalise_text(s: str) -> str:
    """Flatten punctuation so `Wayne's` and `Waynes` index the same."""
    return re.sub(r"[^\w]+", " ", (s or "").replace("'", "").replace("’", "")).strip()


def payload(files: list[list]) -> list[list]:
    return [[p, s] for p, s in files if not is_pad(p)]


def categories_of(cats: list[str]) -> tuple[str | None, str | None]:
    """(parent bucket, tracker's own category id)."""
    parent = next((c for c in cats if c in {"2000", "3000", "4000", "5000", "7000"}
                   or (c[:1] in CAT_PARENT and len(c) <= 5)), cats[0] if cats else None)
    child = next((c for c in cats if c != parent), None)
    return parent, child


def build_record(tracker_name: str, site_id: str, feed_item: dict, parsed: dict) -> dict:
    files = payload(parsed["files"])
    media = [p for p, _ in files if classify(p)[1] in ("video", "audio")]
    parent, child = categories_of(feed_item.get("categories") or [])
    return {
        "schema": SCHEMA,
        "tracker": tracker_name,
        "site_id": site_id,
        "info_hash": parsed["info_hash"],
        "title": feed_item.get("title"),
        "info_name": parsed["info_name"],
        "added_at": feed_item.get("added_at"),
        "size": sum(s for _, s in files),
        "files": files,
        "file_count": len(files),
        "media_count": len(media),
        "categories": feed_item.get("categories") or [],
        "cat_parent": parent,
        "cat_site": child,
        "imdb": feed_item.get("imdb"),
        "tmdb": feed_item.get("tmdb"),
        "page_url": feed_item.get("page_url"),
        "private": parsed["private"],
        "piece_length": parsed["piece_length"],
        "source_tag": parsed.get("source_tag"),
        "selective_allowed": len(media) > 1,
    }
