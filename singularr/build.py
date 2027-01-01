"""Ledger NDJSON -> SQLite (+ FTS5).

Idempotent. A release already in the database is skipped; a release whose file list differs
from the stored one is reported and NOT overwritten (a file list is immutable for a given info
hash, so a difference means a broken ledger, not an edit). Health (seeders/peers/grabs) comes
from the catalogue snapshot on every run, because it changes minute to minute and never
belongs in the ledger.
"""
from __future__ import annotations

import json
import pathlib
import sqlite3
import time

from . import records
from .config import Config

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


def ingest(con: sqlite3.Connection, chunks_dir: pathlib.Path, rebuild: bool = False) -> dict:
    if rebuild:
        con.executescript(
            "DROP TABLE IF EXISTS releases_fts; DROP TABLE IF EXISTS files;"
            "DROP TABLE IF EXISTS episodes; DROP TABLE IF EXISTS releases;"
            "DROP TABLE IF EXISTS health;")
        con.executescript(SCHEMA)

    known = {r["info_hash"]: r["rel_id"] for r in con.execute("SELECT info_hash, rel_id FROM releases")}
    stats = {"records": 0, "inserted": 0, "skipped": 0, "conflicts": 0, "files": 0, "episodes": 0}
    conflicts: list[tuple] = []

    for chunk in sorted(chunks_dir.glob("*.ndjson")):
        with chunk.open() as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                stats["records"] += 1
                ih = rec["info_hash"]
                if ih in known:
                    stats["skipped"] += 1
                    stored = con.execute("SELECT file_count, size FROM releases WHERE rel_id=?",
                                         (known[ih],)).fetchone()
                    if stored and (stored["file_count"] != rec["file_count"] or stored["size"] != rec["size"]):
                        stats["conflicts"] += 1
                        conflicts.append((ih, rec.get("site_id"), stored["file_count"], rec["file_count"]))
                    continue

                files = records.payload(rec["files"])
                parent, child = records.categories_of(rec.get("categories") or [])
                size_payload = sum(s for _, s in files)
                cur = con.execute(
                    """INSERT INTO releases (info_hash, tracker, site_id, title, info_name, added_at,
                           size, cat_parent, cat_site, imdb, tmdb, page_url, file_count, media_count,
                           selective_allowed, private, piece_length, source_tag, first_seen)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (ih, rec["tracker"], rec["site_id"], rec["title"], rec.get("info_name"),
                     rec.get("added_at"), size_payload, parent, child, rec.get("imdb"),
                     rec.get("tmdb"), rec.get("page_url"), len(files), 0,
                     1 if rec.get("selective_allowed") else 0, int(rec.get("private") or 0),
                     rec.get("piece_length"), rec.get("source_tag"), rec.get("seen_at")))
                rel_id = cur.lastrowid
                known[ih] = rel_id
                stats["inserted"] += 1

                media = 0
                epi_rows = []
                for idx, (path, size) in enumerate(files):
                    ext, kind = records.classify(path)
                    if kind in ("video", "audio"):
                        media += 1
                    con.execute("INSERT OR REPLACE INTO files (rel_id, idx, path, size, ext, kind) "
                                "VALUES (?,?,?,?,?,?)", (rel_id, idx, path, size, ext, kind))
                    stats["files"] += 1
                    if kind in ("video", "audio"):
                        for season, ep in records.episodes_of(path, rec.get("title") or ""):
                            epi_rows.append((rel_id, season, ep, path, size))
                if epi_rows:
                    con.executemany("INSERT OR IGNORE INTO episodes (rel_id, season, episode, path, size) "
                                    "VALUES (?,?,?,?,?)", epi_rows)
                    stats["episodes"] += len(epi_rows)
                con.execute("UPDATE releases SET media_count=? WHERE rel_id=?", (media, rel_id))
                con.execute("INSERT INTO releases_fts (rowid, title, files_text) VALUES (?,?,?)",
                            (rel_id, records.normalise_text(rec["title"] or ""),
                             records.normalise_text(" ".join(p for p, _ in files[:400]))))

    con.commit()
    return {"stats": stats, "conflicts": conflicts}


def refresh_health(con: sqlite3.Connection, catalogue_files: list[pathlib.Path]) -> int:
    now = int(time.time())
    for path in catalogue_files:
        if not path.exists():
            continue
        for item in json.loads(path.read_text()):
            attrs = item.get("attrs") or {}

            def first(k):
                v = attrs.get(k)
                return v[0] if v else None

            sid = str(item.get("site_id"))
            con.execute("""UPDATE releases SET size_feed=? WHERE site_id=?""",
                        (int(first("size") or 0), sid))
            con.execute("""UPDATE health SET seeders=?, peers=?, grabs=?, refreshed_at=?
                           WHERE info_hash = (SELECT info_hash FROM releases WHERE site_id=?)""",
                        (int(first("seeders") or 0), int(first("peers") or 0),
                         int(first("grabs") or 0), now, sid))
            con.execute("""INSERT OR IGNORE INTO health (info_hash, seeders, peers, grabs, refreshed_at)
                           SELECT info_hash, ?, ?, ?, ? FROM releases WHERE site_id=?""",
                        (int(first("seeders") or 0), int(first("peers") or 0),
                         int(first("grabs") or 0), now, sid))
    con.commit()
    return con.execute("SELECT COUNT(*) FROM health").fetchone()[0]


def run_build(cfg: Config, rebuild: bool = False, log=print) -> dict:
    con = connect(cfg.db)
    t0 = time.time()
    res = ingest(con, cfg.chunks_dir, rebuild=rebuild)
    catalogues = sorted(cfg.ledger_dir.glob("catalogue-*.json"))
    n_health = refresh_health(con, catalogues)
    con.execute("INSERT OR REPLACE INTO meta (k,v) VALUES ('last_build', ?)", (str(int(time.time())),))
    con.commit()
    tot = con.execute("SELECT COUNT(*) FROM releases").fetchone()[0]
    fcount = con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    packs = con.execute("SELECT COUNT(*) FROM releases WHERE media_count>1").fetchone()[0]
    size = con.execute("SELECT COALESCE(SUM(size),0) FROM releases").fetchone()[0]
    con.close()
    s = res["stats"]
    log(f"ledger: {s['records']} records | inserted {s['inserted']} | skipped {s['skipped']} "
        f"| conflicts {s['conflicts']} | files {s['files']:,} | episode rows {s['episodes']:,}")
    if res["conflicts"]:
        log(f"  CONFLICTS (same info hash, different file list): {res['conflicts'][:10]}")
    log(f"db: {tot:,} releases ({packs:,} multi-media), {fcount:,} files, {size/1e12:.2f} TB, "
        f"health {n_health:,}, build {time.time()-t0:.1f}s")
    return {"releases": tot, "files": fcount, "packs": packs, "bytes": size,
            "health": n_health, "conflicts": s["conflicts"]}
