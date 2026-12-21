<div align="center">

<img src="assets/app_icon.png" alt="Chrono Archive icon" width="160" />

# YT Chrono Archive for Mac

**Keep one private YouTube playlist with every video on your PC, in the order of the date written in each title.**
Not the upload date. And it stays free and correct as you keep uploading.

For **Intel** and **Apple Silicon** Macs. This is the Mac edition of
[YT Chrono Archive](https://github.com/quonkiecoding/yt-chrono-archive).

[![Build macOS app](https://github.com/quonkiecoding/yt-chrono-archive-mac/actions/workflows/build-mac.yml/badge.svg)](https://github.com/quonkiecoding/yt-chrono-archive-mac/actions/workflows/build-mac.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![macOS 14+](https://img.shields.io/badge/macOS-14%2B-000000?logo=apple&logoColor=white)
![Chip: Intel and Apple Silicon](https://img.shields.io/badge/chip-Intel%20%7C%20Apple%20Silicon-555555)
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
- **Bulk upload.** Sends a folder of videos 15 at a time, up to a daily cap of 100, then moves every finished file into
  an `uploaded` sub-folder. A dry run comes first here too. Needs a channel with full feature access (verified phone
  number), see [docs/usage.md](docs/usage.md#uploading-videos).
- **Desktop app and command line.** Both use the same engine.
- **Tested offline.** The tests run against a fake YouTube API: no network, no credentials.
- **Free and local.** Only Google's own YouTube Data API and your own sign-in. Nothing is hosted.

## Install the app

You need **macOS 14 Sonoma or newer**. You don't need Python.

Open the **Apple menu → About This Mac**, then download the matching file from the
[latest release](https://github.com/quonkiecoding/yt-chrono-archive-mac/releases/latest):

| About This Mac shows | Your Mac | Download |
|---|---|---|
| **Chip:** Apple M... | Apple Silicon | [YT-Chrono-Archive-macOS-arm64.dmg](https://github.com/quonkiecoding/yt-chrono-archive-mac/releases/latest/download/YT-Chrono-Archive-macOS-arm64.dmg) |
| **Processor:** ... Intel ... | Intel | [YT-Chrono-Archive-macOS-intel.dmg](https://github.com/quonkiecoding/yt-chrono-archive-mac/releases/latest/download/YT-Chrono-Archive-macOS-intel.dmg) |

1. Open the `.dmg` and drag **YT Chrono Archive** into your **Applications** folder.
2. Open the app. macOS blocks it the first time, because the app is not notarised by Apple.
3. Go to **System Settings → Privacy & Security**, scroll down, click **Open Anyway** and confirm.
   On macOS 14 you can instead right-click the app and choose **Open**.

If macOS says the app is damaged, or still won't open it, run this once in Terminal:

```bash
xattr -dr com.apple.quarantine "/Applications/YT Chrono Archive.app"
```

A guided tour then walks you through the Google setup. You need your own free Google Cloud OAuth client
(about 10 minutes, once).

- **Your files** (settings, `secrets/`, `data/`) are in `~/Library/Application Support/YT Chrono Archive/`.
- **Updates:** download the new `.dmg` from this repository's releases and replace the app. Don't use the in-app
  updater, which checks the Windows project.
- **Shortcuts:** `⌘1`–`⌘9` switch pages, `⌘R` syncs, `⌘F` searches the playlist, `⌘T` toggles the theme.

> The Apple Silicon build has not yet been tried by the maintainer on a real Apple Silicon Mac.

## Run from source

Only needed for the command line or to change the code. In **Terminal**, get the project. If macOS offers to install
the Command Line Developer Tools, accept, then run the commands again.

```bash
git clone https://github.com/quonkiecoding/yt-chrono-archive-mac.git
cd yt-chrono-archive-mac
```

Then follow the steps for your chip. The `python3` that comes with Apple's tools is too old for this project.

### Apple Silicon

Install Python 3.13 from [python.org](https://www.python.org/downloads/macos/), open a new Terminal window, go back to
the project folder and run:

```bash
python3.13 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### Intel

Intel Macs need [Miniforge](https://github.com/conda-forge/miniforge): `cryptography`, one of the dependencies, no
longer has a ready-made Intel Mac package for `pip`, but conda-forge still provides one. Install Miniforge:

```bash
curl -L -O https://github.com/conda-forge/miniforge/releases/latest/download/Miniforge3-MacOSX-x86_64.sh
bash Miniforge3-MacOSX-x86_64.sh
~/miniforge3/bin/conda init zsh
```

Open a new Terminal window, go back to the project folder and run:

```bash
conda create -n ytca python=3.13 cryptography=51.0.1 cffi=2.1.1
conda activate ytca
pip install -r requirements.txt
```

The `cryptography` version in that command must match the one in `requirements.txt`.

### Use it

In every new Terminal window, go to the project folder and activate the environment first: `source venv/bin/activate`
(Apple Silicon) or `conda activate ytca` (Intel).

```bash
python yt_chrono_archive_gui.py                                  # desktop app
python yt_chrono_archive.py doctor                               # check packages and credentials
python yt_chrono_archive.py sync                                 # DRY RUN: writes a report to data/, changes nothing
python yt_chrono_archive.py apply --approve <CODE> --limit 5     # small test, then check YouTube
python yt_chrono_archive.py apply --approve <CODE>               # the rest (safe to repeat)
python yt_chrono_archive.py verify                               # read-only check of the live playlist
python yt_chrono_archive.py upload-scan --folder ~/Movies/to-upload   # optional: DRY RUN of a bulk upload
python yt_chrono_archive.py upload --approve <PLAN_ID>           # upload 15 at a time, up to 100 a day
```

- For the command line, save your OAuth client as `secrets/client_secret.json` in the project folder
  ([docs/setup.md](docs/setup.md), steps 2–5). The source version and the installed app keep separate files.
- Update with `git pull`. Don't use the in-app **Update** button: it can overwrite these files with the Windows edition.

### Build the app yourself

With the environment active, run `bash build/build_mac.sh`. It puts the `.app`, `.dmg` and `.zip` in `dist/`, built
for the chip of the Mac you run it on. To build through GitHub instead, see [docs/build-mac.md](docs/build-mac.md).

## Title format

Start each video title with the date as `YYYY MM DD`, followed by anything else, for example
`2026 12 13 Family trip, part 2`. YouTube strips dashes from titles, so the date is space-separated.

## Documentation

| Guide | What it covers |
|---|---|
| [docs/setup.md](docs/setup.md) | One-time Google Cloud setup, troubleshooting |
| [docs/usage.md](docs/usage.md) | Everyday workflow, all commands and options, output files, overrides |
| [docs/how-it-works.md](docs/how-it-works.md) | API quota table, reorder algorithm, safety design |
| [docs/build-mac.md](docs/build-mac.md) | Building the Mac app |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Dev setup, running tests, pull requests |
| [SECURITY.md](SECURITY.md) | Credentials and how to report a vulnerability |

Some guides are shared with the Windows edition: skip anything about `.exe` or `.bat` files. Where they say `Ctrl`
in the app, press `⌘`.

## Safety

The program can only: create the archive playlist (when none exists), insert an item, change an item's position,
upload the video files you approve, and, only if you pass `--remove-duplicates`, delete an extra copy of a video
already in the playlist. It never edits or deletes your existing videos or the playlist's title, description or
privacy, and it never deletes your video files (uploaded ones are moved, not removed). Credentials stay in `secrets/`
and are redacted from logs. **Never share `client_secret.json` or token files.** Details in
[docs/how-it-works.md](docs/how-it-works.md).

## Project layout

```text
yt-chrono-archive-mac/
├── yt_chrono_archive.py        engine + command line
├── yt_chrono_archive_gui.py    PySide6 desktop app (runs the engine's commands)
├── yt_chrono_updater.py        update check used by the desktop app
├── photo_toolkit.py            optional file-tidying toolkit used by the Toolkit page
├── requirements.txt            Python dependencies
├── overrides.example.csv       example date overrides file
├── build/                      Mac build script and PyInstaller spec
├── tests/                      offline test suite (fake YouTube API)
├── assets/                     app icon and Inter font (SIL OFL)
├── docs/                       guides
├── .github/                    CI and Mac build workflows, issue and pull request templates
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
