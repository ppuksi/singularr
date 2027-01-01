"""qBittorrent API proxy that makes a repeated pack grab work.

The problem: a multi-season pack has one info hash. Taking S01 now and S09 later means the arr
adds the *same* torrent a second time, and qBittorrent answers HTTP 409 Conflict to a duplicate
add. The arr records a failed grab and never creates a queue item for that season.

The proxy sits in front of qBittorrent and recognises the duplicate by **info hash**, before the
client sees the add:

- a torrent the client does not hold: forwarded untouched;
- a torrent the client already holds AND a slice intent exists for it: the season selection is
  grown on the existing torrent and the proxy answers `200 Ok.` — what qBittorrent answers on a
  successful add — so the arr believes the add worked and tracks the download normally;
- a duplicate with no slice intent: forwarded, so qBittorrent's own answer stands.

Everything else (login cookie, torrent list, files, preferences, delete) is relayed verbatim.
`Referer`/`Origin` are dropped on the way out because qBittorrent's CSRF check answers 401 to a
cross-origin one.
"""
from __future__ import annotations

import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import bencode, slices
from .build import connect
from .config import Config

RELAY_HEADERS = ("cookie", "content-type", "user-agent")
CSRF_HEADERS = ("origin", "referer")
MAX_BODY = 32 * 1024 * 1024


def torrent_infohash(blob: bytes) -> str | None:
    """v1 info hash of a .torrent blob, or None when it is not a torrent."""
    if not blob.startswith(b"d"):
        return None
    try:
        top, _ = bencode.bdecode(blob)
        info = top.get(b"info")
        if not isinstance(info, dict):
            return None
        return bencode.info_hash(info)
    except Exception:  # noqa: BLE001
        return None


def infohash_from_multipart(body: bytes, ctype: str) -> str | None:
    """Pull the `torrents` file part out of a qBittorrent torrents/add body."""
    if "boundary=" not in (ctype or ""):
        return None
    boundary = ctype.split("boundary=")[1].split(";")[0].strip().strip('"').encode()
    for part in body.split(b"--" + boundary):
        if b"application/x-bittorrent" not in part:
            continue
        head, sep, data = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        return torrent_infohash(data)
    return None


class QbProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "singularr-qbproxy/0.1"
    cfg: Config = None

    def log_message(self, fmt, *args):
        pass

    # -- plumbing
    def _authorise(self) -> bool:
        """Optional path-prefix token: when qbittorrent.proxy_token is set the client is
        configured with urlBase "/t/<token>" and every other path is refused."""
        token = (self.cfg.qbittorrent or {}).get("proxy_token") or ""
        if not token:
            return True
        prefix = f"/t/{token}"
        if not self.path.startswith(prefix):
            return False
        self.path = self.path[len(prefix):] or "/"
        return True

    def _relay(self, method: str):
        if not self._authorise():
            return self._send(403, b"forbidden", "text/plain")
        upstream = self.cfg.qbittorrent.get("url", "").rstrip("/")
        if not upstream:
            return self._send(502, b"no qbittorrent.url configured", "text/plain")
        if self.headers.get("Transfer-Encoding"):
            return self._send(411, b"Content-Length required", "text/plain")
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            return self._send(413, b"body too large", "text/plain")
        body = self.rfile.read(n) if n else None
        if method == "POST" and self.path.startswith("/api/v2/torrents/add") and self._swallow_duplicate(body or b""):
            return
        headers = {k: v for k, v in self.headers.items() if k.lower() in RELAY_HEADERS}
        if "/torrents/add" not in self.path:
            # qBittorrent's CSRF check wants a same-origin Referer/Origin; the arr's own one points
            # at the proxy, so relay it rewritten to the upstream origin instead of dropping it
            own = f"http://{self.headers.get('Host', '')}"
            for k, v in self.headers.items():
                if k.lower() in CSRF_HEADERS:
                    headers[k] = v.replace(own, upstream)
        req = urllib.request.Request(upstream + self.path, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                status, payload, rh = r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            status, payload, rh = e.code, e.read(), e.headers
        self.send_response(status)
        for k, v in rh.items():
            if k.lower() in ("content-type", "set-cookie"):
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send(self, code: int, payload: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _swallow_duplicate(self, body: bytes) -> bool:
        ih = infohash_from_multipart(body, self.headers.get("Content-Type", ""))
        if not ih:
            return False
        try:
            from .grab import _qb_from_cfg
            qb = _qb_from_cfg(self.cfg)
        except Exception:  # noqa: BLE001
            return False
        if not qb.torrents_by_hash(ih):
            return False                       # a real first add: let the client do it
        con = connect(self.cfg.db)
        try:
            rows = con.execute("SELECT season FROM pending_slice WHERE info_hash=? AND applied>=0",
                               (ih,)).fetchall()
            rel = con.execute("SELECT rel_id, info_name, selective_allowed FROM releases "
                              "WHERE info_hash=?", (ih,)).fetchone()
        finally:
            con.close()
        if not rows or not rel:
            return False                       # no live slice intent: leave the duplicate to qB
        if not rel["selective_allowed"]:
            print(f"   qbproxy: duplicate add {ih[:12]} left to qBittorrent "
                  f"(release is not selective_allowed)", flush=True)
            return False
        held = {s["season"] for s in slices.seasons_of(self.cfg, rel["rel_id"])}
        seasons = sorted({r["season"] for r in rows} & held)
        if not seasons:
            return False
        status = slices.apply_slice(self.cfg, qb, ih, seasons, rel["rel_id"], rel["info_name"])
        print(f"   qbproxy: duplicate add {ih[:12]}: {status}", flush=True)
        if not status.startswith("ok"):
            # do NOT lie to the arr: let qBittorrent answer the duplicate (409) so the arr records
            # the failure and the slice intent stays pending for the watcher to retry
            return False
        con = connect(self.cfg.db)
        try:
            con.execute("UPDATE pending_slice SET applied=1 WHERE info_hash=? AND applied=0", (ih,))
            con.commit()
        finally:
            con.close()
        self._send(200, b"Ok.", "text/plain")
        return True

    def do_GET(self):
        self._relay("GET")

    def do_POST(self):
        self._relay("POST")

    def do_PUT(self):
        self._relay("PUT")

    def do_DELETE(self):
        self._relay("DELETE")


def make_proxy(cfg: Config, host: str | None = None, port: int | None = None) -> ThreadingHTTPServer:
    class Bound(QbProxyHandler):
        pass

    Bound.cfg = cfg
    return ThreadingHTTPServer((host or cfg.host, port or cfg.qb_proxy_port), Bound)


def run_proxy(cfg: Config, host: str | None = None, port: int | None = None) -> ThreadingHTTPServer:
    srv = make_proxy(cfg, host, port)
    print(f"qb proxy on http://{host or cfg.host}:{port or cfg.qb_proxy_port} -> "
          f"{cfg.qbittorrent.get('url', '?')}", flush=True)
    return srv
