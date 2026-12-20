# How it works

## What the YouTube API can and cannot do

| Call | Quota units | Used for |
|---|---:|---|
| `playlistItems.list` | 1 per 50 items | Read the playlist (about 18 units for 900 videos) |
| `playlistItems.insert` | 50 | Add a video; optional `position` puts it at that index (omitted = end) |
| `playlistItems.update` | 50 | Change the `position` of an **existing item in place** |
| `playlistItems.delete` | 50 | Only with `--remove-duplicates` |

- **No remove-and-re-add is ever needed.** Items are moved in place, so there is no moment where a video is
  out of the playlist.
- **Setting a position requires the playlist's Ordering to be Manual.** The API can't read or change that setting.
  If it isn't Manual when a position is needed, `apply` stops at once and changes nothing.
- **Uploads (`videos.insert`) have their own bucket** since June 2026: 100 calls per Cloud project per day (1 unit
  each), separate from the 10,000 units below. The *channel* also has its own daily upload limit that YouTube does not
  publish; it is higher once the phone number is verified. See [Uploading videos](usage.md#uploading-videos).
- **Daily quota is 10,000 units, about 200 writes a day** (resets at midnight Pacific Time). 20 new videos ≈ 1,000 units;
  700 missing videos ≈ 35,000 units ≈ 4 days. The dry run prints the estimate for your situation.
- **The exact meaning of `position` on a downward move isn't documented in detail**, so the tool never assumes. After
  every write it compares the position YouTube reports with what it expected, and after the first add and the first
  move it re-reads the whole playlist and compares it with its own simulation. Any surprise stops the run.

## Fixing the order with few moves

Videos that are already in the playlist and already in the right order relative to each other stay where they are
(the longest correctly ordered run). Only the others are moved or inserted, each right behind its predecessor in
the target order. The number of moves is the minimum possible: `present − longest ordered run`. Every prefix of the
operation list is a safe place to stop, which is what `--limit` and quota stops rely on. The plan is simulated
locally and checked (right final order, nothing lost or duplicated) before the first API call.

## Safety design

- `doctor`, `auth`, `scan`, `sync`, `verify` use YouTube's **read-only** permission.
- Write calls that exist: create the playlist (**only when none exists**), insert an item, update an item's position,
  upload a video (`videos.insert`, only through `upload --approve`), and, with `--remove-duplicates` only, delete an
  extra copy. There is no `playlists.update`, `playlists.delete`, `videos.update` or `videos.delete`.
- The existing playlist is found via `state.json`, then by title plus a marker in its description. A same-named
  playlist it can't be sure about is never adopted or modified (use `--use-playlist`).
- The approval code is a fingerprint of this channel, this playlist title and exactly this target order. Videos
  uploaded after the dry run are untouched until you run `sync` again.
- The playlist's order is saved to `data/backups/` before the first write of each run.
- Duplicates are never created (inserts are checked against the live playlist; a lost response is verified before retry).
- Temporary errors are retried with backoff; quota errors are not; 5 failures in a row stop the run.
- Credentials live in `secrets/` and are redacted from logs.

## Tests

All offline, using a fake YouTube API: no network, no credentials.

```bash
python -m pytest tests          # 108 tests
```

| File | Covers |
|---|---|
| `test_core.py` | date parsing, sorting, plan id, error classes, redaction |
| `test_integration.py` | scan → apply → verify → report, quota, retries, CLI |
| `test_reorder.py` | the reorder engine, including 400 random playlists |
| `test_sync_integration.py` | older-dated inserts, in-place moves, resume, quota, duplicates, approval codes, backups |
| `test_upload.py` | folder scan, titles, approval, batches of 15, the daily cap, the channel limit, failures, moving files |

**What the tests can't prove:** they run against a model of the API built from Google's documentation. The runtime
checks above are what protect you from any difference in the real service, which is why the first real run should be
`apply --limit 5`.
