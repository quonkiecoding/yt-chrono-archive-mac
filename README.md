<div align="center">

<img src="assets/app_icon.png" alt="Chrono Archive icon" width="160" />

# YT Chrono Archive

**Keep one private YouTube playlist with every video on your channel, in the order of the date written in each title.**
Not the upload date. And it stays correct as you keep uploading.

[![CI](https://github.com/quonkiecoding/yt-chrono-archive/actions/workflows/ci.yml/badge.svg)](https://github.com/quonkiecoding/yt-chrono-archive/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Cost: free](https://img.shields.io/badge/cost-free-brightgreen)
![Writes only after your approval](https://img.shields.io/badge/writes-only%20after%20your%20approval-orange)

<img src="docs/images/welcome-tour.png" alt="Chrono Archive desktop app showing the first-run welcome tour" width="860" />

</div>

---

## Why this exists

YouTube sorts playlists by when you *uploaded* a video. If you upload footage long after it was recorded, the
playlist order stops matching reality. YT Chrono Archive reads the date you put in each **title**
(`2026 12 13 ...`) and builds a private playlist, **Chronological Archive**, in that order. Upload an older video
later and it is inserted in its correct place, not at the end.

## Features

- **Dry run first, always.** `scan` / `sync` only read. Nothing is written to YouTube until you review the report and
  approve the plan with a code.
- **Minimal moves.** Videos that are already in the right relative order stay put. Items are moved in place,
  never removed and re-added, so no video is ever lost.
- **Never guesses dates.** Missing, invalid or ambiguous dates go to `manual_review.csv`. Fix them with an override file
  instead of editing titles.
- **Quota aware.** Stops cleanly at YouTube's daily limit and resumes where it stopped.
- **Bulk upload.** An **Upload** tab (and `upload-scan` / `upload` commands) sends a folder of videos 15 at a time, up
  to a daily cap of 100, then moves every finished file into an `uploaded` sub-folder you can keep or delete. Same
  rule as everything else: a dry run first, then your approval. Needs a channel with full feature access (verified
  phone number), see [docs/usage.md](docs/usage.md#uploading-videos).
- **Desktop app and CLI.** A PySide6 "Mission Control" GUI (dashboard, timeline, review, console, reports, guided
  Google setup) on top of the same engine the command line uses.
- **Tested offline.** 134 tests run against a fake YouTube API: no network, no credentials.
- **Free and local.** Only Google's own YouTube Data API and your own sign-in. Nothing is hosted.

## Quick start

### 1. Install

```bash
git clone https://github.com/quonkiecoding/yt-chrono-archive.git
cd yt-chrono-archive
python -m venv venv
```

Activate the virtual environment:

- **Windows:** `venv\Scripts\activate`
- **macOS / Linux:** `source venv/bin/activate`

Then install the dependencies:

```bash
pip install -r requirements.txt
```

> You need your own free Google Cloud OAuth client (about 10 minutes, once). See [docs/setup.md](docs/setup.md).

### 2. Run

**Desktop app:** run `python yt_chrono_archive_gui.py`. On first launch a guided tour walks you through the Google
setup. On Windows, `create_shortcuts.bat` adds Desktop and Start Menu shortcuts with the app icon.

**Command line:**

```bash
python yt_chrono_archive.py doctor                             # check packages and credentials
python yt_chrono_archive.py sync                               # DRY RUN: writes a report to data/, changes nothing
python yt_chrono_archive.py apply --approve <CODE> --limit 5   # small test, then check YouTube
python yt_chrono_archive.py apply --approve <CODE>             # the rest (safe to repeat)
python yt_chrono_archive.py verify                             # read-only check of the live playlist
python yt_chrono_archive.py upload-scan --folder D:/videos       # optional: DRY RUN of a bulk upload (no network)
python yt_chrono_archive.py upload --approve <CODE>            # upload 15 at a time, up to 100 a day
```

### Title format

Start each video title with the date as `YYYY MM DD`, followed by anything else, for example
`2026 12 13 Family trip, part 2`. YouTube strips dashes from titles, so the date is space-separated.

## Documentation

| Guide | What it covers |
|---|---|
| [docs/setup.md](docs/setup.md) | One-time Google Cloud setup, troubleshooting |
| [docs/usage.md](docs/usage.md) | Everyday workflow, all commands and options, output files, overrides |
| [docs/how-it-works.md](docs/how-it-works.md) | API quota table, reorder algorithm, safety design |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Dev setup, running tests, pull requests |
| [SECURITY.md](SECURITY.md) | Credentials and how to report a vulnerability |

## Safety

The program can only: create the archive playlist (when none exists), insert an item, change an item's position,
upload the video files you approve in the Upload tab, and, only if you pass `--remove-duplicates`, delete an extra
copy of a video already in the playlist. It never edits or deletes your existing videos or the playlist's title,
description or privacy, and it never deletes your video files (uploaded ones are moved, not removed). Credentials stay in `secrets/` and are redacted from
logs. **Never share `client_secret.json` or token files.** Details in [docs/how-it-works.md](docs/how-it-works.md).

## Project layout

```text
yt-chrono-archive/
├── yt_chrono_archive.py        engine + CLI (scan, sync, apply, verify, report)
├── yt_chrono_archive_gui.py    PySide6 desktop app (runs the engine's commands)
├── photo_toolkit.py            optional file-tidying toolkit used by the GUI's Toolkit page
├── requirements.txt            Python dependencies
├── overrides.example.csv       example date overrides file
├── create_shortcuts.bat        starts build\create_shortcuts.bat (Desktop / Start Menu shortcuts)
├── tests/                      offline test suite (fake YouTube API)
├── assets/                     app icon and Inter font (SIL OFL)
├── docs/                       guides
├── .github/                    CI workflow, issue and pull request templates
├── CLAUDE.md                   guidance for Claude Code
├── CONTRIBUTING.md
├── SECURITY.md
├── THIRD_PARTY_NOTICES.md
└── LICENSE
```

## Built with Claude

This project is set up to work well with [Claude](https://claude.com). The repository includes a
[`CLAUDE.md`](CLAUDE.md) that gives [Claude Code](https://claude.com/product/claude-code) the project's rules,
commands and safety invariants, and an optional GitHub workflow lets you tag `@claude` in issues and pull requests.
See [CONTRIBUTING.md](CONTRIBUTING.md#working-with-claude).

## Contributing

Issues and pull requests are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) first. The one rule: nothing may
make the tool write to YouTube without explicit approval.

## License

[MIT](LICENSE). Bundled Inter font: SIL OFL 1.1, see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
Not affiliated with Google or YouTube.
