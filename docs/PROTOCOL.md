# The ledger format (schema `singularr/1`)

A tracker publishes its catalogue **with file lists** as a versioned file. A client indexes that
file and answers searches locally. This is what the file looks like, and what it costs.

Everything with a number here was measured on a real private tracker (5,639 releases, 72,432 file
paths) with the code in this repo.

## The file

One edition per release of the ledger, NDJSON, UTF-8, xz.

```
index-2027-01-01.ndjson.xz     snapshot — every live release
delta-2027-01-02.ndjson.xz     changes since the previous edition
```

### A record

```json
{
  "schema": "singularr/1",
  "tracker": "example",
  "site_id": "1234",
  "info_hash": "0123456789abcdef0123456789abcdef01234567",
  "title": "Example.Show.2024.S01-S02.1080p.WEB-DL.x264-GROUP",
  "info_name": "Example Show 2024 S01-S02 1080p WEB-DL x264-GROUP",
  "added_at": 1790000000,
  "size": 5368709120,
  "categories": ["5000", "105000"],
  "files": [
    ["S01/Example Show 2024 S01E01 Pilot 1080p WEB-DL x264-GROUP.mkv", 671088640],
    ["S01/Example Show 2024 S01E02 Second 1080p WEB-DL x264-GROUP.mkv", 655360000],
    ["Example.Show.2024.S01-S02.1080p.WEB-DL.x264-GROUP.nfo", 1024]
  ],
  "selective_allowed": true,
  "imdb": "0000000",
  "tmdb": "0",
  "page_url": "https://tracker/torrents/1234/example-show-2024"
}
```

| field | why it is there |
|---|---|
| `info_hash` | joins the release to the swarm, the magnet and the announce; also the dedupe key across trackers. 40 hex (v1) or 64 hex (v2) |
| `site_id` | rebuilds the page and the download URL |
| `title` | the tracker's display name — what the media apps match on |
| `info_name` | the torrent's root name. It differs from the title (apostrophes, `.mkv`, spaces) and path resolution needs it |
| `added_at` | freshness, delta windowing, sort order (epoch seconds) |
| `size` | payload bytes, **padding excluded** (see below) |
| `categories` | parent bucket for app filtering plus the tracker's own category id |
| `files` | `[path, size]` pairs. Paths are relative to the torrent root; padding files are omitted |
| `selective_allowed` | the tracker's permission bit for taking part of a release |
| `imdb` / `tmdb` | id matching in the media apps |

### A delta

Same record shape, plus a removals list for deleted releases:

```json
{"schema": "singularr/1", "tracker": "example", "removals": ["<info_hash>", "..."]}
```

File lists are immutable for a given info hash, so a delta is additive except for removals. A
client that holds the previous edition never has to re-read a release it already has.

Edition order matters: rank first — every snapshot file (`snapshot-*` or `index-*`) applies before
every delta — then by the date in the filename within each rank. A removal deletes the release together with its file rows, episode rows, health and
search entry. A record that reappears with the same info hash and a different file list is a
conflict — it is reported and not applied, because the file list cannot change for one info hash.

### `selective_allowed`

The one field that is policy rather than data. The client refuses a part-grab of a release whose
`selective_allowed` is false (an explicit `force` overrides). A tracker that wants selective
download to be a per-release permission sets this field per release; a tracker that never wants it
sets it false everywhere. `true` means the receiver may take a subset of the files.

## Size

Measured on 5,639 releases and 72,432 file paths:

| | size | per release |
|---|---|---|
| snapshot, xz | **1.09 MB** | 193 B |
| snapshot raw NDJSON | 10.7 MB | 1,899 B |
| per file path | 15 B xz / 148 B raw | |
| packs only (more than one media file, 1,394 releases) | 0.68 MB | 490 B |
| daily delta (56 uploads/day) | **11 KB** | |
| weekly delta | 74 KB | |
| monthly delta | 317 KB | |

At 193 bytes per release: 50,000 releases ≈ 9.6 MB, 100,000 ≈ 19.3 MB, 500,000 ≈ 96.5 MB.

So a full catalogue for a mid-sized tracker is about a megabyte, and a daily delta is about a text
message. Distribution is not the hard part.

## Where the file list comes from

A tracker already has it: the `info` dict of the `.torrent` it parses at upload carries `name`,
`files[].path` and `files[].length`. Exporting a ledger is a dump of that column.

A client that has to rebuild it from a Torznab feed must fetch one `.torrent` per release —
5,639 requests for the catalogue above, roughly an hour inside that tracker's rate limit, and the
same again for every new release. That is the load a published ledger removes.

## Distribution

| option | suits | note |
|---|---|---|
| HTTPS with the user's passkey | deltas | 11 KB/day. No meaningful load |
| single-file torrent + magnet | the snapshot | peer-served and needs no auth per request; costs seeding and a seed to bootstrap |

Both can coexist: snapshot as a torrent, delta over HTTPS.

Encrypting the file is a membership and revocation lever, not confidentiality — a leaked encrypted
ledger leaks exactly what a leaked `.torrent` does. The `info_hash` inside the record already
anchors integrity against the tracker. Worth adding as a member feature; not needed to start.

## Two data notes

1. **BEP-47 padding.** Some torrent builders insert `.pad/*` zero-fill entries. They are not
   payload: drop them from `files`, from `size` and from the file count. Measured: three torrents
   in the catalogue carried them, and the tracker's own listing counted them for one of those
   three, so the feed size and the torrent total disagreed by 174 MB. The ledger should say once
   which number it publishes.
2. **Category ids need names.** A feed usually declares only the parent buckets (2000 / 3000 /
   4000 / 5000 / 7000) while items also carry a `1000xx` id that is named nowhere. A ledger that
   ships its own category names saves clients from guessing.

## Policy points a tracker has to decide

**Selective download and hit-and-run.** Taking part of a pack means the torrent never completes.
`selective_allowed` carries the rule per release. Three shapes:

- flag packs selective-allowed and exempt them from hit-and-run while the grabbed files keep seeding
  for N days;
- require a minimum seed set (for example the smallest files, or a share of the payload);
- keep the rule as it is and let the client warn. `grab` answers with a `policy_note` when it takes
  part of a release.

**Scope.** In the measured catalogue, 24.7 % of releases carry more than one media file, but they
hold 80.3 % of all file paths. A packs-only ledger is 0.68 MB and 23 % of the daily uploads; the
rest of the catalogue still benefits from local search but has little to pick inside.

**Cadence.** 56 uploads a day average (median 46 over thirty days). Daily deltas cost about 11 KB,
so daily is the obvious default with a weekly snapshot for the torrent artifact.
