"""Ledger files -> SQLite (+ FTS5).

Reads every ledger file under the ledger directory: `.ndjson`, `.ndjson.xz`, `.ndjson.gz`
(and the `.jsonl` spellings). A snapshot carries one record per release; a delta carries changed
records plus an optional `removals` list. Both are the same shape, so a delta is just another file
in order.

Rules:

- A release already in the database with the SAME file list is updated in place: the mutable
  fields (title, categories, added_at, page_url, ids, selective_allowed) take the new values and
  the file rows are left alone.
- A release whose file list DIFFERS for one info hash is reported as a conflict and NOT
  overwritten: the file list is part of the info dict, so it cannot change for that hash.
- `removals` deletes the release together with its files, episodes, health, slice intent and
  FTS row.
- Health (seeders/peers/grabs) is loaded from the catalogue snapshot every run: it changes
  minute to minute and never belongs in the ledger.
- Every file path of every release is indexed. There is no per-release limit on indexed paths.
"""
from __future__ import annotations

import gzip
import json
import lzma
import pathlib
import re
import sqlite3
import time

from . import records
from .config import Config

LEDGER_SUFFIXES = (".ndjson", ".ndjson.xz", ".ndjson.gz", ".jsonl", ".jsonl.xz", ".jsonl.gz")
EDITION_DATE = re.compile(r"(\d{4})[-_]?(\d{2})[-_]?(\d{2})")

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS releases (
  rel_id      INTEGER PRIMARY KEY,
  info_hash   TEXT NOT NULL UNIQUE,
  tracker     TEXT NOT NULL,
  site_id     TEXT NOT NULL,
  title       TEXT NOT NULL,
  info_name   TEXT,
  added_at    INTEGER,
  size        INTEGER NOT NULL,
  size_feed   INTEGER,
  cat_parent  TEXT,
  cat_site    TEXT,
  imdb        TEXT,
  tmdb        TEXT,
  page_url    TEXT,
  file_count  INTEGER NOT NULL,
  media_count INTEGER NOT NULL,
  selective_allowed INTEGER NOT NULL DEFAULT 1,
  private     INTEGER NOT NULL DEFAULT 0,
  piece_length INTEGER,
  source_tag  TEXT,
  first_seen  INTEGER,
  UNIQUE (tracker, site_id)
);
CREATE INDEX IF NOT EXISTS idx_rel_added ON releases(added_at DESC);
CREATE INDEX IF NOT EXISTS idx_rel_site  ON releases(tracker, site_id);
CREATE INDEX IF NOT EXISTS idx_rel_hash  ON releases(info_hash);

CREATE TABLE IF NOT EXISTS files (
  rel_id    INTEGER NOT NULL,
  idx       INTEGER NOT NULL,
  path      TEXT NOT NULL,
  size      INTEGER NOT NULL,
  ext       TEXT,
  kind      TEXT,
  PRIMARY KEY (rel_id, idx)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_files_path ON files(path);

CREATE TABLE IF NOT EXISTS episodes (
  rel_id  INTEGER NOT NULL,
  season  INTEGER NOT NULL,
  episode INTEGER NOT NULL,
  path    TEXT NOT NULL,
  size    INTEGER,
  PRIMARY KEY (rel_id, season, episode, path)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS health (
  info_hash TEXT PRIMARY KEY,
  seeders INTEGER, peers INTEGER, grabs INTEGER,
  refreshed_at INTEGER
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS pending_slice (
  info_hash  TEXT NOT NULL,
  season     INTEGER NOT NULL,
  site_id    TEXT,
  created_at INTEGER NOT NULL,
  applied    INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (info_hash, season)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);

CREATE VIRTUAL TABLE IF NOT EXISTS releases_fts USING fts5(
  title, files_text, tokenize = 'unicode61 remove_diacritics 2'
);
"""


def connect(path: pathlib.Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


# ------------------------------------------------------------------ ledger reading
def _open_ledger(path: pathlib.Path):
    if path.name.endswith(".xz"):
        return lzma.open(path, "rt", encoding="utf-8")
    if path.name.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8")
    return path.open("r", encoding="utf-8")


def iter_ledger(path: pathlib.Path, errors: list | None = None):
    with _open_ledger(path) as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError as e:
                if errors is None:
                    raise
                errors.append(f"{path.name}:{n}: bad json: {e}")


def ledger_files(cfg: Config) -> list[pathlib.Path]:
    """Every ledger file under the ledger directory, applied in edition order.

    A delta is only meaningful after the snapshot it was cut from, so files sort by the date in
    their name first (snapshot before delta on the same day), then by name.
    """
    if not cfg.ledger_dir.exists():
        return []
    # the fetch chunks live under ledger/chunks and are working files, not editions
    chunks = cfg.chunks_dir
    found = [p for p in cfg.ledger_dir.rglob("*")
             if p.is_file() and p.name.endswith(LEDGER_SUFFIXES) and chunks not in p.parents]

    def order(p: pathlib.Path):
        m = EDITION_DATE.search(p.name)
        date = (m.group(1), m.group(2), m.group(3)) if m else ("0000", "00", "00")
        low = p.name.lower()
        # PROTOCOL names the snapshot `index-YYYY-MM-DD.ndjson.xz`; accept both spellings so a
        # same-day snapshot always lands before its delta
        rank = 0 if ("snapshot" in low or low.startswith("index-")) else 1 if "delta" in low else 2
        # rank first: EVERY snapshot applies before ANY delta, then each in date order. A delta
        # dated before its snapshot must not be undone by a later snapshot that resurrects removals.
        return (rank, date, p.name)

    return sorted(found, key=order)


# ------------------------------------------------------------------ ingest
def _delete_release(con: sqlite3.Connection, info_hash: str) -> bool:
    row = con.execute("SELECT rel_id FROM releases WHERE info_hash=?", (info_hash,)).fetchone()
    if not row:
        return False
    rel_id = row["rel_id"]
    con.execute("DELETE FROM files WHERE rel_id=?", (rel_id,))
    con.execute("DELETE FROM episodes WHERE rel_id=?", (rel_id,))
    con.execute("DELETE FROM releases_fts WHERE rowid=?", (rel_id,))
    con.execute("DELETE FROM health WHERE info_hash=?", (info_hash,))
    con.execute("DELETE FROM pending_slice WHERE info_hash=?", (info_hash,))
    con.execute("DELETE FROM releases WHERE rel_id=?", (rel_id,))
    return True


def _upsert_fts(con: sqlite3.Connection, rel_id: int, title: str, paths: list[str]) -> None:
    con.execute("DELETE FROM releases_fts WHERE rowid=?", (rel_id,))
    con.execute("INSERT INTO releases_fts (rowid, title, files_text) VALUES (?,?,?)",
                (rel_id, records.normalise_text(title or ""), records.normalise_text(" ".join(paths))))


def _insert_release(con: sqlite3.Connection, rec: dict) -> int:
    files = records.payload(rec["files"])
    parent, child = records.categories_of(rec.get("categories") or [])
    cur = con.execute(
        """INSERT INTO releases (info_hash, tracker, site_id, title, info_name, added_at,
               size, cat_parent, cat_site, imdb, tmdb, page_url, file_count, media_count,
               selective_allowed, private, piece_length, source_tag, first_seen)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rec["info_hash"], rec["tracker"], rec["site_id"], rec["title"], rec.get("info_name"),
         rec.get("added_at"), sum(s for _, s in files), parent, child, rec.get("imdb"),
         rec.get("tmdb"), rec.get("page_url"), len(files), 0,
         1 if rec.get("selective_allowed") else 0, int(rec.get("private") or 0),
         rec.get("piece_length"), rec.get("source_tag"),
         rec.get("seen_at") or int(time.time())))
    rel_id = cur.lastrowid

    media = 0
    epi_rows = []
    for idx, (path, size) in enumerate(files):
        ext, kind = records.classify(path)
        if kind in ("video", "audio"):
            media += 1
        con.execute("INSERT OR REPLACE INTO files (rel_id, idx, path, size, ext, kind) "
                    "VALUES (?,?,?,?,?,?)", (rel_id, idx, path, size, ext, kind))
        if kind in ("video", "audio"):
            for season, ep in records.episodes_of(path, rec.get("title") or ""):
                epi_rows.append((rel_id, season, ep, path, size))
    if epi_rows:
        con.executemany("INSERT OR IGNORE INTO episodes (rel_id, season, episode, path, size) "
                        "VALUES (?,?,?,?,?)", epi_rows)
    con.execute("UPDATE releases SET media_count=? WHERE rel_id=?", (media, rel_id))
    _upsert_fts(con, rel_id, rec["title"], [p for p, _ in files])
    return rel_id


def _update_release(con: sqlite3.Connection, rel_id: int, rec: dict) -> None:
    """Same info hash, same file list: refresh the mutable fields and the FTS row."""
    parent, child = records.categories_of(rec.get("categories") or [])
    con.execute(
        """UPDATE releases SET title=?, info_name=?, added_at=?, cat_parent=?, cat_site=?,
               imdb=?, tmdb=?, page_url=?, selective_allowed=?, source_tag=?, private=?,
               piece_length=?
           WHERE rel_id=?""",
        (rec["title"], rec.get("info_name"), rec.get("added_at"), parent, child,
         rec.get("imdb"), rec.get("tmdb"), rec.get("page_url"),
         1 if rec.get("selective_allowed") else 0, rec.get("source_tag"),
         int(rec.get("private") or 0), rec.get("piece_length"), rel_id))
    rows = con.execute("SELECT path FROM files WHERE rel_id=? ORDER BY idx", (rel_id,)).fetchall()
    _upsert_fts(con, rel_id, rec["title"], [r["path"] for r in rows])


def ingest(con: sqlite3.Connection, files: list[pathlib.Path], rebuild: bool = False) -> dict:
    if rebuild:
        con.executescript(
            "DROP TABLE IF EXISTS releases_fts; DROP TABLE IF EXISTS files;"
            "DROP TABLE IF EXISTS episodes; DROP TABLE IF EXISTS releases;"
            "DROP TABLE IF EXISTS health; DROP TABLE IF EXISTS pending_slice;")
        con.executescript(SCHEMA)

    known = {r["info_hash"]: r["rel_id"]
             for r in con.execute("SELECT info_hash, rel_id FROM releases")}
    stats = {"records": 0, "inserted": 0, "updated": 0, "unchanged": 0,
             "conflicts": 0, "removed": 0, "files": 0, "episodes": 0, "skipped": 0}
    conflicts: list[tuple] = []
    errors: list[str] = []

    for path in files:
        for rec in iter_ledger(path, errors):
            before_stats, before_conflicts, before_known = dict(stats), len(conflicts), dict(known)
            con.execute("SAVEPOINT rec")
            try:
                _ingest_record(con, rec, known, stats, conflicts)
            except Exception as e:  # noqa: BLE001 — one bad record must not lose the file
                # a record is all-or-nothing: a malformed release must not keep its removals, and
                # the counters and the in-memory index must not keep what the database rolled back
                con.execute("ROLLBACK TO rec")
                con.execute("RELEASE rec")
                stats.clear()
                stats.update(before_stats)
                del conflicts[before_conflicts:]
                known.clear()
                known.update(before_known)
                errors.append(f"{path.name}: {type(e).__name__}: {e}")
            else:
                con.execute("RELEASE rec")
        # commit per ledger file: a crash later does not roll back what this file already added
        con.commit()

    stats["skipped"] = len(errors)
    con.commit()
    return {"stats": stats, "conflicts": conflicts, "errors": errors[:50]}


def _ingest_record(con: sqlite3.Connection, rec: dict, known: dict, stats: dict,
                   conflicts: list[tuple]) -> None:
    schema = rec.get("schema")
    if schema and schema != records.SCHEMA:
        raise ValueError(f"unsupported record schema {schema!r} (this build understands {records.SCHEMA})")
    removals = rec.get("removals")
    if removals:
        for ih in removals:
            if _delete_release(con, ih):
                known.pop(ih, None)
                stats["removed"] += 1
        if rec.get("info_hash") is None:
            return
    stats["records"] += 1
    ih = rec["info_hash"]
    if ih in known:
        rel_id = known[ih]
        stored = con.execute(
            "SELECT file_count, size, title, info_name, added_at, cat_parent, cat_site, imdb, "
            "tmdb, page_url, selective_allowed, source_tag, private, piece_length "
            "FROM releases WHERE rel_id=?", (rel_id,)).fetchone()
        payload = records.payload(rec["files"])
        stored_paths = sorted(r["path"] for r in con.execute(
            "SELECT path FROM files WHERE rel_id=?", (rel_id,)))
        payload_paths = sorted(p for p, _ in payload)
        stored_sizes = sorted(tuple(r) for r in con.execute(
            "SELECT path, size FROM files WHERE rel_id=?", (rel_id,)))
        # identity is the PATH LIST (and its sizes), not just a count and a total: a different
        # list under one info hash is a conflict, reported and not applied
        if stored_paths != payload_paths or stored_sizes != sorted(tuple(p) for p in payload):
            stats["conflicts"] += 1
            conflicts.append((ih, rec.get("site_id"), len(stored_paths), len(payload_paths)))
            return
        parent, child = records.categories_of(rec.get("categories") or [])
        want = (rec.get("title"), rec.get("info_name"), rec.get("added_at"), parent, child,
                rec.get("imdb"), rec.get("tmdb"), rec.get("page_url"),
                1 if rec.get("selective_allowed") else 0, rec.get("source_tag"),
                int(rec.get("private") or 0), rec.get("piece_length"))
        have = (stored["title"], stored["info_name"], stored["added_at"], stored["cat_parent"],
                stored["cat_site"], stored["imdb"], stored["tmdb"], stored["page_url"],
                stored["selective_allowed"], stored["source_tag"], stored["private"],
                stored["piece_length"])
        if have == want:
            stats["unchanged"] += 1
            return
        _update_release(con, rel_id, rec)
        stats["updated"] += 1
        return

    rel_id = _insert_release(con, rec)
    known[ih] = rel_id
    stats["inserted"] += 1
    stats["files"] += con.execute("SELECT COUNT(*) FROM files WHERE rel_id=?",
                                  (rel_id,)).fetchone()[0]
    stats["episodes"] += con.execute("SELECT COUNT(*) FROM episodes WHERE rel_id=?",
                                     (rel_id,)).fetchone()[0]

def refresh_health(con: sqlite3.Connection, catalogue_files: list[pathlib.Path]) -> int:
    now = int(time.time())
    for path in catalogue_files:
        if not path.exists():
            continue
        # catalogue-<tracker>.json: scope every update by the tracker it came from
        tracker = (path.name[len("catalogue-"):-len(".json")]
                   if path.name.startswith("catalogue-") and path.name.endswith(".json") else None)
        for item in json.loads(path.read_text()):
            attrs = item.get("attrs") or {}

            def first(k):
                v = attrs.get(k)
                return v[0] if v else None

            sid = str(item.get("site_id"))
            tq = " AND tracker=?" if tracker else ""
            tp = (tracker,) if tracker else ()
            con.execute(f"UPDATE releases SET size_feed=? WHERE site_id=?{tq}",
                        (int(first("size") or 0), sid) + tp)
            con.execute(f"""UPDATE health SET seeders=?, peers=?, grabs=?, refreshed_at=?
                            WHERE info_hash = (SELECT info_hash FROM releases WHERE site_id=?{tq})""",
                        (int(first("seeders") or 0), int(first("peers") or 0),
                         int(first("grabs") or 0), now, sid) + tp)
            con.execute(f"""INSERT OR IGNORE INTO health (info_hash, seeders, peers, grabs,
                                                           refreshed_at)
                            SELECT info_hash, ?, ?, ?, ? FROM releases WHERE site_id=?{tq}""",
                        (int(first("seeders") or 0), int(first("peers") or 0),
                         int(first("grabs") or 0), now, sid) + tp)
    # a health row for a release that is gone is stale: drop it with the release
    con.execute("DELETE FROM health WHERE info_hash NOT IN (SELECT info_hash FROM releases)")
    con.commit()
    return con.execute("SELECT COUNT(*) FROM health").fetchone()[0]


def run_build(cfg: Config, rebuild: bool = False, log=print) -> dict:
    con = connect(cfg.db)
    t0 = time.time()
    files = ledger_files(cfg)
    res = ingest(con, files, rebuild=rebuild)
    catalogues = sorted(cfg.ledger_dir.glob("catalogue-*.json"))
    n_health = refresh_health(con, catalogues)
    con.execute("INSERT OR REPLACE INTO meta (k,v) VALUES ('last_build', ?)", (str(int(time.time())),))
    cur = con.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()
    if cur and cur["v"] != records.SCHEMA:
        log(f"  WARNING: this db was built with {cur['v']}, the code expects {records.SCHEMA}")
    con.execute("INSERT OR REPLACE INTO meta (k,v) VALUES ('schema_version', ?)", (records.SCHEMA,))
    con.commit()
    tot = con.execute("SELECT COUNT(*) FROM releases").fetchone()[0]
    fcount = con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    packs = con.execute("SELECT COUNT(*) FROM releases WHERE media_count>1").fetchone()[0]
    size = con.execute("SELECT COALESCE(SUM(size),0) FROM releases").fetchone()[0]
    con.close()
    s = res["stats"]
    log(f"ledger files: {len(files)} | records {s['records']} | inserted {s['inserted']} "
        f"| updated {s['updated']} | unchanged {s['unchanged']} | removed {s['removed']} "
        f"| conflicts {s['conflicts']} | skipped {s['skipped']}")
    if res.get("errors"):
        log(f"  SKIPPED records: {res['errors'][:5]}")
    if res["conflicts"]:
        log(f"  CONFLICTS (same info hash, different file list): {res['conflicts'][:10]}")
    log(f"db: {tot:,} releases ({packs:,} multi-media), {fcount:,} files, {size/1e12:.2f} TB, "
        f"health {n_health:,}, build {time.time()-t0:.1f}s")
    return {"releases": tot, "files": fcount, "packs": packs, "bytes": size,
            "health": n_health, "conflicts": s["conflicts"], "removed": s["removed"],
            "updated": s["updated"], "inserted": s["inserted"], "skipped": s["skipped"],
            "errors": res.get("errors") or []}
