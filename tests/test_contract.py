"""Contract test — stdlib only, no network outside localhost.

Builds a synthetic ledger, then checks the index, the Torznab surface, the file API and the
fetch path against a stub Torznab endpoint that serves a generated .torrent.
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from singularr import bencode, config as cfgmod, records
from singularr.build import run_build
from singularr.fetch import run_fetch
from singularr.server import make_server, local_key

NS = {"torznab": "http://torznab.com/schemas/2015/feed",
      "newznab": "http://www.newznab.com/DTD/2010/feeds/attributes/"}


def free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def make_torrent(name: str, files: list[tuple[str, int]], private: int = 1) -> bytes:
    info = {
        b"name": name.encode(),
        b"piece length": 262144,
        b"pieces": b"\x00" * 20,
        b"private": private,
        b"files": [{b"length": size, b"path": [p.encode() for p in path.split("/")]}
                   for path, size in files],
    }
    return bencode.bencode({b"announce": b"http://tracker.invalid/announce", b"info": info})


STUB_TORRENTS = {
    "101": make_torrent("Show.Name.S01.1080p",
                        [("S01/Show Name S01E01 Pilot 1080p.mkv", 5_000_000),
                         ("S01/Show Name S01E02 Second 1080p.mkv", 4_000_000),
                         ("Show.Name.S01.1080p.nfo", 1200)]),
    "102": make_torrent("Feature.Film.2024.1080p",
                        [("Feature.Film.2024.1080p.mkv", 9_000_000)]),
    "103": make_torrent("Padded.Pack.2024",
                        [("Padded.Pack.2024.mkv", 3_000_000),
                         (".pad/1024", 1024)]),
}

STUB_FEED = {
    "101": ("example-101", "Show.Name.S01.1080p.WEB-DL.x264-GRP", "5001200",
            "Tue, 01 Dec 2026 10:00:00 +0000", "5000"),
    "102": ("example-102", "Feature.Film.2024.1080p.BluRay.x264-GRP", "9000000",
            "Wed, 02 Dec 2026 10:00:00 +0000", "2000"),
    "103": ("example-103", "Padded.Pack.2024.1080p-GRP", "3001024",
            "Thu, 03 Dec 2026 10:00:00 +0000", "2000"),
}


class StubTorznab(BaseHTTPRequestHandler):
    """A minimal Torznab endpoint: caps, search and t=get."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        g = lambda k, d=None: (q.get(k) or [d])[0]
        if g("t") == "get":
            blob = STUB_TORRENTS.get(g("id"))
            if blob is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)
            return
        items = []
        offset = int(g("offset") or 0)
        keys = sorted(STUB_FEED)
        for sid in keys[offset:offset + 100]:
            guid, title, size, pub, cat = STUB_FEED[sid]
            items.append(f"""    <item>
      <title>{title}</title>
      <guid isPermaLink="false">{guid}</guid>
      <pubDate>{pub}</pubDate>
      <size>{size}</size>
      <comments>http://tracker.invalid/torrents/{sid}</comments>
      <torznab:attr name="category" value="{cat}" />
      <torznab:attr name="category" value="{int(cat) + 100000}" />
      <torznab:attr name="seeders" value="3" />
      <torznab:attr name="peers" value="1" />
      <torznab:attr name="grabs" value="7" />
    </item>""")
        body = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed"
     xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">
  <channel>
    <title>stub</title>
    <newznab:response offset="{offset}" total="{len(keys)}" />
{''.join(items)}
  </channel>
</rss>""".encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class SingularrCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="singularr-test-")
        cls.port = free_port()
        cls.stub_port = free_port()
        cls.stub = ThreadingHTTPServer(("127.0.0.1", cls.stub_port), StubTorznab)
        threading.Thread(target=cls.stub.serve_forever, daemon=True).start()

        cfg_path = f"{cls.tmp}/config.json"
        with open(cfg_path, "w") as fh:
            json.dump({
                "db": "db/singularr.db", "ledger_dir": "ledger",
                "trackers": [{"name": "example",
                              "torznab": f"http://127.0.0.1:{cls.stub_port}/torznab/api",
                              "api_key": "stub-key", "guid_prefix": "example-",
                              "min_interval": 0, "page_size": 100}],
                "server": {"host": "127.0.0.1", "port": cls.port},
            }, fh)
        cls.cfg = cfgmod.load(cfg_path)

        # fetch through the stub, then build
        cls.fetch_result = run_fetch(cls.cfg, log=lambda *a: None)
        cls.build_result = run_build(cls.cfg, log=lambda *a: None)

        cls.srv = make_server(cls.cfg, "127.0.0.1", cls.port)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.key = local_key(cls.cfg)
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.stub.shutdown()

    # -- helpers
    def get(self, path: str, **params):
        url = f"{self.base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        with urllib.request.urlopen(url, timeout=30) as r:
            return r.status, r.read()

    def torznab(self, **params):
        params.setdefault("apikey", self.key)
        status, body = self.get("/torznab/api", **params)
        root = ET.fromstring(body)
        resp = root.find(".//newznab:response", NS)
        total = int(resp.get("total")) if resp is not None and resp.get("total") else 0
        return status, total, root.findall(".//item")

    # -- tests
    def test_fetch_and_build(self):
        self.assertEqual(self.fetch_result["ok"], 3)
        self.assertEqual(self.fetch_result["dead"], 0)
        self.assertEqual(self.fetch_result["errors"], 0)
        self.assertEqual(self.build_result["releases"], 3)
        self.assertEqual(self.build_result["conflicts"], 0)
        # pads are not payload
        self.assertEqual(self.build_result["files"], 5)

    def test_caps(self):
        status, body = self.get("/torznab/api", t="caps", apikey=self.key)
        self.assertEqual(status, 200)
        root = ET.fromstring(body)
        ids = {c.get("id") for c in root.findall(".//category")}
        self.assertTrue({"2000", "5000"} <= ids)

    def test_apikey_required(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get("/torznab/api", t="search", q="Show")
        self.assertEqual(cm.exception.code, 401)
        cm.exception.close()

    def test_search_by_title(self):
        _, total, items = self.torznab(t="search", q="Feature Film")
        self.assertEqual(total, 1)
        attrs: dict[str, list[str]] = {}
        for a in items[0].findall("torznab:attr", NS):
            attrs.setdefault(a.get("name"), []).append(a.get("value"))
        self.assertIn("2000", attrs["category"])
        self.assertEqual(len(attrs["infohash"][0]), 40)

    def test_search_by_file_path_not_in_title(self):
        # "Pilot" only exists inside a file name, never in the release title
        _, total, items = self.torznab(t="search", q="Pilot")
        self.assertEqual(total, 1)
        self.assertIn("Show.Name.S01", items[0].findtext("title"))

    def test_tvsearch_matches_through_file_names(self):
        _, total, items = self.torznab(t="tvsearch", q="Show", season=1, ep=2)
        self.assertEqual(total, 1)
        _, total, _ = self.torznab(t="tvsearch", q="Show", season=1, ep=9)
        self.assertEqual(total, 0)

    def test_size_excludes_padding(self):
        _, total, items = self.torznab(t="search", q="Padded Pack")
        self.assertEqual(total, 1)
        self.assertEqual(int(items[0].findtext("size")), 3_000_000)

    def test_file_api_returns_matching_rows(self):
        status, body = self.get("/api/search", q="Pilot")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["total"], 1)
        paths = [f["path"] for f in data["results"][0]["files"]]
        self.assertTrue(any("S01E01" in p for p in paths))

    def test_files_endpoint(self):
        status, body = self.get("/api/files", hash=self._hash_of("102"))
        self.assertEqual(status, 200)
        files = json.loads(body)["files"]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["kind"], "video")

    def _hash_of(self, site_id: str) -> str:
        _, _, items = self.torznab(t="search", q="Show" if site_id == "101" else "Feature")
        for it in items:
            values = {a.get("name"): a.get("value") for a in it.findall("torznab:attr", NS)}
            if it.findtext("guid").endswith(site_id):
                return values["infohash"]
        raise AssertionError("release not found")

    def test_grab_dry_run_picks_only_requested_files(self):
        req = urllib.request.Request(
            f"{self.base}/api/grab", method="POST",
            data=json.dumps({"site_id": "101", "pick": ["S01E02"], "dry_run": True}).encode(),
            headers={"X-Api-Key": self.key, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read())
        self.assertTrue(data["ok"])
        self.assertEqual(data["picked"], 1)
        self.assertEqual(data["file_count"], 3)
        self.assertIn("S01E02", data["files"][0])
        self.assertIn("policy_note", data)

    def test_grab_requires_key(self):
        req = urllib.request.Request(f"{self.base}/api/grab", method="POST",
                                     data=b'{"site_id":"101"}',
                                     headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=30)
        self.assertEqual(cm.exception.code, 401)
        cm.exception.close()

    def test_stats(self):
        status, body = self.get("/api/stats")
        data = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(data["releases"], 3)
        self.assertEqual(data["multi_media_releases"], 1)


if __name__ == "__main__":
    unittest.main()
