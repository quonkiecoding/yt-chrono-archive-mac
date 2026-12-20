#!/usr/bin/env python3
"""
yt_chrono_archive.py -- put every PRIVATE and UNLISTED video of your YouTube channel into a single
PRIVATE archive playlist called "Chronological Archive", ordered by the date written in each video's
TITLE -- not the upload date. 100% free: it only uses Google's own YouTube Data API and OAuth
sign-in, and it runs entirely on your own PC; nothing is hosted anywhere.

Expected title format:  YYYY MM DD   e.g.  "2026 12 13"  (December 13, 2026)
(YouTube strips dashes from titles on upload, so dates are recognised space-separated, not
dash-separated. No time is extracted or used; videos sharing the same date are still ordered
deterministically, by title then video ID.)

Commands   (python yt_chrono_archive.py <command> -h   shows the options of each one)
  doctor   Check Python, packages and credentials. Changes nothing.
  auth     Sign in to Google (read-only by default; --write asks for the write permission).
  scan     DRY RUN. Read every upload, extract title dates, sort, write the CSV reports + plan.json.
  sync     DRY RUN. Like scan, and the one to run after every batch of new uploads: it also reads the
           EXISTING archive playlist and reports what to add, what is out of order and what to move.
  apply    Add new videos at their correct place and move misplaced ones, in the EXISTING playlist
           (a playlist is created only if none exists). Needs --approve <PLAN_ID> printed by scan/sync.
  upload-scan  DRY RUN. List the videos in a folder that would be uploaded and print the approval code. No network.
  upload   Upload those videos 15 at a time (up to 100 a day), then move each finished file into an "uploaded"
           sub-folder. Needs --approve <PLAN_ID> printed by upload-scan. The channel needs full feature access
           (verified phone number) or YouTube's own daily upload limit will stop the run early.
  verify   Compare the real playlist with the plan (read-only).
  report   Rebuild final_report.md from the local files (no network needed).

Safety design
  * doctor / scan / verify sign in with YouTube's READ-ONLY permission, so they cannot change anything.
  * The write calls in this file are: playlists.insert (only when NO archive playlist exists yet),
    playlistItems.insert (add one video at a chosen position) and playlistItems.update (change the
    POSITION of one existing item, in place -- the item and video are never removed and re-added).
    videos.insert (upload one video file) exists only behind `upload --approve`. playlistItems.delete exists only behind the opt-in --remove-duplicates flag and only ever removes a
    second copy of a video that is already in the playlist. The playlist itself (ID, title,
    description, privacy) is never edited, and your videos (titles, descriptions, thumbnails, privacy)
    and other playlists are never touched.
  * Credentials live in the secrets folder, are never logged, and are kept out of Git (.gitignore).
"""
from __future__ import annotations

import argparse
import bisect
import csv
import dataclasses
import datetime as dt
import hashlib
import importlib
import importlib.metadata
import importlib.util
import io
import json
import logging
import logging.handlers
import os
import random
import re
import shlex
import socket
import sys
import time
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Optional

__version__ = "1.32"
APP = "yt-chrono-archive"

DEFAULT_TITLE = "Chronological Archive"
SCOPE_READ = "https://www.googleapis.com/auth/youtube.readonly"
SCOPE_WRITE = "https://www.googleapis.com/auth/youtube"
PLAYLIST_MARKER = "Created automatically by yt-chrono-archive."
PLAYLIST_DESCRIPTION = "Every video in order of the date written in its title, oldest first.\n\n" + PLAYLIST_MARKER

# YouTube Data API v3 quota units per call. Default allowance: 10,000 units per day per Cloud
# project, reset at midnight Pacific Time. https://developers.google.com/youtube/v3/determine_quota_cost
QUOTA_COST = {
    "channels.list": 1,
    "playlistItems.list": 1,
    "videos.list": 1,
    "playlists.list": 1,
    "playlists.insert": 50,
    "playlistItems.insert": 50,
    "playlistItems.update": 50,
    "playlistItems.delete": 50,
}
DEFAULT_DAILY_QUOTA = 10_000
MAX_PLAYLIST_ITEMS = 5_000                      # YouTube's limit per playlist
# A playlist can take YouTube's API a few seconds to become visible to *reads* right after it is
# created by a *write* (playlists.insert) -- ordinary read-after-write propagation delay, not an
# error. These bound how long a lookup tolerates a NOT_FOUND right after creation before treating
# the playlist as genuinely missing. Bounded and read-only: never retries a write, never creates
# a replacement playlist, never touches state.json's recorded playlist ID.
PLAYLIST_LOOKUP_RETRIES = 5
PLAYLIST_LOOKUP_WAIT = 3.0                      # seconds; doubles each attempt, capped at 30s
YOUTUBE_FIRST_UPLOAD = dt.date(2005, 4, 23)     # used only for a "possible typo" warning
BAD_UPLOAD_STATES = {"failed", "rejected", "deleted"}

# Uploader. Since June 2026 videos.insert has its own default allowance of 100 calls per Cloud project per day
# (1 unit each, separate from the 10,000-unit bucket). The channel has its OWN daily upload limit on top of that;
# YouTube does not publish it and it is higher once the phone number is verified (full feature access).
# "15" is YouTube Studio's own batch size, used here as the size of each batch.
UPLOAD_BATCH_SIZE = 15
UPLOAD_DAILY_LIMIT = 100
UPLOAD_BATCH_PAUSE = 30.0                       # seconds between two batches
UPLOAD_SUBFOLDER = "uploaded"                   # finished files are moved here, inside the folder being uploaded
UPLOAD_FAILURE_STREAK = 3                       # stop after this many failed files in a row
UPLOAD_TITLE_MAX = 100                          # YouTube's title length limit
UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024            # resumable upload chunk (must be a multiple of 256 KB)
UPLOAD_LANDED_WAITS = (5.0, 15.0, 30.0)         # seconds to wait before each further look at YouTube after an unclear failure
UPLOAD_PLACEHOLDER_TITLES = {"private video", "deleted video"}
UPLOAD_CATEGORY = "22"                          # "People & Blogs" (a category id is required by the API)
VIDEO_EXTENSIONS = (".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".wmv", ".flv", ".mpg", ".mpeg", ".mts",
                    ".m2ts", ".3gp")

# How each video is classified
OK, NO_DATE, INVALID_DATE, AMBIGUOUS = "OK", "NO_DATE", "INVALID_DATE", "AMBIGUOUS_DATES"
UNAVAILABLE, RETRIEVAL_FAILED, EXCLUDED_PRIVACY = "UNAVAILABLE", "RETRIEVAL_FAILED", "EXCLUDED_PRIVACY"
REVIEW_EXPLAINED = {
    NO_DATE: "no YYYY MM DD date in the title",
    INVALID_DATE: "date-like text that is not a real calendar date",
    AMBIGUOUS: "several different (or partly invalid) dates in the title",
    UNAVAILABLE: "YouTube reports the upload as failed / rejected / deleted",
    RETRIEVAL_FAILED: "listed as an upload but YouTube returned no details for it",
    EXCLUDED_PRIVACY: "has a valid title date, but its privacy status was excluded with --only-privacy",
}
ALL_PRIVACY_STATUSES = {"private", "unlisted", "public"}

# Kinds of API failure (see classify_http)
QUOTA, RATE, TRANSIENT, AUTH, SETUP = "quota", "rate", "transient", "auth", "setup"
NOT_FOUND, DUPLICATE, SORT = "not_found", "duplicate", "manual_sort"
FORBIDDEN, BAD_REQUEST, OTHER = "forbidden", "bad_request", "other"

EXIT_OK, EXIT_ERROR, EXIT_SETUP, EXIT_INCOMPLETE, EXIT_MISMATCH = 0, 1, 2, 3, 4


# ====================================================================================== errors
class SetupError(Exception):
    """Something the user has to configure or fix; the message says exactly what."""


class AuthError(Exception):
    """Not signed in, or the saved sign-in no longer works."""


class QuotaExceeded(Exception):
    """YouTube's daily API quota is used up."""


class ApiCallError(Exception):
    def __init__(self, kind: str, status: int, reason: str, message: str):
        super().__init__(f"{kind}: HTTP {status} {reason} {message}".strip())
        self.kind, self.status, self.reason, self.message = kind, status, reason, message


# ============================================================ logging & credential hygiene
_SECRET_PATTERNS = (
    re.compile(r"ya29\.[A-Za-z0-9_.\-]+"),          # Google access tokens
    re.compile(r"1//[A-Za-z0-9_\-]{20,}"),          # Google refresh tokens
    re.compile(r"GOCSPX-[A-Za-z0-9_\-]+"),          # Google OAuth client secrets
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),         # Google API keys
    re.compile(r"(?i)bearer\s+[A-Za-z0-9_.\-=]+"),
)
_SECRET_KV = re.compile(
    r"(?i)((?:access_token|refresh_token|client_secret|id_token)[\"']?\s*[:=]\s*[\"']?)[^\"'\s,&}]+")


def redact(text: str) -> str:
    """Blank out anything that looks like a credential before it reaches the screen or a log file."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return _SECRET_KV.sub(lambda m: m.group(1) + "[REDACTED]", text)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


LOG = logging.getLogger(APP)


def setup_logging(data_dir: Path, verbose: bool = False) -> None:
    LOG.setLevel(logging.DEBUG)
    LOG.propagate = False
    for handler in list(LOG.handlers):
        LOG.removeHandler(handler)
        handler.close()
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(RedactingFormatter("%(message)s"))
    LOG.addHandler(console)
    try:
        (data_dir / "logs").mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            data_dir / "logs" / "yt_chrono_archive.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)-7s %(message)s"))
        LOG.addHandler(file_handler)
    except OSError as exc:
        LOG.warning("Could not open the log file (%s); continuing without it.", exc)
    for noisy in ("googleapiclient", "google", "urllib3", "httplib2", "oauthlib", "requests_oauthlib"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def out(text: str = "") -> None:
    """A line for the person running the tool: shown on screen and kept in the log file."""
    LOG.info(text)


# ============================================================================ small helpers
def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def shorten(text: str, width: int = 70) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= width else text[: width - 1] + "\u2026"


def chunks(seq, size: int):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def atomic_write(path: Path, data: str, *, private: bool = False, encoding: str = "utf-8") -> None:
    """Write via a temp file + rename so a crash can never leave a half-written file behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o666)
    with os.fdopen(fd, "w", encoding=encoding, newline="") as fh:
        fh.write(data)
    os.replace(tmp, path)


def read_json(path: Path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SetupError(f"{path} is damaged ({exc}). Fix or delete it; the playlist on YouTube "
                         f"always remains the source of truth.") from None


def write_json(path: Path, obj) -> None:
    atomic_write(path, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def write_csv(path: Path, header: list, rows: list, delimiter: str = ",") -> None:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=delimiter)
    writer.writerow(header)
    writer.writerows(rows)
    atomic_write(path, buf.getvalue(), encoding="utf-8-sig")      # BOM so Excel shows accents correctly


# ================================================================================ title dates
# YouTube strips dashes from video titles on upload, so a title that used to read "2024-02-24" now
# reads "2024 02 24": the date survives, space-separated, with no dashes anywhere. That is the only
# format recognised in titles now; OVERRIDE_DATE_RE below (for overrides.csv, which you type by hand,
# not YouTube) still accepts the classic dashed YYYY-MM-DD, since that file never goes through YouTube.
_DASH_TABLE = {ord(c): "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"}
TITLE_DATE_RE = re.compile(r"(?<![0-9])([0-9]{4})[ ]+([0-9]{2})[ ]+([0-9]{2})(?![0-9])")
OVERRIDE_DATE_RE = re.compile(r"(?<![0-9])([0-9]{4})-([0-9]{2})-([0-9]{2})(?![0-9])")
_HINT_RES = (
    re.compile(r"(?<![0-9])[0-9]{1,4}[./_-][0-9]{1,2}[./_-][0-9]{1,4}(?![0-9])"),
    re.compile(r"(?<![0-9])[0-9]{8}(?![0-9])"),
)


def normalize_text(text: str) -> str:
    """Unicode-normalise (full-width digits -> ASCII, etc.) and unify the look-alike dash characters."""
    return unicodedata.normalize("NFKC", text or "").translate(_DASH_TABLE)


@dataclasses.dataclass(frozen=True)
class DateResult:
    status: str
    date: Optional[dt.date] = None
    detail: str = ""
    matches: tuple = ()
    hints: tuple = ()


def extract_title_date(title: str) -> DateResult:
    """Find a YYYY MM DD date (space-separated; YouTube strips dashes from titles on upload) anywhere
    in a title. No time is ever looked for or used. Never guesses: anything unclear is reported, not
    resolved."""
    text = normalize_text(title)
    found = list(TITLE_DATE_RE.finditer(text))
    if not found:
        hints: list = []
        for rx in _HINT_RES:                      # date-like text in other formats: shown to you, never used
            hints += [m.group(0) for m in rx.finditer(text)]
        return DateResult(NO_DATE, None, "No YYYY MM DD date found in the title.", (),
                          tuple(dict.fromkeys(hints))[:5])
    good, bad = [], []
    for m in found:
        try:
            good.append(dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:                        # e.g. 2024 02 30 or 2024 13 01
            bad.append(m.group(0))
    texts = tuple(m.group(0) for m in found)
    distinct = sorted(set(good))
    bad_text = ", ".join(dict.fromkeys(bad))
    if not distinct:
        return DateResult(INVALID_DATE, None, f"Not a real calendar date: {bad_text}", texts)
    if bad:
        return DateResult(AMBIGUOUS, None, "Contains a valid date (" + ", ".join(d.isoformat() for d in distinct)
                          + f") and invalid date-like text ({bad_text}).", texts)
    if len(distinct) > 1:
        return DateResult(AMBIGUOUS, None, "Several different dates: " + ", ".join(d.isoformat() for d in distinct), texts)
    return DateResult(OK, distinct[0], "", texts)


def date_warning(d: dt.date, today: dt.date) -> str:
    if d < YOUTUBE_FIRST_UPLOAD:
        return f"date is before YouTube's first upload ({YOUTUBE_FIRST_UPLOAD}) - possible typo"
    if d > today + dt.timedelta(days=366):
        return "date is more than a year in the future - possible typo"
    return ""


def normalize_title(title: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", title or "").casefold().split())


def natural_key(text: str) -> list:
    """'part 2' sorts before 'part 10'. The list alternates str, int, str, ... so it always compares safely."""
    return [int(p) if i % 2 else p for i, p in enumerate(re.split(r"([0-9]+)", text))]


def sort_key(video: "Video", mode: str = "natural"):
    """Primary: the date in the title (time is never extracted or used). Secondary: the normalised
    title, so same-day videos are still ordered consistently. Then the video ID (only so that ties -
    two videos with the exact same date and title - are fully stable and deterministic). The YouTube
    upload date is never used."""
    t = normalize_title(video.title)
    return (video.title_date, natural_key(t) if mode == "natural" else t, video.video_id)


# =========================================================================== video catalogue
@dataclasses.dataclass
class UploadRef:
    video_id: str
    title: str = ""
    published_at: str = ""
    added_at: str = ""              # snippet.publishedAt: when it entered the uploads playlist = when it was uploaded


@dataclasses.dataclass
class Video:
    video_id: str
    title: str = ""
    published_at: str = ""
    privacy: str = ""
    upload_status: str = ""
    duration: str = ""
    failure: str = ""
    status: str = ""
    title_date: Optional[dt.date] = None
    date_source: str = ""
    detail: str = ""
    hints: str = ""
    warning: str = ""
    position: Optional[int] = None

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


@dataclasses.dataclass
class Catalog:
    videos: list          # every unique video, in the order YouTube listed them
    plan: list            # the classified videos, sorted: this is the proposed playlist order
    review: list          # everything else, needing a human look
    notes: list           # messages about overrides etc.


def video_from_api(item: dict) -> Video:
    sn, cd, stt = item.get("snippet") or {}, item.get("contentDetails") or {}, item.get("status") or {}
    return Video(
        video_id=item["id"], title=sn.get("title", ""), published_at=sn.get("publishedAt", ""),
        privacy=stt.get("privacyStatus", ""), upload_status=stt.get("uploadStatus", ""),
        duration=cd.get("duration", ""), failure=stt.get("failureReason") or stt.get("rejectionReason") or "")


def classify(video: Video) -> None:
    if video.upload_status in BAD_UPLOAD_STATES:
        video.status = UNAVAILABLE
        video.detail = f"YouTube reports uploadStatus={video.upload_status}" + (f" ({video.failure})" if video.failure else "")
        return
    res = extract_title_date(video.title)
    video.status, video.title_date, video.detail = res.status, res.date, res.detail
    video.hints = "; ".join(res.hints)
    if res.status == OK:
        video.date_source = "title"


def build_catalog(refs, details: dict, overrides: Optional[dict] = None, *, title_sort: str = "natural",
                  today: Optional[dt.date] = None, only_privacy: Optional[set] = None) -> Catalog:
    """Pure function (no network): classify every video, apply manual overrides, sort, number the plan.
    only_privacy, if given, is a subset of {"private","unlisted","public"}: videos outside it are kept
    in the review file (status EXCLUDED_PRIVACY) but never put in the playlist plan."""
    today = today or dt.date.today()
    overrides = overrides or {}
    notes: list = []
    videos: list = []
    seen: set = set()
    for ref in refs:
        if ref.video_id in seen:
            notes.append(f"{ref.video_id} was listed twice by YouTube; counted once.")
            continue
        seen.add(ref.video_id)
        item = details.get(ref.video_id)
        if item is None:
            video = Video(ref.video_id, title=ref.title, published_at=ref.published_at, status=RETRIEVAL_FAILED,
                          detail="YouTube listed this upload but returned no details for it "
                                 "(deleted, unavailable, or still processing).")
        else:
            video = video_from_api(item)
            classify(video)
        videos.append(video)
    by_id = {v.video_id: v for v in videos}
    for vid, day in overrides.items():
        video = by_id.get(vid)
        if video is None:
            notes.append(f"overrides.csv: {vid} is not one of this channel's videos (ignored).")
        elif video.status in (NO_DATE, INVALID_DATE, AMBIGUOUS):
            video.detail = f"Date set manually in overrides.csv (was {video.status})."
            video.status, video.title_date, video.date_source = OK, day, "override"
        else:
            why = "it already has a valid date in its title" if video.status == OK else f"its status is {video.status}"
            notes.append(f"overrides.csv: override for {vid} ignored because {why}.")
    for video in videos:
        if video.status == OK:
            video.warning = date_warning(video.title_date, today)
    if only_privacy:
        for video in videos:
            if video.status == OK and video.privacy not in only_privacy:
                video.detail = f"privacy status is '{video.privacy}'; not in --only-privacy {sorted(only_privacy)}"
                video.status = EXCLUDED_PRIVACY
    plan = sorted((v for v in videos if v.status == OK), key=lambda v: sort_key(v, title_sort))
    for number, video in enumerate(plan, 1):
        video.position = number
    review = sorted((v for v in videos if v.status != OK), key=lambda v: (v.status, normalize_title(v.title), v.video_id))
    return Catalog(videos, plan, review, notes)


def compute_plan_id(channel_id: str, playlist_title: str, ordered_ids: list, remove_duplicates: bool = False) -> str:
    """Short fingerprint of 'this channel, this playlist title, exactly this order'. Approving it approves that order.
    remove_duplicates is part of the fingerprint only when True, so approving a plan never also approves deletions."""
    parts = [channel_id, playlist_title, ordered_ids] + ([True] if remove_duplicates else [])
    payload = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


# ============================================================================ settings & files
DELIMITERS = {"comma": ",", "semicolon": ";", "tab": "\t"}


@dataclasses.dataclass
class Settings:
    data_dir: Path = Path("data")
    secrets_dir: Path = Path("secrets")
    delimiter: str = ","

    def __post_init__(self):
        self.data_dir, self.secrets_dir = Path(self.data_dir), Path(self.secrets_dir)

    all_videos = property(lambda s: s.data_dir / "all_videos.csv")
    review = property(lambda s: s.data_dir / "manual_review.csv")
    proposed = property(lambda s: s.data_dir / "proposed_order.csv")
    overrides = property(lambda s: s.data_dir / "overrides.csv")
    plan = property(lambda s: s.data_dir / "plan.json")
    state = property(lambda s: s.data_dir / "state.json")
    verification = property(lambda s: s.data_dir / "verification.json")
    sync_report = property(lambda s: s.data_dir / "sync_report.md")
    to_add_csv = property(lambda s: s.data_dir / "to_add.csv")
    wrong_position_csv = property(lambda s: s.data_dir / "wrong_position.csv")
    operations_csv = property(lambda s: s.data_dir / "operations.csv")
    issues_csv = property(lambda s: s.data_dir / "playlist_issues.csv")
    backups_dir = property(lambda s: s.data_dir / "backups")
    report = property(lambda s: s.data_dir / "final_report.md")
    client_secret = property(lambda s: s.secrets_dir / "client_secret.json")
    token_read = property(lambda s: s.secrets_dir / "token_readonly.json")
    token_write = property(lambda s: s.secrets_dir / "token_write.json")
    upload_plan = property(lambda s: s.data_dir / "upload_plan.json")
    upload_state = property(lambda s: s.data_dir / "upload_state.json")
    upload_log = property(lambda s: s.data_dir / "upload_log.csv")


ALL_COLUMNS = ["video_id", "title", "title_date", "date_source", "status", "playlist_position",
               "upload_date", "privacy", "upload_status", "duration", "warning", "detail", "url"]
ORDER_COLUMNS = ["position", "title_date", "video_id", "title", "warning", "url", "current_position", "action"]
REVIEW_COLUMNS = ["video_id", "title", "category", "detail", "date_like_text_found", "upload_date",
                  "privacy", "upload_status", "url", "override_date"]


def _iso(day: Optional[dt.date]) -> str:
    return day.isoformat() if day else ""


def write_reports(st: Settings, cat: Catalog, analysis: "Optional[SyncAnalysis]" = None) -> None:
    cur, act = {}, {}
    if analysis is not None:
        first_seen: dict = {}
        for n, it in enumerate(analysis.live):
            first_seen.setdefault(it.video_id, n + 1)
        cur = first_seen
        in_moves = {m["video_id"] for m in analysis.misplaced}
        adds = {a["video_id"] for a in analysis.to_add}
        for v in cat.plan:
            act[v.video_id] = ("add" if v.video_id in adds else "move" if v.video_id in in_moves else
                               "ok" if v.video_id in cur else "")
    rows = [[v.video_id, v.title, _iso(v.title_date), v.date_source, v.status, v.position or "",
             v.published_at, v.privacy, v.upload_status, v.duration, v.warning, v.detail, v.url]
            for v in cat.plan + cat.review]
    write_csv(st.all_videos, ALL_COLUMNS, rows, st.delimiter)
    write_csv(st.proposed, ORDER_COLUMNS,
              [[v.position, _iso(v.title_date), v.video_id, v.title, v.warning, v.url,
                cur.get(v.video_id, ""), act.get(v.video_id, "")] for v in cat.plan], st.delimiter)
    write_csv(st.review, REVIEW_COLUMNS,
              [[v.video_id, v.title, v.status, v.detail, v.hints, v.published_at, v.privacy, v.upload_status, v.url, ""]
               for v in cat.review], st.delimiter)


def load_overrides(path: Path):
    """overrides.csv: columns video_id and override_date (YYYY-MM-DD). Returns ({video_id: date}, [problems])."""
    if not path.exists():
        return {}, []
    text = path.read_text(encoding="utf-8-sig")
    first_line = text.splitlines()[0] if text.strip() else ""
    delimiter = max(",;\t", key=first_line.count)            # Excel in many countries saves with ';'
    result, problems = {}, []
    for row in csv.DictReader(io.StringIO(text), delimiter=delimiter):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        vid, raw = row.get("video_id", ""), row.get("override_date") or row.get("date", "")
        if not vid or not raw:
            continue
        m = OVERRIDE_DATE_RE.fullmatch(normalize_text(raw))
        try:
            if not m:
                raise ValueError
            result[vid] = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            problems.append(f"overrides.csv: '{raw}' for {vid} is not a valid YYYY-MM-DD date (ignored).")
    return result, problems


# ================================================================================ API gateway
@dataclasses.dataclass
class ChannelInfo:
    id: str
    title: str
    uploads_playlist_id: str
    public_video_count: int = 0


@dataclasses.dataclass
class PlaylistInfo:
    id: str
    title: str
    description: str = ""
    item_count: int = 0
    privacy: str = ""


@dataclasses.dataclass
class PlaylistItem:
    video_id: str
    item_id: str = ""
    position: Optional[int] = None


def parse_playlist_item(raw: dict) -> PlaylistItem:
    sn = raw.get("snippet") or {}
    vid = (raw.get("contentDetails") or {}).get("videoId") or (sn.get("resourceId") or {}).get("videoId", "")
    return PlaylistItem(vid, raw.get("id", ""), sn.get("position"))


def _transport_errors() -> tuple:
    errors: list = [OSError, EOFError]                     # includes timeouts, connection resets, SSL errors
    for module, name in (("httplib2", "HttpLib2Error"), ("google.auth.exceptions", "TransportError")):
        try:
            errors.append(getattr(importlib.import_module(module), name))
        except Exception:
            pass
    return tuple(errors)


def _error_reasons(exc) -> tuple:
    reasons, message = [], ""
    try:
        data = json.loads((getattr(exc, "content", b"") or b"").decode("utf-8", "replace"))
        err = data.get("error", {}) if isinstance(data, dict) else {}
        message = str(err.get("message", ""))
        for key in ("errors", "details"):
            reasons += [str(e.get("reason", "")) for e in err.get(key, []) if isinstance(e, dict)]
        if err.get("status"):
            reasons.append(str(err["status"]))
    except (ValueError, AttributeError, TypeError):
        pass
    return [r for r in reasons if r], message


def classify_http(status: int, reasons: list, message: str = "") -> str:
    rs, text = set(reasons), (" ".join(reasons) + " " + message).lower()
    if rs & {"quotaExceeded", "dailyLimitExceeded"}:
        return QUOTA
    if rs & {"accessNotConfigured", "SERVICE_DISABLED"} or "has not been used in project" in text:
        return SETUP
    if status == 401 or rs & {"authError", "unauthorized", "youtubeSignupRequired", "insufficientPermissions"}:
        return AUTH
    if status == 429 or rs & {"rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED"}:
        return RATE
    if "videoAlreadyInPlaylist" in rs:
        return DUPLICATE
    if "manualSortRequired" in rs:
        return SORT
    if status == 404 or rs & {"videoNotFound", "playlistNotFound", "notFound"}:
        return NOT_FOUND
    if status >= 500 or status == 409 or rs & {"backendError", "internalError", "serviceUnavailable", "SERVICE_UNAVAILABLE"}:
        return TRANSIENT                                   # outcome unknown -> callers check before retrying a write
    if status == 403:
        return FORBIDDEN
    if status == 400:
        return BAD_REQUEST
    return OTHER


def describe_failure(exc: BaseException):
    """(kind, http_status, reason, message) for an API or network failure; None for anything else."""
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status is not None and hasattr(exc, "content"):
        reasons, message = _error_reasons(exc)
        return classify_http(int(status), reasons, message), int(status), (reasons[0] if reasons else ""), message
    if type(exc).__name__ == "RefreshError":
        return AUTH, 401, "RefreshError", str(exc)
    if isinstance(exc, _transport_errors()):
        return TRANSIENT, 0, type(exc).__name__, str(exc)
    return None


class YouTubeGateway:
    """Thin, retrying wrapper around the YouTube Data API v3 `service` object.

    Reads  : channels.list, playlistItems.list, videos.list, playlists.list     (1 quota unit each)
    Writes : playlists.insert, playlistItems.insert  - only if allow_writes=True (50 units each); upload_video
             (videos.insert, own daily bucket of 100 calls)
    There is deliberately no video update/delete method anywhere in this program.
    """

    def __init__(self, service, *, allow_writes: bool = False, sleep=time.sleep, max_attempts: int = 6,
                 write_delay: float = 0.5):
        self.service, self.allow_writes, self.sleep = service, allow_writes, sleep
        self.max_attempts, self.write_delay = max_attempts, write_delay
        self.units_used = 0
        self.calls: Counter = Counter()

    # ---- plumbing --------------------------------------------------------------------------
    def _need_writes(self) -> None:
        if not self.allow_writes:
            raise RuntimeError("This connection is read-only (dry run); refusing to write to YouTube.")

    def _backoff(self, attempt: int, kind: str) -> None:
        delay = min(120.0, (5.0 if kind == RATE else 2.0) * 2 ** (attempt - 1)) * random.uniform(0.75, 1.25)
        LOG.info("  temporary YouTube problem (%s); waiting %.0fs, then retrying (%d/%d)...",
                 kind, delay, attempt, self.max_attempts - 1)
        self.sleep(delay)

    def _call(self, label: str, make_request, *, on_ambiguous=None):
        """Execute one API request. Retries temporary failures with exponential backoff.

        For writes, `on_ambiguous` is asked first whether the request actually landed (a lost response
        must never lead to a duplicate). Daily-quota errors are NOT retried: they raise QuotaExceeded."""
        attempt = 0
        while True:
            attempt += 1
            self.units_used += QUOTA_COST[label]
            self.calls[label] += 1
            try:
                return make_request().execute()
            except Exception as exc:
                info = describe_failure(exc)
                if info is None:
                    raise
                kind, status, reason, message = info
                LOG.debug("API %s failed: kind=%s http=%s reason=%s %s", label, kind, status, reason, message)
                if kind == QUOTA:
                    raise QuotaExceeded(message or "quotaExceeded") from None
                if kind == AUTH:
                    raise AuthError(message or reason or "not authorised") from None
                if kind == SETUP:
                    raise SetupError("The YouTube Data API is not enabled for your Google Cloud project yet. Open "
                                     "https://console.cloud.google.com/apis/library/youtube.googleapis.com , choose "
                                     "your project and click ENABLE (wait a minute, then try again).") from None
                if kind in (RATE, TRANSIENT):
                    if attempt >= self.max_attempts:
                        raise ApiCallError(kind, status, reason, f"gave up after {attempt} attempts: {message}") from None
                    if kind == TRANSIENT and on_ambiguous is not None:
                        landed = on_ambiguous()
                        if landed is not None:
                            LOG.info("  the earlier attempt had actually succeeded; not repeating it.")
                            return landed
                    self._backoff(attempt, kind)
                    continue
                raise ApiCallError(kind, status, reason, message) from None

    def _collect(self, label: str, make_request):
        """All items of a paginated list call: (items, totalResults)."""
        items, token, seen, total = [], None, set(), None
        while True:
            resp = self._call(label, lambda t=token: make_request(t))
            items.extend(resp.get("items", []))
            total = (resp.get("pageInfo") or {}).get("totalResults", total)
            token = resp.get("nextPageToken")
            if not token:
                return items, total
            if token in seen:
                raise ApiCallError(OTHER, 0, "pageTokenLoop", "YouTube returned the same page token twice")
            seen.add(token)

    # ---- upload ------------------------------------------------------------------------------
    def upload_video(self, path, *, title: str, privacy: str = "private", made_for_kids: Optional[bool] = None,
                     description: str = "", progress=None, landed=None) -> str:
        """Upload one video file (resumable, in chunks) and return its video ID. Needs a write connection.
        made_for_kids=None leaves the setting out so the channel's own default applies (it is a legal declaration
        that this tool does not make for you). Rate/transient problems are retried from where the upload stopped;
        the channel's daily upload limit raises UploadLimitReached; daily API quota raises QuotaExceeded.
        landed: optional callable returning the video id when the video is already on the channel. It is asked before
        the LAST chunk is re-sent after a timeout / server error, because YouTube may have stored the video even though
        its answer was lost, and sending it again would create a duplicate."""
        self._need_writes()
        try:
            from googleapiclient.http import MediaFileUpload
        except ImportError as exc:
            raise _missing_packages(exc) from None
        status = {"privacyStatus": privacy}
        if made_for_kids is not None:
            status["selfDeclaredMadeForKids"] = bool(made_for_kids)
        body = {"snippet": {"title": title, "description": description, "categoryId": UPLOAD_CATEGORY},
                "status": status}
        total = os.path.getsize(str(path))
        media = MediaFileUpload(str(path), chunksize=UPLOAD_CHUNK_BYTES, resumable=True)
        request = self.service.videos().insert(part="snippet,status", body=body, media_body=media)
        self.calls["videos.insert"] += 1
        attempt, response = 0, None
        try:
            while response is None:
                self.sleep(0)                                   # lets the app's Stop button act between chunks
                try:
                    st, response = request.next_chunk()
                    if st is not None and progress:
                        progress(st.progress())
                    attempt = 0
                except Exception as exc:
                    info = describe_failure(exc)
                    if info is None:
                        raise
                    kind, code, reason, message = info
                    LOG.debug("upload chunk failed: kind=%s http=%s reason=%s %s", kind, code, reason, message)
                    if reason == "uploadLimitExceeded":
                        raise UploadLimitReached(message or reason) from None
                    if kind == QUOTA:
                        raise QuotaExceeded(message or "quotaExceeded") from None
                    if kind == AUTH:
                        raise AuthError(message or reason or "not authorised") from None
                    if kind == SETUP:
                        raise SetupError("The YouTube Data API is not enabled for your Google Cloud project yet. Open "
                                         "https://console.cloud.google.com/apis/library/youtube.googleapis.com , choose "
                                         "your project and click ENABLE (wait a minute, then try again).") from None
                    if kind in (RATE, TRANSIENT):
                        if landed is not None and getattr(request, "resumable_progress", 0) + UPLOAD_CHUNK_BYTES >= total:
                            LOG.info("  the last part did not get a clear answer; looking on the channel before re-sending...")
                            found = landed()
                            if found:
                                return found
                        attempt += 1
                        if attempt >= self.max_attempts:
                            raise ApiCallError(kind, code, reason, f"gave up after {attempt} attempts: {message}") from None
                        self._backoff(attempt, kind)
                        continue
                    raise ApiCallError(kind, code, reason, message) from None
        finally:
            # MediaFileUpload only closes its file when garbage-collected; on Windows an open file cannot be moved
            # into 'uploaded', so release it right now.
            fd = getattr(media, "_fd", None)
            if fd is not None:
                try:
                    fd.close()
                except OSError:
                    pass
        video_id = (response or {}).get("id", "")
        if not video_id:
            raise ApiCallError(OTHER, 0, "noVideoId", "YouTube accepted the upload but returned no video id")
        return video_id

    # ---- reads -------------------------------------------------------------------------------
    def get_my_channel(self) -> ChannelInfo:
        resp = self._call("channels.list", lambda: self.service.channels().list(
            part="snippet,contentDetails,statistics", mine=True))
        items = resp.get("items", [])
        if not items:
            raise SetupError("The Google account you signed in with has no YouTube channel. Sign in again with the "
                             "account (or brand-account channel) that owns the videos.")
        if len(items) > 1:
            LOG.warning("More than one channel was returned; using the first: %s", items[0]["snippet"]["title"])
        ch = items[0]
        return ChannelInfo(ch["id"], (ch.get("snippet") or {}).get("title", ""),
                           ch["contentDetails"]["relatedPlaylists"]["uploads"],
                           int((ch.get("statistics") or {}).get("videoCount", 0) or 0))

    def list_upload_refs(self, uploads_playlist_id: str) -> list:
        """Every video in the channel's 'uploads' playlist, across ALL pages (50 per page)."""
        items, total = self._collect("playlistItems.list", lambda t: self.service.playlistItems().list(
            part="snippet,contentDetails", playlistId=uploads_playlist_id, maxResults=50, pageToken=t))
        refs = []
        for it in items:
            pi = parse_playlist_item(it)
            if not pi.video_id:
                LOG.warning("Skipping an uploads entry without a video id.")
                continue
            refs.append(UploadRef(pi.video_id, (it.get("snippet") or {}).get("title", ""),
                                  (it.get("contentDetails") or {}).get("videoPublishedAt", ""),
                                  (it.get("snippet") or {}).get("publishedAt", "")))
        LOG.debug("uploads playlist: %d entries read, YouTube reports totalResults=%s", len(refs), total)
        return refs

    def get_video_details(self, video_ids: list) -> dict:
        found = {}
        for batch in chunks(video_ids, 50):
            resp = self._call("videos.list", lambda b=batch: self.service.videos().list(
                part="snippet,contentDetails,status", id=",".join(b)))
            for item in resp.get("items", []):
                found[item["id"]] = item
        return found

    def list_my_playlists(self) -> list:
        items, _ = self._collect("playlists.list", lambda t: self.service.playlists().list(
            part="snippet,contentDetails,status", mine=True, maxResults=50, pageToken=t))
        return [PlaylistInfo(it["id"], (it.get("snippet") or {}).get("title", ""),
                             (it.get("snippet") or {}).get("description", ""),
                             int((it.get("contentDetails") or {}).get("itemCount", 0) or 0),
                             (it.get("status") or {}).get("privacyStatus", "")) for it in items]

    def list_playlist_items(self, playlist_id: str) -> list:
        items, _ = self._collect("playlistItems.list", lambda t: self.service.playlistItems().list(
            part="snippet,contentDetails", playlistId=playlist_id, maxResults=50, pageToken=t))
        parsed = [parse_playlist_item(it) for it in items]
        parsed.sort(key=lambda i: (i.position is None, i.position if i.position is not None else 0))
        return parsed

    def list_playlist_items_patient(self, playlist_id: str, *, max_attempts: int = PLAYLIST_LOOKUP_RETRIES,
                                    wait: float = PLAYLIST_LOOKUP_WAIT) -> list:
        """Like list_playlist_items, but tolerates the short read-after-write delay YouTube's API can
        have right after a playlist is created: a NOT_FOUND is retried a bounded number of times, with
        an increasing wait each time (capped), before being treated as a genuine missing playlist.
        Purely read-only -- never retries a write and never creates anything."""
        attempt = 0
        while True:
            attempt += 1
            try:
                return self.list_playlist_items(playlist_id)
            except ApiCallError as exc:
                if exc.kind != NOT_FOUND or attempt > max_attempts:
                    raise
                delay = min(30.0, wait * (2 ** (attempt - 1)))
                LOG.info("  playlist %s not visible to the API yet (attempt %d/%d) -- this is usually just "
                         "YouTube's read servers catching up a few seconds after the playlist was created; "
                         "waiting %.0fs and checking again...", playlist_id, attempt, max_attempts, delay)
                self.sleep(delay)

    def _find_raw(self, playlist_id: str, video_id: str) -> Optional[dict]:
        resp = self._call("playlistItems.list", lambda: self.service.playlistItems().list(
            part="snippet,contentDetails", playlistId=playlist_id, videoId=video_id, maxResults=5))
        items = resp.get("items", [])
        return items[0] if items else None

    def _landed(self, playlist_id: str, video_id: str) -> Optional[dict]:
        try:
            return self._find_raw(playlist_id, video_id)
        except ApiCallError:
            return None

    def _item_raw(self, item_id: str) -> Optional[dict]:
        """One playlist item looked up by its own ID (None if it no longer exists)."""
        resp = self._call("playlistItems.list", lambda: self.service.playlistItems().list(
            part="snippet,contentDetails", id=item_id, maxResults=1))
        items = resp.get("items", [])
        return items[0] if items else None

    def _item_landed(self, item_id: str, want_position: int) -> Optional[dict]:
        try:
            raw = self._item_raw(item_id)
        except ApiCallError:
            return None
        if raw is not None and (raw.get("snippet") or {}).get("position") == want_position:
            return raw
        return None

    def _item_gone(self, item_id: str) -> Optional[dict]:
        try:
            return {} if self._item_raw(item_id) is None else None
        except ApiCallError:
            return None

    # ---- writes -------------------------------------------------------------------------------
    # playlists.insert (only if no archive playlist exists), playlistItems.insert, playlistItems.update
    # (position only), videos.insert (upload_video, only behind `upload --approve`) and -- behind the opt-in
    # --remove-duplicates flag -- playlistItems.delete.
    # There is deliberately NO playlists.update / playlists.delete / videos.update / videos.delete anywhere.
    def create_playlist(self, title: str, description: str, privacy: str) -> str:
        self._need_writes()
        body = {"snippet": {"title": title, "description": description}, "status": {"privacyStatus": privacy}}

        def already_created():
            try:
                for p in self.list_my_playlists():
                    if p.title == title and PLAYLIST_MARKER in p.description:
                        return {"id": p.id}
            except ApiCallError:
                pass
            return None

        resp = self._call("playlists.insert", lambda: self.service.playlists().insert(part="snippet,status", body=body),
                          on_ambiguous=already_created)
        return resp["id"]

    def insert_playlist_item(self, playlist_id: str, video_id: str, position: Optional[int] = None) -> PlaylistItem:
        """Add one video. position=None appends to the end; an int inserts at that 0-based index."""
        self._need_writes()
        snippet = {"playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}}
        if position is not None:
            snippet["position"] = position
        try:
            raw = self._call("playlistItems.insert",
                             lambda: self.service.playlistItems().insert(part="snippet", body={"snippet": snippet}),
                             on_ambiguous=lambda: self._landed(playlist_id, video_id))
        except ApiCallError as exc:
            raw = self._landed(playlist_id, video_id) if exc.kind == DUPLICATE else None
            if raw is None:
                raise
        self.sleep(self.write_delay)
        return parse_playlist_item(raw)

    def move_playlist_item(self, playlist_id: str, item_id: str, video_id: str, position: int) -> PlaylistItem:
        """Change the position of ONE existing item, in place (playlistItems.update, part=snippet only,
        so notes/start/end times in contentDetails are not touched). position = the 0-based index the item
        should end up at. Raises ApiCallError(kind=SORT) if the playlist is not in manual sort order."""
        self._need_writes()
        body = {"id": item_id, "snippet": {"playlistId": playlist_id, "position": position,
                                            "resourceId": {"kind": "youtube#video", "videoId": video_id}}}
        raw = self._call("playlistItems.update",
                         lambda: self.service.playlistItems().update(part="snippet", body=body),
                         on_ambiguous=lambda: self._item_landed(item_id, position))
        self.sleep(self.write_delay)
        return parse_playlist_item(raw)

    def delete_playlist_item(self, item_id: str) -> None:
        """Remove ONE playlist item (a duplicate copy). Only reachable through --remove-duplicates."""
        self._need_writes()
        self._call("playlistItems.delete",
                   lambda: self.service.playlistItems().delete(id=item_id),
                   on_ambiguous=lambda: self._item_gone(item_id))
        self.sleep(self.write_delay)


# ===================================================================================== sign-in
def setup_help(client_file: Path) -> str:
    return (
        "YouTube access is not set up yet. One-time setup (free, about 10 minutes):\n"
        "  1. Go to https://console.cloud.google.com/ and create a project (any name).\n"
        "  2. Enable the API:  https://console.cloud.google.com/apis/library/youtube.googleapis.com  -> ENABLE\n"
        "  3. Set up the consent screen (APIs & Services -> OAuth consent screen / Google Auth Platform):\n"
        "     user type External, fill in an app name + your e-mail, and under 'Test users' add the Google\n"
        "     account that owns the channel.\n"
        "  4. APIs & Services -> Credentials -> CREATE CREDENTIALS -> OAuth client ID -> Application type\n"
        "     'Desktop app' -> Create -> DOWNLOAD JSON.\n"
        f"  5. Save the downloaded file exactly as:  {client_file}\n"
        "  6. Run:  python yt_chrono_archive.py doctor     (then `scan`)\n"
        "When you sign in, Google shows an 'app isn't verified' warning. That is normal for your own private\n"
        "project: click Advanced -> Go to <your app>. More detail in README.md.")


@dataclasses.dataclass(frozen=True)
class ClientFile:
    """What a downloaded Google OAuth file turned out to be. `ok` means it can be used for sign-in as it is."""
    ok: bool
    kind: str = "unknown"          # installed (Desktop app) | web | service_account | token | unknown | invalid
    project: str = ""
    problem: str = ""              # plain-language explanation when not ok (never contains the secret itself)


def inspect_client_secret(text: str) -> ClientFile:
    """Looks at the text of a downloaded client_secret.json and says whether sign-in can use it. Offline, no secrets
    are returned or logged. Used by the desktop app's import and by the packaged-build self-test."""
    try:
        data = json.loads((text or "").lstrip("\ufeff"))
    except ValueError:
        return ClientFile(False, "invalid", problem="That file is not valid JSON. Download it again from Google Cloud "
                          "(Credentials -> your OAuth client -> Download JSON).")
    if not isinstance(data, dict):
        return ClientFile(False, "invalid", problem="That file does not look like a Google OAuth client file.")
    if data.get("type") == "service_account":
        return ClientFile(False, "service_account", str(data.get("project_id") or ""),
                          "That is a service-account key. YouTube sign-in needs an OAuth client of type 'Desktop app' "
                          "(Credentials -> Create credentials -> OAuth client ID -> Desktop app).")
    if "refresh_token" in data and "installed" not in data and "web" not in data:
        return ClientFile(False, "token", problem="That is a saved sign-in (token) file, not the client file. "
                          "You need the one called client_secret_....json from Google Cloud.")
    kind = "installed" if "installed" in data else "web" if "web" in data else ""
    section = data.get(kind) if kind else None
    if not isinstance(section, dict):
        return ClientFile(False, "unknown", problem="That file has no 'installed' section, so it is not a Desktop app "
                          "OAuth client. Create one under Credentials -> OAuth client ID -> Desktop app and download its JSON.")
    project = str(section.get("project_id") or "")
    if kind == "web":
        return ClientFile(False, "web", project, "That is a 'Web application' client. Sign-in only works with the "
                          "'Desktop app' type. Create a new OAuth client ID, choose Desktop app, and download that JSON.")
    if not section.get("client_id") or not section.get("client_secret"):
        return ClientFile(False, "installed", project, "The file is missing its client_id or client_secret. Download it "
                          "again from Google Cloud (the download button on your OAuth client).")
    return ClientFile(True, "installed", project)


def install_client_secret(text: str, dest: Path) -> ClientFile:
    """Validates `text` and stores it as `dest` (owner-only permissions, atomic). Raises SetupError when the text is
    unusable and OSError when the folder cannot be written; the caller shows either to the person."""
    info = inspect_client_secret(text)
    if not info.ok:
        raise SetupError(info.problem)
    atomic_write(Path(dest), (text or "").lstrip("\ufeff").strip() + "\n", private=True)
    try:
        os.chmod(Path(dest).parent, 0o700)
    except OSError:
        pass
    return info


def save_token(path: Path, creds) -> None:
    atomic_write(path, creds.to_json(), private=True)         # created with owner-only permissions
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass


def _missing_packages(exc: BaseException) -> "SetupError":
    """The error shown when a Google library cannot be imported. Inside the packaged .exe nothing can be pip-installed,
    so the message names the module that is really missing (the exe was built incompletely) instead of suggesting pip."""
    name = getattr(exc, "name", None) or str(exc)
    if getattr(sys, "frozen", False):
        return SetupError(f"This copy of the program was built without a required component ({name}). "
                          f"Rebuild it with build\\build_exe.bat and run build\\verify_exe.bat, or download a fresh release.")
    return SetupError(f"Required Python packages are missing ({name}). Run:  pip install -r requirements.txt")


def self_check() -> list:
    """Offline check that every library the sign-in and the YouTube API need is really present and working.
    Returns [(name, ok, detail)]. Used by `YT Chrono Archive.exe --selftest` to prove a packaged build is complete;
    no network, no sign-in, nothing is read or written."""
    results = []

    def check(name, fn):
        try:
            results.append((name, True, str(fn() or "ok")))
        except BaseException as exc:                      # a broken bundle can fail in many ways; report, never crash
            results.append((name, False, f"{type(exc).__name__}: {exc}"))

    def imports():
        import importlib as _il
        mods = ("google.auth.exceptions", "google.auth.transport.requests", "google.oauth2.credentials",
                "google_auth_oauthlib.flow", "google_auth_httplib2", "httplib2", "googleapiclient.discovery",
                "googleapiclient.http", "googleapiclient.errors", "requests", "requests_oauthlib", "oauthlib.oauth2",
                "wsgiref.simple_server", "webbrowser")
        for m in mods:
            _il.import_module(m)
        return f"{len(mods)} modules"

    def api_client():
        from google.oauth2.credentials import Credentials
        svc = build_service(Credentials(token="selftest"))
        for res in ("channels", "playlists", "playlistItems", "videos"):
            getattr(svc, res)()
        return "YouTube v3 client built from the bundled API description"

    def certs():
        import certifi
        import httplib2
        for label, path in (("certifi", certifi.where()), ("httplib2", httplib2.CA_CERTS)):
            if not Path(path).is_file():
                raise FileNotFoundError(f"{label} certificate bundle missing: {path}")
        return "certificate bundles present"

    def metadata():
        return ", ".join(f"{p} {importlib.metadata.version(p)}" for p in
                         ("google-api-python-client", "google-auth", "google-auth-oauthlib", "google-auth-httplib2"))

    def timezones():
        from zoneinfo import ZoneInfo
        ZoneInfo("America/Los_Angeles")
        return "timezone data present"

    def oauth_flow():
        from google_auth_oauthlib.flow import InstalledAppFlow
        cfg = {"installed": {"client_id": "x.apps.googleusercontent.com", "client_secret": "x",
                             "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                             "token_uri": "https://oauth2.googleapis.com/token", "redirect_uris": ["http://localhost"]}}
        flow = InstalledAppFlow.from_client_config(cfg, [SCOPE_READ])
        flow.redirect_uri = "http://localhost:1/"
        url, _ = flow.authorization_url()
        if "accounts.google.com" not in url:
            raise RuntimeError("sign-in URL could not be built")
        return "sign-in URL builds"

    def client_file():
        import tempfile
        from google_auth_oauthlib.flow import InstalledAppFlow
        sample = json.dumps({"installed": {"client_id": "x.apps.googleusercontent.com", "project_id": "selftest",
                                           "client_secret": "x", "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                                           "token_uri": "https://oauth2.googleapis.com/token",
                                           "redirect_uris": ["http://localhost"]}})
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "secrets" / "client_secret.json"
            install_client_secret(sample, dest)
            InstalledAppFlow.from_client_secrets_file(str(dest), [SCOPE_READ])
        return "client_secret.json imports and loads"

    check("sign-in and API libraries import", imports)
    check("YouTube API client", api_client)
    check("sign-in flow", oauth_flow)
    check("client_secret.json import", client_file)
    check("HTTPS certificates", certs)
    check("package metadata", metadata)
    check("timezone data", timezones)
    return results



def load_credentials(st: Settings, write: bool, *, open_browser: bool = True):
    """Return valid credentials, refreshing or signing in through the browser when needed."""
    try:
        from google.auth.exceptions import RefreshError
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as exc:
        raise _missing_packages(exc) from None
    scope = SCOPE_WRITE if write else SCOPE_READ
    token_file = st.token_write if write else st.token_read
    if not st.client_secret.exists():
        raise SetupError(setup_help(st.client_secret))
    creds = None
    if token_file.exists():
        try:
            saved = json.loads(token_file.read_text(encoding="utf-8"))
            if scope in (saved.get("scopes") or []):
                creds = Credentials.from_authorized_user_info(saved, [scope])
        except Exception:
            LOG.info("The saved sign-in file could not be read; signing in again.")
    if creds and creds.valid:
        return creds
    if creds and creds.refresh_token:
        try:
            creds.refresh(Request())
            save_token(token_file, creds)
            return creds
        except RefreshError:
            LOG.info("Your saved Google sign-in expired or was revoked; signing in again.")
    if write:
        out("Signing in with the WRITE permission (needed to create the playlist, add videos to it and upload videos).")
    else:
        out("Signing in with the READ-ONLY permission (this step cannot change anything on YouTube).")
    try:
        flow = InstalledAppFlow.from_client_secrets_file(str(st.client_secret), [scope])
    except (ValueError, json.JSONDecodeError):
        raise SetupError(f"{st.client_secret} is not a valid OAuth client file. Download it again from Google Cloud "
                         "(Credentials -> your OAuth client -> Download JSON); the client type must be 'Desktop app'.") from None
    creds = flow.run_local_server(
        port=0, open_browser=open_browser, prompt="consent",
        authorization_prompt_message="Choose the Google account / channel that owns the videos in the browser "
                                     "window that opens.\nIf nothing opens, paste this link into a browser:\n{url}",
        success_message="Signed in. You can close this tab and return to the terminal.")
    save_token(token_file, creds)
    out(f"Sign-in saved to {token_file} (keep this folder private; it is git-ignored).")
    return creds


def build_service(creds):
    try:
        import google_auth_httplib2
        import httplib2
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise _missing_packages(exc) from None
    raw = httplib2.Http(timeout=60)
    # YouTube answers every non-final chunk of a resumable upload with "308 Resume Incomplete" (= "got it, send the
    # next chunk"). httplib2 treats 308 as a redirect by default, which breaks every upload bigger than one chunk
    # (google-api-python-client's own build_http() removes 308 for the same reason; a hand-made Http must do it too).
    try:
        raw.redirect_codes = set(raw.redirect_codes) - {308}
    except AttributeError:
        pass
    http = google_auth_httplib2.AuthorizedHttp(creds, http=raw)
    return build("youtube", "v3", http=http, cache_discovery=False)


def connect(st: Settings, *, write: bool, no_browser: bool = False, delay: float = 0.5) -> YouTubeGateway:
    creds = load_credentials(st, write, open_browser=not no_browser)
    return YouTubeGateway(build_service(creds), allow_writes=write, write_delay=delay)


# ============================================================================ quota & wording
def estimate_quota(n_to_add: int, daily_quota: int = DEFAULT_DAILY_QUOTA, playlist_exists: bool = False):
    """(units needed, videos per day, days) - a planning estimate; YouTube's own error is the final word."""
    overhead = 0 if playlist_exists else QUOTA_COST["playlists.insert"]
    reads = 30                                         # listing the playlist + verification, per run
    cost = QUOTA_COST["playlistItems.insert"]
    per_day = max(1, (daily_quota - overhead - reads) // cost)
    return overhead + n_to_add * cost + reads, per_day, max(1, -(-n_to_add // per_day))


def next_quota_reset() -> str:
    try:
        from zoneinfo import ZoneInfo
        now = dt.datetime.now(ZoneInfo("America/Los_Angeles"))
        reset = (now + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return reset.astimezone().strftime("%Y-%m-%d %H:%M %Z") + " your local time (midnight Pacific Time)"
    except Exception:
        return "midnight Pacific Time"


def cli_hint(st: Settings, tail: str) -> str:
    extra = ""
    if st.data_dir != Path("data"):
        extra += f" --data-dir {shlex.quote(str(st.data_dir))}"
    if st.secrets_dir != Path("secrets"):
        extra += f" --secrets-dir {shlex.quote(str(st.secrets_dir))}"
    return f"python yt_chrono_archive.py {tail}{extra}"


def _dots(label: str, value, note: str = "") -> str:
    return f"  {label} {'.' * max(2, 46 - len(label))} {value}" + (f"   {note}" if note else "")


def _order_line(v: Video) -> str:
    return f"  {v.position:>4}  {_iso(v.title_date)}  {shorten(v.title, 52):<52}  {v.video_id}"



# ============================================================================ sync dry-run report
OP_WORDS = {"insert": "add", "move": "move", "delete": "remove duplicate"}


def _md(text) -> str:
    return str(text).replace("|", "/").replace("\n", " ")


def write_sync_reports(st: Settings, cat: Catalog, an: SyncAnalysis, plan_id: str, playlist_title: str,
                       channel: ChannelInfo, quota: tuple, limit_hint: str) -> None:
    by_id = {v.video_id: v for v in cat.plan}
    target = [v.video_id for v in cat.plan]
    write_csv(st.to_add_csv, ["target_position", "title_date", "video_id", "title", "url"],
              [[a["target_position"], a["title_date"], a["video_id"], a["title"],
                f"https://www.youtube.com/watch?v={a['video_id']}"] for a in an.to_add], st.delimiter)
    write_csv(st.wrong_position_csv,
              ["video_id", "title_date", "title", "current_position", "target_position", "belongs_after", "belongs_before"],
              [[m["video_id"], m["title_date"], m["title"], m["current_position"], m["target_position"],
                m["belongs_after"], m["belongs_before"]] for m in an.misplaced], st.delimiter)
    steps = []
    for n, op in enumerate(an.ops, 1):
        v = by_id.get(op["video_id"])
        steps.append([n, OP_WORDS[op["op"]], op["video_id"], _iso(v.title_date) if v else "", v.title if v else "",
                      "" if op["op"] == "insert" else op["from_position"] + 1,
                      "end" if op.get("append") else ("" if op["op"] == "delete" else op["to_position"] + 1),
                      f"https://www.youtube.com/watch?v={op['video_id']}"])
    write_csv(st.operations_csv, ["step", "action", "video_id", "title_date", "title", "from_position",
                                  "to_position", "url"], steps, st.delimiter)
    issues = [[d["video_id"], "DUPLICATE", d["title"], f"{d['copies']} copies in the playlist"] for d in an.duplicates]
    issues += [[u["video_id"], "UNMANAGED", u["title"], f"position {u['position']}: {u['reason']}"] for u in an.unmanaged]
    write_csv(st.issues_csv, ["video_id", "issue", "title", "detail"], issues, st.delimiter)

    units, per_day, days = quota
    w = count_writes(an.ops)
    L = ["# Chronological Archive - sync dry-run report", "",
         f"Generated: {now_iso()}   |   **Approval code: `{plan_id}`**", "",
         f"- Channel: {channel.title} (`{channel.id}`)",
         f"- Playlist: {playlist_title} - https://www.youtube.com/playlist?list={an.playlist_id}"
         f"  (privacy: {an.privacy or 'unknown'}; the tool never edits the playlist itself, only the order of its items)",
         "- **Nothing has been changed on YouTube.** This is a dry run.", "",
         "| | Videos |", "|---|---:|",
         f"| Eligible videos on the channel (valid date in title) | {len(cat.plan)} |",
         f"| Already in the playlist | {len(cat.plan) - len(an.to_add)} |",
         f"| **New videos to add** | {len(an.to_add)} |",
         f"| **Existing videos in the wrong position (must be moved)** | {len(an.misplaced)} |",
         f"| Existing videos already in order (no move needed) | {an.in_order} (of which {an.shifted} only change index) |",
         f"| Duplicate entries in the playlist | {len(an.duplicates)} |",
         f"| Items in the playlist that are not eligible (left untouched) | {len(an.unmanaged)} |",
         f"| Videos needing manual review (missing/uncertain date) | {len(cat.review)} |",
         f"| **Write operations needed** | {len(an.ops)} (add {w['insert']}, move {w['move']}, "
         f"remove duplicate {w['delete']}) |",
         f"| Estimated quota | about {units:,} units = about {days} day(s) at {DEFAULT_DAILY_QUOTA:,} units/day |", ""]
    if not an.ops:
        L += ["**The playlist is already complete and in the correct order. There is nothing to do.**", ""]
    L += ["To approve exactly this plan (nothing is written until you do):", "", "```",
          f"python yt_chrono_archive.py apply --approve {plan_id} --limit 5     # small test first",
          f"python yt_chrono_archive.py apply --approve {plan_id}               # then the rest", "```", ""]

    cap = 100
    L += [f"## New videos to add ({len(an.to_add)})", ""]
    if an.to_add:
        L += ["| Goes to position | Date | Title | Video |", "|---:|---|---|---|"]
        L += [f"| {a['target_position']} | {a['title_date']} | {_md(a['title'])} | {a['video_id']} |" for a in an.to_add[:cap]]
        if len(an.to_add) > cap:
            L += ["", f"... {len(an.to_add) - cap} more in `{st.to_add_csv.name}`."]
    else:
        L.append("None.")
    L += ["", f"## Existing videos in the wrong position ({len(an.misplaced)})", ""]
    if an.misplaced:
        L += ["| Now at | Belongs at | Date | Title | Belongs after |", "|---:|---:|---|---|---|"]
        L += [f"| {m['current_position']} | {m['target_position']} | {m['title_date']} | {_md(m['title'])} | "
              f"{_md(m['belongs_after'])} |" for m in an.misplaced[:cap]]
        if len(an.misplaced) > cap:
            L += ["", f"... {len(an.misplaced) - cap} more in `{st.wrong_position_csv.name}`."]
    else:
        L.append("None - everything already in the playlist is in chronological order.")
    L += ["", f"## Moves and additions, in the order they will be done ({len(an.ops)})", "",
          "Positions are 1-based and apply at the moment of each step, after the earlier steps. Any prefix of this "
          "list is a safe place to stop (that is what `--limit` does).", ""]
    if steps:
        L += ["| Step | Action | From | To | Date | Title |", "|---:|---|---:|---:|---|---|"]
        L += [f"| {r[0]} | {r[1]} | {r[5]} | {r[6]} | {r[3]} | {_md(r[4])} |" for r in steps[:cap]]
        if len(steps) > cap:
            L += ["", f"... {len(steps) - cap} more in `{st.operations_csv.name}`."]
    else:
        L.append("None.")
    L += ["", f"## Videos with a missing or uncertain date ({len(cat.review)})", "",
          "Never guessed and never added to the playlist. Fix the title, or add a row to `overrides.csv`.", ""]
    if cat.review:
        L += ["| Category | Title | Video |", "|---|---|---|"]
        L += [f"| {v.status} | {_md(v.title)} | {v.video_id} |" for v in cat.review]
    else:
        L.append("None.")
    if an.duplicates or an.unmanaged:
        L += ["", "## Other things found in the playlist", ""]
        for d in an.duplicates:
            L.append(f"- DUPLICATE: {d['video_id']} ({_md(d['title'])}) appears {d['copies']} times. "
                     + ("The extra copies will be removed (you passed --remove-duplicates)." if an.remove_duplicates
                        else "Left as is; re-run with --remove-duplicates to plan their removal."))
        for u in an.unmanaged:
            L.append(f"- NOT MANAGED: {u['video_id']} ({_md(u['title'])}) at position {u['position']}: {u['reason']}. "
                     "Left exactly where it is.")
    adds = {a["video_id"] for a in an.to_add}
    moves = {m["video_id"] for m in an.misplaced}
    first_seen: dict = {}
    for n, it in enumerate(an.live):
        first_seen.setdefault(it.video_id, n + 1)
    L += ["", f"## Complete proposed order ({len(target)} videos, oldest title date first)", "",
          "| # | Date | Title | Video | Now | Action |", "|---:|---|---|---|---:|---|"]
    for n, vid in enumerate(target, 1):
        v = by_id[vid]
        act = "add" if vid in adds else "move" if vid in moves else "ok"
        L.append(f"| {n} | {_iso(v.title_date)} | {_md(v.title)} | {vid} | {first_seen.get(vid, '')} | {act} |")
    atomic_write(st.sync_report, "\n".join(L) + "\n")


# =========================================================================== scan (DRY RUN)
@dataclasses.dataclass
class ScanOutcome:
    channel: ChannelInfo
    catalog: Catalog
    plan_id: str
    uploads_listed: int
    analysis: Optional[SyncAnalysis] = None
    playlist_note: str = ""


def run_scan(gw: YouTubeGateway, st: Settings, *, playlist_title: str = DEFAULT_TITLE, privacy: str = "private",
             title_sort: str = "natural", daily_quota: int = DEFAULT_DAILY_QUOTA,
             only_privacy: Optional[set] = None, today: Optional[dt.date] = None, use_playlist: str = "",
             remove_duplicates: bool = False) -> ScanOutcome:
    """Read everything (channel uploads AND the existing archive playlist), decide the order, work out what is
    missing / out of order, write the reports. Makes no change anywhere on YouTube."""
    if privacy not in ("private", "unlisted"):
        raise SetupError("This archive playlist is only ever created as 'private' or 'unlisted' (never 'public'); "
                         f"got '{privacy}'.")
    channel = gw.get_my_channel()
    out(f"Channel: {channel.title} ({channel.id})")
    out("Reading every upload (all pages) -- this includes your PRIVATE and UNLISTED videos, because you "
        "are signed in as the channel owner and this reads your 'uploads' playlist directly, not public search...")
    refs = gw.list_upload_refs(channel.uploads_playlist_id)
    unique_ids = list(dict.fromkeys(r.video_id for r in refs))
    out(f"  {len(refs)} uploads listed; fetching details for {len(unique_ids)} videos...")
    details = gw.get_video_details(unique_ids)
    overrides, override_problems = load_overrides(st.overrides)
    cat = build_catalog(refs, details, overrides, title_sort=title_sort, today=today, only_privacy=only_privacy)
    cat.notes.extend(override_problems)
    plan_id = compute_plan_id(channel.id, playlist_title, [v.video_id for v in cat.plan], remove_duplicates)
    entries = [{"position": v.position, "video_id": v.video_id, "title_date": _iso(v.title_date),
                "date_source": v.date_source, "title": v.title} for v in cat.plan]

    # ---- read the EXISTING archive playlist (read-only) and compare it with the target order ----------
    analysis, playlist_note = None, ""
    state = load_state(st.state)
    out("Reading the existing archive playlist (if any)...")
    try:
        playlists = gw.list_my_playlists()
        found = locate_playlist(gw, state, playlist_title, use_playlist, playlists)
        if found is None:
            analysis = analyze_playlist(entries, [], playlist_id="(not created yet)", privacy=privacy,
                                        known_videos={v.video_id: v for v in cat.videos},
                                        remove_duplicates=remove_duplicates)
            playlist_note = f"No playlist called '{playlist_title}' exists yet; `apply` would create it ({privacy})."
        else:
            live_items = gw.list_playlist_items(found.id)
            analysis = analyze_playlist(entries, live_items, playlist_id=found.id, privacy=found.privacy,
                                        known_videos={v.video_id: v for v in cat.videos},
                                        remove_duplicates=remove_duplicates)
            out(f"  '{playlist_title}' ({found.id}) holds {len(live_items)} items.")
    except SetupError as exc:
        playlist_note = str(exc)
    except ApiCallError as exc:
        if exc.kind != NOT_FOUND:
            raise
        playlist_note = ("The playlist recorded in state.json was not found on YouTube (it may have been deleted, or "
                         "YouTube is slow to show it). Nothing was compared; run again in a minute.")

    write_reports(st, cat, analysis)
    by_status = Counter(v.status for v in cat.review)
    quota = estimate_quota(len(analysis.ops) if analysis else len(cat.plan),
                           playlist_exists=bool(analysis and not analysis.playlist_id.startswith("(")))
    if analysis is not None:
        write_sync_reports(st, cat, analysis, plan_id, playlist_title, channel, quota, "")
    else:
        for stale in (st.sync_report, st.to_add_csv, st.wrong_position_csv, st.operations_csv, st.issues_csv):
            stale.unlink(missing_ok=True)
    write_json(st.plan, {
        "version": 1, "app_version": __version__, "created_at": now_iso(), "plan_id": plan_id,
        "channel": {"id": channel.id, "title": channel.title},
        "playlist": {"title": playlist_title, "privacy": privacy}, "title_sort": title_sort,
        "remove_duplicates": bool(remove_duplicates),
        "only_privacy": sorted(only_privacy) if only_privacy else None,
        "sync": ({"playlist_id": analysis.playlist_id, "live_items": len(analysis.live),
                  "to_add": len(analysis.to_add), "to_move": len(analysis.misplaced),
                  "operations": len(analysis.ops), "duplicates": len(analysis.duplicates),
                  "unmanaged": len(analysis.unmanaged)} if analysis else None),
        "counts": {"uploads_listed": len(refs), "unique_videos": len(cat.videos),
                   "details_retrieved": len(cat.videos) - by_status.get(RETRIEVAL_FAILED, 0),
                   "classified": len(cat.plan), "manual_review": len(cat.review), "by_status": dict(by_status)},
        "entries": entries})

    _print_scan_preview(st, channel, len(refs), cat, plan_id, playlist_title, daily_quota, privacy, only_privacy,
                        analysis, playlist_note, quota)
    return ScanOutcome(channel, cat, plan_id, len(refs), analysis, playlist_note)


def _print_scan_preview(st, channel, listed, cat, plan_id, playlist_title, daily_quota, privacy="private",
                        only_privacy=None, analysis=None, playlist_note="", quota=None) -> None:
    plan, review = cat.plan, cat.review
    shared = {d: n for d, n in Counter(v.title_date for v in plan).items() if n > 1}
    warned = [v for v in plan if v.warning]
    out()
    out("=" * 78)
    out("  DRY RUN - nothing has been changed on your YouTube account")
    out("=" * 78)
    out(f"Channel: {channel.title}  ({channel.id})")
    out(f"Destination playlist: '{playlist_title}'  (privacy: {privacy} -- archive playlists stay private/unlisted; "
        "'public' is not offered by this tool)")
    if only_privacy:
        out(f"Only including videos whose privacy status is: {', '.join(sorted(only_privacy))}")
    out()
    out(_dots("Videos found", len(cat.videos),
              f"(private + unlisted + public, all included; channel's public counter: {channel.public_video_count})"))
    out(_dots("Classified (valid date in title)", len(plan)))
    out(_dots("Left unclassified (manual review)", len(review)))
    for status, n in sorted(Counter(v.status for v in review).items()):
        out(_dots("    " + status, n, REVIEW_EXPLAINED[status]))
    if shared:
        out(_dots("Dates shared by several videos", f"{len(shared)} dates / {sum(shared.values())} videos",
                  "(all kept; same-date videos are ordered by title)"))
    if warned:
        out(_dots("Dates that look like typos", len(warned), "(see the 'warning' column in proposed_order.csv)"))
    for note in cat.notes:
        out(f"  note: {note}")
    out()
    if len(plan) <= 40:
        out(f"All {len(plan)} videos in proposed order (oldest title date first):")
        for v in plan:
            out(_order_line(v))
    else:
        out("First 20 in proposed order (oldest title date first):")
        for v in plan[:20]:
            out(_order_line(v))
        out(f"  ... {len(plan) - 40} more ...")
        out("Last 20 in proposed order (newest title date last):")
        for v in plan[-20:]:
            out(_order_line(v))
    out()
    out()
    if analysis is not None:
        w = count_writes(analysis.ops)
        out(f"Existing playlist compared with the proposed order (playlist {analysis.playlist_id}, "
            f"privacy {analysis.privacy or 'unknown'} -- never changed by this tool):")
        out(_dots("  Already in the playlist", len(cat.plan) - len(analysis.to_add)))
        out(_dots("  NEW videos to add", len(analysis.to_add)))
        out(_dots("  Existing videos in the WRONG position", len(analysis.misplaced), "(these must be moved)"))
        out(_dots("  Existing videos already in order", analysis.in_order, f"({analysis.shifted} only shift index)"))
        out(_dots("  Duplicate entries", len(analysis.duplicates),
                  "" if not analysis.duplicates else ("will be removed" if analysis.remove_duplicates
                                                      else "reported only; add --remove-duplicates to plan removal")))
        out(_dots("  Playlist items not managed", len(analysis.unmanaged), "(left untouched)"))
        out(_dots("  Write operations needed", len(analysis.ops),
                  f"(add {w['insert']}, move {w['move']}, remove duplicate {w['delete']})"))
        for m in analysis.misplaced[:10]:
            out(f"    wrong position: {m['title_date']}  {shorten(m['title'], 40)}  now #{m['current_position']} -> "
                f"#{m['target_position']}")
        if len(analysis.misplaced) > 10:
            out(f"    ... {len(analysis.misplaced) - 10} more in {st.wrong_position_csv}")
        for a in analysis.to_add[:10]:
            out(f"    new: {a['title_date']}  {shorten(a['title'], 40)}  -> #{a['target_position']}")
        if len(analysis.to_add) > 10:
            out(f"    ... {len(analysis.to_add) - 10} more in {st.to_add_csv}")
    elif playlist_note:
        out("Playlist comparison NOT done:")
        out("  " + playlist_note.replace("\n", "\n  "))
    if analysis is not None and playlist_note:
        out("  note: " + playlist_note)
    out()
    out("Files written:")
    files = [("every video + extracted date", st.all_videos), ("proposed playlist order (+ what happens to each)", st.proposed),
             ("needs a human look", st.review), ("the frozen plan", st.plan)]
    if analysis is not None:
        files = [("READ THIS FIRST: the dry-run report", st.sync_report), ("videos to add", st.to_add_csv),
                 ("videos in the wrong position", st.wrong_position_csv), ("every step, in order", st.operations_csv),
                 ("duplicates / unmanaged items", st.issues_csv)] + files
    for label, path in files:
        out(f"  {path}   ({label})")
    n_writes = len(analysis.ops) if analysis is not None else len(plan)
    units, per_day, days = quota or estimate_quota(n_writes)
    out()
    out(f"Quota: {n_writes} write operation(s) cost about {units:,} units (50 each, plus a few reads). The default "
        f"YouTube allowance is {DEFAULT_DAILY_QUOTA:,} units/day, so expect ~{per_day} operations per day, i.e. about "
        f"{days} day(s). `apply` stops by itself when the quota is used up and continues where it left off next time.")
    if len(plan) > MAX_PLAYLIST_ITEMS:
        out(f"WARNING: YouTube playlists hold at most {MAX_PLAYLIST_ITEMS} videos; this plan has {len(plan)}.")
    out()
    out(f"PLAN ID: {plan_id}      (playlist: '{playlist_title}')")
    if analysis is not None and not analysis.ops:
        out("Nothing to do: the playlist already contains every eligible video in the correct order.")
    else:
        out("To approve exactly this plan (nothing is written to YouTube until you do):")
        out(f"  small test first (5 operations):  {cli_hint(st, f'apply --approve {plan_id} --limit 5')}")
        out(f"  everything:                       {cli_hint(st, f'apply --approve {plan_id}')}")


# ============================================================================== state & plan
def load_plan(path: Path) -> dict:
    plan = read_json(path)
    if not plan:
        raise SetupError(f"No plan found at {path}. Run `scan` first.")
    ids = [e["video_id"] for e in plan.get("entries", [])]
    if compute_plan_id(plan["channel"]["id"], plan["playlist"]["title"], ids,
                       bool(plan.get("remove_duplicates"))) != plan.get("plan_id"):
        raise SetupError("plan.json was modified or damaged (its ID no longer matches its contents). Run `scan` again.")
    return plan


def load_state(path: Path) -> dict:
    state = read_json(path, None) or {}
    state.setdefault("version", 1)
    state.setdefault("playlist", {})
    state.setdefault("processed", {})       # video_id -> where/when it was added (the record of processed videos)
    state.setdefault("failed", {})          # video_id -> why it could not be added
    state.setdefault("runs", [])
    return state


def save_state(path: Path, state: dict) -> None:
    write_json(path, state)


def check_approval(plan: dict, approve: str, st: Settings) -> None:
    if (approve or "").strip().lower() != plan["plan_id"]:
        raise SetupError(
            "Nothing was changed. `apply` only runs with the approval code of the plan you reviewed "
            f"(current plan ID: {plan['plan_id']}).\nReview {st.proposed} and {st.review}, then run:\n"
            f"    {cli_hint(st, 'apply --approve ' + plan['plan_id'])}")



# ============================================================== reorder engine (pure, no network)
def longest_increasing_subsequence(seq: list) -> list:
    """Indices (into seq) of a longest strictly increasing subsequence (patience sorting, O(n log n)).
    Deterministic: the same input always gives the same answer."""
    tails: list = []          # tails[k] = index into seq of the smallest tail of an increasing run of length k+1
    tail_vals: list = []      # the values at those indices (kept in step, so bisect works)
    prev = [-1] * len(seq)
    for i, x in enumerate(seq):
        k = bisect.bisect_left(tail_vals, x)
        if k:
            prev[i] = tails[k - 1]
        if k == len(tails):
            tails.append(i)
            tail_vals.append(x)
        else:
            tails[k] = i
            tail_vals[k] = x
    out_idx, i = [], tails[-1] if tails else -1
    while i != -1:
        out_idx.append(i)
        i = prev[i]
    return out_idx[::-1]


@dataclasses.dataclass
class LiveItem:
    """One entry of the real playlist: which video, and the playlist item's own ID."""
    video_id: str
    item_id: str


def _sim_apply(sim: list, op: dict, new_item_id: str = "") -> None:
    """Apply one operation to the local copy of the playlist (list of LiveItem). This is exactly what the
    API is expected to do; the real run compares the API's answers against it after every write."""
    kind = op["op"]
    if kind == "insert":
        item = LiveItem(op["video_id"], new_item_id or f"new:{op['video_id']}")
        sim.insert(len(sim) if op.get("append") else op["to_position"], item)
    elif kind == "move":
        idx = next(i for i, it in enumerate(sim) if it.item_id == op["item_id"])
        sim.insert(op["to_position"], sim.pop(idx))
    elif kind == "delete":
        idx = next(i for i, it in enumerate(sim) if it.item_id == op["item_id"])
        sim.pop(idx)
    else:                                                       # pragma: no cover
        raise ValueError(kind)


def plan_operations(target_ids: list, live: list, *, remove_duplicates: bool = False) -> tuple:
    """Work out the smallest set of playlist changes that puts every target video in target order.

    target_ids : eligible video IDs, already sorted (date, title, id).   live : list[LiveItem], real playlist order.
    Returns (ops, info). ops is an ordered list of dicts:
        {"op": "delete", "video_id", "item_id", "from_position"}                    (only with remove_duplicates)
        {"op": "move",   "video_id", "item_id", "from_position", "to_position"}      (in-place position update)
        {"op": "insert", "video_id", "to_position", "append": bool}                  (new video at its place)
    to_position is the 0-based index the item ends up at, given that all earlier ops were applied.

    Method: videos that are already in the playlist AND already in the right relative order (a longest
    increasing run of their target ranks) stay where they are -- they are the 'anchors'. Every other video is
    placed right behind its predecessor in the target order, in target order. That moves the fewest items
    possible (misplaced = present - longest run) and every prefix of the ops is a safe stopping point.

    Items that are not eligible videos (not in target_ids) are never touched. A second copy of an eligible
    video is never moved; it is only deleted when remove_duplicates is set. The final order is checked on a
    local copy and any inconsistency raises SetupError BEFORE a single API call is made."""
    tindex = {v: i for i, v in enumerate(target_ids)}
    if len(tindex) != len(target_ids):
        raise SetupError("Internal check failed: the target order contains the same video twice. Nothing was changed.")
    first: dict = {}                       # video_id -> LiveItem (first copy in the playlist)
    extras: list = []                      # (live index, LiveItem) of second/third copies of eligible videos
    for idx, it in enumerate(live):
        if it.video_id in tindex:
            if it.video_id in first:
                extras.append((idx, it))
            else:
                first[it.video_id] = it
    live_pos = {it.item_id: i for i, it in enumerate(live)}
    present_order = sorted(first, key=lambda v: live_pos[first[v].item_id])
    keep = longest_increasing_subsequence([tindex[v] for v in present_order])
    anchors = {present_order[i] for i in keep}

    sim = list(live)
    ops: list = []
    if remove_duplicates:
        for idx, it in sorted(extras, key=lambda t: -t[0]):                 # back to front: indices stay valid
            op = {"op": "delete", "video_id": it.video_id, "item_id": it.item_id, "from_position": idx}
            ops.append(op)
            _sim_apply(sim, op)
    key_of = {v: it.item_id for v, it in first.items()}
    for i, vid in enumerate(target_ids):
        if vid in anchors:
            continue
        if vid in first:
            cur = next(k for k, it in enumerate(sim) if it.item_id == key_of[vid])
            moving = sim.pop(cur)
            dest = 0 if i == 0 else next(k for k, it in enumerate(sim) if it.item_id == key_of[target_ids[i - 1]]) + 1
            sim.insert(cur, moving)                                           # put back; the op below re-applies it
            if dest == cur:
                continue                                                      # already exactly where it belongs
            op = {"op": "move", "video_id": vid, "item_id": key_of[vid], "from_position": cur, "to_position": dest}
        else:
            dest = 0 if i == 0 else next(k for k, it in enumerate(sim) if it.item_id == key_of[target_ids[i - 1]]) + 1
            op = {"op": "insert", "video_id": vid, "to_position": dest, "append": dest >= len(sim)}
            key_of[vid] = f"new:{vid}"
        ops.append(op)
        _sim_apply(sim, op)

    # ---- safety net: prove the result locally before anything is sent ---------------------------------
    result = [it.video_id for it in sim if it.video_id in tindex and (key_of.get(it.video_id) == it.item_id)]
    if result != target_ids:
        raise SetupError("Internal safety check failed: the planned changes would not produce the intended order. "
                         "Nothing was changed. Please report this.")
    before = Counter(it.item_id for it in live)
    after = Counter(it.item_id for it in sim if not it.item_id.startswith("new:"))
    deleted = Counter(op["item_id"] for op in ops if op["op"] == "delete")
    if before - deleted != after or after - before:
        raise SetupError("Internal safety check failed: the planned changes would lose or duplicate a playlist "
                         "item. Nothing was changed. Please report this.")
    inserted = [op["video_id"] for op in ops if op["op"] == "insert"]
    if len(inserted) != len(set(inserted)) or set(inserted) & set(first):
        raise SetupError("Internal safety check failed: the plan would add a video that is already there. "
                         "Nothing was changed. Please report this.")
    info = {"anchors": anchors, "present": present_order, "extras": [it for _, it in extras],
            "final": [LiveItem(it.video_id, it.item_id) for it in sim]}
    return ops, info


@dataclasses.dataclass
class SyncAnalysis:
    """Everything the dry-run report says about the playlist as it is right now."""
    playlist_id: str
    privacy: str
    live: list                      # list[LiveItem]
    ops: list
    to_add: list                    # [{video_id, title, title_date, target_position}]
    misplaced: list                 # existing videos out of date order (these are the ones that must move)
    shifted: int                    # existing videos that are fine but change index because of the changes
    duplicates: list                # [{video_id, title, copies, item_ids}]
    unmanaged: list                 # [{video_id, title, position, reason}]
    in_order: int                   # existing videos already in the right relative order
    remove_duplicates: bool = False


def analyze_playlist(plan_entries: list, live_items: list, *, playlist_id: str = "", privacy: str = "",
                     known_videos: Optional[dict] = None, remove_duplicates: bool = False) -> SyncAnalysis:
    """Compare the real playlist with the approved target order. Pure function (no network).
    plan_entries : [{video_id, title, title_date, ...}] in target order.   live_items : [PlaylistItem|LiveItem]."""
    known_videos = known_videos or {}
    live = [LiveItem(i.video_id, i.item_id or f"pos{n}") for n, i in enumerate(live_items)]
    target = [e["video_id"] for e in plan_entries]
    by_id = {e["video_id"]: e for e in plan_entries}
    tindex = {v: i for i, v in enumerate(target)}
    ops, info = plan_operations(target, live, remove_duplicates=remove_duplicates)
    live_index = {}
    for n, it in enumerate(live):
        if it.video_id in tindex:
            live_index.setdefault(it.video_id, n)
    final_index = {it.item_id: n for n, it in enumerate(info["final"])}
    first_item = {}
    for it in live:
        first_item.setdefault(it.video_id, it)
    to_add, misplaced = [], []
    for op in ops:
        e = by_id[op["video_id"]]
        if op["op"] == "insert":
            to_add.append({"video_id": e["video_id"], "title": e["title"], "title_date": e["title_date"],
                           "target_position": tindex[e["video_id"]] + 1})
    for vid in info["present"]:
        if vid in info["anchors"]:
            continue
        e = by_id[vid]
        n = tindex[vid]
        prev_e = by_id[target[n - 1]] if n else None
        next_e = by_id[target[n + 1]] if n + 1 < len(target) else None
        misplaced.append({"video_id": vid, "title": e["title"], "title_date": e["title_date"],
                          "current_position": live_index[vid] + 1, "target_position": n + 1,
                          "belongs_after": f"{prev_e['title_date']}  {prev_e['title']}" if prev_e else "(the very start)",
                          "belongs_before": f"{next_e['title_date']}  {next_e['title']}" if next_e else "(the very end)"})
    shifted = 0
    for vid in info["anchors"]:
        if final_index.get(first_item[vid].item_id) != live_index[vid]:
            shifted += 1
    counts = Counter(it.video_id for it in live)
    dup_rows = []
    for vid, n in counts.items():
        if n > 1 and vid in tindex:
            dup_rows.append({"video_id": vid, "title": by_id[vid]["title"], "copies": n,
                             "item_ids": [it.item_id for it in live if it.video_id == vid]})
    unmanaged = []
    for n, it in enumerate(live):
        if it.video_id in tindex:
            continue
        v = known_videos.get(it.video_id)
        if v is None:
            reason = "not one of this channel's uploads (or deleted)"
        elif v.status == OK:
            reason = "valid date, but excluded from the plan (see --only-privacy)"
        else:
            reason = f"no reliable title date ({v.status}); it is in manual_review.csv"
        unmanaged.append({"video_id": it.video_id, "title": (v.title if v else ""), "position": n + 1, "reason": reason})
    return SyncAnalysis(playlist_id, privacy, live, ops, to_add, misplaced, shifted, dup_rows, unmanaged,
                        len(info["anchors"]), remove_duplicates)


def count_writes(ops: list) -> Counter:
    return Counter(op["op"] for op in ops)


# =============================================================================== playlist checks
def check_playlist_consistency(plan_ids: list, present: list) -> list:
    """Problems that make it unsafe to keep adding (empty list = the playlist is a clean, in-order part of the plan)."""
    problems, index = [], {v: i for i, v in enumerate(plan_ids)}
    counts = Counter(present)
    dups = [v for v, n in counts.items() if n > 1]
    foreign = [v for v in present if v not in index]
    if dups:
        problems.append(f"{len(dups)} video(s) appear more than once in the playlist (e.g. {dups[0]})")
    if foreign:
        problems.append(f"{len(foreign)} item(s) in the playlist are not in the plan (e.g. {foreign[0]})")
    order = [index[v] for v in present if v in index]
    if order != sorted(order):
        problems.append("the videos already in the playlist are not in plan order")
    return problems


def count_misordered(plan_ids: list, present: list) -> int:
    """How many videos already in the playlist are out of date order (= moves still needed)."""
    index = {v: i for i, v in enumerate(plan_ids)}
    seen, ranks = set(), []
    for v in present:
        if v in index and v not in seen:
            seen.add(v)
            ranks.append(index[v])
    return len(ranks) - len(longest_increasing_subsequence(ranks))


def compare_playlist(plan_ids: list, failed_ids: set, actual: list, dates: dict) -> dict:
    index = {v: i for i, v in enumerate(plan_ids)}
    counts = Counter(actual)
    dups = [v for v, n in counts.items() if n > 1]
    unmanaged = [v for v in actual if v not in index]
    problems = ([f"{len(dups)} video(s) appear more than once in the playlist (e.g. {dups[0]}); "
                 "plan their removal with `sync --remove-duplicates`"] if dups else [])
    misordered = count_misordered(plan_ids, actual)
    actual_set = set(actual)
    pending = [v for v in plan_ids if v not in actual_set and v not in failed_ids]
    failed = [v for v in plan_ids if v not in actual_set and v in failed_ids]
    seq = [dates[v] for v in actual if v in dates]
    return {"consistent": not problems, "problems": problems, "expected_count": len(plan_ids),
            "actual_count": len(actual), "pending_count": len(pending), "failed_count": len(failed),
            "pending_examples": pending[:20], "date_order_ok": seq == sorted(seq),
            "misordered_count": misordered, "unmanaged_count": len(unmanaged),
            "complete": not problems and not pending and not failed and not misordered}


def verify_playlist(gw: YouTubeGateway, plan: dict, state: dict, *, retries: int = 1, wait: float = 5.0) -> dict:
    """Read the real playlist back from YouTube and compare it with the plan (read-only)."""
    pid = (state.get("playlist") or {}).get("id")
    if not pid:
        raise SetupError("No playlist has been created yet. Run `apply` first.")
    ids = [e["video_id"] for e in plan["entries"]]
    dates = {e["video_id"]: e["title_date"] for e in plan["entries"]}
    failed = set(state.get("failed") or {})
    believed = len(state.get("processed") or {})
    for attempt in range(retries + 1):
        actual = [i.video_id for i in gw.list_playlist_items_patient(pid)]
        result = compare_playlist(ids, failed, actual, dates)
        if result["consistent"] and (result["complete"] or len(actual) >= believed):
            break
        if attempt < retries:                                  # give YouTube a moment to catch up, then re-read once
            gw.sleep(wait)
    result.update({"checked_at": now_iso(), "playlist_id": pid, "plan_id": plan["plan_id"]})
    return result


def locate_playlist(gw: YouTubeGateway, state: dict, title: str, use_playlist: str = "",
                    playlists: Optional[list] = None) -> Optional[PlaylistInfo]:
    """Find the EXISTING archive playlist (read-only; never creates anything). Returns None if there is none.

    Order: --use-playlist, then the ID recorded in state.json, then the one playlist on the channel with this
    title that this tool created (marker in its description). A same-named playlist this tool did NOT create,
    or several candidates, raise SetupError instead of being guessed. `playlists` = an already-fetched
    list_my_playlists() result, to save a quota unit."""
    def info_for(pid: str) -> PlaylistInfo:
        for p in (playlists or []):                         # details are only known if the caller already listed them
            if p.id == pid:
                return p
        return PlaylistInfo(pid, title)
    if use_playlist:
        state["playlist"] = {"id": use_playlist, "title": title, "adopted": True, "at": now_iso()}
        return info_for(use_playlist)
    known = state.get("playlist") or {}
    if known.get("id") and known.get("title") == title:
        return info_for(known["id"])
    if playlists is None:
        playlists = gw.list_my_playlists()
    same = [p for p in playlists if p.title.strip().casefold() == title.strip().casefold()]
    if not same:
        return None
    ours = [p for p in same if PLAYLIST_MARKER in (p.description or "")]
    if len(same) == 1 and len(ours) == 1:                       # created by this tool in an earlier run
        state["playlist"] = {"id": ours[0].id, "title": title, "recovered": True, "at": now_iso()}
        return ours[0]
    raise SetupError(
        f"A playlist called '{title}' already exists on your channel ({', '.join(p.id for p in same)}) but this tool "
        "cannot tell for sure that it is the archive playlist, so nothing was changed.\n  - If it IS your archive "
        "playlist, re-run with  --use-playlist <ID>  (the ID is the list=... part of its web address).\n  - otherwise "
        "pick another name with --playlist-title \"Some other name\".")


def resolve_playlist(gw: YouTubeGateway, state: dict, plan: dict, use_playlist: str = "") -> str:
    """The playlist to work on: the existing one if there is one; a new one is created ONLY if none exists."""
    title, privacy = plan["playlist"]["title"], plan["playlist"]["privacy"]
    found = locate_playlist(gw, state, title, use_playlist)
    if found is not None:
        if found.id != (state.get("playlist") or {}).get("id"):
            state["playlist"] = {"id": found.id, "title": title, "recovered": True, "at": now_iso()}
        else:
            out(f"Using the existing playlist '{title}' ({found.id}); its settings are not touched.")
        return found.id
    out(f"No playlist called '{title}' exists yet -- creating it ({privacy})...")
    pid = gw.create_playlist(title, PLAYLIST_DESCRIPTION, privacy)
    state["playlist"] = {"id": pid, "title": title, "privacy": privacy, "created_at": now_iso()}
    return pid


# ================================================================================ apply
@dataclasses.dataclass
class ApplyOutcome:
    # complete | limit | quota | max_units | manual_sort | mismatch | unexpected_position | api_trouble
    # | failures | interrupted
    stop_reason: str = "complete"
    inserted: int = 0
    moved: int = 0
    deleted: int = 0
    failed: int = 0
    units_used: int = 0
    playlist_id: str = ""
    verification: Optional[dict] = None
    exit_code: int = EXIT_OK
    message: str = ""
    backup: str = ""


def pacific_day() -> str:
    """The date it is right now on YouTube's quota clock (midnight Pacific Time)."""
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()
    except Exception:
        return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=8)).date().isoformat()


def record_quota(state: dict, units: int) -> int:
    """Add this run's units to today's tally (this tool only; other apps on the same Cloud project also count)."""
    q = state.setdefault("quota", {})
    today = pacific_day()
    if q.get("day") != today:
        q.clear()
        q["day"] = today
        q["units"] = 0
    q["units"] += units
    return q["units"]


def save_backup(st: Settings, pid: str, live: list) -> str:
    """Local snapshot of the playlist before the first write, so the original order can always be restored by hand."""
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = st.backups_dir / f"playlist_{pid}_{stamp}.json"
    st.backups_dir.mkdir(parents=True, exist_ok=True)
    write_json(path, {"playlist_id": pid, "saved_at": now_iso(),
                      "items": [{"position": n + 1, "video_id": it.video_id, "item_id": it.item_id}
                                for n, it in enumerate(live)]})
    return str(path)


def _reread_matches(gw: YouTubeGateway, pid: str, sim: list, attempts: int = 3) -> bool:
    """Read the real playlist back and compare it with the local simulation. A fresh write can take a moment
    to show up in reads, so a difference is only believed after a few short waits."""
    for attempt in range(attempts):
        live = [i.video_id for i in gw.list_playlist_items(pid)]
        if live == [it.video_id for it in sim]:
            return True
        if attempt < attempts - 1:
            gw.sleep(3.0 * (attempt + 1))
    return False


def run_apply(gw: YouTubeGateway, st: Settings, *, approve: str, limit: int = 0, retry_failed: bool = False,
              use_playlist: str = "", max_units: int = 0) -> ApplyOutcome:
    """Bring the EXISTING archive playlist to the approved order: insert new videos at their place, move
    misplaced ones (in place), nothing else. Resumable: the live playlist is re-read first and the remaining work is
    recomputed from it, so a re-run never duplicates or reverts anything.  limit = max write operations this run."""
    plan = load_plan(st.plan)
    check_approval(plan, approve, st)
    entries = plan["entries"]
    ids = [e["video_id"] for e in entries]
    if not ids:
        raise SetupError("The plan contains no videos, so there is nothing to add.")
    if len(ids) > MAX_PLAYLIST_ITEMS:
        raise SetupError(f"The plan has {len(ids)} videos but a YouTube playlist holds at most {MAX_PLAYLIST_ITEMS}.")
    remove_dups = bool(plan.get("remove_duplicates"))
    by_id = {e["video_id"]: e for e in entries}

    channel = gw.get_my_channel()
    if channel.id != plan["channel"]["id"]:
        raise SetupError(f"You are signed in to channel '{channel.title}' ({channel.id}), but the plan was made for "
                         f"'{plan['channel']['title']}' ({plan['channel']['id']}). Nothing was changed.")
    state = load_state(st.state)
    if state.get("channel_id") not in (None, channel.id):
        raise SetupError("state.json belongs to a different channel. Use a different --data-dir for each channel.")
    state["channel_id"] = channel.id
    run = {"started": now_iso()}
    outcome = ApplyOutcome()

    pid = resolve_playlist(gw, state, plan, use_playlist)
    save_state(st.state, state)                                 # remember the playlist before changing anything
    outcome.playlist_id = pid
    out(f"Playlist '{plan['playlist']['title']}': https://www.youtube.com/playlist?list={pid}")

    try:
        present_items = gw.list_playlist_items_patient(pid)
    except ApiCallError as exc:
        if exc.kind == NOT_FOUND:
            raise SetupError(
                f"YouTube still reports no playlist with ID {pid} after waiting and checking several times. "
                f"state.json was NOT changed -- the ID {pid} is still the one recorded there, and no "
                "replacement playlist was created.\n"
                "  - If you can see this playlist yourself on youtube.com or in YouTube Studio, this was most "
                "likely a temporary delay on YouTube's side (a newly created playlist can take a little while "
                "to show up in reads). Just run the exact same `apply` command again in a minute or two; it "
                "will resume filling this same playlist, not create a new one.\n"
                "  - If you deliberately deleted the playlist on YouTube, open state.json and remove just its "
                "\"playlist\" entry (do not delete the whole file), then run `apply` again to create a "
                "replacement.") from None
        raise
    live = [LiveItem(i.video_id, i.item_id or f"pos{n}") for n, i in enumerate(present_items)]
    present_set = {it.video_id for it in live}
    processed, failed = state["processed"], state["failed"]
    for it in present_items:                                    # YouTube is the truth; sync our record to it
        processed.setdefault(it.video_id, {"position": it.position, "item_id": it.item_id, "at": now_iso(),
                                           "source": "found on playlist"})
    for vid in [v for v in processed if v not in present_set]:
        del processed[vid]
    for vid in [v for v in failed if v not in by_id or v in present_set]:
        del failed[vid]
    skip = set() if retry_failed else set(failed)
    if retry_failed:
        failed.clear()
    target_ids = [v for v in ids if v not in skip]
    ops, _info = plan_operations(target_ids, live, remove_duplicates=remove_dups)
    w = count_writes(ops)
    if len(live) + w["insert"] - w["delete"] > MAX_PLAYLIST_ITEMS:
        raise SetupError(f"The playlist would hold more than {MAX_PLAYLIST_ITEMS} items (YouTube's limit). "
                         "Nothing was changed.")
    out(f"In the playlist now: {len(live)}   to add: {w['insert']}   to move: {w['move']}"
        + (f"   duplicates to remove: {w['delete']}" if w["delete"] else "")
        + (f"   skipped (failed earlier; use --retry-failed): {len(skip)}" if skip else ""))
    if ops:
        outcome.backup = save_backup(st, pid, live)
        out(f"Backup of the current playlist order saved to {outcome.backup}")

    sim = list(live)
    queue = list(ops)
    writes, consecutive_failures, stop, checked_kinds = 0, 0, "complete", set()
    try:
        while queue:
            if limit and writes >= limit:
                stop = "limit"
                break
            if max_units and gw.units_used + QUOTA_COST["playlistItems.insert"] > max_units:
                stop = "max_units"
                break
            op = queue.pop(0)
            vid, entry, kind = op["video_id"], by_id[op["video_id"]], op["op"]
            if kind != "insert":
                cur = next((n for n, it in enumerate(sim) if it.item_id == op["item_id"]), None)
                if cur != op["from_position"]:
                    stop, outcome.message = "mismatch", "internal position check failed before a write; nothing sent"
                    break
            expected = len(sim) if op.get("append") else op.get("to_position")
            try:
                if kind == "insert":
                    item = gw.insert_playlist_item(pid, vid, None if op["append"] else op["to_position"])
                elif kind == "move":
                    item = gw.move_playlist_item(pid, op["item_id"], vid, op["to_position"])
                else:
                    gw.delete_playlist_item(op["item_id"])
                    item = None
            except QuotaExceeded:
                stop = "quota"
                break
            except ApiCallError as exc:
                if exc.kind in (RATE, TRANSIENT):
                    LOG.warning("  YouTube keeps returning temporary errors (%s); stopping so nothing is lost.", exc)
                    stop = "api_trouble"
                    break
                if exc.kind == SORT:
                    stop = "manual_sort"
                    outcome.message = ("This playlist is not in MANUAL sort order, so YouTube refuses to set item "
                                       "positions. Nothing was changed by this step. Fix: on youtube.com open the "
                                       "playlist, click the sort dropdown and choose 'Manual', then run the same "
                                       "`apply` command again.")
                    break
                why = exc.message or exc.reason or exc.kind
                failed[vid] = {"reason": f"{exc.kind}: {why}", "at": now_iso()}
                outcome.failed += 1
                consecutive_failures += 1
                out(f"  FAILED  {entry['title_date']}  {shorten(entry['title'], 50)}  ({exc.kind}: {shorten(why, 80)})")
                save_state(st.state, state)
                if consecutive_failures >= 5:
                    stop = "failures"
                    break
                target_ids = [v for v in target_ids if v != vid]          # re-plan around the video that failed
                queue, _ = plan_operations(target_ids, sim, remove_duplicates=remove_dups)
                continue
            consecutive_failures = 0
            _sim_apply(sim, op, (item.item_id if item and item.item_id else ""))
            writes += 1
            if kind == "insert":
                outcome.inserted += 1
                processed[vid] = {"position": item.position, "item_id": item.item_id, "at": now_iso()}
                failed.pop(vid, None)
                out(f"[{writes}] added   {entry['title_date']}  {shorten(entry['title'], 52)}  -> #{expected + 1}")
            elif kind == "move":
                outcome.moved += 1
                out(f"[{writes}] moved   {entry['title_date']}  {shorten(entry['title'], 52)}  "
                    f"#{op['from_position'] + 1} -> #{op['to_position'] + 1}")
            else:
                outcome.deleted += 1
                out(f"[{writes}] removed duplicate copy of {vid}")
            save_state(st.state, state)
            if item is not None and item.position is not None and item.position != expected:
                stop = "unexpected_position"
                outcome.message = (f"YouTube put '{entry['title']}' at position {item.position + 1}, not the "
                                   f"{expected + 1} that was expected. Stopped so that nothing is made worse; no "
                                   "video was removed. Run `sync` to see the playlist as it is now.")
                break
            if kind not in checked_kinds:                          # first write of each kind: prove it on a fresh read
                checked_kinds.add(kind)
                if not _reread_matches(gw, pid, sim):
                    stop = "mismatch"
                    outcome.message = ("After the first " + OP_WORDS[kind] + " the playlist on YouTube does not look "
                                       "like the tool expected. Stopped; no video was removed. Run `sync` to see it "
                                       "as it is now.")
                    break
    except KeyboardInterrupt:
        stop = "interrupted"

    outcome.stop_reason, outcome.units_used = stop, gw.units_used
    today_units = record_quota(state, gw.units_used)
    run.update({"ended": now_iso(), "stop_reason": stop, "inserted": outcome.inserted, "moved": outcome.moved,
                "deleted": outcome.deleted, "failed": outcome.failed, "units_used": gw.units_used,
                "tool_units_today": today_units})
    state["runs"].append(run)
    save_state(st.state, state)
    if stop not in ("quota", "interrupted"):
        try:
            outcome.verification = verify_playlist(gw, plan, state)
            write_json(st.verification, outcome.verification)
        except (QuotaExceeded, ApiCallError, AuthError) as exc:
            LOG.warning("Could not verify the playlist right now (%s). Run `verify` later.", exc)
    atomic_write(st.report, build_report(st))
    ver = outcome.verification
    if stop in ("mismatch", "unexpected_position"):
        outcome.exit_code = EXIT_MISMATCH
    elif stop == "manual_sort":
        outcome.exit_code = EXIT_SETUP
    else:
        outcome.exit_code = (EXIT_MISMATCH if ver and not ver["consistent"]
                             else EXIT_OK if ver and ver["complete"] else EXIT_INCOMPLETE)
    return outcome


# ================================================================================ report
# ============================================================================ uploader
# Upload the videos in a folder, 15 at a time, up to a daily cap, and move each one into an "uploaded"
# sub-folder as soon as YouTube has accepted it. Same safety model as `apply`: a local dry run first
# (`upload-scan`, no network), then `upload --approve <PLAN_ID>`.
class UploadLimitReached(Exception):
    """YouTube refused the upload because the CHANNEL reached its own daily upload limit."""


_FILE_DATE_RE = re.compile(r"(?<![0-9])([0-9]{4})[-._/]([0-9]{2})[-._/]([0-9]{2})(?![0-9])")


def title_from_filename(stem: str, *, fix_dates: bool = True) -> str:
    """The video title for a file: its name without the extension. With fix_dates, a leading-style date such as
    2026-12-13 or 2026.12.13 becomes '2026 12 13' (the space-separated form this tool reads; YouTube strips dashes
    from titles). '<' and '>' are not allowed in YouTube titles and the limit is 100 characters."""
    title = unicodedata.normalize("NFKC", stem or "")
    if fix_dates:
        title = _FILE_DATE_RE.sub(r"\1 \2 \3", title)
    title = title.replace("<", "").replace(">", "")
    title = " ".join(title.split())
    return title[:UPLOAD_TITLE_MAX].rstrip() or "Untitled"


def file_signature(name: str, size: int, mtime_ns: int) -> str:
    return f"{name}|{size}|{mtime_ns}"


@dataclasses.dataclass
class UploadItem:
    name: str
    title: str
    size: int
    mtime_ns: int
    date: Optional[dt.date] = None
    warning: str = ""

    @property
    def signature(self) -> str:
        return file_signature(self.name, self.size, self.mtime_ns)

    def to_json(self) -> dict:
        return {"name": self.name, "title": self.title, "size": self.size, "mtime_ns": self.mtime_ns,
                "date": self.date.isoformat() if self.date else "", "warning": self.warning}


def scan_upload_folder(folder: Path, *, fix_dates: bool = True) -> list:
    """Video files directly inside `folder` (sub-folders, including 'uploaded', are never entered), oldest
    title-date first, then by name. Local only: no network."""
    folder = Path(folder)
    if not folder.is_dir():
        raise SetupError(f"The upload folder does not exist: {folder}")
    items = []
    for path in folder.iterdir():
        if not path.is_file() or path.name.startswith(".") or path.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        try:
            info = path.stat()
        except OSError:
            continue
        if info.st_size <= 0:
            continue
        title = title_from_filename(path.stem, fix_dates=fix_dates)
        res = extract_title_date(title)
        warning = ""
        if res.status != OK:
            warning = f"no usable YYYY MM DD date in the title ({res.detail.rstrip('.')}); it will land in manual review"
        elif res.date:
            warning = date_warning(res.date, dt.date.today())
        items.append(UploadItem(path.name, title, info.st_size, info.st_mtime_ns, res.date, warning))
    items.sort(key=lambda i: (i.date or dt.date.max, natural_key(normalize_title(i.title)), i.name.lower()))
    seen: dict = {}
    for it in items:                                           # same title twice: allowed, but worth a look
        key = normalize_title(it.title)
        if key in seen:
            it.warning = (it.warning + "; " if it.warning else "") + f"same title as {seen[key]}"
        else:
            seen[key] = it.name
    return items


def compute_upload_plan_id(folder: str, privacy: str, kids: str, items: list) -> str:
    """Fingerprint of 'this folder, this privacy, exactly these files'. Approving it approves exactly that."""
    payload = json.dumps([str(folder), privacy, kids, [[i.name, i.size, i.mtime_ns, i.title] for i in items]],
                         ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def load_upload_plan(path: Path) -> dict:
    plan = read_json(path)
    if not plan:
        raise SetupError(f"No upload plan found at {path}. Run `upload-scan` first.")
    items = [UploadItem(f["name"], f["title"], int(f["size"]), int(f["mtime_ns"])) for f in plan.get("files", [])]
    if compute_upload_plan_id(plan.get("folder", ""), plan.get("privacy", ""), plan.get("made_for_kids", "default"),
                              items) != plan.get("plan_id"):
        raise SetupError("upload_plan.json was modified or damaged (its ID no longer matches its contents). "
                         "Run `upload-scan` again.")
    return plan


def load_upload_state(path: Path) -> dict:
    state = read_json(path, None) or {}
    state.setdefault("version", 1)
    state.setdefault("count", {"day": "", "attempts": 0})   # upload attempts today (Pacific day = YouTube's quota clock)
    state.setdefault("uploaded", {})                        # file signature -> {video_id, title, at, moved_to}
    state.setdefault("failed", {})                          # file signature -> why it could not be uploaded
    state.setdefault("inflight", {})                        # file signature -> upload that was started and has no recorded result
    state.setdefault("blocked_until", "")                   # set when YouTube says the channel hit ITS daily limit
    state.setdefault("runs", [])
    return state


def uploads_today(state: dict) -> int:
    c = state.get("count") or {}
    return int(c.get("attempts", 0)) if c.get("day") == pacific_day() else 0


def record_upload_attempt(state: dict) -> int:
    c = state.setdefault("count", {})
    today = pacific_day()
    if c.get("day") != today:
        c.clear()
        c.update(day=today, attempts=0)
    c["attempts"] += 1
    return c["attempts"]


def run_upload_scan(st: Settings, folder: Path, *, privacy: str = "private", made_for_kids: str = "default",
                    fix_dates: bool = True, batch_size: int = UPLOAD_BATCH_SIZE,
                    daily_limit: int = UPLOAD_DAILY_LIMIT) -> dict:
    """DRY RUN of the uploader: lists the files, writes upload_plan.json, prints the approval code. No network."""
    folder = Path(folder).expanduser().resolve()
    items = scan_upload_folder(folder, fix_dates=fix_dates)
    state = load_upload_state(st.upload_state)
    done = state["uploaded"]
    pending = [i for i in items if i.signature not in done]
    plan_id = compute_upload_plan_id(str(folder), privacy, made_for_kids, items)
    plan = {"plan_id": plan_id, "created_at": now_iso(), "folder": str(folder), "privacy": privacy,
            "made_for_kids": made_for_kids, "batch_size": batch_size, "daily_limit": daily_limit,
            "files": [i.to_json() for i in items]}
    write_json(st.upload_plan, plan)
    n = len(pending)
    per_day = max(1, daily_limit)
    out("=" * 78)
    out("  UPLOAD DRY RUN  -  nothing was sent to YouTube")
    out("=" * 78)
    out(_dots("Folder", folder))
    out(_dots("Videos found", len(items), f"({sum(i.size for i in items) / 1e9:.2f} GB)"))
    out(_dots("to upload", n))
    out(_dots("Privacy of the uploads", privacy))
    out(_dots("Batches", f"{batch_size} at a time, then the next {batch_size}"))
    out(_dots("Daily cap", f"{daily_limit} per day", f"-> about {max(1, -(-n // per_day))} day(s) for {n} video(s)"))
    out()
    for number, it in enumerate(pending, 1):
        out(f"  {number:>4}  {it.date.isoformat() if it.date else '----------'}  {shorten(it.title, 60)}"
            + (f"   [warn] {it.warning}" if it.warning else ""))
    if len(pending) != len(items):
        out(f"\n  ({len(items) - len(pending)} file(s) already uploaded earlier are not listed; they only need moving.)")
    out()
    out("BEFORE YOU UPLOAD: the channel needs full feature access (verify the phone number at youtube.com/verify,")
    out("Studio > Settings > Channel > Feature eligibility). Without it YouTube's daily upload limit is far lower")
    out("than 100 and the run will stop early. YouTube does not publish the exact limit of a channel.")
    out()
    out(f"PLAN ID: {plan_id}")
    out(f"To upload:  {cli_hint(st, 'upload --approve ' + plan_id)}")
    return plan


def _unique_destination(directory: Path, name: str) -> Path:
    dest = directory / name
    if not dest.exists():
        return dest
    stem, suffix, n = Path(name).stem, Path(name).suffix, 2
    while (directory / f"{stem} ({n}){suffix}").exists():
        n += 1
    return directory / f"{stem} ({n}){suffix}"


def move_to_uploaded(folder: Path, name: str) -> Optional[Path]:
    """Move folder/name into folder/uploaded/. Never overwrites; returns the new path, None if it could not be moved."""
    import shutil
    try:
        target = Path(folder) / UPLOAD_SUBFOLDER
        target.mkdir(exist_ok=True)
        dest = _unique_destination(target, name)
        shutil.move(str(Path(folder) / name), str(dest))
        return dest
    except OSError as exc:
        LOG.warning("Could not move %s into '%s': %s", name, UPLOAD_SUBFOLDER, exc)
        return None


def append_upload_log(st: Settings, row: list) -> None:
    header = ["uploaded_at", "file", "title", "video_id", "url", "size_bytes", "privacy", "moved_to"]
    new = not st.upload_log.exists()
    st.data_dir.mkdir(parents=True, exist_ok=True)
    with open(st.upload_log, "a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter=st.delimiter)
        if new:
            w.writerow(header)
        w.writerow(row)


def check_upload_approval(plan: dict, approve: str, st: Settings) -> None:
    if (approve or "").strip().lower() != plan["plan_id"]:
        raise SetupError("Nothing was uploaded. `upload` only runs with the approval code of the plan you reviewed "
                         f"(current plan ID: {plan['plan_id']}).\nReview the list from `upload-scan`, then run:\n"
                         f"    {cli_hint(st, 'upload --approve ' + plan['plan_id'])}")


def check_channel_eligibility(gw) -> str:
    """Best-effort, read-only look at whether YouTube lets this channel upload long videos (= phone verified =
    'intermediate' feature access, the level the daily limit depends on). Returns allowed|eligible|disallowed|unknown."""
    try:
        resp = gw._call("channels.list", lambda: gw.service.channels().list(part="status", mine=True))
        status = ((resp.get("items") or [{}])[0].get("status") or {}).get("longUploadsStatus", "")
        return status if status in ("allowed", "eligible", "disallowed") else "unknown"
    except (QuotaExceeded, AuthError, SetupError):
        raise
    except Exception:                                       # never block an upload on this check
        return "unknown"


@dataclasses.dataclass
class UploadOutcome:
    # complete | limit | daily_limit | channel_limit | quota | failures | blocked
    stop_reason: str = "complete"
    uploaded: int = 0
    failed: int = 0
    batches: int = 0
    remaining: int = 0
    today: int = 0
    daily_limit: int = UPLOAD_DAILY_LIMIT
    exit_code: int = EXIT_OK
    message: str = ""
    unmoved: int = 0
    held: int = 0                   # files not sent because a video with the same title is already on the channel
    recovered: int = 0              # uploads that had reached YouTube although the response was lost


def channel_titles(gw) -> list:
    """Every video on the channel (title + when it was uploaded). Read-only; about 1 quota unit per 50 videos."""
    refs = gw.list_upload_refs(gw.get_my_channel().uploads_playlist_id)
    odd = [r.video_id for r in refs if not r.title or r.title.strip().lower() in UPLOAD_PLACEHOLDER_TITLES]
    if odd:
        details = gw.get_video_details(odd)
        for r in refs:
            d = details.get(r.video_id)
            if d is not None and d.title:
                r.title = d.title
    return refs


def _parse_when(text: str) -> Optional[dt.datetime]:
    try:
        when = dt.datetime.fromisoformat((text or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)


def find_landed(refs: list, title: str, since: str, claimed: set) -> Optional["UploadRef"]:
    """A video on the channel with this title that appeared after `since` and that no finished upload has claimed:
    proof that an upload whose answer was lost actually reached YouTube."""
    start, want = _parse_when(since), normalize_title(title)
    if start is None:
        return None
    start -= dt.timedelta(minutes=10)                       # clock differences between this PC and YouTube
    for r in refs:
        if r.video_id in claimed or normalize_title(r.title) != want:
            continue
        added = _parse_when(r.added_at) or _parse_when(r.published_at)
        if added is not None and added >= start:
            return r
    return None


def recover_landed_upload(gw, title: str, since: str, claimed: set) -> Optional[str]:
    """After an upload call failed in a way that does not prove the file was NOT stored (timeout, server error, lost
    answer), look at the channel instead of assuming: re-sending a video that is already there makes a duplicate."""
    for wait in (0.0,) + UPLOAD_LANDED_WAITS:
        if wait:
            gw.sleep(wait)
        try:
            hit = find_landed(channel_titles(gw), title, since, claimed)
        except (ApiCallError, QuotaExceeded):
            return None
        if hit:
            return hit.video_id
    return None


def run_upload(gw, st: Settings, *, approve: str, batch_size: int = UPLOAD_BATCH_SIZE,
               daily_limit: int = UPLOAD_DAILY_LIMIT, batch_pause: float = UPLOAD_BATCH_PAUSE, limit: int = 0,
               retry_failed: bool = False, ignore_block: bool = False,
               allow_existing_titles: bool = False) -> UploadOutcome:
    """Upload the approved files in batches. Resumable: what was uploaded is recorded per file, so re-running never
    uploads a file twice. Stops cleanly at the daily cap, at YouTube's own channel limit, on quota or after repeated
    failures."""
    plan = load_upload_plan(st.upload_plan)
    check_upload_approval(plan, approve, st)
    batch_size = max(1, min(int(batch_size), 50))
    daily_limit = max(1, int(daily_limit))
    folder, privacy, kids = Path(plan["folder"]), plan["privacy"], plan.get("made_for_kids", "default")
    made_for_kids = {"yes": True, "no": False}.get(kids)
    state = load_upload_state(st.upload_state)
    res = UploadOutcome(daily_limit=daily_limit)

    if not folder.is_dir():
        raise SetupError(f"The upload folder no longer exists: {folder}")
    blocked = parse_blocked(state.get("blocked_until", ""))
    if blocked and not ignore_block:
        res.stop_reason, res.exit_code, res.today = "blocked", EXIT_INCOMPLETE, uploads_today(state)
        res.message = (f"YouTube told us this channel reached its own daily upload limit. Try again after "
                       f"{blocked.astimezone().strftime('%Y-%m-%d %H:%M %Z')} (or add --ignore-block to try anyway).")
        return res

    # Look at the channel first. (a) An upload that was started earlier and has no recorded result (Stop pressed, crash,
    # lost answer) may well have reached YouTube: adopt it instead of sending the file again. (b) Remember which titles
    # are already there, so a file is never sent a second time.
    refs: list = []
    claimed = {v.get("video_id") for v in state["uploaded"].values()}
    if plan["files"]:
        try:
            refs = channel_titles(gw)
        except QuotaExceeded:
            res.stop_reason, res.exit_code, res.today = "quota", EXIT_INCOMPLETE, uploads_today(state)
            return res
        except ApiCallError as exc:
            res.stop_reason, res.exit_code, res.today = "failures", EXIT_ERROR, uploads_today(state)
            res.message = ("Nothing was uploaded: could not read your channel to check for videos that are already "
                           f"there ({redact(str(exc))}). Try again in a few minutes.")
            return res
    for sig, rec in list(state["inflight"].items()):
        state["inflight"].pop(sig)
        if sig in state["uploaded"]:
            continue
        hit = find_landed(refs, rec.get("title", ""), rec.get("started", ""), claimed)
        if not hit:
            continue                                         # it never reached YouTube: the file simply stays pending
        claimed.add(hit.video_id)
        dest = move_to_uploaded(folder, rec["name"]) if (folder / rec.get("name", "")).is_file() else None
        state["uploaded"][sig] = {"video_id": hit.video_id, "title": rec.get("title", ""), "at": now_iso(),
                                  "moved_to": str(dest) if dest else "", "recovered": True}
        state["failed"].pop(sig, None)
        res.recovered += 1
        append_upload_log(st, [now_iso(), rec.get("name", ""), rec.get("title", ""), hit.video_id,
                               f"https://youtu.be/{hit.video_id}", rec.get("size", 0), privacy, str(dest) if dest else ""])
        out(f"  found {rec.get('name')} already on YouTube (https://youtu.be/{hit.video_id}): an earlier upload did "
            "arrive although its answer was lost. It will NOT be sent again.")

    # what is still to do, in the approved order
    pending, notes = [], []
    for f in plan["files"]:
        path = folder / f["name"]
        sig = file_signature(f["name"], int(f["size"]), int(f["mtime_ns"]))
        if sig in state["uploaded"]:                         # uploaded earlier; only the move may be missing
            if path.exists():
                dest = move_to_uploaded(folder, f["name"])
                if dest:
                    state["uploaded"][sig]["moved_to"] = str(dest)
                    out(f"  moved {f['name']} (uploaded earlier) into '{UPLOAD_SUBFOLDER}'.")
                else:
                    res.unmoved += 1
            continue
        if not path.is_file():
            continue
        info = path.stat()
        if info.st_size != int(f["size"]) or info.st_mtime_ns != int(f["mtime_ns"]):
            notes.append(f"  skipped {f['name']}: it changed after the dry run (run `upload-scan` again to include it).")
            continue
        if sig in state["failed"] and not retry_failed:
            notes.append(f"  skipped {f['name']}: it failed in an earlier run ({shorten(str(state['failed'][sig]), 60)}); "
                         "use --retry-failed to try it again.")
            continue
        pending.append(UploadItem(f["name"], f["title"], int(f["size"]), int(f["mtime_ns"])))
    if not allow_existing_titles and pending:
        on_channel: dict = {}
        for r in refs:
            if r.video_id not in claimed:
                on_channel.setdefault(normalize_title(r.title), r)
        kept = []
        for item in pending:
            twin = on_channel.get(normalize_title(item.title))
            if twin is None:
                kept.append(item)
                continue
            res.held += 1
            notes.append(f"  NOT sent: {item.name}. A video titled \"{twin.title}\" is already on your channel "
                         f"(https://youtu.be/{twin.video_id}). If it is the same video, move the file away; if it really "
                         "is a different one, run again with --allow-existing-titles (Upload dialog: tick the box).")
        pending = kept
    for n in notes:
        out(n)
    write_json(st.upload_state, state)

    status = check_channel_eligibility(gw)
    if status == "allowed":
        out("[ok] YouTube reports full feature access for this channel (long uploads allowed).")
    elif status in ("eligible", "disallowed"):
        out("WARNING: this channel does NOT have full feature access yet (YouTube reports long uploads as "
            f"'{status}'). Verify the phone number at youtube.com/verify first, otherwise the daily upload limit "
            "is far below your cap and this run will stop early.")
    else:
        out("note: could not check the channel's feature access. If uploads stop early, verify the phone number at "
            "youtube.com/verify (Studio > Settings > Channel > Feature eligibility).")

    out(f"to upload: {len(pending)}   batch size: {batch_size}   daily cap: {daily_limit}   "
        f"already used today: {uploads_today(state)}")
    run = {"started": now_iso(), "uploaded": 0, "failed": 0, "batches": 0, "stop_reason": ""}
    state["runs"].append(run)
    attempted, streak, index, number = 0, 0, 0, 0
    stop = ""
    while index < len(pending) and not stop:
        room = daily_limit - uploads_today(state)
        if room <= 0:
            stop = "daily_limit"
            break
        if limit and attempted >= limit:
            stop = "limit"
            break
        size = min(batch_size, room, (limit - attempted) if limit else batch_size)
        batch = pending[index:index + size]
        index += len(batch)
        run["batches"] += 1
        res.batches += 1
        out()
        out(f"--- Batch {run['batches']}: {len(batch)} video(s)   (today {uploads_today(state)}/{daily_limit} before this batch) ---")
        for item in batch:
            attempted += 1
            record_upload_attempt(state)
            sig = item.signature
            started = now_iso()
            state["inflight"][sig] = {"name": item.name, "title": item.title, "size": item.size, "started": started}
            write_json(st.upload_state, state)            # counted BEFORE the call: a crash can never undercount
            video_id, recovered = "", False
            found_inside: list = []

            def landed_check(_t=item.title, _s=started, _f=found_inside):
                vid = recover_landed_upload(gw, _t, _s, claimed)
                if vid:
                    _f.append(vid)
                return vid
            try:
                out(f"      uploading {item.name}  ({item.size / 1e6:,.0f} MB)")
                last = [-1]

                def progress(frac, _n=item.name):
                    step = int(frac * 10) * 10
                    if step > last[0] and 0 < step < 100:
                        last[0] = step
                        out(f"      {step:>3}%  {shorten(_n, 50)}")
                video_id = gw.upload_video(folder / item.name, title=item.title, privacy=privacy,
                                           made_for_kids=made_for_kids, progress=progress,
                                           landed=landed_check)
                if found_inside:
                    recovered = True
                    res.recovered += 1
                    out(f"  {item.name} had already reached YouTube although the answer was lost; it was not sent twice.")
            except UploadLimitReached:
                state["inflight"].pop(sig, None)          # YouTube refused it: it is not there
                state["blocked_until"] = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=24)).isoformat(timespec="seconds")
                stop = "channel_limit"
                break
            except QuotaExceeded:
                state["inflight"].pop(sig, None)
                stop = "quota"
                break
            except (ApiCallError, OSError) as exc:
                reason = redact(str(exc))
                # A clear refusal (HTTP 400/403...) means nothing was stored. Anything else (timeout, server error, lost
                # answer) might have been stored: check the channel before calling it a failure.
                unclear = isinstance(exc, OSError) or getattr(exc, "kind", "") in (TRANSIENT, RATE, OTHER)
                if unclear:
                    out(f"  unclear failure for {item.name} ({shorten(reason, 60)}); checking YouTube before trusting it...")
                    video_id = recover_landed_upload(gw, item.title, started, claimed) or ""
                if video_id:
                    recovered = True
                    res.recovered += 1
                    out(f"  {item.name} did reach YouTube; it will not be sent again.")
                else:
                    state["inflight"].pop(sig, None)
                    state["failed"][sig] = reason
                    run["failed"] += 1
                    res.failed += 1
                    streak += 1
                    out(f"  FAILED {item.name}: {reason}")
                    write_json(st.upload_state, state)
                    if streak >= UPLOAD_FAILURE_STREAK:
                        stop = "failures"
                        break
                    continue
            streak = 0
            claimed.add(video_id)
            state["inflight"].pop(sig, None)
            state["failed"].pop(sig, None)
            dest = move_to_uploaded(folder, item.name)
            state["uploaded"][sig] = {"video_id": video_id, "title": item.title, "at": now_iso(),
                                      "moved_to": str(dest) if dest else "", **({"recovered": True} if recovered else {})}
            run["uploaded"] += 1
            res.uploaded += 1
            if not dest:
                res.unmoved += 1
            append_upload_log(st, [now_iso(), item.name, item.title, video_id, f"https://youtu.be/{video_id}",
                                   item.size, privacy, str(dest) if dest else ""])
            write_json(st.upload_state, state)
            number += 1
            out(f"[{number}] uploaded  {item.name} -> https://youtu.be/{video_id}"
                + (f"   (could not move it; it is recorded as uploaded and will not be sent again)" if not dest else ""))
        if not stop and index < len(pending):
            room = daily_limit - uploads_today(state)
            if room > 0 and not (limit and attempted >= limit):
                out(f"--- Batch {run['batches']} done. Waiting {batch_pause:.0f}s before the next {min(batch_size, room)} ---")
                gw.sleep(batch_pause)
    if not stop:
        stop = "complete" if index >= len(pending) else "limit"
    run.update(ended=now_iso(), stop_reason=stop)
    state["runs"] = state["runs"][-50:]
    write_json(st.upload_state, state)
    res.stop_reason, res.today = stop, uploads_today(state)
    res.remaining = max(0, len(pending) - res.uploaded - res.failed)
    res.exit_code = {"complete": EXIT_OK, "limit": EXIT_OK, "failures": EXIT_ERROR}.get(stop, EXIT_INCOMPLETE)
    return res


def parse_blocked(text: str) -> Optional[dt.datetime]:
    try:
        when = dt.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    when = when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)
    return when if when > dt.datetime.now(dt.timezone.utc) else None


def _print_upload_summary(res: UploadOutcome, st: Settings) -> None:
    out()
    out("=" * 78)
    out(f"  STOPPED: {res.stop_reason}")
    out("=" * 78)
    out(f"Uploaded: {res.uploaded}   Failed: {res.failed}   Batches: {res.batches}   Still waiting: {res.remaining}   "
        f"Today: {res.today}/{res.daily_limit}")
    if res.recovered:
        out(f"{res.recovered} upload(s) had reached YouTube although the answer was lost; they were recognised on the "
            "channel and recorded, not sent again.")
    if res.held:
        out(f"{res.held} file(s) were NOT sent because a video with the same title is already on your channel "
            "(listed above). Nothing was uploaded twice.")
    if res.unmoved:
        out(f"{res.unmoved} uploaded file(s) could not be moved into '{UPLOAD_SUBFOLDER}' (see the log); they are "
            "recorded and will never be uploaded twice.")
    if res.message:
        out(res.message)
    if res.stop_reason == "daily_limit":
        out(f"Hit your daily cap of {res.daily_limit}. Run the exact same `upload` command again after "
            f"{next_quota_reset()}.")
    elif res.stop_reason == "channel_limit":
        out("Hit the daily upload limit of the CHANNEL itself (YouTube: 'uploadLimitExceeded'). Nothing is lost. "
            "Wait 24 hours, and make sure the phone number is verified (youtube.com/verify): channels with full "
            "feature access get a much higher limit.")
    elif res.stop_reason == "quota":
        out("YouTube's upload quota for this Google Cloud project is used up for today. Try again after "
            f"{next_quota_reset()}.")
    elif res.stop_reason == "failures":
        out(f"Stopped after {UPLOAD_FAILURE_STREAK} failures in a row. Read the messages above, fix the cause, then run "
            "again with --retry-failed.")
    elif res.stop_reason == "limit":
        out("Stopped at your --limit. Run the same command again to continue.")
    elif res.stop_reason == "complete":
        out(f"All approved videos are uploaded. Originals are in the '{UPLOAD_SUBFOLDER}' folder: keep or delete them.")
        out(f"Now run `{cli_hint(st, 'sync')}` to put the new videos into their place in the archive playlist.")


def build_report(st: Settings) -> str:
    plan = read_json(st.plan)
    if not plan:
        raise SetupError("No plan found. Run `scan` first.")
    state, ver = read_json(st.state, {}) or {}, read_json(st.verification, None)
    ids = {e["video_id"] for e in plan["entries"]}
    pl = state.get("playlist") or {}
    counts = plan["counts"]
    recorded = len([v for v in (state.get("processed") or {}) if v in ids])
    failed = {v: i for v, i in (state.get("failed") or {}).items() if v in ids}
    confirmed = ver["actual_count"] if ver and ver.get("playlist_id") == pl.get("id") else None
    added = confirmed if confirmed is not None else recorded
    waiting = max(0, len(ids) - added - len(failed))
    L = ["# Chronological Archive - final report", "",
         f"Generated: {now_iso()}   |   Plan ID: `{plan['plan_id']}`", "",
         f"- Channel: {plan['channel']['title']} (`{plan['channel']['id']}`)",
         f"- Playlist: {plan['playlist']['title']} ({plan['playlist']['privacy']})"
         + (f" - https://www.youtube.com/playlist?list={pl['id']}" if pl.get("id") else " - not created yet"), "",
         "| | Videos |", "|---|---:|",
         f"| Retrieved from the channel | {counts['unique_videos']} |",
         f"| Classified (valid date in title) | {counts['classified']} |",
         f"| Added to the playlist ({'confirmed on YouTube' if confirmed is not None else 'recorded locally'}) | {added} |",
         f"| Still waiting to be added | {waiting} |",
         f"| Failed to add | {len(failed)} |",
         f"| Need manual review | {counts['manual_review']} |"]
    for status, n in sorted((counts.get("by_status") or {}).items()):
        L.append(f"| &nbsp;&nbsp;&nbsp;{status} | {n} |")
    L += ["", "## Verification"]
    if ver:
        mo = ver.get("misordered_count", 0)
        state_word = ("playlist matches the plan exactly" if ver["complete"] else
                      "PROBLEMS FOUND" if not ver["consistent"] else
                      f"{mo} video(s) still need to be moved, and {ver['pending_count']} still need to be added"
                      if mo and ver["pending_count"] else
                      f"{mo} video(s) are still out of order (run sync, then apply)" if mo else
                      "order is correct so far, but the playlist is not complete yet")
        L += [f"Checked {ver['checked_at']}: **{state_word}** ({ver['actual_count']} of {ver['expected_count']} videos "
              f"present; dates in non-decreasing order: {'yes' if ver['date_order_ok'] else 'NO'}).",
              *[f"- {p}" for p in ver["problems"]]]
    else:
        L.append("Not verified yet - run `verify`.")
    if failed:
        L += ["", "## Videos that could not be added", "", "| Video | Reason |", "|---|---|"]
        L += [f"| https://www.youtube.com/watch?v={v} | {str(i.get('reason', '')).replace('|', '/')} |"
              for v, i in failed.items()]
    L += ["", f"Manual-review list: `{st.review}`   |   All videos: `{st.all_videos}`   |   Proposed order: `{st.proposed}`"]
    runs = state.get("runs") or []
    if runs:
        L += ["", "## Runs", "", "| Started | Stopped because | Added | Moved | Failed | Quota units |",
              "|---|---|---:|---:|---:|---:|"]
        L += [f"| {r['started']} | {r.get('stop_reason', '')} | {r.get('inserted', 0)} | {r.get('moved', 0)} | "
              f"{r.get('failed', 0)} | {r.get('units_used', 0)} |" for r in runs[-10:]]
    return "\n".join(L) + "\n"


# =================================================================================== doctor
def run_doctor(st: Settings) -> int:
    out("yt-chrono-archive doctor -- checks only, nothing is changed or contacted on your behalf except a")
    out("plain connectivity check to Google's servers (no sign-in, no API calls).")
    out()
    ok = True

    if getattr(sys, "frozen", False):
        out(f"Python: {sys.version.split()[0]}  (built into this program; no separate Python needed)")
    else:
        out(f"Python: {sys.version.split()[0]}" + ("  (3.9+ required)" if sys.version_info < (3, 9) else ""))
        ok &= sys.version_info >= (3, 9)

    out("Required packages:")
    for pkg in ("google-api-python-client", "google-auth", "google-auth-oauthlib", "google-auth-httplib2"):
        try:
            out(f"  [ok] {pkg} {importlib.metadata.version(pkg)}")
        except importlib.metadata.PackageNotFoundError:
            out(f"  [MISSING] {pkg}  ->  " + ("this build is incomplete; rebuild with build\\build_exe.bat"
                                              if getattr(sys, "frozen", False) else "pip install -r requirements.txt"))
            ok = False

    out("Credentials:")
    if st.client_secret.exists():
        try:
            data = json.loads(st.client_secret.read_text(encoding="utf-8"))
            kind = "installed" if "installed" in data else "web" if "web" in data else "unknown"
            out(f"  [ok] {st.client_secret} found (OAuth client type: {kind})")
            if kind != "installed":
                out("  [warn] expected a 'Desktop app' OAuth client (JSON key 'installed'); re-download if sign-in fails.")
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            out(f"  [ERROR] {st.client_secret} exists but is not readable JSON - download it again.")
            ok = False
    else:
        out(f"  [missing] {st.client_secret}")
        out("  " + setup_help(st.client_secret).replace("\n", "\n  "))
        ok = False
    for label, path in (("read-only sign-in", st.token_read), ("write sign-in", st.token_write)):
        out(f"  {'[ok] saved' if path.exists() else '[ ] not yet saved'} {label}: {path}")

    out("Local files:")
    for label, path in (("plan", st.plan), ("state (progress record)", st.state)):
        out(f"  {'[ok] found' if path.exists() else '[ ] not yet created'} {label}: {path}")

    out("Network reachability (plain TCP, no data sent):")
    try:
        socket.create_connection(("oauth2.googleapis.com", 443), timeout=5).close()
        out("  [ok] oauth2.googleapis.com reachable")
    except OSError as exc:
        out(f"  [warn] could not reach oauth2.googleapis.com ({exc}); check your internet connection / firewall.")

    out()
    out("Everything here runs on this computer and only talks to Google's YouTube API - there is nothing to "
        "host or pay for." if ok else "Fix the items marked [MISSING] / [missing] / [ERROR] above, then run `doctor` again.")
    return EXIT_OK if ok else EXIT_SETUP


# =================================================================================== CLI
def _privacy_set(text: str) -> set:
    values = {v.strip().lower() for v in text.split(",") if v.strip()}
    bad = values - ALL_PRIVACY_STATUSES
    if bad:
        raise argparse.ArgumentTypeError(f"unknown privacy status: {', '.join(sorted(bad))} "
                                         f"(choose from {', '.join(sorted(ALL_PRIVACY_STATUSES))})")
    return values


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--data-dir", default="data", help="folder for reports/plan/state (default: ./data)")
    p.add_argument("--secrets-dir", default="secrets", help="folder for OAuth credentials (default: ./secrets)")
    p.add_argument("--delimiter", choices=sorted(DELIMITERS), default="comma", help="CSV delimiter (default: comma)")
    p.add_argument("--verbose", action="store_true", help="show detailed debug logging")


def _add_scan_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--playlist-title", default=DEFAULT_TITLE, help=f"name of the archive playlist (default: '{DEFAULT_TITLE}')")
    p.add_argument("--playlist-privacy", choices=["private", "unlisted"], default="private",
                   help="privacy of the NEW archive playlist itself (default: private; 'public' is not offered, "
                        "this tool is built for private archives)")
    p.add_argument("--only-privacy", type=_privacy_set, default=None, metavar="private,unlisted,public",
                   help="only include source videos with these privacy statuses (default: all of them)")
    p.add_argument("--title-sort", choices=["natural", "lexicographic"], default="natural",
                   help="tie-break for same-date titles (default: natural, so '...part 2' < '...part 10')")
    p.add_argument("--daily-quota", type=int, default=DEFAULT_DAILY_QUOTA, help=argparse.SUPPRESS)
    p.add_argument("--remove-duplicates", action="store_true",
                   help="also plan the removal of EXTRA copies of a video that is in the playlist more than once "
                        "(the only delete this tool can do; default: duplicates are only reported)")
    p.add_argument("--use-playlist", default="", metavar="PLAYLIST_ID",
                   help="use this existing playlist as the archive instead of finding it by name")
    p.add_argument("--no-browser", action="store_true", help="print the sign-in link instead of opening a browser")


def _add_apply_args(p: argparse.ArgumentParser, *, with_no_browser: bool = True) -> None:
    p.add_argument("--limit", type=int, default=0, metavar="N",
                   help="do at most N write operations (adds + moves) this run; a good first test is 5 (0 = no limit)")
    p.add_argument("--max-units", type=int, default=0, metavar="UNITS",
                   help="stop before this run would use more than UNITS of API quota (0 = no cap)")
    p.add_argument("--retry-failed", action="store_true", help="retry videos that failed in a previous run")
    p.add_argument("--use-playlist", default="", metavar="PLAYLIST_ID",
                   help="work on this existing playlist (e.g. after renaming) instead of finding it by name")
    p.add_argument("--write-delay", type=float, default=0.5, metavar="SECONDS",
                   help="pause between additions, polite to the API (default: 0.5)")
    if with_no_browser:
        p.add_argument("--no-browser", action="store_true", help="print the sign-in link instead of opening a browser")


def _add_upload_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--privacy", choices=sorted(ALL_PRIVACY_STATUSES), default="private",
                   help="privacy of the uploaded videos (default: private)")
    p.add_argument("--made-for-kids", choices=["default", "yes", "no"], default="default",
                   help="'default' leaves it unset so your channel's default applies; yes/no declares it for every upload")
    p.add_argument("--batch-size", type=int, default=UPLOAD_BATCH_SIZE, metavar="N", help=argparse.SUPPRESS)
    p.add_argument("--daily-limit", type=int, default=UPLOAD_DAILY_LIMIT, metavar="N", help=argparse.SUPPRESS)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="yt_chrono_archive.py", description=__doc__.strip().splitlines()[0])
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    d = sub.add_parser("doctor", help="check setup; changes nothing")
    _add_common(d)

    a = sub.add_parser("auth", help="sign in to Google and save the token")
    _add_common(a)
    a.add_argument("--write", action="store_true", help="request the WRITE permission (default: read-only)")
    a.add_argument("--no-browser", action="store_true", help="print the sign-in link instead of opening a browser")

    s = sub.add_parser("scan", help="DRY RUN: read channel, extract dates, write reports + plan.json")
    _add_common(s)
    _add_scan_args(s)

    ap = sub.add_parser("apply", help="add new videos and move misplaced ones in the existing playlist (needs approval code)")
    _add_common(ap)
    ap.add_argument("--approve", required=True, metavar="PLAN_ID", help="the plan ID printed by `scan`")
    _add_apply_args(ap)

    sy = sub.add_parser("sync", help="DRY RUN: compare the existing playlist with every eligible video; "
                                     "report what to add / move; print the approval code")
    _add_common(sy)
    _add_scan_args(sy)
    sy.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)      # removed; refused with an explanation

    us = sub.add_parser("upload-scan", help="DRY RUN: list the videos in a folder that would be uploaded; "
                                            "no network; prints the approval code")
    _add_common(us)
    us.add_argument("--folder", required=True, help="folder that holds the video files (sub-folders are not entered)")
    _add_upload_options(us)
    us.add_argument("--no-title-fix", action="store_true",
                    help="keep file names exactly as titles (default: 2026-12-13 becomes '2026 12 13')")

    up = sub.add_parser("upload", help="upload the videos from the last upload-scan, 15 at a time, then move them "
                                      "into an 'uploaded' sub-folder (needs approval code)")
    _add_common(up)
    up.add_argument("--approve", required=True, metavar="PLAN_ID", help="the plan ID printed by `upload-scan`")
    up.add_argument("--batch-size", type=int, default=UPLOAD_BATCH_SIZE, metavar="N",
                    help=f"videos per batch (default: {UPLOAD_BATCH_SIZE}, YouTube Studio's own batch size)")
    up.add_argument("--daily-limit", type=int, default=UPLOAD_DAILY_LIMIT, metavar="N",
                    help=f"stop after N upload attempts per day (default: {UPLOAD_DAILY_LIMIT}, the API's own daily cap)")
    up.add_argument("--batch-pause", type=float, default=UPLOAD_BATCH_PAUSE, metavar="SECONDS",
                    help=f"pause between two batches (default: {UPLOAD_BATCH_PAUSE:.0f})")
    up.add_argument("--limit", type=int, default=0, metavar="N", help="upload at most N videos this run (0 = no limit)")
    up.add_argument("--retry-failed", action="store_true", help="retry files that failed in a previous run")
    up.add_argument("--ignore-block", action="store_true",
                    help="try even though YouTube said the channel reached its daily limit less than 24 hours ago")
    up.add_argument("--allow-existing-titles", action="store_true",
                    help="also send a file whose title is already on the channel (normally such a file is held back "
                         "so nothing is uploaded twice)")
    up.add_argument("--no-browser", action="store_true", help="print the sign-in link instead of opening a browser")

    v = sub.add_parser("verify", help="read-only: compare the live playlist with plan.json")
    _add_common(v)
    v.add_argument("--no-browser", action="store_true", help="print the sign-in link instead of opening a browser")

    r = sub.add_parser("report", help="rebuild final_report.md from local files (no network)")
    _add_common(r)
    return p


def _settings(args) -> Settings:
    return Settings(data_dir=args.data_dir, secrets_dir=args.secrets_dir, delimiter=DELIMITERS[args.delimiter])


def main(argv: Optional[list] = None) -> int:
    args = build_parser().parse_args(argv)
    st = _settings(args)
    setup_logging(st.data_dir, getattr(args, "verbose", False))
    try:
        if args.command == "doctor":
            return run_doctor(st)

        if args.command == "auth":
            gw = connect(st, write=args.write, no_browser=args.no_browser)
            ch = gw.get_my_channel()
            out(f"Signed in to: {ch.title} ({ch.id})  [{'write' if args.write else 'read-only'} permission]")
            return EXIT_OK

        if args.command == "scan":
            gw = connect(st, write=False, no_browser=args.no_browser)
            run_scan(gw, st, playlist_title=args.playlist_title, privacy=args.playlist_privacy,
                     title_sort=args.title_sort, daily_quota=args.daily_quota, only_privacy=args.only_privacy,
                     use_playlist=args.use_playlist, remove_duplicates=args.remove_duplicates)
            out(f"\nAPI quota used this run: {gw.units_used} units (read-only step).")
            return EXIT_OK

        if args.command == "apply":
            gw = connect(st, write=True, no_browser=args.no_browser)
            res = run_apply(gw, st, approve=args.approve, limit=args.limit, retry_failed=args.retry_failed,
                            use_playlist=args.use_playlist, max_units=args.max_units)
            _print_apply_summary(res)
            return res.exit_code

        if args.command == "sync":
            if args.auto:
                out("`sync --auto` was removed: changing your playlist now always needs an explicit approval.\n"
                    f"Run `{cli_hint(st, 'sync')}`, read data/sync_report.md, then run the `apply --approve <CODE>` "
                    "command it prints.")
                return EXIT_SETUP
            gw = connect(st, write=False, no_browser=args.no_browser)
            run_scan(gw, st, playlist_title=args.playlist_title, privacy=args.playlist_privacy,
                     title_sort=args.title_sort, daily_quota=args.daily_quota, only_privacy=args.only_privacy,
                     use_playlist=args.use_playlist, remove_duplicates=args.remove_duplicates)
            out(f"\nAPI quota used this run: {gw.units_used} units (read-only step). Nothing was changed on YouTube.")
            return EXIT_OK

        if args.command == "upload-scan":
            run_upload_scan(st, Path(args.folder), privacy=args.privacy, made_for_kids=args.made_for_kids,
                            fix_dates=not args.no_title_fix, batch_size=args.batch_size, daily_limit=args.daily_limit)
            return EXIT_OK

        if args.command == "upload":
            check_upload_approval(load_upload_plan(st.upload_plan), args.approve, st)   # before any sign-in
            gw = connect(st, write=True, no_browser=args.no_browser)
            res = run_upload(gw, st, approve=args.approve, batch_size=args.batch_size, daily_limit=args.daily_limit,
                             batch_pause=args.batch_pause, limit=args.limit, retry_failed=args.retry_failed,
                             ignore_block=args.ignore_block, allow_existing_titles=args.allow_existing_titles)
            _print_upload_summary(res, st)
            return res.exit_code

        if args.command == "verify":
            gw = connect(st, write=False, no_browser=args.no_browser)
            plan, state = load_plan(st.plan), load_state(st.state)
            result = verify_playlist(gw, plan, state, retries=2)
            write_json(st.verification, result)
            out(json.dumps(result, indent=2))
            return EXIT_OK if result["complete"] else (EXIT_MISMATCH if not result["consistent"] else EXIT_INCOMPLETE)

        if args.command == "report":
            atomic_write(st.report, build_report(st))
            out(f"Wrote {st.report}")
            return EXIT_OK

        return EXIT_ERROR
    except SetupError as exc:
        out(f"\nSETUP NEEDED:\n{redact(str(exc))}")
        return EXIT_SETUP
    except AuthError as exc:
        out(f"\nSIGN-IN PROBLEM: {redact(str(exc))}\nRun `auth`"
            + (" --write" if getattr(args, "command", "") in ("apply", "sync", "upload") else "") + " to sign in again.")
        return EXIT_SETUP
    except QuotaExceeded:
        out(f"\nYouTube's daily API quota is used up for today. Nothing was lost: progress is saved. Try again "
            f"after {next_quota_reset()}.")
        return EXIT_INCOMPLETE
    except ApiCallError as exc:
        out(f"\nYouTube API error, stopping safely (progress is saved): {redact(str(exc))}")
        return EXIT_ERROR
    except KeyboardInterrupt:
        out("\nStopped by you (Ctrl+C). Progress is saved; run the same command again to continue.")
        return EXIT_INCOMPLETE
    except Exception as exc:                        # noqa: BLE001 -- last resort: never show a raw traceback
        LOG.exception("Unexpected error (full details below and in the log file)")
        log_path = st.data_dir / "logs" / "yt_chrono_archive.log"
        out(f"\nSOMETHING WENT WRONG that this program did not expect: {redact(type(exc).__name__ + ': ' + str(exc))}")
        out(f"Nothing further was changed. Full details (with a traceback) were written to:\n  {log_path}")
        out("If you report this, please include that file's last ~30 lines (it never contains your "
            "credentials -- those are always redacted) and the exact command you ran.")
        return EXIT_ERROR


def _print_apply_summary(res: ApplyOutcome) -> None:
    out()
    out("=" * 78)
    out(f"  STOPPED: {res.stop_reason}")
    out("=" * 78)
    out(f"Added: {res.inserted}   Moved: {res.moved}   Duplicates removed: {res.deleted}   Failed: {res.failed}   "
        f"API quota used this run: {res.units_used} units")
    out(f"Playlist: https://www.youtube.com/playlist?list={res.playlist_id}")
    if res.backup:
        out(f"Order before this run (backup): {res.backup}")
    if res.message:
        out(res.message)
    if res.verification:
        v = res.verification
        out(f"Verification: {v['actual_count']}/{v['expected_count']} planned videos present"
            + (f"; {v.get('misordered_count', 0)} still out of order" if v.get("misordered_count") else "")
            + ("" if v["consistent"] else "  **PROBLEMS: " + "; ".join(v["problems"]) + "**"))
    if res.stop_reason == "quota":
        out(f"Hit the daily API quota. Nothing is lost -- run the exact same `apply` command again after "
            f"{next_quota_reset()} and it will pick up exactly where it stopped.")
    elif res.stop_reason == "limit":
        out("Stopped at your --limit. Run the same command without --limit (or with a bigger one) to continue.")
    elif res.stop_reason == "failures":
        out("Stopped after 5 failures in a row so nothing is missed silently. Check final_report.md, fix the "
            "cause, then re-run with --retry-failed.")


if __name__ == "__main__":
    sys.exit(main())
