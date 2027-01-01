"""Configuration: one JSON file next to the database."""
from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass, field

DEFAULT_CONFIG = "config.json"


@dataclass
class Tracker:
    name: str
    torznab: str                       # e.g. https://tracker.example/torznab/api
    api_key: str = ""
    guid_prefix: str = ""              # guid "<prefix>1234" -> site_id 1234
    categories: str = "2000,3000,4000,5000,7000"
    page_size: int = 100
    min_interval: float = 0.52         # seconds between requests; 0 = no pacing
    quota_reserve: int = 3             # wait for the reset with this many requests left

    def site_id(self, guid: str) -> str:
        if self.guid_prefix and guid.startswith(self.guid_prefix):
            return guid[len(self.guid_prefix):]
        return guid.rsplit("-", 1)[-1] if "-" in guid else guid


@dataclass
class Config:
    path: pathlib.Path
    root: pathlib.Path
    trackers: list[Tracker] = field(default_factory=list)
    db: pathlib.Path = None
    ledger_dir: pathlib.Path = None
    host: str = "127.0.0.1"
    port: int = 8895
    qb_proxy_port: int = 0             # 0 = no qBittorrent proxy
    public_url: str = ""               # URL clients use to call back; default = host:port
    qbittorrent: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.db is None:
            self.db = self.root / "db" / "singularr.db"
        if self.ledger_dir is None:
            self.ledger_dir = self.root / "ledger"

    def tracker(self, name: str | None = None) -> Tracker:
        if not self.trackers:
            raise SystemExit("no trackers configured")
        if name is None:
            if len(self.trackers) == 1:
                return self.trackers[0]
            raise SystemExit("several trackers configured: pass --tracker")
        for t in self.trackers:
            if t.name == name:
                return t
        raise SystemExit(f"unknown tracker {name!r}")

    @property
    def chunks_dir(self) -> pathlib.Path:
        return self.ledger_dir / "chunks"

    def catalogue_path(self, tracker: str) -> pathlib.Path:
        return self.ledger_dir / f"catalogue-{tracker}.json"


def load(path: str | pathlib.Path | None = None) -> Config:
    p = pathlib.Path(path or DEFAULT_CONFIG).expanduser().resolve()
    if not p.exists():
        raise SystemExit(f"no config at {p} — copy config.example.json to {p.name} and fill it in")
    raw = json.loads(p.read_text())
    root = p.parent
    trackers = [Tracker(**t) for t in raw.get("trackers", [])]
    server = raw.get("server", {})
    cfg = Config(path=p, root=root, trackers=trackers,
                 host=server.get("host", "127.0.0.1"), port=int(server.get("port", 8895)),
                 qb_proxy_port=int(server.get("qb_proxy_port", 0)),
                 public_url=server.get("public_url", ""),
                 qbittorrent=raw.get("qbittorrent", {}))
    if raw.get("db"):
        cfg.db = (root / raw["db"]).resolve()
    if raw.get("ledger_dir"):
        cfg.ledger_dir = (root / raw["ledger_dir"]).resolve()
    return cfg
