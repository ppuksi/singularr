"""Fetch a tracker catalogue into a ledger.

Two passes, deliberately separate:

  1. catalogue pass — t=search with no `q` and the parent categories pages the whole site;
                      gives the id list plus the volatile fields (seeders/peers/grabs).
  2. torrent pass   — t=get per release -> bencode -> info.files. This is the only place a
                      file list can come from unless the tracker publishes a ledger itself,
                      so it is also the part a tracker-side ledger makes unnecessary.

Requests are paced and the tracker's own rate-limit headers are obeyed: sweeps stay inside the
quota instead of tripping 429s.
"""
from __future__ import annotations

import json
import pathlib
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from . import bencode, records
from .config import Config, Tracker

NS = {"torznab": "http://torznab.com/schemas/2015/feed",
      "newznab": "http://www.newznab.com/DTD/2010/feeds/attributes/"}
UA = "singularr/0.1"


class Torznab:
    """One tracker's Torznab endpoint, paced, with a rate-limit guard."""

    def __init__(self, tracker: Tracker, ua: str = UA):
        self.t = tracker
        self.ua = ua
        self._next = 0.0

    def _wait(self) -> None:
        if self.t.min_interval <= 0:
            return
        while True:
            now = time.monotonic()
            if now >= self._next:
                self._next = now + self.t.min_interval
                return
            time.sleep(min(0.2, self._next - now))

    @staticmethod
    def _reset_wait(headers) -> float:
        reset = headers.get("X-RateLimit-Reset")
        if reset and str(reset).isdigit():
            return max(1.0, min(int(reset) - time.time() + 1.0, 90.0))
        ra = headers.get("Retry-After")
        if ra and str(ra).isdigit():
            return max(1.0, min(int(ra) + 1.0, 90.0))
        return 61.0

    def get(self, params: dict, timeout: int = 90, tries: int = 5, log=print) -> tuple[int, bytes]:
        url = f"{self.t.torznab}?{urllib.parse.urlencode(dict(params, apikey=self.t.api_key))}"
        last: tuple[int, bytes] = (0, b"")
        for attempt in range(tries):
            self._wait()
            req = urllib.request.Request(url, headers={"User-Agent": self.ua})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    body = r.read()
                    rem = r.headers.get("X-RateLimit-Remaining")
                    if rem and rem.isdigit() and int(rem) <= self.t.quota_reserve:
                        wait = self._reset_wait(r.headers)
                        log(f"   .. rate-limit guard: sleeping {wait:.0f}s")
                        time.sleep(wait)
                    return r.status, body
            except urllib.error.HTTPError as e:
                body = e.read()
                if e.code == 429:
                    wait = self._reset_wait(e.headers)
                    log(f"   .. 429: sleeping {wait:.0f}s")
                    time.sleep(wait)
                    last = (429, body)
                    continue
                if e.code in (500, 502, 503, 504, 403):
                    last = (e.code, body)
                    time.sleep(3.0 * (attempt + 1))
                    continue
                return e.code, body
            except Exception as e:  # noqa: BLE001 — timeouts, resets
                last = (0, str(e).encode())
                time.sleep(2.0 * (attempt + 1))
        return last


def parse_feed(body: bytes, tracker: Tracker) -> tuple[int | None, list[dict]]:
    root = ET.fromstring(body)
    resp = root.find(".//newznab:response", NS)
    total = None
    if resp is not None and (resp.get("total") or "").isdigit():
        total = int(resp.get("total"))
    items = []
    for it in root.findall(".//item"):
        attrs: dict[str, list[str]] = {}
        for a in it.findall("torznab:attr", NS):
            attrs.setdefault(a.get("name"), []).append(a.get("value"))
        pub = it.findtext("pubDate")
        items.append({
            "site_id": tracker.site_id(it.findtext("guid") or ""),
            "title": it.findtext("title"),
            "size": int(it.findtext("size") or 0),
            "added_at": _epoch(pub),
            "page_url": it.findtext("comments"),
            "attrs": attrs,
            "categories": attrs.get("category", []),
            "imdb": (attrs.get("imdb") or [None])[0],
            "tmdb": (attrs.get("tmdbid") or [None])[0],
        })
    return total, items


def _epoch(rfc822: str | None) -> int | None:
    if not rfc822:
        return None
    import email.utils
    try:
        return int(email.utils.parsedate_to_datetime(rfc822).timestamp())
    except Exception:  # noqa: BLE001
        return None


def catalogue_pass(tz: Torznab, log=print) -> list[dict]:
    """Page the whole catalogue with an empty query. Costs one request per page."""
    seen: dict[str, dict] = {}
    offset, total = 0, None
    while True:
        status, body = tz.get({"t": "search", "cat": tz.t.categories,
                               "limit": tz.t.page_size, "offset": offset})
        if status != 200:
            log(f"   catalogue offset={offset} -> HTTP {status}, stopping")
            break
        page_total, items = parse_feed(body, tz.t)
        if page_total:                      # a page without <total> must not reset a known total
            total = page_total
        if not items:
            break
        for it in items:
            seen[it["site_id"]] = it
        offset += len(items)
        log(f"   catalogue: offset={offset} collected={len(seen)}"
            + (" (tracker reports no total: paging until a short page)" if total is None else ""))
        if total is not None and offset >= total:
            break
        if total is None and len(items) < tz.t.page_size:
            break
    return list(seen.values())


def torrent_pass(tz: Torznab, site_id: str) -> tuple[dict | None, str]:
    status, body = tz.get({"t": "get", "id": site_id})
    if status == 404:
        return None, "dead"
    if status != 200:
        return None, f"http{status}"
    try:
        parsed = bencode.parse_torrent(body)
    except Exception as e:  # noqa: BLE001
        return None, f"torrent:{type(e).__name__}"
    return parsed, "ok"


class _nullcontext:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


def run_fetch(cfg: Config, tracker_name: str | None = None, log=print,
              max_new: int | None = None, refresh_catalogue: bool = True) -> dict:
    tracker = cfg.tracker(tracker_name)
    tz = Torznab(tracker)
    cfg.chunks_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    n = 2
    while (cfg.chunks_dir / f"{tracker.name}-{ts}.ndjson").exists():   # two runs in one second
        ts = f"{time.strftime('%Y%m%d-%H%M%S')}-{n}"
        n += 1

    # 1. catalogue (ids + health). Reused when it is fresh: it costs quota.
    cat_path = cfg.catalogue_path(tracker.name)
    cat: list[dict] = []
    if cat_path.exists():
        cat = json.loads(cat_path.read_text())
        log(f"== catalogue ==  reused {cat_path.name}: {len(cat)} items")
    if refresh_catalogue or not cat:
        log("== catalogue pass ==")
        cat = catalogue_pass(tz, log=log)
        cat_path.write_text(json.dumps(cat))
        log(f"   wrote {cat_path.name} ({len(cat)} items)")

    # 2. what the ledger already holds
    known: set[str] = set()
    for chunk in sorted(cfg.chunks_dir.glob(f"{tracker.name}-*.ndjson")):
        for line in chunk.open():
            try:
                known.add(json.loads(line)["site_id"])
            except Exception:  # noqa: BLE001
                pass
    dead_path = cfg.ledger_dir / f"dead-{tracker.name}.json"
    dead: dict = json.loads(dead_path.read_text()) if dead_path.exists() else {}

    todo = [c["site_id"] for c in cat if c["site_id"] not in known and c["site_id"] not in dead]
    if max_new is not None:
        todo = todo[:max_new]
    log(f"== torrent pass ==  known={len(known)} dead={len(dead)} to_fetch={len(todo)}")

    by_id = {c["site_id"]: c for c in cat}
    out = cfg.chunks_dir / f"{tracker.name}-{ts}.ndjson"
    ok = dead_new = bad = 0
    seen_hashes: dict[str, str] = {}
    if not todo:
        out = None                        # nothing new: never create (or truncate) a chunk
    with (out.open("w") if out is not None else _nullcontext()) as fh:
        for i, site_id in enumerate(todo, 1):
            parsed, status = torrent_pass(tz, site_id)
            if status == "ok" and parsed:
                rec = records.build_record(tracker.name, site_id, by_id.get(site_id, {}), parsed)
                rec["seen_at"] = int(time.time())
                if rec["info_hash"] in seen_hashes:
                    rec["duplicate_of_site_id"] = seen_hashes[rec["info_hash"]]
                seen_hashes.setdefault(rec["info_hash"], site_id)
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                ok += 1
            elif status == "dead":
                dead[site_id] = int(time.time())
                dead_new += 1
            else:
                bad += 1
                log(f"   !! id={site_id} {status}")
            if i % 200 == 0:
                fh.flush()
                log(f"   {i}/{len(todo)} ok={ok} dead={dead_new} bad={bad}")
    dead_path.write_text(json.dumps(dead, indent=0))

    # the chunk under ledger/chunks is the fetch's resume store; the ledger EDITION is what
    # `build` ingests. Keeping them separate matters: a chunk still holding a record must not
    # resurrect it after a delta removed it.
    edition = None
    if out is not None and out.exists() and out.stat().st_size > 0:
        edition = cfg.ledger_dir / f"delta-{tracker.name}-{ts}.ndjson"
        n = 2
        while edition.exists():          # two trackers (or two runs) must not share an edition name
            edition = cfg.ledger_dir / f"delta-{tracker.name}-{ts}-{n}.ndjson"
            n += 1
        edition.write_bytes(out.read_bytes())
        log(f"   ledger edition: {edition.name}")
    return {"ok": ok, "dead": dead_new, "errors": bad, "chunk": str(out) if out else None,
            "edition": str(edition) if edition else None,
            "catalogue": len(cat), "known": len(known)}
