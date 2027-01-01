# Open items — known gaps, not bugs

Everything here is known. It was found during the audit rounds behind **v0.4.0 – v0.5.1** (see the
commit log) and is left open deliberately: it is a **design decision**, a **tracker-side contract**,
or something for the tracker admins to think about — not a defect in this code.

Each item states what is missing, what breaks today because of it, and what "done" would look like,
so it can be picked up, argued about, or dropped without re-deriving it.

Status per item: **open** · **partial** (a client half exists) · **tracker-side** (the client can
only prepare for it).

---

## 1. Edition identity — no `seq`, parent hash or record count — **open**

Edition order is decided by the filename: rank first (every `snapshot-*` / `index-*` file before
every `delta-*`), then by the date inside the name. Nothing in an edition proves it follows the
previous one, and `docs/PROTOCOL.md` has no header record at all.

- What is missing: `seq` (monotonic), `prev` (digest of the previous edition), `records` (count),
  `edition_id`.
- What breaks today: a client that misses one delta indexes a stale picture with no way to notice;
  a mislabelled or renamed file silently reorders history.
- Done looks like: a header record in every edition; `build` refuses an edition whose `prev` does not
  match the last applied one and reports the gap.
- Code: `singularr/build.py` (`ledger_files`, `ingest`), `docs/PROTOCOL.md`.

## 2. No signature or checksum per edition — **open** — tracker-side

Integrity rests on the info hashes inside the records, which the publisher chooses. An edition can be
altered in transit unnoticed.

- What is missing: a SHA-256 of the file, published out of band or as a detached signature from the
  tracker's key.
- Done looks like: `fetch`/`build` verifies a sidecar digest before applying an edition; the protocol
  says where the digest comes from (tracker key, HTTPS-only, digest list).
- Code: none yet.

## 3. No tombstone or re-appearance rule — **open**

`removals` only helps a client that already indexed the release, and removals are not persisted.

- What breaks today: ordering is rank first, then date (`build.py` `ledger_files`), so **every**
  delta applies after **every** snapshot. A snapshot that re-publishes a release which an *older*
  delta removed therefore loses: `snapshot-2027-01-01` + `index-2027-01-20` + `delta-2027-01-05`
  ends with the release deleted. And a client that never saw a delta (or dropped it during a
  rotation) keeps the removed release live for good.
- Blocker: this cannot be settled until editions carry `seq` / `prev` (item 1) — a filename cannot
  say "this snapshot supersedes that delta". `docs/PROTOCOL.md` also calls a re-appearance with a
  different file list a conflict, which is not a resurrection rule either.
- What is missing: a tombstone table with a retention window, and a rule for re-appearance.
- Done looks like: the protocol names the retention window and the supersede rule; the client keeps
  tombstones for it; a post-removal insert is treated as new, not as a conflict.
- Code: `singularr/build.py` (`_delete_release`, `SCHEMA`).

## 4. `selective_allowed` has no tracker source yet — **partial**

`docs/PROTOCOL.md` describes `selective_allowed` as a per-release permission from the tracker. No
tracker publishes it, and the two code paths treat that differently:

- the **ledger path stores what the record says** (`build.py` `_insert_release`): a record without the
  field lands as `0` = *deny*, not as a guess — so a tracker that omits it makes every release
  non-selective on a ledger-fed index;
- only the client's own scrape path guesses: `records.build_record()` sets it to `len(media) > 1`
  (a count of video/audio files, not a file count).

- What is missing: the tracker sending the field per release — and, if the H&R policy differs, a way
  to express more than one bit (the protocol text names several shapes; the record carries one
  boolean).
- Done looks like: the record carries `selective_allowed` from the tracker plus (optionally)
  `policy: "exempt" | "min_seed" | "none"`; `build_record` stops guessing when the field is present.
- Code: `singularr/build.py` (`_insert_release`), `singularr/records.py` (`build_record`),
  `singularr/grab.py`, `singularr/server.py`.

## 5. v2 / hybrid hashes documented, only v1 computed — **partial**

`docs/PROTOCOL.md` says an info hash is 40 or 64 hex characters. `bencode.info_hash()` computes the
v1 SHA-1 **over a re-encode** of the parsed dict: there is no v2 path (no truncated SHA-256), and
the original info bytes are never hashed.

- What breaks today: a hybrid torrent, or one whose info dict has a non-canonical key order, hashes
  differently here than at the tracker.
- Done looks like: `info_hash` identical to the tracker's for hybrid torrents (hash the `info` byte
  span from the blob instead of re-encoding); a stated decision for v2; a test with a generated
  hybrid torrent.
- Code: `singularr/bencode.py` (`bdecode`, `info_hash`, `parse_torrent`).

## 6. The local key rides in every enclosure URL — **open — code choice**

`item_xml()` builds `.../torznab/api?t=get&id=N&tracker=T&apikey=<local key>`, so any client that can
read the feed can read the key. Log redaction (`server.py` `log_message`) protects the server's
stdout, not the client's copy.

- This is a decision made in code, not a tracker-side matter. Binding the shim to a LAN/tailnet
  address (documented in the README) is a mitigation, not the root fix.
- Options: a download URL carrying an opaque download id (needs a token table in `meta`), or
  certificate/header auth where the arr supports it.
- Done looks like: the enclosure URL no longer contains the API key, and the feed is still usable by
  Prowlarr.
- Code: `singularr/server.py` (`item_xml`).

## 7. Releases are never removed when the catalogue changes — **open**

`fetch` only adds releases it has not seen and marks a release dead when `t=get` returns 404. A
release that vanishes from the catalogue, or whose title / categories / ids change there, is never
reconciled.

- What breaks today: removed releases stay searchable; tracker-side metadata edits never reach the
  index.
- Done looks like: a catalogue diff that emits `removals` for missing ids and updates for changed
  attributes — or a protocol statement that only a tracker ledger may change or remove a release.
- Code: `singularr/fetch.py` (catalogue pass).

## 8. Cross-tracker identity collision — **open**

`releases.info_hash` is globally `UNIQUE`, while `docs/PROTOCOL.md` calls the info hash "the dedupe
key across trackers". `removals` deletes by info hash with no tracker scope.

- What breaks today: the same release indexed from two trackers either collides (one row wins) or
  one tracker's `removals` deletes the other's row. A re-import of the second tracker's record
  updates fields but leaves the first tracker's `tracker` / `site_id` in the row, so the download
  link then points at the wrong tracker's site id.
- Done looks like: the key is `(tracker, info_hash)` and `removals` are scoped to the edition's
  tracker — or the protocol says each tracker publishes its own ledger and hashes are not global.
- Code: `singularr/build.py` (`SCHEMA`, `_delete_release`).

## 9. No applied-edition state and no compaction — **open**

`build` re-reads every ledger file on every run; `meta` keeps only `last_build`, `schema_version`.

- What breaks today: build cost grows with the whole history, and rotating or compacting older
  snapshots is undefined.
- Done looks like: applied edition ids/digests in `meta`, skipped on the next build; a stated
  compaction cadence in the protocol.
- Code: `singularr/build.py` (`ingest`, `run_build`).

## 10. Category names — **open** — tracker-side

`docs/PROTOCOL.md` recommends the ledger carry category names; it does not. `caps_xml` hardcodes five
buckets and `cat_site` is stored unnamed.

- Done looks like: a category table in the ledger (id → name) and `caps` exposing the tracker's names.
- Code: `singularr/server.py` (`caps_xml`), `singularr/build.py`.

## 11. Schema migration rule — **open**

`run_build` writes `schema_version` but only warns when an existing DB carries another value, and a
record in a newer schema is skipped one by one — so a whole edition can land as `skipped` without
anyone noticing.

- Done looks like: fail fast on an edition whose schema is unknown; document rebuild-vs-migrate.
- Code: `singularr/build.py` (`run_build`, `_ingest_record`), `singularr/__main__.py`.

## 12. Padding / size semantics — **open** — tracker-side

`docs/PROTOCOL.md` says the ledger "should say once which number it publishes", but never does. The
client strips `.pad/` files from `size` while `size_feed` keeps the number the tracker feed published.

- Done looks like: the protocol fixes `size` = padding-excluded and says how `size_feed` reconciles.
- Code: `singularr/records.py` (`is_pad`, `payload`), `singularr/build.py` (`size_feed`).

## 13. Health freshness has no TTL — **open**

`refresh_health` overwrites seeders/peers/grabs from the catalogue, but a release that stops
appearing in a catalogue keeps its last numbers forever.

- Done looks like: a `max_health_age`; rows older than that are dropped instead of advertising stale
  seeders to the arrs.
- Code: `singularr/build.py` (`refresh_health`).

## 14. No ledger producer in this repo — **open** — tracker-side

The code consumes a ledger; nothing here emits one. A tracker needs its own exporter (it already has
the catalogue and the `.torrent` file lists).

- Done looks like: a small exporter (or a documented exporter contract) turning a catalogue + info
  dicts into `snapshot-*` / `delta-*` editions with `seq` / `prev` / `records`.
- Code: none yet.

## 15. The private prototype still diverges from this repo — **open** — to delete

`/home/pasip/work/singularr` is a working prototype written before this repo. It was patched
piecemeal during the audit rounds but still differs: its GET `/api/stats|search|files` have no key
(it is LAN-bound), its log lines are not redacted, `scrape_fip.py` has its own paging and a separate
`ledger/ratelimit.json`, and `build_db.py` is a different implementation of the same DB (extra
`created_by`, no `private` / `piece_length` columns).

- Plan: keep it running for the live stack, treat this repo as the product, and delete the prototype
  once the ledger import replaces the live scrape.
- Risk while both exist: a fix lands in one place only (that happened several times before the
  audit). `docs/PROTOCOL.md` + this repo are the source of truth.
- Files to delete then: `scrape_fip.py`, `build_db.py`, `singularr_torznab.py`, `grab.py`,
  `slices.py`, `verify.py` under `/home/pasip/work/singularr/`.

## 16. Health (seeders/peers/grabs) has no source in a ledger-only world — **open** — tracker-side

`refresh_health` fills health from the Torznab catalogue (`ledger/catalogue-<tracker>.json`). A client
that only ingests a published ledger has no catalogue, so every release would serve 0 seeders and
the arrs' seeder minimums would filter everything out.

- Done looks like: the ledger carries health (or a freshness stamp per release), or the protocol
  states that the client must keep polling the feed for health even when it indexes from a ledger.
- Code: `singularr/build.py` (`refresh_health`).

## 17. Edition filename conventions are not a contract — **open**

`ledger_files` ranks by name: anything matching `snapshot` / `index-` is rank 0, `delta` is rank 1,
and any other `.ndjson` name sorts **after** every delta (rank 2). A tracker that names its files
differently (say `changes-2027-01-05.ndjson`) sorts its deltas last regardless of date.

- Done looks like: the edition rank lives in the file (item 1's header), not in the filename.
- Code: `singularr/build.py` (`ledger_files`).

---

## Done / can be ticked off (history)

| item | where |
|---|---|
| ledger order: rank first (every snapshot before any delta), then date | v0.5.0 `build.ledger_files` |
| record identity = path list + sizes; `private` / `piece_length` tracked | v0.5.0 `build._ingest_record` |
| chunks excluded from ledger editions; `fetch` writes `delta-<tracker>-<ts>.ndjson` | v0.5.0 |
| malformed ledger lines skipped, records in a savepoint, counts surfaced | v0.4.0 / v0.5.0 |
| slice read-back honesty, intent idempotency, expired intents rejected | v0.4.0 … v0.5.0 |
| `/api/*` key, constant-time compare, log redaction, no Host reflection | v0.4.0 / v0.5.0 |
| bencode depth / length / trailing-bytes limits | v0.4.0 / v0.5.0 |
| `schema_version` in `meta` (warn on mismatch) | v0.5.0 |
| catalogue paging without `<total>` | v0.4.0 |
| `qbproxy`: honest failure, no expired intents, token prefix option | v0.5.0 |
