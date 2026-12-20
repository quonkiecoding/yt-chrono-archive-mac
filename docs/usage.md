# Usage

## Everyday workflow

Upload → `sync` → read `data/sync_report.md` → `apply --approve <CODE> --limit 5` → `apply --approve <CODE>`.
If you only uploaded newer videos, the work is plain appends (cheap, and they never need Manual sort).

```bash
# 1. DRY RUN. Reads your channel and the existing playlist. Writes NOTHING to YouTube.
python yt_chrono_archive.py sync          # (scan does exactly the same)

# 2. Read the report, then decide.

# 3. Small test first: just 5 write operations (adds or moves). Check the playlist on YouTube.
python yt_chrono_archive.py apply --approve <CODE> --limit 5

# 4. The rest. Safe to repeat: it stops at the quota limit and the next run continues.
python yt_chrono_archive.py apply --approve <CODE>

# 5. Read-only check of the live playlist.
python yt_chrono_archive.py verify
```

Other options: `apply --max-units 3000`, `apply --retry-failed`, `sync --only-privacy private,unlisted`,
`sync --use-playlist <ID>` (pick the archive when you own another playlist with the same name),
`sync --remove-duplicates`. Run any command with `-h` for details.

Changing your playlist always needs an explicit approval. For a scheduled job, schedule `sync` only: it is read-only.

## Titles and dates

`YYYY MM DD ...`, for example `2026 12 13`. Anything after the date is ignored for the date. Videos with the same
date are ordered by title (numbers compared numerically, so `part 2` comes before `part 10`), then by video ID.
Videos with no, invalid or ambiguous date are never guessed: they go to `data/manual_review.csv`.

## Fixing a video without editing its title

Add a row to `data/overrides.csv` (`video_id,override_date`, format `YYYY-MM-DD`; see
[`overrides.example.csv`](../overrides.example.csv)) and run `sync` again. Overrides are only used for videos that
couldn't otherwise be classified.

## Output files (under `data/`)

| File | Contents |
|---|---|
| `sync_report.md` | Start here: summary, what to add, what to move, review list, full order |
| `to_add.csv` | New videos and the position each will get |
| `wrong_position.csv` | Existing videos that are out of order (current → correct position) |
| `operations.csv` | Every step, in the exact order it will be done |
| `proposed_order.csv` | The full proposed order with `current_position` and `action` |
| `manual_review.csv` | Videos with a missing or uncertain date |
| `playlist_issues.csv` | Duplicates and items that are not eligible videos |
| `all_videos.csv`, `plan.json`, `state.json`, `verification.json`, `final_report.md` | Working and resume records |
| `upload_plan.json`, `upload_state.json`, `upload_log.csv` | Upload plan from `upload-scan`, what was uploaded / failed / counted today, and a log of every uploaded video with its link |
| `backups/`, `logs/` | Playlist order saved before each run; redacted logs |

## Uploading videos

The **Upload** tab (or the two commands below) uploads every video file in a folder and keeps the folder tidy.

```bash
python yt_chrono_archive.py upload-scan --folder "D:/videos"   # DRY RUN: lists the files, no network, prints a PLAN ID
python yt_chrono_archive.py upload --approve <PLAN_ID> --limit 1   # test with one video, check it in YouTube Studio
python yt_chrono_archive.py upload --approve <PLAN_ID>             # the rest
python yt_chrono_archive.py sync                                   # then place the new videos in the archive playlist
```

How it behaves:

- **15 at a time, up to 100 a day.** It uploads a batch of 15, pauses (30 s by default), then does the next 15, until
  the daily cap is reached (the last batch of the day is smaller: 15 × 6 + 10 = 100). Run the same command again after
  the reset (midnight Pacific Time) and it continues. Change the numbers with `--batch-size`, `--daily-limit` and
  `--batch-pause`, or in the Upload tab.
- **Finished files are moved** into an `uploaded` folder inside your video folder the moment YouTube has accepted
  them. Keep them or delete them yourself; the tool never deletes a video file and never overwrites one in `uploaded`.
  Only files directly in the folder are uploaded, never sub-folders.
- **Titles come from the file names.** Name files like `2026 12 13 Family trip.mp4`; a dashed date such as
  `2026-12-13` is written as `2026 12 13` (turn this off with `--no-title-fix`). Files without a usable date are
  still uploaded but will show up in manual review on the next sync.
- **Approval first.** `upload-scan` writes `data/upload_plan.json`; `upload` only runs with its PLAN ID and only
  uploads files that are in it and unchanged. Files added later are left alone until you scan again.
- **Never twice.** Each upload is recorded in `data/upload_state.json` and `data/upload_log.csv` (with the video link),
  so a re-run, a crash or a failed move can never upload the same file again.
- **Privacy** is private by default (`--privacy unlisted|public`). *Made for kids* is not declared on your behalf
  unless you choose yes or no; by default your channel's own default applies.

**Your channel needs full feature access, or this will stop early.** YouTube limits how many videos a channel can
upload in 24 hours, across the website, the app and the API, and it does not publish the number. It is low for a channel
without verification and higher once the phone number is verified. Do it first at https://www.youtube.com/verify
(Studio → Settings → Channel → Feature eligibility → Intermediate features). The API itself allows 100 uploads a day per
Google Cloud project (since June 2026); the channel's own limit can be lower than that. When YouTube says the channel
limit is reached the run stops cleanly, remembers it, and waits 24 hours (`--ignore-block` tries anyway).

**Every video is uploaded once.** Before sending anything, the uploader reads your channel (read-only, about 1 quota unit
per 50 videos). If an earlier attempt did reach YouTube but its answer was lost (timeout, server error, you pressed Stop,
the PC crashed), the video is recognised and recorded instead of being sent again. A file whose title is already on your
channel is held back and listed; if it really is a different video, use `--allow-existing-titles` (or tick the box in the
Upload dialog). The app never deletes videos, so if you already have a duplicate, delete the extra copy in YouTube Studio.

Stop reasons: `complete`, `limit` (your `--limit`), `daily_limit` (your cap), `channel_limit` (YouTube refused),
`quota` (the Cloud project's upload quota), `failures` (3 files failed in a row; fix the cause, then
`--retry-failed`). Uploading uses the same write sign-in as `apply` (`auth --write`).

## Desktop app

Dashboard, Playlist, Review, Console, Reports, Upload, Toolkit, Setup and Settings pages. Shortcuts: `Ctrl+1..9` pages,
`Ctrl+R` sync, `F5` refresh, `Ctrl+F` search playlist, `Ctrl+T` toggle theme. On Windows run `create_shortcuts.bat`
for Desktop and Start Menu shortcuts. To change the icon, replace the three files in `assets/` and keep the names.
