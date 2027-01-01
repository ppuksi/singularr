# Singularr

A local file-level index of a Torznab tracker.

A tracker feed tells you a release's title and size. Singularr adds the file list inside each
release: which episodes a season pack holds, and every file name with its size. Search then works
on file names, a season pack matches an episode query, and a download can take one file out of a
three-hundred-file pack. The index runs on your own machine and searches never touch the tracker;
every `.torrent` still comes from the tracker with your own passkey.

## What it does

- Torznab endpoint: `t=caps`, `t=search`, `t=tvsearch`, `t=movie` for Prowlarr, Sonarr and Radarr.
- Search over titles **and** file paths. `S07E03` finds releases whose episode is only in the name.
- Episode table from the file names (`S01E02`, `1x02`, anime `- 07`), so `tvsearch&season=&ep=`
  matches a season pack that has no episode in its title.
- `t=get` is proxied to the tracker, never cached or re-served.
- Ledger importer for compressed snapshots and deltas: `.ndjson`, `.ndjson.xz`, `.ndjson.gz`,
  applied in edition order, with `removals` deleting a release everywhere it is stored.
- Season slices: `tvsearch&season=` on a multi-season pack answers with a single-season release,
  and the grab path downloads only that season's files. A second season taken from the same pack
  grows the selection: earlier seasons stay kept, the new one joins them. A pack the tracker did
  not mark `selective_allowed` is **not** sliced: it is offered whole, never as a part-grab.
- Ledger order is **rank first, then date**: every snapshot applies before any delta, so a delta
  dated before its snapshot cannot be undone by a later snapshot. `fetch` names its edition
  `delta-<tracker>-<ts>.ndjson` (two trackers can fetch in the same second).
- A delta that changes `private` or `piece_length`, or a file size, updates the release; a record is
  re-ingested only when the whole mutable field set matches.
- `selective_allowed` is enforced everywhere a part is taken: `POST /api/grab`, the CLI and the
  season-slice path (a slice intent is only recorded for a selective pack, and only for a season
  the pack actually holds). `force` overrides on the grab path.
- Identity of a record is its **path list**: a record whose info hash matches an indexed release
  but whose files differ is a conflict — reported, not applied. A record whose paths match but whose
  other fields changed (categories, ids, page URL, `selective_allowed`) updates the release.
- A malformed ledger line is skipped and counted, not fatal; the build commits per ledger file.
  Each record is applied inside a SQLite savepoint: a record that fails halfway rolls back its own
  removals, its counters and the in-memory index, so nothing half-applies.
- File API: `/api/search` returns the matching file rows, `/api/files?hash=` lists one release.
- Grab: take only the files you pick out of a pack (`add stopped` → `filePrio` 0/1 → resume → verify).
- qBittorrent proxy (`server.qb_proxy_port`, optional; `qbittorrent.proxy_token` locks it to a path
  prefix): lets an arr add the same pack again for a
  later season. The duplicate is recognised by info hash **before** the client sees it: the season
  selection is grown on the torrent already there and the proxy answers `200 Ok.` instead of
  qBittorrent's `409 Conflict`, so the arr keeps its queue item and imports normally. Point the
  arr's qBittorrent download client at the proxy and assign that client to the Singularr indexer
  (both Sonarr and Radarr support a per-indexer download client), leaving every other indexer on
  the direct client.

## Install

1. `git clone https://github.com/ppuksi/singularr && cd singularr`
2. `cp config.example.json config.json` and fill in `trackers[]`: name, Torznab URL, API key.
3. `python3 -m singularr fetch` — pages the catalogue, then one `t=get` per release. Paced, resumable.
   It writes a ledger edition (`delta-<timestamp>.ndjson`) next to its resume chunks; `build` reads
   the editions, never `ledger/chunks/`.
4. `python3 -m singularr build` — ledger (snapshot + deltas, plain or xz/gz) → SQLite with FTS5.
5. `python3 -m singularr serve` and `python3 -m singularr key` — add that key and
   `http://127.0.0.1:8895/torznab` to Prowlarr as a Torznab indexer.

Python 3.10+, standard library only. No database server, no build step.

## Configuration

Necessary:

| key | what |
|---|---|
| `trackers[].name` | short name, used for the ledger files and the guid |
| `trackers[].torznab` | the tracker's Torznab endpoint |
| `trackers[].api_key` | its API key |
| `server.port` | the port the shim listens on (default 8895) |

Everything else:

| key | default | what |
|---|---|---|
| `trackers[].guid_prefix` | — | guid prefix stripped off to get the tracker's own id (`example-1234` → `1234`) |
| `trackers[].categories` | `2000,3000,4000,5000,7000` | categories used to page the catalogue |
| `trackers[].min_interval` | `0.52` | seconds between requests; the sweep stays inside the tracker's rate limit |
| `trackers[].quota_reserve` | `3` | stop this many requests short of the limit and wait for the reset |
| `server.host` | `127.0.0.1` | bind address; set the LAN or tailnet address only if Prowlarr runs on another host |
| `server.public_url` | — | the URL clients call back. Defaults to `http://<host>:<port>`; the request's `Host` header is never trusted, because the Torznab links carry the local key |
| `qbittorrent.url` | — | only needed for `grab` |
| `qbittorrent.proxy_token` | — | optional: when set, the qB proxy only answers under `/t/<token>/...` (give the arr that `urlBase`) |
| `qbittorrent.category` | `singularr` | client category for grabbed torrents |
| `qbittorrent.username_env` / `password_env` | `QBIT_USERNAME` / `QBIT_PASSWORD` | names of the env vars holding the client credentials |

## API

| route | what it returns |
|---|---|
| `/torznab/api?t=caps` | what this index offers |
| `/torznab/api?t=search&q=` | release search over titles and file paths |
| `/torznab/api?t=tvsearch&q=&season=&ep=` | the same, filtered through the episode table |
| `/torznab/api?t=movie&q=&year=&imdbid=&tmdbid=` | the same, filtered by year and ids |
| `/torznab/api?t=get&id=` | the tracker's `.torrent`, passed through |
| `/api/search?q=` | release matches, each with the file rows that matched |
| `/api/files?hash=` | every file of one release |
| `POST /api/grab` | `{"site_id": "…", "paths": ["exact/file.mkv"], "pick": ["S03"], "dry_run": false, "force": false}` |
| `/api/stats` | index size, pack count, last build |

`/api/*` needs the key from `python3 -m singularr key` — in an `X-Api-Key` header or an `apikey`
query parameter. `dry_run: true` on a grab returns what would be taken and touches nothing.

Grab selection: `paths` are exact file rows of that release (anything else is refused and listed),
`pick` is a case-insensitive substring, both together are the union, neither takes the whole
release. A partial grab on a release whose `selective_allowed` is false is refused unless `force`.

## Grab

The media apps take a release whole or not at all, and refuse a multi-season pack outright. The
pick happens here instead: the release is added to qBittorrent stopped, every file gets priority 0
except the picked ones, then the torrent is resumed and the priorities are read back and verified.

```bash
python3 -m singularr grab --site 1234 --pick S03 --dry-run   # what would be taken
python3 -m singularr grab --site 1234 --pick S03             # season 3 only, not the pack
python3 -m singularr grab --site 1234                        # no picks = the whole release
```

A partial grab means the torrent will not complete. On a private tracker that can break the
hit-and-run rules, so check them first; every partial grab says so in `policy_note`.

## Ledger format

`docs/PROTOCOL.md` — the record schema (`singularr/1`), what a snapshot and a delta look like, and
the measured size of a real catalogue.

`docs/OPEN-ITEMS.md` — the known gaps that are design-level, not bugs (17 items: edition identity and
signing, tombstones, `selective_allowed` ownership, v2 hashes, the key in enclosure URLs, cross-tracker
identity, catalogue reconciliation, applied-edition state, category names, migration, padding, health
TTL, the missing ledger producer, health in a ledger-only world, edition filename conventions, the prototype), each with what "done" would look like, so they can
be picked up, argued about or dropped without re-deriving.

Files live under `ledger_dir` (default `ledger/`); `build` walks it recursively:

| file | what |
|---|---|
| `snapshot-YYYY-MM-DD.ndjson.xz` | full catalogue |
| `delta-YYYY-MM-DD.ndjson.xz` | changed records plus `{"removals": [info_hash, …]}` |

Order: rank first (every `snapshot-*` / `index-*` file applies before every `delta-*`), then by the
date inside the name. A record already in the
database with the same file list updates its mutable fields; a record with a different file list
for the same info hash is a conflict and is not applied; a `removals` entry deletes the release,
its files, episodes, health row and search entry.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

44 tests: fetch and build through a stub Torznab, caps, key enforcement, title and file-path
search, episode matching, padding excluded from size, the file API, the grab dry run, stats;
plus xz snapshot + delta removals, path indexing past 400 files per release, exact-path selection,
`selective_allowed` enforcement, the multi-season slice, a two-season multi-grab, the
qBittorrent proxy, and the audit regressions: `/api/*` key enforcement, no `Host` reflection, a
conflict decided on the path list, a delta update with an unchanged title, chunk exclusion,
slice read-back honesty, intent idempotency, a malformed ledger line, bencode depth limits and a
non-selective pack that is not sliced, an `index-*` snapshot ordered before a same-day delta,
and a record in an unknown schema refused.

## Limits

- Indexing a tracker from its feed costs one `t=get` per release. A tracker that publishes a
  ledger (snapshot + delta) removes that cost — that is what the format in `docs/PROTOCOL.md` is for.
- `grab` needs qBittorrent 5.x and credentials in env; the seed-ratio call is best effort because
  `torrents/setShareLimits` changed shape across 5.x.
- qBittorrent 5.3 answers HTTP 409 to a duplicate add. Without the qB proxy the second season of
  a pack is still downloaded (the watcher grows the selection), but the arr records a failed grab
  and has no queue item for that season, so it needs a manual import. With `server.qb_proxy_port`
  set and the arr pointed at the proxy, the add is answered `Ok.` and tracked normally.
- qBittorrent reports `progress` over the **selected** bytes (`(size - amount_left) / size`), so a
  partially-selected pack reaches 100% when its wanted files finish and the arr imports it.
- No settings UI. Configuration is the JSON file.
- Health numbers (seeders, peers, grabs) are a snapshot from the last catalogue pass.

## Licence

MIT.
