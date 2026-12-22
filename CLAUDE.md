# CLAUDE.md

Guidance for Claude Code (and other AI assistants) working in this repository.

## What this project is

YT Chrono Archive keeps one private YouTube playlist ("Chronological Archive") containing every eligible video on a
channel, ordered by the date written in each video's **title** (`YYYY MM DD ...`), not the upload date.

- `yt_chrono_archive.py` — engine and CLI (`doctor`, `auth`, `scan`, `sync`, `apply`, `verify`, `report`,
  `upload-scan`, `upload`).
- `yt_chrono_archive_gui.py` — PySide6 desktop app. It runs the engine's own commands; it must stay in the same
  folder as the engine.
- `photo_toolkit.py` — standalone file-tidying helper imported by the GUI's Toolkit page. Unrelated to YouTube.
- `tests/` — offline tests against a fake YouTube API.
- `docs/` — user documentation. Keep `README.md` short; put detail in `docs/`.

## Commands

```bash
pip install -r requirements.txt pytest
python -m pytest tests                       # all 255 tests, offline, no credentials needed
python yt_chrono_archive.py doctor           # environment check
python yt_chrono_archive_gui.py              # launch the GUI
```

## Safety invariants (do not break these)

1. **No write to YouTube without explicit approval.** `scan`/`sync`/`verify`/`doctor`/`upload-scan` never write
   (`upload-scan` does not even touch the network). `apply` and `upload` require `--approve <PLAN_ID>` from a dry run.
   Never reintroduce `sync --auto`.
2. The only write calls are: `playlists.insert` (only when no archive playlist exists), `playlistItems.insert`,
   `playlistItems.update` (position), `playlistItems.delete` only behind `--remove-duplicates`, and `videos.insert`
   (the uploader, only behind `upload --approve`). Never add `playlists.update`, `playlists.delete`, `videos.update`
   or `videos.delete`.
3. Reordering is done **in place**. Never remove-and-re-add an item to reorder it.
4. The plan is simulated locally and verified before the first API call; the runtime position checks after writes
   must stay.
5. Videos without a clear date are never guessed; they go to manual review.
6. Credentials live in `secrets/` and must be redacted from logs. Never print, log or commit tokens or client secrets.
7. Never commit `secrets/`, `data/`, `client_secret*.json`, `token_*.json` or `yt_chrono_gui_settings.json`.
8. The uploader must never upload a file twice and never delete a video file. Every attempt is counted against the
   daily cap *before* the API call, a finished file is recorded in `upload_state.json` and then *moved* (never
   overwritten, never deleted) into `<folder>/uploaded/`. Every attempt is journaled in `upload_state.json` (`inflight`) before the call. Before any file is sent, the channel is read
   (read-only): an earlier attempt that did arrive (lost answer, Stop, crash) is adopted instead of re-sent, the last chunk
   is never re-sent after a timeout without first checking the channel, and a file whose title is already on the channel
   is held back unless `--allow-existing-titles`. Only files listed in the approved `upload_plan.json`
   (unchanged since the dry run) are uploaded. It stops cleanly on the daily cap, `uploadLimitExceeded`, quota
   errors and repeated failures. `selfDeclaredMadeForKids` is only sent when the user chose yes/no.

## Conventions

- Python 3.10+, standard library first. The engine does not import Qt; only the GUI does.
- Behavior changes need tests. The reorder engine has randomized tests; keep them deterministic (seeded).
- Don't hit the network from tests. Use the fake API in `tests/`.
- The title date format is space-separated because YouTube strips dashes from titles. Overrides use `YYYY-MM-DD`.
- The bundled Source Sans 3 font is under the SIL OFL; keep `assets/fonts/SourceSans3-LICENSE.txt`.
- Releases are cut by the maintainer. Don't create tags, releases or version bumps unless asked.
