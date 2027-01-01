"""Season slices: let Sonarr accept a multi-season pack, then download only the season it wanted.

Sonarr 4.x refuses a multi-season release outright (a permanent rejection) and Sonarr 5.x refuses
it for automatic search only. The arrs cannot be talked out of it, so the answer is rewritten on
the way out:

- `t=tvsearch&season=N` on a release whose `episodes` span several seasons returns a
  SINGLE-SEASON item: title with the season token fixed (`S01-S13` -> `S13`, `Complete` -> `S02`),
  `size` = that season's payload, guid `<tracker>-<site>-s<NN>`.
- that item's download link carries `&season=N&slice=1`; when the arr fetches it, an intent row
  goes into `pending_slice`.
- a watcher thread polls qBittorrent and, once the torrent exists, sets `filePrio` 0 on every
  other file and 1 on the wanted season's files, verifying on read-back.

Result: the arr treats a 135 GB S01-S13 pack as a normal S13 season pack and only that season's
bytes are downloaded.
"""
from __future__ import annotations

import re
import sqlite3
import threading
import time

from .config import Config

SEASON_SPAN = re.compile(r"\bS(\d{1,2})\s*[-–]\s*S?(\d{1,2})\b", re.I)
COMPLETE = re.compile(r"\b(tv\s*)?complete\b", re.I)
YEAR = re.compile(r"(?:^|[.\s_(\[])((?:19|20)\d{2})(?=[.\s_)\]])")


def _conn(cfg: Config) -> sqlite3.Connection:
    con = sqlite3.connect(cfg.db, timeout=20)
    con.row_factory = sqlite3.Row
    return con


def slice_title(title: str, season: int) -> str:
    """Rewrite a multi-season title into a single-season one the arr's parser accepts."""
    token = f"S{season:02d}"
    if SEASON_SPAN.search(title):
        return SEASON_SPAN.sub(token, title, count=1)
    if COMPLETE.search(title):
        return COMPLETE.sub(token, title, count=1)
    m = YEAR.search(title)
    if m:
        end = m.end()
        return f"{title[:end]}.{token}{title[end:]}"
    return f"{title}.{token}"


def seasons_of(cfg: Config, rel_id: int) -> list[dict]:
    """[{season, files, bytes}] from the episodes table, one entry per season."""
    con = _conn(cfg)
    try:
        rows = con.execute(
            """SELECT e.season AS season, COUNT(*) AS files, SUM(f.size) AS bytes
               FROM episodes e JOIN files f ON f.rel_id = e.rel_id AND f.path = e.path
               WHERE e.rel_id = ? GROUP BY e.season ORDER BY e.season""", (rel_id,)).fetchall()
        return [{"season": r["season"], "files": r["files"], "bytes": r["bytes"] or 0} for r in rows]
    finally:
        con.close()


def record_intent(cfg: Config, info_hash: str, season: int, site_id: str | None) -> None:
    """Record a slice intent. A season already applied stays applied (re-recording must not reset it)."""
    con = _conn(cfg)
    try:
        row = con.execute("SELECT applied FROM pending_slice WHERE info_hash=? AND season=?",
                          (info_hash, season)).fetchone()
        if row and row["applied"] == 1:
            con.execute("UPDATE pending_slice SET created_at=?, site_id=? WHERE info_hash=? AND season=?",
                        (int(time.time()), site_id, info_hash, season))
        else:
            con.execute("INSERT OR REPLACE INTO pending_slice "
                        "(info_hash, season, site_id, created_at, applied) VALUES (?,?,?,?,0)",
                        (info_hash, season, site_id, int(time.time())))
        con.commit()
    finally:
        con.close()


def season_paths(cfg: Config, rel_id: int, season: int) -> list[str]:
    con = _conn(cfg)
    try:
        return [r["path"] for r in con.execute(
            "SELECT DISTINCT path FROM episodes WHERE rel_id=? AND season=?", (rel_id, season))]
    finally:
        con.close()


def apply_slice(cfg: Config, qb, info_hash: str, seasons: list[int], rel_id: int, info_name: str) -> str:
    """Keep the files of EVERY requested season of this pack (multi-grab grows the selection).

    The kept set comes from the requested seasons, never from the client's current priorities:
    a freshly added torrent has priority 1 on all its files, so "keep what is already > 0" would
    keep everything."""
    qbfiles = qb.files(info_hash)
    if not qbfiles:
        return "no files yet"
    root = (info_name or "").rstrip("/")
    by_name: dict[str, dict] = {}
    for f in qbfiles:
        by_name.setdefault(f["name"], f)
        if root and f["name"].startswith(root + "/"):
            by_name.setdefault(f["name"][len(root) + 1:], f)

    want_paths: list[str] = []
    for seas in sorted(set(seasons)):
        for pth in season_paths(cfg, rel_id, seas):
            if pth not in want_paths:
                want_paths.append(pth)
    sel, missed = [], []
    for p in want_paths:
        f = by_name.get(p)
        if f is None:
            sfx = [x for x in qbfiles if x["name"].endswith("/" + p) or x["name"] == p]
            f = sfx[0] if len(sfx) == 1 else None
        if f is None:
            missed.append(p)
        else:
            sel.append(f["index"])
    if not sel:
        return f"no season files matched ({len(want_paths)} wanted)"

    all_ids = [f["index"] for f in qbfiles]
    sel = sorted(set(sel))
    qb.file_prio(info_hash, all_ids, 0)
    try:
        qb.file_prio(info_hash, sel, 1)
    except Exception:
        # the selection call failed after everything was zeroed: restore the files rather than
        # leave the torrent with every file at priority 0
        qb.file_prio(info_hash, all_ids, 1)
        raise
    check = {f["index"]: f["priority"] for f in qb.files(info_hash)}
    ok = all(check.get(i) == 1 for i in sel) and all(check.get(i) == 0 for i in all_ids if i not in sel)
    # "ok" only when every wanted path was matched AND the read-back is clean: an unmatched path
    # means the wanted episode was NOT enabled, so the intent must stay pending
    bad = (not ok) or bool(missed)
    head = "readback mismatch" if not ok else ("unmatched paths" if missed else "ok")
    return (f"{head}: seasons {sorted(set(seasons))} -> {len(sel)}/{len(all_ids)} files kept"
            + (f", {len(missed)} paths unmatched" if missed else ""))


def watch_once(cfg: Config, qb) -> int:
    """Apply every pending slice whose torrent is now in the client."""
    con = _conn(cfg)
    done = 0
    try:
        for row in con.execute("SELECT * FROM pending_slice WHERE applied=0 ORDER BY created_at").fetchall():
            if time.time() - row["created_at"] > 3600:
                con.execute("UPDATE pending_slice SET applied=-1 WHERE info_hash=? AND season=?",
                            (row["info_hash"], row["season"]))
                continue
            if not qb.torrents_by_hash(row["info_hash"]):
                continue
            rel = con.execute("SELECT rel_id, info_name FROM releases WHERE info_hash=?",
                              (row["info_hash"],)).fetchone()
            if not rel:
                continue
            # every season already applied for this pack stays kept (multi-grab grows it)
            done_seasons = [r["season"] for r in con.execute(
                "SELECT season FROM pending_slice WHERE info_hash=? AND applied=1", (row["info_hash"],))]
            seasons = sorted(set(done_seasons) | {row["season"]})
            try:
                status = apply_slice(cfg, qb, row["info_hash"], seasons, rel["rel_id"], rel["info_name"])
            except Exception as e:  # noqa: BLE001 — one row must not abort the whole pass
                status = f"error: {type(e).__name__}: {e}"
                con.commit()
            print(f"   slice {row['site_id']} s{row['season']}: {status}", flush=True)
            if status.startswith("ok"):
                con.execute("UPDATE pending_slice SET applied=1 WHERE info_hash=? AND season=?",
                            (row["info_hash"], row["season"]))
                con.commit()          # commit per row: a later failure cannot roll this back
                done += 1
        con.commit()
    finally:
        con.close()
    return done


def watcher(cfg: Config, stop: threading.Event, interval: float = 2.0) -> None:
    try:
        from .grab import _qb_from_cfg
        qb = _qb_from_cfg(cfg)
    except Exception as e:  # noqa: BLE001
        print(f"   slice watcher off: {e}", flush=True)
        return
    while not stop.is_set():
        try:
            watch_once(cfg, qb)
        except Exception as e:  # noqa: BLE001
            print(f"   slice watcher error: {type(e).__name__}: {e}", flush=True)
        stop.wait(interval)
