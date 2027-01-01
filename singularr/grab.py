"""Take only the picked files out of a multi-file release.

This is the "singular grab": a media app can only accept or reject a whole release, so when a
pack is what you want (and it is too big, or it spans more seasons than you asked for), the
pick has to happen somewhere else. It happens here, using the file list already in the index:

  1. resolve the release -> exact file paths
  2. fetch the tracker's .torrent (t=get, the user's own passkey)
  3. add it to the download client STOPPED so nothing moves yet
  4. read the client's own file list back, set filePrio 0 for everything else and 1 for the picks
  5. resume, then verify the priorities on read-back
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import pathlib
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import Config

UA = "singularr/0.1"
CATEGORY = "singularr"
PRIVATE_RATIO = 3.0


class Qb:
    """The slice of the qBittorrent 5.x Web API this needs."""

    def __init__(self, url: str, username: str = "", password: str = ""):
        self.url = url.rstrip("/")
        self.user = username
        self.password = password
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def _call(self, path: str, data: dict | bytes | None = None, headers: dict | None = None):
        body = None
        if isinstance(data, bytes):
            body = data
        elif data is not None:
            body = urllib.parse.urlencode(data).encode()
        hdrs = {"Referer": self.url, "User-Agent": UA}
        hdrs.update(headers or {})
        req = urllib.request.Request(self.url + path, data=body, headers=hdrs)
        with self.op.open(req, timeout=60) as r:
            raw = r.read()
        text = raw.decode("utf-8", "replace").strip()
        if not text:
            return ""
        if text[:1] in "[{":
            return json.loads(text)
        return text

    def login(self):
        if not (self.user and self.password):
            raise RuntimeError("no qBittorrent credentials configured")
        self._call("/api/v2/auth/login", {"username": self.user, "password": self.password})
        return self

    def version(self):
        return self._call("/api/v2/app/version")

    def torrents_by_hash(self, h: str):
        return self._call(f"/api/v2/torrents/info?hashes={h}") or []

    def add(self, name: str, blob: bytes, category: str = CATEGORY, savepath: str | None = None):
        """Add with stopped=true so file priorities can be set before a byte moves."""
        boundary = "----singularr" + str(int(time.time() * 1000))
        parts: list[bytes] = []

        def field(k, v):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())

        field("stopped", "true")
        field("category", category)
        if savepath:
            field("savepath", savepath)
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="torrents"; '
                      f'filename="{name}"\r\nContent-Type: application/x-bittorrent\r\n\r\n').encode())
        parts.append(blob)
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        return self._call("/api/v2/torrents/add", b"".join(parts),
                          {"Content-Type": f"multipart/form-data; boundary={boundary}"})

    def files(self, h: str):
        rows = self._call(f"/api/v2/torrents/files?hash={h}") or []
        return [{"index": int(f["index"]), "name": f["name"], "size": int(f.get("size") or 0),
                 "priority": int(f.get("priority") or 0), "progress": float(f.get("progress") or 0)}
                for f in rows]

    def file_prio(self, h: str, ids: list[int], prio: int):
        if not ids:
            return
        return self._call("/api/v2/torrents/filePrio",
                          {"hash": h, "id": "|".join(str(i) for i in ids), "priority": str(prio)})

    def resume(self, h: str):
        """qB 5.x renamed resume -> start (torrents/resume answers 404 since 5.0)."""
        try:
            return self._call("/api/v2/torrents/start", {"hashes": h})
        except urllib.error.HTTPError:
            return self._call("/api/v2/torrents/resume", {"hashes": h})

    def remove(self, h: str, delete_files: bool = True):
        return self._call("/api/v2/torrents/delete",
                          {"hashes": h, "deleteFiles": "true" if delete_files else "false"})

    def share_limit(self, h: str, ratio: float, seeding_time: int = -1):
        """Best effort — setShareLimits changed shape across 5.x; a refusal must not abort."""
        last = None
        for payload in ({"hashes": h, "ratioLimit": ratio, "seedingTimeLimit": seeding_time,
                         "inactiveSeedingTimeLimit": seeding_time, "shareLimitAction": "Default"},
                        {"hashes": h, "ratioLimit": str(ratio), "seedingTimeLimit": str(seeding_time)}):
            try:
                return self._call("/api/v2/torrents/setShareLimits", payload)
            except urllib.error.HTTPError as e:  # noqa: PERF203
                last = e
        return f"setShareLimits refused ({last.code if last else '?'}); client default applies"


def _qb_from_cfg(cfg: Config) -> Qb:
    qbc = cfg.qbittorrent or {}
    if not qbc.get("url"):
        raise RuntimeError("no qbittorrent.url in the config")
    user_env = qbc.get("username_env", "QBIT_USERNAME")
    pass_env = qbc.get("password_env", "QBIT_PASSWORD")
    user = os.environ.get(user_env) or qbc.get("username", "")
    pw = os.environ.get(pass_env) or qbc.get("password", "")
    if not (user and pw):
        cf = qbc.get("credentials_file")
        if cf:
            p = pathlib.Path(cf) if pathlib.Path(cf).is_absolute() else cfg.root / cf
            if p.exists():
                d = json.loads(p.read_text())
                user, pw = d.get("username", user), d.get("password", pw)
    return Qb(qbc["url"], user, pw).login()


def _resolve(cfg: Config, site_id: str | None, info_hash: str | None,
             tracker: str | None = None):
    """A site_id is only unique inside one tracker: an ambiguous lookup returns None."""
    con = sqlite3.connect(cfg.db)
    con.row_factory = sqlite3.Row
    try:
        if info_hash:
            rows = con.execute("SELECT * FROM releases WHERE info_hash=?", (info_hash,)).fetchall()
        elif site_id and tracker:
            rows = con.execute("SELECT * FROM releases WHERE site_id=? AND tracker=?",
                               (str(site_id), tracker)).fetchall()
        elif site_id:
            rows = con.execute("SELECT * FROM releases WHERE site_id=?", (str(site_id),)).fetchall()
        else:
            return None
        return rows[0] if len(rows) == 1 else None
    finally:
        con.close()


def _files(cfg: Config, rel_id: int):
    con = sqlite3.connect(cfg.db)
    con.row_factory = sqlite3.Row
    try:
        return con.execute("SELECT idx, path, size, kind FROM files WHERE rel_id=? ORDER BY idx",
                           (rel_id,)).fetchall()
    finally:
        con.close()


def _torrent(cfg: Config, tracker_name: str, site_id: str) -> bytes:
    tracker = cfg.tracker(tracker_name)
    url = f"{tracker.torznab}?t=get&id={site_id}&apikey={tracker.api_key}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=90) as r:
        blob = r.read()
    if not blob.startswith(b"d"):
        raise RuntimeError(f"tracker answered {blob[:120]!r} instead of a torrent")
    return blob


def grab(cfg: Config, site_id: str | None = None, info_hash: str | None = None,
         picks: list[str] | None = None, exact_paths: list[str] | None = None,
         category: str | None = None, dry_run: bool = False, force: bool = False,
         tracker: str | None = None) -> dict:
    """Selection: `exact_paths` must be file rows of this release and nothing else is taken;
    `picks` are case-insensitive substrings. Both given = the union. Neither = the whole release."""
    rel = _resolve(cfg, site_id, info_hash, tracker)
    if not rel:
        return {"ok": False, "error": "release not in the index"
                                      + (" (pass tracker= or info_hash= if several trackers share "
                                         "that site_id)" if site_id and not tracker and not info_hash
                                         else "")}
    files = _files(cfg, rel["rel_id"])
    all_paths = [f["path"] for f in files]
    sizes = {f["path"]: f["size"] for f in files}

    exact = list(exact_paths or [])
    unknown = [p for p in exact if p not in all_paths]
    if unknown:
        return {"ok": False, "error": f"{len(unknown)} path(s) are not files of this release",
                "unknown": unknown[:20], "available": all_paths[:40]}

    selected: list[str] = []
    if picks:
        selected = [p for p in all_paths if any(s.lower() in p.lower() for s in picks)]
    selected = sorted(set(selected) | set(exact))
    missing = [s for s in (picks or []) if not any(s.lower() in p.lower() for p in all_paths)]
    if (picks or exact) and not selected:
        return {"ok": False, "error": "no file matched the pick", "patterns": picks,
                "available": all_paths[:40]}
    want = selected or all_paths
    whole = len(want) == len(all_paths)

    if not whole and not rel["selective_allowed"] and not force:
        return {"ok": False, "error": "this release is not marked selective_allowed: the tracker "
                                      "does not allow taking part of it (pass force to override)",
                "file_count": len(all_paths), "picked": len(want),
                "selective_allowed": False}

    summary = {
        "site_id": rel["site_id"], "info_hash": rel["info_hash"], "title": rel["title"],
        "file_count": len(all_paths), "picked": len(want),
        "picked_bytes": sum(sizes.get(p, 0) for p in want), "total_bytes": rel["size"],
        "whole_release": whole, "unmatched_patterns": missing, "private_tracker": bool(rel["private"]),
    }
    if not whole:
        summary["policy_note"] = (
            "partial grab: the torrent will not complete, so the tracker's hit-and-run rules may "
            "apply. Check them before doing this on a private tracker.")
    if dry_run:
        summary.update({"ok": True, "dry_run": True, "files": want[:50]})
        return summary

    blob = _torrent(cfg, rel["tracker"], rel["site_id"])
    qb = _qb_from_cfg(cfg)
    cat = category or (cfg.qbittorrent or {}).get("category") or CATEGORY
    ih = rel["info_hash"]

    added = False
    if not qb.torrents_by_hash(ih):
        qb.add(f"{rel['title']}.torrent", blob, category=cat)
        for _ in range(40):
            if qb.torrents_by_hash(ih):
                break
            time.sleep(0.5)
        if not qb.torrents_by_hash(ih):
            return {"ok": False, "error": "the client did not accept the torrent", **summary}
        added = True

    qbfiles = qb.files(ih)
    # client names carry the torrent's root folder for multi-file torrents, index paths do not
    root = (rel["info_name"] or "").rstrip("/")
    by_name: dict[str, dict] = {}
    for f in qbfiles:
        by_name.setdefault(f["name"], f)
        if root and f["name"].startswith(root + "/"):
            by_name.setdefault(f["name"][len(root) + 1:], f)

    sel_ids: list[int] = []
    unmatched: list[str] = []
    for p in want:
        f = by_name.get(p)
        if f is None:
            sfx = [x for x in qbfiles if x["name"].endswith("/" + p) or x["name"] == p]
            f = sfx[0] if len(sfx) == 1 else None
        if f is None:
            unmatched.append(p)
        else:
            sel_ids.append(f["index"])
    if unmatched:
        if added:                           # do not leave a stopped torrent we just added behind
            qb.remove(ih, delete_files=True)
        return {"ok": False, "error": f"{len(unmatched)} picked path(s) not in the client's file list",
                "unmatched": unmatched[:20], **summary}

    all_ids = [f["index"] for f in qbfiles]
    prev_sel = set() if added else {f["index"] for f in qbfiles if f["priority"] > 0}
    sel = sorted(prev_sel | set(sel_ids))
    if len(sel) < len(all_ids):
        qb.file_prio(ih, all_ids, 0)
        qb.file_prio(ih, sel, 1)
    elif not added:
        # whole-release grab of a torrent that was already partially selected: re-enable all
        qb.file_prio(ih, all_ids, 1)
    qb.resume(ih)
    share = qb.share_limit(ih, PRIVATE_RATIO if rel["private"] else 1.0, -1)

    check = {f["index"]: f["priority"] for f in qb.files(ih)}
    ok = all(check.get(i) == 1 for i in sel) and all(check.get(i) == 0 for i in all_ids if i not in sel)
    if not ok and added:
        qb.remove(ih, delete_files=True)
    return {"ok": ok, "hash": ih, "added": added, "selected": len(sel), "of": len(all_ids),
            "priority_readback": "clean" if ok else "mismatch", "share_limit": share, **summary}
