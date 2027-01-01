"""The service: Torznab shim + file-level API, served from the local index.

  /torznab/api?t=caps                          what this index offers
  /torznab/api?t=search&q=...                  release search over titles AND file paths
  /torznab/api?t=tvsearch&q=&season=&ep=       same, filtered through the episode table
  /torznab/api?t=movie&q=&year=&imdbid=        same, filtered by year/imdb/tmdb
  /torznab/api?t=get&id=<site_id>              .torrent passthrough to the tracker
  /api/search?q=...                            release matches + the matching FILE rows
  /api/files?hash=<info_hash>                  every file of one release
  POST /api/grab                               take only picked files (see grab.py)
  /api/stats                                   index size and freshness

Search is all this service does. The download bytes still come from the tracker, through the
user's own passkey, so announce, ratio and hit-and-run accounting stay untouched.
"""
from __future__ import annotations

import hmac
import html
import json
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import slices
from .config import Config
from .grab import CATEGORY as DEFAULT_CATEGORY, grab

CATS = [("2000", "Movies"), ("3000", "Audio"), ("4000", "PC"), ("5000", "TV"), ("7000", "Other")]
UA = "singularr/0.1"

_local_key: str | None = None
_lock = threading.Lock()


def key_ok(cfg: Config, given: str | None) -> bool:
    """Constant-time key check; an empty stored key never authorises anything."""
    want = local_key(cfg)
    if not want:
        return False
    try:                       # compare bytes: compare_digest raises TypeError on non-ASCII str
        return hmac.compare_digest(want.encode("utf-8"), (given or "").encode("utf-8"))
    except Exception:  # noqa: BLE001
        return False


def public_base(cfg: Config) -> str:
    """The address a client should call back. Config, never the request's Host header."""
    url = (getattr(cfg, "public_url", "") or "").strip().rstrip("/")
    if url:
        return url
    host = cfg.host if cfg.host not in ("", "0.0.0.0", "::") else "127.0.0.1"
    return f"http://{host}:{cfg.port}"


def local_key(cfg: Config) -> str:
    """Stable key for the local Torznab endpoint, so Prowlarr has something to send."""
    global _local_key
    if _local_key:
        return _local_key
    with _lock:
        if _local_key:
            return _local_key
        path = cfg.db.parent / "local_apikey.txt"
        if path.exists():
            _local_key = path.read_text().strip()
            try:
                if path.stat().st_mode & 0o077:
                    path.chmod(0o600)          # an existing key file may be world-readable
            except OSError:
                pass
        if not _local_key:                       # missing or empty file: mint a real key
            path.parent.mkdir(parents=True, exist_ok=True)
            _local_key = secrets.token_hex(24)
            path.write_text(_local_key)
            path.chmod(0o600)
        return _local_key


def db_conn(db_path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def tokens(q: str) -> list[str]:
    q = (q or "").replace("'", "").replace("’", "")
    return [t for t in re.split(r"[^\w]+", q.lower()) if t]


def fts_query(toks: list[str], mode: str = "AND") -> str:
    return f" {mode} ".join(f'"{t}"' for t in toks)


def xml_escape(s) -> str:
    return html.escape("" if s is None else str(s), quote=True)


def search_releases(db_path, q: str = "", cat: str | None = None, season: int | None = None,
                    episode: int | None = None, year: int | None = None,
                    imdbid: str | None = None, tmdbid: str | None = None,
                    limit: int = 50, offset: int = 0):
    con = db_conn(db_path)
    try:
        toks = tokens(q)
        params: list = []
        where: list[str] = []
        fts_join = ""
        rank = ""
        if toks:
            fts_join = "JOIN releases_fts ON releases_fts.rowid = r.rel_id"
            rank = ", bm25(releases_fts) AS rank"
            where.append("releases_fts MATCH ?")
            params.append(fts_query(toks, "AND"))
            if not con.execute("SELECT 1 FROM releases_fts WHERE releases_fts MATCH ? LIMIT 1",
                               (params[0],)).fetchone():
                params[0] = fts_query(toks, "OR")
        if cat:
            values = cat.split(",")
            where.append("r.cat_parent IN (%s)" % ",".join("?" * len(values)))
            params.extend(values)
        if year:
            where.append("r.title LIKE ?")
            params.append(f"%{year}%")
        if imdbid:
            where.append("r.imdb = ?")
            params.append(re.sub(r"\D", "", imdbid))
        if tmdbid:
            where.append("r.tmdb = ?")
            params.append(str(tmdbid))
        if season is not None and episode is not None:
            where.append("EXISTS (SELECT 1 FROM episodes e WHERE e.rel_id=r.rel_id AND e.season=? AND e.episode=?)")
            params.extend([int(season), int(episode)])
        elif season is not None:
            where.append("EXISTS (SELECT 1 FROM episodes e WHERE e.rel_id=r.rel_id AND e.season=?)")
            params.append(int(season))

        wsql = " AND ".join(where) if where else "1"
        order = "rank ASC" if toks else "r.added_at DESC"
        base = ("FROM releases r LEFT JOIN health h ON h.info_hash = r.info_hash "
                f"{fts_join} WHERE {wsql}")
        total = con.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
        rows = con.execute(
            f"SELECT r.*, h.seeders, h.peers, h.grabs{rank} {base} ORDER BY {order} LIMIT ? OFFSET ?",
            params + [limit, offset]).fetchall()
        return rows, total
    finally:
        con.close()


def item_xml(row, base_url: str, key: str, slice_season: int | None = None,
             slice_title: str | None = None, slice_size: int | None = None) -> str:
    dl = (f"{base_url}/torznab/api?t=get&id={xml_escape(row['site_id'])}"
          f"&tracker={xml_escape(row['tracker'] or '')}&apikey={key}")
    if slice_season is not None:
        dl += f"&season={slice_season}&slice=1"
    title = slice_title or row["title"]
    size = slice_size if slice_size is not None else row["size"]
    pub = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(row["added_at"] or 0))
    attrs = [("category", row["cat_parent"]), ("category", row["cat_site"]),
             ("size", size),
             ("seeders", row["seeders"] if row["seeders"] is not None else 0),
             ("peers", row["peers"] if row["peers"] is not None else 0),
             ("grabs", row["grabs"] if row["grabs"] is not None else 0),
             ("infohash", row["info_hash"])]
    if row["imdb"]:
        attrs.append(("imdb", row["imdb"]))
    if row["tmdb"]:
        attrs.append(("tmdbid", row["tmdb"]))
    attr_xml = "\n".join(
        f'                <torznab:attr name="{k}" value="{xml_escape(v)}" />'
        for k, v in attrs if v not in (None, ""))
    return f"""            <item>
                <title>{xml_escape(title)}</title>
                <guid isPermaLink="false">{xml_escape(row["tracker"])}-{xml_escape(row["site_id"])}{("-s%02d" % slice_season) if slice_season is not None else ""}</guid>
                <link>{xml_escape(dl)}</link>
                <comments>{xml_escape(row["page_url"])}</comments>
                <description>{xml_escape(title)}</description>
                <pubDate>{pub}</pubDate>
                <size>{size}</size>
                <enclosure url="{xml_escape(dl)}" length="{size}" type="application/x-bittorrent" />
{attr_xml}
            </item>"""


def rss(items: list[str], offset: int, total: int, port: int, base: str | None = None) -> str:
    base = base or f"http://127.0.0.1:{port}"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed"
     xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">
  <channel>
    <title>Singularr</title>
    <description>Local file-level index</description>
    <link>{base}</link>
    <newznab:response offset="{offset}" total="{total}" />
{chr(10).join(items)}
  </channel>
</rss>
"""


def caps_xml(port: int, base: str | None = None) -> str:
    base = base or f"http://127.0.0.1:{port}"
    cats = "\n".join(f'                    <category id="{i}" name="{n}" />' for i, n in CATS)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<caps>
    <server version="1.0" title="Singularr" url="{base}" />
    <limits max="100" default="50" />
    <registration available="no" open="no" />
    <searching>
        <search available="yes" supportedParams="q,cat" />
        <tv-search available="yes" supportedParams="q,imdbid,tmdbid,tvdbid,season,ep,cat" />
        <movie-search available="yes" supportedParams="q,imdbid,tmdbid,year,cat" />
        <audio-search available="no" supportedParams="q" />
        <book-search available="no" supportedParams="q" />
    </searching>
    <categories>
{cats}
    </categories>
</caps>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "singularr/0.1"
    protocol_version = "HTTP/1.1"
    cfg: Config = None            # set by make_server()

    def log_message(self, fmt, *args):
        line = re.sub(r"(apikey=)[^&\s\"']+", r"\1<redacted>", fmt % args)
        print(f"  {self.address_string()} {line}", flush=True)

    # -- helpers
    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, indent=1, default=str).encode(), "application/json")

    # -- routing
    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        g = lambda k, d=None: (q.get(k) or [d])[0]

        if url.path in ("/api/stats", "/api/search", "/api/files"):
            if not key_ok(self.cfg, g("apikey", "") or self.headers.get("X-Api-Key", "")):
                return self._json({"ok": False, "error": "invalid apikey"}, 401)
        if url.path == "/api/stats":
            return self.api_stats()
        if url.path == "/api/search":
            return self.api_search(q)
        if url.path == "/api/files":
            return self.api_files(g("hash"))
        if url.path == "/torznab/api":
            if not key_ok(self.cfg, g("apikey", "")):
                return self._send(401, b'<error code="100" description="Invalid API key" />', "application/xml")
            t = g("t", "search")
            if t == "caps":
                return self._send(200, caps_xml(self.cfg.port, public_base(self.cfg)).encode(), "application/xml")
            if t == "get":
                return self.proxy_get(g("id"), g("tracker"), g("season"))
            if t in ("search", "tvsearch", "movie"):
                return self.torznab_search(t, g)
            return self._send(400, b'<error code="200" description="unsupported t" />', "application/xml")
        return self._send(404, b"not found", "text/plain")

    def do_POST(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        key = (q.get("apikey") or [""])[0] or self.headers.get("X-Api-Key", "")
        if not key_ok(self.cfg, key):
            return self._json({"ok": False, "error": "invalid apikey"}, 401)
        if url.path != "/api/grab":
            return self._json({"ok": False, "error": "unknown endpoint"}, 404)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1024 * 1024:
                return self._json({"ok": False, "error": "body too large"}, 413)
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception as e:  # noqa: BLE001
            return self._json({"ok": False, "error": f"bad json: {e}"}, 400)
        try:
            res = grab(self.cfg,
                       site_id=body.get("site_id"), info_hash=body.get("info_hash"),
                       tracker=body.get("tracker"),
                       picks=list(body.get("pick") or []),
                       exact_paths=list(body.get("paths") or []),
                       category=body.get("category") or DEFAULT_CATEGORY,
                       dry_run=bool(body.get("dry_run")),
                       force=bool(body.get("force")))
        except Exception as e:  # noqa: BLE001
            return self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)
        self._json(res, 200 if res.get("ok") else 400)

    # -- handlers
    def torznab_search(self, t: str, g):
        try:
            limit = max(1, min(100, int(g("limit", "50"))))
            offset = max(0, int(g("offset", "0")))
        except ValueError:
            limit, offset = 50, 0
        season = g("season")
        season_i = int(season) if season and season.isdigit() else None
        rows, total = search_releases(
            self.cfg.db, q=g("q", "") or "", cat=g("cat"),
            season=season_i,
            episode=int(g("ep")) if (g("ep") or "").isdigit() else None,
            year=int(g("year")) if (g("year") or "").isdigit() else None,
            imdbid=g("imdbid"), tmdbid=g("tmdbid"), limit=limit, offset=offset)
        base = public_base(self.cfg)
        key = local_key(self.cfg)
        items = []
        for r in rows:
            # a multi-season pack holding the season this query asks for is rewritten into a
            # single-season release so the arr can accept it (see slices.py)
            if t == "tvsearch" and season_i is not None and r["selective_allowed"]:
                seasons = slices.seasons_of(self.cfg, r["rel_id"])
                if len(seasons) > 1:
                    hit = next((x for x in seasons if x["season"] == season_i), None)
                    if hit:
                        items.append(item_xml(
                            r, base, key, slice_season=hit["season"],
                            slice_title=slices.slice_title(r["title"] or "", hit["season"]),
                            slice_size=hit["bytes"]))
                    continue  # a multi-season pack without that season is not an answer here
            items.append(item_xml(r, base, key))
        self._send(200, rss(items, offset, total, self.cfg.port, public_base(self.cfg)).encode(), "application/xml")

    def proxy_get(self, site_id: str | None, tracker_name: str | None, season: str | None = None):
        if not site_id or not site_id.isdigit():
            return self._send(400, b'<error code="200" description="missing id" />', "application/xml")
        con = db_conn(self.cfg.db)
        try:
            if tracker_name:
                rows = con.execute("SELECT tracker, info_hash, selective_allowed FROM releases "
                                   "WHERE site_id=? AND tracker=?", (site_id, tracker_name)).fetchall()
            else:
                rows = con.execute("SELECT tracker, info_hash, selective_allowed FROM releases "
                                   "WHERE site_id=?", (site_id,)).fetchall()
        finally:
            con.close()
        row = rows[0] if len(rows) == 1 else None
        name = tracker_name or (row["tracker"] if row else None)
        try:
            tracker = self.cfg.tracker(name)
        except SystemExit as e:
            return self._send(400, str(e).encode(), "text/plain")
        url = f"{tracker.torznab}?t=get&id={site_id}&apikey={tracker.api_key}"
        req = urllib.request.Request(url, headers={"User-Agent": UA})

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):   # a redirect is an error, not a new target
                return None

        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(req, timeout=90) as r:
                body = r.read()
                if season and season.isdigit() and row is not None:
                    # a slice intent needs the tracker's selective_allowed bit AND a season the
                    # pack actually holds: a slice is a partial grab like any other
                    con = db_conn(self.cfg.db)
                    rel = con.execute("SELECT rel_id, selective_allowed FROM releases WHERE info_hash=? "
                                      "LIMIT 1", (row["info_hash"],)).fetchone()
                    con.close()
                    held = sorted({s["season"] for s in slices.seasons_of(self.cfg, rel["rel_id"])}) if rel else []
                    if rel and rel["selective_allowed"] and int(season) in held:
                        slices.record_intent(self.cfg, row["info_hash"], int(season), site_id)
                        print(f"   slice intent: site={site_id} season={season}", flush=True)
                    else:
                        print(f"   slice intent refused: site={site_id} season={season} "
                              f"(selective_allowed={bool(rel and rel['selective_allowed'])}, held={held})",
                              flush=True)
                return self._send(r.status, body, "application/x-bittorrent")
        except urllib.error.HTTPError as e:
            return self._send(e.code, e.read(), "application/xml")
        except Exception as e:  # noqa: BLE001
            print(f"   tracker fetch failed: {type(e).__name__}", flush=True)
            return self._send(502, b"tracker fetch failed", "text/plain")

    def api_search(self, q):
        g = lambda k, d=None: (q.get(k) or [d])[0]
        toks = tokens(g("q", ""))
        try:
            limit = max(1, min(200, int(g("limit", "50"))))
            offset = max(0, int(g("offset", "0")))
        except ValueError:
            return self._json({"ok": False, "error": "limit/offset must be integers"}, 400)
        rows, total = search_releases(self.cfg.db, q=g("q", ""), cat=g("cat"),
                                      limit=limit, offset=offset)
        con = db_conn(self.cfg.db)
        out = []
        try:
            for r in rows:
                fl = con.execute("SELECT path, size, kind FROM files WHERE rel_id=? ORDER BY idx",
                                 (r["rel_id"],)).fetchall()
                if toks:
                    low = [t.lower() for t in toks]
                    matched = [f for f in fl if all(t in f["path"].lower() for t in low)]
                    fl = matched or fl
                out.append({
                    "site_id": r["site_id"], "info_hash": r["info_hash"], "title": r["title"],
                    "size": r["size"], "added_at": r["added_at"], "category": r["cat_parent"],
                    "seeders": r["seeders"], "peers": r["peers"], "page_url": r["page_url"],
                    "file_count": r["file_count"], "media_count": r["media_count"],
                    "files": [{"path": f["path"], "size": f["size"], "kind": f["kind"]} for f in fl[:50]],
                })
        finally:
            con.close()
        self._json({"query": g("q", ""), "total": total, "returned": len(out), "results": out})

    def api_files(self, ih: str | None):
        if not ih:
            return self._json({"error": "hash required"}, 400)
        con = db_conn(self.cfg.db)
        try:
            r = con.execute("""SELECT r.*, h.seeders, h.peers, h.grabs FROM releases r
                               LEFT JOIN health h ON h.info_hash=r.info_hash WHERE r.info_hash=?""",
                            (ih,)).fetchone()
            if not r:
                return self._json({"error": "unknown info hash"}, 404)
            fl = con.execute("SELECT idx, path, size, kind, ext FROM files WHERE rel_id=? ORDER BY idx",
                             (r["rel_id"],)).fetchall()
        finally:
            con.close()
        self._json({"site_id": r["site_id"], "info_hash": ih, "title": r["title"],
                    "info_name": r["info_name"], "size": r["size"], "added_at": r["added_at"],
                    "seeders": r["seeders"], "peers": r["peers"], "page_url": r["page_url"],
                    "files": [dict(f) for f in fl]})

    def api_stats(self):
        con = db_conn(self.cfg.db)
        try:
            n = con.execute("SELECT COUNT(*) FROM releases").fetchone()[0]
            nf = con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            nb = con.execute("SELECT COALESCE(SUM(size),0) FROM releases").fetchone()[0]
            media = con.execute("SELECT COUNT(*) FROM releases WHERE media_count>1").fetchone()[0]
            last = con.execute("SELECT v FROM meta WHERE k='last_build'").fetchone()
            newest = con.execute("SELECT MAX(added_at) FROM releases").fetchone()[0]
            eps = con.execute("SELECT COUNT(DISTINCT rel_id) FROM episodes").fetchone()[0]
        finally:
            con.close()
        self._json({"releases": n, "files": nf, "bytes": nb, "multi_media_releases": media,
                    "releases_with_episodes": eps, "newest_release_epoch": newest,
                    "last_build_epoch": int(last["v"]) if last else None, "port": self.cfg.port})


def make_server(cfg: Config, host: str | None = None, port: int | None = None) -> ThreadingHTTPServer:
    if host:
        cfg.host = host
    if port:
        cfg.port = port

    class Bound(Handler):
        pass

    Bound.cfg = cfg
    return ThreadingHTTPServer((cfg.host, cfg.port), Bound)


def run_server(cfg: Config, host: str | None = None, port: int | None = None) -> int:
    srv = make_server(cfg, host, port)
    stop = threading.Event()
    threading.Thread(target=slices.watcher, args=(cfg, stop), daemon=True).start()
    if cfg.qb_proxy_port and cfg.qbittorrent.get("url"):
        from . import qbproxy
        qbsrv = qbproxy.run_proxy(cfg, host, cfg.qb_proxy_port)
        threading.Thread(target=qbsrv.serve_forever, daemon=True).start()
    print(f"singularr listening on http://{cfg.host}:{cfg.port}  (db {cfg.db})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    return 0
