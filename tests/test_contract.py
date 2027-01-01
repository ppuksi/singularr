"""Contract test — stdlib only, no network outside localhost.

Builds a synthetic ledger, then checks the index, the Torznab surface, the file API and the
fetch path against a stub Torznab endpoint that serves a generated .torrent.
"""
from __future__ import annotations

import json
import lzma
import pathlib
import sqlite3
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
        status, body = self.get("/api/search", q="Pilot", apikey=self.key)
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["total"], 1)
        paths = [f["path"] for f in data["results"][0]["files"]]
        self.assertTrue(any("S01E01" in p for p in paths))

    def test_files_endpoint(self):
        status, body = self.get("/api/files", hash=self._hash_of("102"), apikey=self.key)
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
        status, body = self.get("/api/stats", apikey=self.key)
        data = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(data["releases"], 3)
        self.assertEqual(data["multi_media_releases"], 1)


class LedgerRulesCase(unittest.TestCase):
    """Rules that do not need a tracker: xz snapshot, delta removals, path indexing, selection."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="singularr-rules-")
        cls.port = free_port()
        ledger = pathlib.Path(cls.tmp) / "ledger"
        ledger.mkdir(parents=True)
        cfg_path = pathlib.Path(cls.tmp) / "config.json"
        json.dump({"db": "db/singularr.db", "ledger_dir": "ledger",
                   "trackers": [{"name": "example", "torznab": "http://127.0.0.1:9/x",
                                 "api_key": "k", "guid_prefix": "example-"}],
                   "server": {"host": "127.0.0.1", "port": cls.port}}, cfg_path.open("w"))
        cls.cfg = cfgmod.load(cfg_path)

        def rec(site, ih, title, files, selective=True, cats=("5000", "105000")):
            return {"schema": "singularr/1", "tracker": "example", "site_id": site,
                    "info_hash": ih, "title": title, "info_name": title, "added_at": 1790000000,
                    "size": sum(s for _, s in files), "files": files,
                    "file_count": len(files), "categories": list(cats),
                    "selective_allowed": selective, "private": 1, "piece_length": 262144,
                    "seen_at": 1790000000}

        # snapshot: a) a 401-file release (index must not stop at 400), b) a no-select release,
        #           c) a two-season pack for the slice test, d) a release the delta will remove
        big = [[f"pack/file-{i:04d}.mkv", 1000] for i in range(1, 402)]
        snapshot = [
            rec("1", "1" * 40, "Big.Pack.2024.1080p", big),
            rec("2", "2" * 40, "No.Select.2024.1080p", [["a.mkv", 5000], ["b.mkv", 6000]],
                selective=False, cats=("2000", "102000")),
            rec("3", "3" * 40, "Twin.Show.S01-S02.1080p",
                [["S01/Twin Show S01E01.mkv", 1000], ["S01/Twin Show S01E02.mkv", 1000],
                 ["S02/Twin Show S02E01.mkv", 4000]]),
            rec("4", "4" * 40, "Gone.Soon.2024.1080p", [["g.mkv", 7000]], cats=("2000", "102000")),
        ]
        with lzma.open(ledger / "snapshot-2027-01-01.ndjson.xz", "wt", encoding="utf-8") as z:
            for r in snapshot:
                z.write(json.dumps(r) + "\n")

        # delta: removes d, adds e
        delta = [
            {"schema": "singularr/1", "tracker": "example", "removals": ["4" * 40]},
            rec("5", "5" * 40, "Added.After.2024.1080p", [["added.mkv", 8000]],
                cats=("2000", "102000")),
        ]
        with (ledger / "delta-2027-01-02.ndjson").open("w") as fh:
            for r in delta:
                fh.write(json.dumps(r) + "\n")

        cls.build_result = run_build(cls.cfg, log=lambda *a: None)
        cls.srv = make_server(cls.cfg, "127.0.0.1", cls.port)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.key = local_key(cls.cfg)
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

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

    def test_xz_snapshot_and_delta_applied(self):
        # 4 in the snapshot - 1 removed + 1 added = 4 releases
        self.assertEqual(self.build_result["releases"], 4)
        self.assertEqual(self.build_result["removed"], 1)
        _, total, _ = self.torznab(t="search", q="Gone Soon")
        self.assertEqual(total, 0, "a removal in a delta must delete the release")
        _, total, _ = self.torznab(t="search", q="Added After")
        self.assertEqual(total, 1)

    def test_every_file_path_is_indexed_not_just_the_first_400(self):
        _, total, items = self.torznab(t="search", q="file-0401")
        self.assertEqual(total, 1, "path 401 of a release must be searchable")
        self.assertIn("Big.Pack", items[0].findtext("title"))
        _, total, _ = self.torznab(t="search", q="file-0001")
        self.assertEqual(total, 1)

    def test_exact_path_selection(self):
        body = json.dumps({"site_id": "1", "paths": ["pack/file-0401.mkv"], "dry_run": True}).encode()
        req = urllib.request.Request(f"{self.base}/api/grab", method="POST", data=body,
                                     headers={"X-Api-Key": self.key, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read())
        self.assertTrue(data["ok"])
        self.assertEqual(data["picked"], 1)
        self.assertEqual(data["file_count"], 401)
        self.assertEqual(data["files"], ["pack/file-0401.mkv"])

    def test_exact_path_must_exist(self):
        body = json.dumps({"site_id": "1", "paths": ["pack/nope.mkv"], "dry_run": True}).encode()
        req = urllib.request.Request(f"{self.base}/api/grab", method="POST", data=body,
                                     headers={"X-Api-Key": self.key, "Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=30)
        self.assertEqual(cm.exception.code, 400)
        payload = json.loads(cm.exception.read())
        cm.exception.close()
        self.assertIn("not files of this release", payload["error"])

    def test_selective_allowed_enforced(self):
        body = json.dumps({"site_id": "2", "paths": ["a.mkv"], "dry_run": True}).encode()
        req = urllib.request.Request(f"{self.base}/api/grab", method="POST", data=body,
                                     headers={"X-Api-Key": self.key, "Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=30)
        self.assertEqual(cm.exception.code, 400)
        payload = json.loads(cm.exception.read())
        cm.exception.close()
        self.assertFalse(payload["ok"])
        self.assertIn("selective_allowed", payload["error"])
        # the whole release is still allowed, and force overrides the part-grab refusal
        body = json.dumps({"site_id": "2", "dry_run": True}).encode()
        req = urllib.request.Request(f"{self.base}/api/grab", method="POST", data=body,
                                     headers={"X-Api-Key": self.key, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            self.assertTrue(json.loads(r.read())["ok"])
        body = json.dumps({"site_id": "2", "paths": ["a.mkv"], "dry_run": True, "force": True}).encode()
        req = urllib.request.Request(f"{self.base}/api/grab", method="POST", data=body,
                                     headers={"X-Api-Key": self.key, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            self.assertTrue(json.loads(r.read())["ok"])

    def test_tvsearch_slices_a_multi_season_pack(self):
        _, total, items = self.torznab(t="tvsearch", q="Twin Show", season=2)
        self.assertEqual(total, 1)
        item = items[0]
        self.assertEqual(item.findtext("title"), "Twin.Show.S02.1080p")
        self.assertEqual(int(item.findtext("size")), 4000, "size must be the season's payload")
        self.assertTrue(item.findtext("guid").endswith("-s02"))
        self.assertIn("season=2", item.findtext("link"))
        # a season the pack does not hold returns nothing
        _, total, _ = self.torznab(t="tvsearch", q="Twin Show", season=5)
        self.assertEqual(total, 0)


class FakeQb:
    """Just enough of the qBittorrent client for the slice watcher; fresh torrents start at
    priority 1 on every file, which is what the real client does and what the union must ignore."""

    def __init__(self, names: list[str]):
        self._files = [{"index": i, "name": n, "size": 100, "priority": 1, "progress": 0.0}
                       for i, n in enumerate(names)]

    def torrents_by_hash(self, h):
        return [{"hash": h}]

    def files(self, h):
        return [dict(f) for f in self._files]

    def file_prio(self, h, ids, prio):
        chosen = set(ids)
        for f in self._files:
            if f["index"] in chosen:
                f["priority"] = prio


class MultiGrabCase(unittest.TestCase):
    """Two seasons taken from one pack: the selection grows, the earlier season stays kept."""

    def test_second_season_keeps_the_first(self):
        from singularr import slices
        tmp = tempfile.mkdtemp(prefix="singularr-multigrab-")
        cfg_path = pathlib.Path(tmp) / "config.json"
        json.dump({"db": "db/singularr.db", "ledger_dir": "ledger", "trackers": [],
                   "server": {"host": "127.0.0.1", "port": 1}}, cfg_path.open("w"))
        cfg = cfgmod.load(cfg_path)
        ledger = cfg.ledger_dir
        ledger.mkdir(parents=True)
        rec = {"schema": "singularr/1", "tracker": "example", "site_id": "1", "info_hash": "a" * 40,
               "title": "Twin.Show.S01-S02.1080p", "info_name": "Twin.Show.S01-S02.1080p",
               "added_at": 1790000000, "size": 300, "categories": ["5000", "105000"],
               "selective_allowed": True,
               "files": [["S01/Twin Show S01E01.mkv", 100], ["S01/Twin Show S01E02.mkv", 100],
                         ["S02/Twin Show S02E01.mkv", 100]], "file_count": 3}
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(rec) + "\n")
        run_build(cfg, log=lambda *a: None)

        qb = FakeQb(["Twin.Show.S01-S02.1080p/S01/Twin Show S01E01.mkv",
                     "Twin.Show.S01-S02.1080p/S01/Twin Show S01E02.mkv",
                     "Twin.Show.S01-S02.1080p/S02/Twin Show S02E01.mkv"])

        slices.record_intent(cfg, "a" * 40, 1, "1")
        self.assertEqual(slices.watch_once(cfg, qb), 1)
        prios = {f["name"].split("/")[-1]: f["priority"] for f in qb.files("a" * 40)}
        self.assertEqual(prios["Twin Show S01E01.mkv"], 1)
        self.assertEqual(prios["Twin Show S01E02.mkv"], 1)
        self.assertEqual(prios["Twin Show S02E01.mkv"], 0, "season 2 must stay off after an S01 grab")

        slices.record_intent(cfg, "a" * 40, 2, "1")
        self.assertEqual(slices.watch_once(cfg, qb), 1)
        prios = {f["name"].split("/")[-1]: f["priority"] for f in qb.files("a" * 40)}
        self.assertEqual(prios, {"Twin Show S01E01.mkv": 1, "Twin Show S01E02.mkv": 1,
                                 "Twin Show S02E01.mkv": 1},
                         "the second season must grow the selection, not replace it")


class QbProxyCase(unittest.TestCase):
    """A repeated add of a pack the client already holds is answered Ok. and grows the slice."""

    def test_duplicate_add_is_swallowed_and_selection_grows(self):
        import http.server
        import threading
        import urllib.request
        from singularr import qbproxy, slices

        tmp = pathlib.Path(tempfile.mkdtemp(prefix="singularr-qbproxy-"))
        torrent = make_torrent("Twin.Show.S01-S02.1080p",
                               [("S01/Twin Show S01E01.mkv", 100), ("S01/Twin Show S01E02.mkv", 100),
                                ("S02/Twin Show S02E01.mkv", 100)], private=1)
        ih = qbproxy.torrent_infohash(torrent)
        self.assertEqual(len(ih), 40)

        files = [{"index": 0, "name": "Twin.Show.S01-S02.1080p/S01/Twin Show S01E01.mkv",
                  "size": 100, "priority": 1, "progress": 0.0},
                 {"index": 1, "name": "Twin.Show.S01-S02.1080p/S01/Twin Show S01E02.mkv",
                  "size": 100, "priority": 1, "progress": 0.0},
                 {"index": 2, "name": "Twin.Show.S01-S02.1080p/S02/Twin Show S02E01.mkv",
                  "size": 100, "priority": 1, "progress": 0.0}]
        calls = []

        class StubQb(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass
            def _out(self, body=b"", code=200, ctype="application/json"):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def do_GET(self):
                calls.append(("GET", self.path))
                if self.path.startswith("/api/v2/torrents/info"):
                    self._out(json.dumps([{"hash": ih, "name": "Twin.Show"}]).encode())
                elif self.path.startswith("/api/v2/torrents/files"):
                    self._out(json.dumps(files).encode())
                else:
                    self._out(b"5.3.0", ctype="text/plain")
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                calls.append(("POST", self.path))
                if self.path.startswith("/api/v2/torrents/filePrio"):
                    ids = set(int(x) for x in urllib.parse.parse_qs(body.decode()).get("id", [""])[0].split("|") if x)
                    prio = int(urllib.parse.parse_qs(body.decode()).get("priority", ["0"])[0])
                    for f in files:
                        if f["index"] in ids: f["priority"] = prio
                    self._out(b"")
                elif self.path.startswith("/api/v2/torrents/add"):
                    self._out(b"Fails.", ctype="text/plain")   # the real client's 409 for a duplicate
                else:
                    self._out(b"Ok.", ctype="text/plain")

        upstream = http.server.ThreadingHTTPServer(("127.0.0.1", free_port()), StubQb)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.shutdown)

        cfg_path = tmp / "config.json"
        json.dump({"db": "db/singularr.db", "ledger_dir": "ledger", "trackers": [],
                   "server": {"host": "127.0.0.1", "port": 1},
                   "qbittorrent": {"url": f"http://127.0.0.1:{upstream.server_address[1]}",
                                   "username": "u", "password": "p"}}, cfg_path.open("w"))
        cfg = cfgmod.load(cfg_path)
        cfg.ledger_dir.mkdir(parents=True)
        rec = {"schema": "singularr/1", "tracker": "example", "site_id": "1", "info_hash": ih,
               "title": "Twin.Show.S01-S02.1080p", "info_name": "Twin.Show.S01-S02.1080p",
               "added_at": 1790000000, "size": 300, "categories": ["5000", "105000"],
               "selective_allowed": True, "file_count": 3,
               "files": [["S01/Twin Show S01E01.mkv", 100], ["S01/Twin Show S01E02.mkv", 100],
                         ["S02/Twin Show S02E01.mkv", 100]]}
        (cfg.ledger_dir / "snapshot-2027-01-01.ndjson").write_text(json.dumps(rec) + "\n")
        run_build(cfg, log=lambda *a: None)
        slices.record_intent(cfg, ih, 1, "1")
        slices.record_intent(cfg, ih, 2, "1")

        proxy = qbproxy.make_proxy(cfg, "127.0.0.1", free_port())
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        self.addCleanup(proxy.shutdown)
        base = f"http://127.0.0.1:{proxy.server_address[1]}"

        boundary = "----singularr-test"
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="torrents"; '
                f'filename="pack.torrent"\r\nContent-Type: application/x-bittorrent\r\n\r\n').encode()
        body += torrent + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(base + "/api/v2/torrents/add", data=body, method="POST",
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.read().strip(), b"Ok.")

        self.assertFalse([c for c in calls if c[1].startswith("/api/v2/torrents/add")],
                         "the duplicate add must not reach qBittorrent")
        prios = {f["name"].split("/")[-1]: f["priority"] for f in files}
        self.assertEqual(prios["Twin Show S01E02.mkv"], 1)
        self.assertEqual(prios["Twin Show S02E01.mkv"], 1)


# ---------------------------------------------------------------- audit regressions (2027-01-01)
def new_cfg(prefix: str, port: int = 1):
    tmp = tempfile.mkdtemp(prefix=prefix)
    ledger = pathlib.Path(tmp) / "ledger"
    ledger.mkdir(parents=True)
    path = pathlib.Path(tmp) / "config.json"
    json.dump({"db": "db/singularr.db", "ledger_dir": "ledger",
               "trackers": [{"name": "example", "torznab": "http://127.0.0.1:9/x",
                             "api_key": "stub", "guid_prefix": "example-"}],
               "server": {"host": "127.0.0.1", "port": port}}, path.open("w"))
    return cfgmod.load(path), ledger


def ledger_rec(site: str, ih: str, title: str, files, selective: bool = True,
               cats=("5000", "105000")) -> dict:
    return {"schema": "singularr/1", "tracker": "example", "site_id": site, "info_hash": ih,
            "title": title, "info_name": title, "added_at": 1790000000,
            "size": sum(s for _, s in files), "files": files, "file_count": len(files),
            "categories": list(cats), "selective_allowed": selective, "private": 1,
            "piece_length": 262144, "seen_at": 1790000000}


class AuditFixCase(unittest.TestCase):
    """Auth on /api/*, no Host reflection, conflict on the PATH list, delta field updates,
    chunks are not editions, readback honesty, malformed input, no slice without selective_allowed."""

    def _serve(self, cfg):
        port = free_port()
        srv = make_server(cfg, "127.0.0.1", port)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return port

    def test_api_get_needs_the_key_and_ignores_the_host_header(self):
        cfg, ledger = new_cfg("singularr-audit-auth-")
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(ledger_rec(
            "1", "a" * 40, "Alpha.Show.S01.1080p", [["a1.mkv", 10], ["a2.mkv", 20]])) + "\n")
        run_build(cfg, log=lambda *a: None)
        port = self._serve(cfg)
        key = local_key(cfg)
        base = f"http://127.0.0.1:{port}"
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(base + "/api/stats", timeout=30)
        self.assertEqual(cm.exception.code, 401)
        with urllib.request.urlopen(f"{base}/api/stats?apikey={key}", timeout=30) as r:
            self.assertEqual(r.status, 200)
        req = urllib.request.Request(f"{base}/torznab/api?t=search&apikey={key}",
                                     headers={"Host": "evil.example"})
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode()
        self.assertIn(f"{base}/torznab/api", body)
        self.assertNotIn("evil.example", body)

    def test_conflict_is_decided_on_the_path_list(self):
        cfg, ledger = new_cfg("singularr-audit-conflict-")
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(ledger_rec(
            "1", "d" * 40, "Dup.Film.2024", [["x.mkv", 1000], ["y.nfo", 100]])) + "\n")
        self.assertEqual(run_build(cfg, log=lambda *a: None)["inserted"], 1)
        # same info hash, same count (2), same total bytes (1100) — only a path differs
        (ledger / "delta-2027-01-03.ndjson").write_text(json.dumps(ledger_rec(
            "1", "d" * 40, "Dup.Film.2024.Renamed", [["x2.mkv", 1000], ["y.nfo", 100]])) + "\n")
        res = run_build(cfg, log=lambda *a: None)
        self.assertEqual(res["conflicts"], 1)
        con = sqlite3.connect(cfg.db)
        paths = [r[0] for r in con.execute("SELECT path FROM files")]
        con.close()
        self.assertIn("x.mkv", paths)
        self.assertNotIn("x2.mkv", paths)

    def test_delta_updates_fields_even_when_the_title_is_unchanged(self):
        cfg, ledger = new_cfg("singularr-audit-update-")
        files = [["x.mkv", 1000]]
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(ledger_rec(
            "1", "e" * 40, "Moved.Film.2024", files, cats=("2000", "102000"))) + "\n")
        run_build(cfg, log=lambda *a: None)
        (ledger / "delta-2027-01-03.ndjson").write_text(json.dumps(ledger_rec(
            "1", "e" * 40, "Moved.Film.2024", files, cats=("5000", "105000"))) + "\n")
        res = run_build(cfg, log=lambda *a: None)
        self.assertEqual(res["updated"], 1)
        con = sqlite3.connect(cfg.db)
        cats = con.execute("SELECT cat_parent, cat_site FROM releases").fetchone()
        con.close()
        self.assertEqual(cats[0], "5000")

    def test_fetch_chunks_are_not_ingested_as_editions(self):
        cfg, ledger = new_cfg("singularr-audit-chunks-")
        files = [["z.mkv", 10]]
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(ledger_rec(
            "1", "f" * 40, "Chunk.Film.2024", files)) + "\n")
        cfg.chunks_dir.mkdir(parents=True, exist_ok=True)
        (cfg.chunks_dir / "example-20270101-000000.ndjson").write_text(json.dumps(
            ledger_rec("1", "f" * 40, "Chunk.Film.2024", files)) + "\n")
        (ledger / "delta-2027-01-02.ndjson").write_text(
            json.dumps({"schema": "singularr/1", "tracker": "example", "removals": ["f" * 40]}) + "\n")
        res = run_build(cfg, log=lambda *a: None)
        self.assertEqual(res["removed"], 1)
        self.assertEqual(res["releases"], 0, "a chunk still holding the record must not resurrect it")

    def test_slice_readback_mismatch_is_not_marked_applied(self):
        from singularr import slices
        cfg, ledger = new_cfg("singularr-audit-readback-")
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(ledger_rec(
            "1", "1" * 40, "Twin.Show.S01-S02.1080p",
            [["S01/Twin Show S01E01.mkv", 100], ["S02/Twin Show S02E01.mkv", 100]])) + "\n")
        run_build(cfg, log=lambda *a: None)

        class DeafQb(FakeQb):
            def file_prio(self, h, ids, prio):
                pass                      # ignores the call: the read-back cannot match

        qb = DeafQb(["Twin.Show.S01-S02.1080p/S01/Twin Show S01E01.mkv",
                     "Twin.Show.S01-S02.1080p/S02/Twin Show S02E01.mkv"])
        slices.record_intent(cfg, "1" * 40, 1, "1")
        self.assertEqual(slices.watch_once(cfg, qb), 0)
        con = sqlite3.connect(cfg.db)
        applied = con.execute("SELECT applied FROM pending_slice").fetchone()[0]
        con.close()
        self.assertEqual(applied, 0, "a readback mismatch must leave the intent at applied=0")

    def test_record_intent_keeps_an_applied_season(self):
        from singularr import slices
        cfg, _ledger = new_cfg("singularr-audit-intent-")
        run_build(cfg, log=lambda *a: None)              # creates the db + pending_slice table
        slices.record_intent(cfg, "9" * 40, 1, "1")
        con = sqlite3.connect(cfg.db)
        con.execute("UPDATE pending_slice SET applied=1 WHERE info_hash=? AND season=?", ("9" * 40, 1))
        con.commit()
        con.close()
        slices.record_intent(cfg, "9" * 40, 1, "1")       # the arr asks for S01 again
        con = sqlite3.connect(cfg.db)
        applied = con.execute("SELECT applied FROM pending_slice WHERE info_hash=? AND season=?",
                              ("9" * 40, 1)).fetchone()[0]
        con.close()
        self.assertEqual(applied, 1, "re-recording a season must not reset applied")

    def test_malformed_ledger_line_is_skipped_not_fatal(self):
        cfg, ledger = new_cfg("singularr-audit-badline-")
        (ledger / "snapshot-2027-01-01.ndjson").write_text(
            json.dumps(ledger_rec("1", "7" * 40, "Good.One.2024", [["one.mkv", 10]])) + "\n"
            + '{"truncated": ' + "\n"
            + json.dumps(ledger_rec("2", "8" * 40, "Good.Two.2024", [["two.mkv", 10]])) + "\n")
        res = run_build(cfg, log=lambda *a: None)
        self.assertEqual(res["inserted"], 2)

    def test_bencode_rejects_deep_nesting(self):
        with self.assertRaises(ValueError):
            bencode.bdecode(b"l" * 5000 + b"e" * 5000, 0)

    def test_non_selective_pack_is_not_sliced(self):
        cfg, ledger = new_cfg("singularr-audit-noslice-")
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(ledger_rec(
            "3", "c" * 40, "NoSelect.Pack.S01-S02.1080p",
            [["S01/NS S01E01.mkv", 1000], ["S02/NS S02E01.mkv", 1000]], selective=False)) + "\n")
        run_build(cfg, log=lambda *a: None)
        port = self._serve(cfg)
        key = local_key(cfg)
        url = f"http://127.0.0.1:{port}/torznab/api?t=tvsearch&season=1&apikey={key}"
        with urllib.request.urlopen(url, timeout=30) as r:
            body = r.read().decode()
        self.assertNotIn("-s01", body, "a pack the tracker did not mark selective must not be sliced")

    def test_index_named_snapshot_sorts_before_a_same_day_delta(self):
        cfg, ledger = new_cfg("singularr-audit-indexname-")
        (ledger / "index-2027-01-01.ndjson").write_text(json.dumps(ledger_rec(
            "1", "b" * 40, "Index.Snapshot.2024", [["i.mkv", 100]])) + "\n")
        (ledger / "delta-2027-01-01.ndjson").write_text(json.dumps(
            {"schema": "singularr/1", "tracker": "example", "removals": ["b" * 40]}) + "\n")
        res = run_build(cfg, log=lambda *a: None)
        self.assertEqual(res["inserted"], 1)
        self.assertEqual(res["removed"], 1, "the index-* snapshot must apply before the same-day delta")
        self.assertEqual(res["releases"], 0)

    def test_unknown_schema_record_is_skipped_not_ingested(self):
        cfg, ledger = new_cfg("singularr-audit-schema-")
        good = ledger_rec("1", "3" * 40, "Good.Schema.2024", [["g.mkv", 10]])
        future = dict(ledger_rec("2", "4" * 40, "Future.Schema.2025", [["f.mkv", 10]]), schema="singularr/2")
        (ledger / "snapshot-2027-01-01.ndjson").write_text(
            json.dumps(good) + "\n" + json.dumps(future) + "\n")
        res = run_build(cfg, log=lambda *a: None)
        self.assertEqual(res["inserted"], 1, "a record in an unknown schema must not be ingested")


class AuditFixR2Case(unittest.TestCase):
    """Round 2: unique fetch names, record atomicity, tracker-scoped health, unmatched slice paths,
    expired intents, strict bencode, whole-grab repair, request validation."""

    def _serve(self, cfg):
        port = free_port()
        srv = make_server(cfg, "127.0.0.1", port)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return port

    def test_same_second_fetches_keep_both_editions_and_zero_new_writes_nothing(self):
        from singularr import fetch as fetchmod
        cfg, ledger = new_cfg("singularr-r2-fetch-")
        port = free_port()
        stub = ThreadingHTTPServer(("127.0.0.1", port), StubTorznab)
        threading.Thread(target=stub.serve_forever, daemon=True).start()
        self.addCleanup(stub.shutdown)
        tz = {"name": "example", "torznab": f"http://127.0.0.1:{port}/torznab/api",
              "api_key": "stub", "guid_prefix": "example-", "min_interval": 0, "page_size": 100}
        cfg.trackers = [cfgmod.Tracker(**tz)]

        real_strftime = fetchmod.time.strftime
        fetchmod.time.strftime = lambda fmt, *a: "20270101-120000"      # freeze the clock
        try:
            r1 = run_fetch(cfg, log=lambda *a: None)
            for ch in cfg.chunks_dir.glob("*.ndjson"):   # pretend the resume store is gone
                ch.unlink()
            r2 = run_fetch(cfg, log=lambda *a: None, refresh_catalogue=False)
        finally:
            fetchmod.time.strftime = real_strftime
        self.assertTrue(r1["edition"] and r2["edition"])
        self.assertNotEqual(r1["edition"], r2["edition"], "same-second runs must not overwrite")
        editions = sorted(ledger.glob("delta-*.ndjson"))
        self.assertEqual(len(editions), 2)
        # the third run finds nothing new: no chunk, no edition
        chunks_before = len(list(cfg.chunks_dir.glob("*.ndjson")))
        r3 = run_fetch(cfg, log=lambda *a: None, refresh_catalogue=False)
        self.assertIsNone(r3["chunk"])
        self.assertIsNone(r3["edition"])
        self.assertEqual(len(list(cfg.chunks_dir.glob("*.ndjson"))), chunks_before)

    def test_malformed_combined_record_is_atomic(self):
        cfg, ledger = new_cfg("singularr-r2-atomic-")
        good = ledger_rec("1", "a" * 40, "Keep.Me.2024", [["keep.mkv", 10]])
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(good) + "\n")
        run_build(cfg, log=lambda *a: None)
        # a record that both removes the good release and carries a broken one
        bad = {"schema": "singularr/1", "tracker": "example", "removals": ["a" * 40],
               "info_hash": "b" * 40, "site_id": "2", "title": "Broken.2024", "files": "not-a-list"}
        (ledger / "delta-2027-01-02.ndjson").write_text(json.dumps(bad) + "\n")
        res = run_build(cfg, log=lambda *a: None)
        self.assertEqual(res["removed"], 0, "the removal must roll back with the broken record")
        self.assertEqual(res["releases"], 1)

    def test_health_is_scoped_by_tracker(self):
        cfg, ledger = new_cfg("singularr-r2-health-")
        cfg.trackers = [cfgmod.Tracker(name="one", torznab="http://127.0.0.1:9/x"),
                        cfgmod.Tracker(name="two", torznab="http://127.0.0.1:9/x")]
        ra = dict(ledger_rec("7", "c" * 40, "Alpha.2024", [["a.mkv", 10]]), tracker="one")
        rb = dict(ledger_rec("7", "d" * 40, "Beta.2024", [["b.mkv", 10]]), tracker="two")
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(ra) + "\n" + json.dumps(rb) + "\n")
        run_build(cfg, log=lambda *a: None)
        (ledger / "catalogue-one.json").write_text(json.dumps(
            [{"site_id": "7", "attrs": {"seeders": ["42"], "peers": ["3"], "grabs": ["9"], "size": ["10"]}}]))
        run_build(cfg, log=lambda *a: None)
        con = sqlite3.connect(cfg.db)
        rows = dict(con.execute("SELECT info_hash, seeders FROM health").fetchall())
        con.close()
        self.assertEqual(rows.get("c" * 40), 42)
        self.assertNotIn("d" * 40, rows, "tracker two's release must not get tracker one's health")

    def test_unmatched_wanted_path_leaves_the_intent_pending(self):
        from singularr import slices
        cfg, ledger = new_cfg("singularr-r2-unmatched-")
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(ledger_rec(
            "1", "1" * 40, "Twin.Show.S01-S02.1080p",
            [["S01/Twin Show S01E01.mkv", 100], ["S02/Twin Show S02E01.mkv", 100]])) + "\n")
        run_build(cfg, log=lambda *a: None)

        class PartialQb(FakeQb):
            """Only the S01 file exists in the client: the S02 path cannot be matched."""

        qb = PartialQb(["Twin.Show.S01-S02.1080p/S01/Twin Show S01E01.mkv"])
        slices.record_intent(cfg, "1" * 40, 2, "1")          # the season the client cannot match
        self.assertEqual(slices.watch_once(cfg, qb), 0)
        con = sqlite3.connect(cfg.db)
        applied = con.execute("SELECT applied FROM pending_slice WHERE season=2").fetchone()[0]
        con.close()
        self.assertEqual(applied, 0, "an unmatched wanted path must not mark the intent applied")

    def test_expired_intent_is_not_consumed_by_the_proxy(self):
        from singularr import qbproxy
        cfg, ledger = new_cfg("singularr-r2-expired-")
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(ledger_rec(
            "1", "e" * 40, "Twin.Show.S01-S02.1080p",
            [["S01/Twin Show S01E01.mkv", 100], ["S02/Twin Show S02E01.mkv", 100]])) + "\n")
        run_build(cfg, log=lambda *a: None)
        con = sqlite3.connect(cfg.db)
        con.execute("INSERT INTO pending_slice (info_hash, season, site_id, created_at, applied) "
                    "VALUES (?,?,?,?, -1)", ("e" * 40, 1, "1", 0))
        con.commit()
        con.close()
        h = qbproxy.QbProxyHandler.__new__(qbproxy.QbProxyHandler)
        h.cfg = cfg
        h.headers = {"Content-Type": "multipart/form-data; boundary=----x"}
        torrent = make_torrent("Twin.Show.S01-S02.1080p",
                               [("S01/Twin Show S01E01.mkv", 100), ("S02/Twin Show S02E01.mkv", 100)])
        body = (b"------x\r\nContent-Disposition: form-data; name=\"torrents\"; "
                b"filename=\"p.torrent\"\r\nContent-Type: application/x-bittorrent\r\n\r\n"
                + torrent + b"\r\n------x--\r\n")
        from singularr import grab as grabmod
        old_send, old_qb = qbproxy.QbProxyHandler._send, getattr(grabmod, "_qb_from_cfg", None)
        qbproxy.QbProxyHandler._send = lambda *a, **k: None     # no real socket
        grabmod._qb_from_cfg = lambda c: FakeQb(["x"])
        try:
            swallowed = h._swallow_duplicate(body)
        finally:
            qbproxy.QbProxyHandler._send = old_send
            grabmod._qb_from_cfg = old_qb
        self.assertFalse(swallowed, "an expired intent must be left to qBittorrent")

    def test_bencode_rejects_short_string_and_trailing_bytes(self):
        with self.assertRaises(ValueError):
            bencode.parse_torrent(b"d4:infod5:filesl5:abe")
        good = make_torrent("X.2024", [("x.mkv", 10)])
        with self.assertRaises(ValueError):
            bencode.parse_torrent(good + b"junk")

    def test_api_rejects_bad_paging_and_oversized_post(self):
        cfg, ledger = new_cfg("singularr-r2-api-")
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(ledger_rec(
            "1", "9" * 40, "Alpha.2024", [["a.mkv", 10]])) + "\n")
        run_build(cfg, log=lambda *a: None)
        port = self._serve(cfg)
        key = local_key(cfg)
        base = f"http://127.0.0.1:{port}"
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(f"{base}/api/search?limit=abc&apikey={key}", timeout=30)
        self.assertEqual(cm.exception.code, 400)
        req = urllib.request.Request(f"{base}/api/grab?apikey={key}", data=b"x" * (2 * 1024 * 1024),
                                     method="POST", headers={"Content-Type": "application/json"})
        # the server refuses before reading the body, so the client may see the 413 or a reset
        try:
            urllib.request.urlopen(req, timeout=30)
            self.fail("an oversized POST must not be accepted")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 413)
        except (urllib.error.URLError, ConnectionError, OSError):
            pass

    def test_download_link_names_the_tracker(self):
        cfg, ledger = new_cfg("singularr-r2-link-")
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(ledger_rec(
            "1", "9" * 40, "Alpha.2024", [["a.mkv", 10]])) + "\n")
        run_build(cfg, log=lambda *a: None)
        port = self._serve(cfg)
        key = local_key(cfg)
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/torznab/api?t=search&apikey={key}", timeout=30) as r:
            body = r.read().decode()
        self.assertIn("tracker=example", body)

    def test_whole_grab_of_an_existing_partial_torrent_reenables_every_file(self):
        from singularr import grab as grabmod
        cfg, ledger = new_cfg("singularr-r2-whole-")
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(ledger_rec(
            "1", "a" * 40, "Whole.2024.1080p", [["w1.mkv", 10], ["w2.mkv", 10]])) + "\n")
        run_build(cfg, log=lambda *a: None)

        class HalfQb(FakeQb):
            def __init__(self, names):
                super().__init__(names)
                self._files[1]["priority"] = 0          # second file was disabled by an earlier grab

            def torrents_by_hash(self, h):
                return [{"hash": h}]

            def add(self, *a, **k):
                raise AssertionError("must not re-add an existing torrent")

            def resume(self, h):
                return ""

            def share_limit(self, h, ratio, seeding_time=-1):
                return "ok"

            def remove(self, *a, **k):
                return ""

        qb = HalfQb(["Whole.2024.1080p/w1.mkv", "Whole.2024.1080p/w2.mkv"])
        old_t, old_q = grabmod._torrent, grabmod._qb_from_cfg
        grabmod._torrent = lambda cfg_, tracker, site: b"d4:infod4:name5:Whol"
        grabmod._qb_from_cfg = lambda c: qb
        try:
            res = grabmod.grab(cfg, site_id="1")
        finally:
            grabmod._torrent, grabmod._qb_from_cfg = old_t, old_q
        self.assertTrue(res["ok"], res)
        self.assertEqual([f["priority"] for f in qb.files("a" * 40)], [1, 1])

    def test_qbproxy_does_not_answer_ok_when_the_slice_fails(self):
        from singularr import qbproxy, slices
        cfg, ledger = new_cfg("singularr-r2-honest-")
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(ledger_rec(
            "1", "c" * 40, "Twin.Show.S01-S02.1080p",
            [["S01/Twin Show S01E01.mkv", 100], ["S02/Twin Show S02E01.mkv", 100]])) + "\n")
        run_build(cfg, log=lambda *a: None)

        class DeafQb(FakeQb):
            def file_prio(self, h, ids, prio):
                pass                      # read-back will mismatch

        qb = DeafQb(["Twin.Show.S01-S02.1080p/S01/Twin Show S01E01.mkv",
                     "Twin.Show.S01-S02.1080p/S02/Twin Show S02E01.mkv"])
        slices.record_intent(cfg, "c" * 40, 1, "1")
        h = qbproxy.QbProxyHandler.__new__(qbproxy.QbProxyHandler)
        h.cfg = cfg
        torrent = make_torrent("Twin.Show.S01-S02.1080p",
                               [("S01/Twin Show S01E01.mkv", 100), ("S02/Twin Show S02E01.mkv", 100)])
        boundary = "----singularr-honest"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"torrents\"; "
                f"filename=\"p.torrent\"\r\nContent-Type: application/x-bittorrent\r\n\r\n"
                ).encode() + torrent + f"\r\n--{boundary}--\r\n".encode()
        h.headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        from singularr import grab as grabmod
        old_qb = getattr(grabmod, "_qb_from_cfg", None)
        grabmod._qb_from_cfg = lambda c: qb
        try:
            swallowed = h._swallow_duplicate(body)
        finally:
            grabmod._qb_from_cfg = old_qb
        self.assertFalse(swallowed, "a failed slice must not be answered Ok. to the arr")

    def test_sample_word_boundary(self):
        from singularr import records
        self.assertEqual(records.classify("Show/Samples.mkv")[1], "video")
        self.assertEqual(records.classify("Show/Show.Samples.mkv")[1], "video")
        self.assertEqual(records.classify("Show/show.sample.mkv")[1], "sample")
        self.assertEqual(records.classify("Show/Sample/clip.mkv")[1], "sample")

    def test_grab_site_id_needs_the_tracker_when_two_share_it(self):
        from singularr import grab as grabmod
        cfg, ledger = new_cfg("singularr-r2-scope-")
        cfg.trackers = [cfgmod.Tracker(name="one", torznab="http://127.0.0.1:9/x"),
                        cfgmod.Tracker(name="two", torznab="http://127.0.0.1:9/x")]
        ra = dict(ledger_rec("7", "c" * 40, "Alpha.2024", [["a.mkv", 10]]), tracker="one")
        rb = dict(ledger_rec("7", "d" * 40, "Beta.2024", [["b.mkv", 10]]), tracker="two")
        (ledger / "snapshot-2027-01-01.ndjson").write_text(json.dumps(ra) + "\n" + json.dumps(rb) + "\n")
        run_build(cfg, log=lambda *a: None)
        res = grabmod.grab(cfg, site_id="7", dry_run=True)
        self.assertFalse(res["ok"])
        self.assertIn("several trackers", res["error"])
        ok = grabmod.grab(cfg, site_id="7", tracker="two", dry_run=True)
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ok["info_hash"], "d" * 40)

    def test_qbproxy_token_prefix_is_enforced(self):
        from singularr import qbproxy
        cfg, _ledger = new_cfg("singularr-r2-token-")
        cfg.qbittorrent = {"url": "http://127.0.0.1:9", "proxy_token": "sekrit"}
        h = qbproxy.QbProxyHandler.__new__(qbproxy.QbProxyHandler)
        h.cfg = cfg
        h.path = "/api/v2/app/version"
        self.assertFalse(h._authorise(), "a path without the token must be refused")
        h.path = "/t/sekrit/api/v2/app/version"
        self.assertTrue(h._authorise())
        self.assertEqual(h.path, "/api/v2/app/version")
        cfg.qbittorrent = {"url": "http://127.0.0.1:9"}
        h.path = "/api/v2/app/version"
        self.assertTrue(h._authorise(), "no token configured = open, as before")


if __name__ == "__main__":
    unittest.main()
