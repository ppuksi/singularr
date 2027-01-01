# Open items — known gaps, not bugs

Everything here is known, was found by the audit rounds (see `docs/AUDIT.md` history in the commit
log: v0.4.0 … v0.5.0), and was left deliberately because it is a **design decision** or a
**tracker-side contract** rather than a defect in this code. Each item states what is missing, what
breaks today because of it, and what "done" would look like — so it can be picked up, or dropped,
without re-deriving it.

Status line per item: **open** (nothing done), **partial** (client half exists), **tracker-side**
(the client can only prepare for it).

---

## 1. Edition identity — no `seq`, parent hash or record count — **open**

Today editions are ordered by the date in the filename and then by rank (snapshot before delta).
Nothing in a ledger file proves it is the next one: a dropped, re-ordered or duplicated delta is
invisible to the client.

- What is missing: `seq` (monotonic), `prev` (hash of the previous edition), `records` (record
  count), `edition_id`.
- What breaks today: a client that misses one delta silently indexes a stale picture, and a
  mislabelled file can reorder history.
- Done looks like: a header record in every ledger file; `build` refuses an edition whose `prev`
  does not match the last applied one and reports the gap.
- Code: `singularr/build.py` (`ledger_files`, `iter_ledger`), `docs/PROTOCOL.md` (header section).

## 2. No signature or checksum per edition — **open** — tracker-side

Integrity currently rests on the info hashes inside the records, which the publisher chooses.
An edition can be altered in transit without any client noticing.

- What is missing: a SHA-256 of the file, published out of band (or a detached signature made by
  the tracker's key).
- Done looks like: `fetch`/`build` verifies a sidecar digest before applying an edition; the
  protocol states where the digest comes from.
- Code: none yet. Needs a decision on the trusting root: tracker key file, HTTPS-only, or an
  out-of-band digest list.

## 3. No tombstone / re-appearance rule — **open**

`removals` only helps a client that already indexed the release. A client that joins later never
learns the release existed; a release removed and later re-published has no defined behaviour.

- What is missing: retention for tombstones (how long a removal is remembered), and a rule for a
  release that comes back (same info hash after a removal).
- What breaks today: a re-import of an older snapshot resurrects a release a newer delta removed;
  re-publishing the same release is indistinguishable from a correction.
- Done looks like: the protocol names a retention window and the client keeps tombstones for that
  window; `build` treats a post-removal insert as a new record, not a conflict.

## 4. `selective_allowed` is not the tracker's field yet — **partial**

The field is described in `docs/PROTOCOL.md` as a per-release permission from the tracker, but the
client-side `records.build_record()` invents it (`file_count > 1`). A publisher that never fills it
in gets the client's guess.

- What is missing: the tracker publishing `selective_allowed` per release, and — if the tracker
  wants the H&R exemptions already discussed — a way to express more than one bit (currently the
  protocol text names several shapes, the record carries one boolean).
- Done looks like: the record carries `selective_allowed` from the tracker plus (optionally)
  `shared_policy: "exempt" | "min_seed" | "none"`; `records.build_record` stops guessing when the
  field is present.
- Code: `singularr/records.py` (`build_record`), `singularr/grab.py` (the policy check).

## 5. v2 / hybrid hashes documented, only v1 computed — **partial**

`docs/PROTOCOL.md` says an info hash is 40 or 64 hex characters. `bencode.info_hash()` computes the
v1 SHA-1 over a **re-encode** of the parsed dict, so a hybrid torrent (or a torrent whose info dict
has a non-canonical key order) is hashed differently from what the tracker published.

- What is missing: hashing the original `info` bytes (span of the bencode blob) instead of a
  re-encode, and a documented decision for v2 (truncated SHA-256 of the info dict, or v1-only with
  hybrid torrents identified by their v1 hash).
- Done looks like: `info_hash` identical to the tracker for hybrid torrents; a test with a
  generated hybrid torrent.
- Code: `singularr/bencode.py` (`bdecode`, `info_hash`, `parse_torrent`).

## 6. The local key rides in every enclosure URL — **tracker-admin decision**

`item_xml()` builds `.../torznab/api?t=get&id=N&tracker=T&apikey=<local key>`; any client that can
read the feed reads the key. Log redaction (`server.py:log_message`) protects the server's stdout,
not the client's copy.

- Background: this is how Torznab works; Prowlarr/Sonarr expect a keyed download URL. The real
  question is whether the deployment binds the shim to a LAN address only (as the private one
  does) — that is a deployment choice, not a code defect.
- Options: bind to a LAN/tailnet address (documented in the README config table), or proxy the
  download through a header-authenticated hop (Prowlarr supports custom headers, Sonarr does not
  always).
- Done looks like: either a documented LAN-only deployment note, or a download URL that carries an
  opaque download id instead of the key (needs a token table in `meta`).

## 7. The private prototype still diverges from this repo — **open** — to delete

`/home/pasip/work/singularr` is a working prototype written before this repo (live FileIPlay index:
scraper, DB builder, shim, grab). It was patched piecemeal during the audit rounds, but it still
differs: no key on `/api/*` on its side (it is LAN-bound), `scrape_fip.py` has its own paging and
rate-limit state (`ledger/ratelimit.json`), and `build_db.py` is a different implementation of the
same DB.

- Plan: keep it running for the live Prowlarr/arr stack, but treat the repo as the product. When
  the ledger import replaces the live scrape (tracker-side snapshots), delete the prototype and run
  the repo instead.
- Risk while both exist: a fix can land in one place only (that happened several times before the
  audit; `docs/PROTOCOL.md` + the repo are the source of truth).
- Code to delete when the time comes: `scrape_fip.py`, `build_db.py`, `singularr_torznab.py`,
  `grab.py`, `slices.py`, `verify.py` under `/home/pasip/work/singularr/`.

---

## Done / can be ticked off (history)

| item | where |
|---|---|
| ledger order: rank first, then date (snapshot always before a delta) | v0.5.0 `build.ledger_files` |
| record identity = path list + sizes; `private` / `piece_length` tracked | v0.5.0 `build._ingest_record` |
| chunks excluded from ledger editions; `fetch` writes `delta-<tracker>-<ts>.ndjson` | v0.5.0 |
| malformed ledger lines skipped, records inside a savepoint, counts surfaced | v0.4.0 / v0.5.0 |
| slice read-back honesty, intent idempotency, expired intents | v0.4.0 … v0.5.0 |
| `/api/*` key, constant-time compare, log redaction, no Host reflection | v0.4.0 / v0.5.0 |
| bencode depth / length / trailing-bytes limits | v0.4.0 / v0.5.0 |
| `schema_version` in `meta` | b77ab57 |
