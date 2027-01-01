"""Command line: fetch | build | serve | grab | key."""
from __future__ import annotations

import argparse
import json
import sys

from . import config as cfgmod


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="singularr", description="local file-level index for Torznab trackers")
    ap.add_argument("--config", default=cfgmod.DEFAULT_CONFIG)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("fetch", help="pull a tracker catalogue into the ledger")
    p.add_argument("--tracker")
    p.add_argument("--max-new", type=int, default=None)
    p.add_argument("--reuse-catalogue", action="store_true",
                   help="skip the catalogue pass and reuse the stored id list")

    p = sub.add_parser("build", help="ledger -> SQLite + FTS5")
    p.add_argument("--rebuild", action="store_true")

    p = sub.add_parser("serve", help="run the Torznab shim + file API")
    p.add_argument("--host")
    p.add_argument("--port", type=int)

    p = sub.add_parser("grab", help="take only the picked files of a release")
    p.add_argument("--site")
    p.add_argument("--hash")
    p.add_argument("--pick", action="append", default=[], help="substring of a path; repeatable")
    p.add_argument("--paths", action="append", default=[], help="exact file path; repeatable")
    p.add_argument("--force", action="store_true", help="override selective_allowed")
    p.add_argument("--category")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--cleanup", action="store_true", help="remove the torrent again after verifying")

    sub.add_parser("key", help="print the local Torznab API key")

    a = ap.parse_args(argv)
    cfg = cfgmod.load(a.config)

    if a.cmd == "fetch":
        from .fetch import run_fetch
        res = run_fetch(cfg, tracker_name=a.tracker, max_new=a.max_new,
                        refresh_catalogue=not a.reuse_catalogue)
        print(json.dumps(res, indent=1))
        return 0

    if a.cmd == "build":
        from .build import run_build
        run_build(cfg, rebuild=a.rebuild)
        return 0

    if a.cmd == "serve":
        from .server import run_server
        return run_server(cfg, host=a.host, port=a.port)

    if a.cmd == "key":
        from .server import local_key
        print(local_key(cfg))
        return 0

    if a.cmd == "grab":
        from .grab import Qb, _qb_from_cfg, grab
        if not (a.site or a.hash):
            ap.error("grab needs --site or --hash")
        res = grab(cfg, site_id=a.site, info_hash=a.hash, picks=a.pick, exact_paths=a.paths,
                   category=a.category, dry_run=a.dry_run, force=a.force)
        print(json.dumps(res, indent=1, ensure_ascii=False))
        if a.cleanup and res.get("ok") and not a.dry_run:
            _qb_from_cfg(cfg).remove(res["hash"], delete_files=True)
        return 0 if res.get("ok") else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
