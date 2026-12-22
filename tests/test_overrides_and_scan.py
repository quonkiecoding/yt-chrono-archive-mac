"""Offline tests: overrides.csv `force` and `ignored` columns, the 'title date is later than the upload date' warning,
and upload-scan skipping files that may still be being written. No network."""
import datetime as dt
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import yt_chrono_archive as app
from test_integration import TMP, FakeYouTube, fresh_settings


def details_for(rows: dict) -> dict:
    """rows: video_id -> (title, publishedAt)"""
    return {vid: {"id": vid, "snippet": {"title": t, "publishedAt": pub},
                  "status": {"privacyStatus": "private", "uploadStatus": "processed"}, "contentDetails": {}}
            for vid, (t, pub) in rows.items()}


def catalog(rows: dict, **kw):
    refs = [app.UploadRef(vid, t) for vid, (t, _p) in rows.items()]
    return app.build_catalog(refs, details_for(rows), today=dt.date(2026, 12, 20), **kw)


LATE = "2099-01-01T00:00:00Z"


# ---- 1. force ----------------------------------------------------------------------------------------
def test_forced_override_beats_a_valid_title_date():
    rows = {"a": ("2024 01 01 first", LATE), "b": ("2024 06 01 second", LATE)}
    cat = catalog(rows, overrides={"a": dt.date(2025, 1, 1)}, forced={"a"})
    assert [v.video_id for v in cat.plan] == ["b", "a"]                      # a moved behind b
    a = cat.plan[1]
    assert a.title_date == dt.date(2025, 1, 1) and a.date_source == "override (forced)"
    assert [v.video_id for v in cat.forced] == ["a"]
    assert any("FORCED a" in n and "2024-01-01" in n for n in cat.notes)


def test_without_force_a_valid_title_date_still_wins():
    rows = {"a": ("2024 01 01 first", LATE)}
    cat = catalog(rows, overrides={"a": dt.date(2025, 1, 1)})
    assert cat.plan[0].title_date == dt.date(2024, 1, 1) and cat.plan[0].date_source == "title"
    assert not cat.forced and any("already has a valid date" in n for n in cat.notes)


def test_force_without_a_date_changes_nothing_and_says_so():
    cat = catalog({"a": ("2024 01 01", LATE)}, forced={"a"})
    assert cat.plan[0].title_date == dt.date(2024, 1, 1)
    assert any("force=yes but no valid override date" in n for n in cat.notes)


def test_load_override_flags_reads_yes_values_in_any_delimiter(tmp_path):
    f = tmp_path / "overrides.csv"
    f.write_text("video_id;override_date;force;ignored\na;2025-01-01;YES;\nb;;;y\nc;2025-02-02;no;no\nd;;;\n",
                 encoding="utf-8-sig")
    forced, ignored = app.load_override_flags(f)
    assert forced == {"a"} and ignored == {"b"}
    dates, problems = app.load_overrides(f)                                  # the old reader is unchanged
    assert dates == {"a": dt.date(2025, 1, 1), "c": dt.date(2025, 2, 2)} and not problems
    assert app.load_override_flags(tmp_path / "missing.csv") == (set(), set())


# ---- 2. ignore ---------------------------------------------------------------------------------------
def test_ignored_videos_are_in_neither_plan_nor_review_and_are_counted_apart():
    rows = {"a": ("2024 01 01", LATE), "x": ("no date at all", LATE), "y": ("2024 03 03 ignore me", LATE)}
    cat = catalog(rows, ignored={"x", "y", "ghost"})
    assert [v.video_id for v in cat.plan] == ["a"]
    assert cat.review == []
    assert sorted(v.video_id for v in cat.ignored) == ["x", "y"]
    assert all(v.status == app.IGNORED for v in cat.ignored)
    assert any("ghost" in n for n in cat.notes)                             # unknown id is reported, not fatal


def test_update_overrides_keeps_other_columns_and_set_ignored_roundtrips(tmp_path):
    f = tmp_path / "overrides.csv"
    f.write_text("video_id,override_date,force,note\na,2025-01-01,yes,keep me\n", encoding="utf-8-sig")
    app.set_ignored(f, ["b"])
    forced, ignored = app.load_override_flags(f)
    assert forced == {"a"} and ignored == {"b"}
    assert "keep me" in f.read_text(encoding="utf-8-sig")
    app.update_overrides(f, {"a": {"override_date": "2025-05-05"}})         # what the Review page's Save does
    assert app.load_overrides(f)[0]["a"] == dt.date(2025, 5, 5) and app.load_override_flags(f)[0] == {"a"}
    app.set_ignored(f, ["b"], ignored=False)                                # un-ignore: the now-empty row goes away
    assert app.load_override_flags(f)[1] == set()
    assert "b," not in f.read_text(encoding="utf-8-sig")
    new = tmp_path / "new.csv"                                              # works when the file does not exist yet
    app.set_ignored(new, ["z"])
    assert app.load_override_flags(new)[1] == {"z"}


class PublishedYouTube(FakeYouTube):
    """FakeYouTube whose videos carry the upload dates in `published` (default: far in the future)."""
    published: dict = {}

    def _videos_list(self, part, id):
        res = super()._videos_list(part, id)
        for it in res["items"]:
            it["snippet"]["publishedAt"] = self.published.get(it["id"], LATE)
        return res


def test_scan_end_to_end_report_notes_force_ignore_and_warning(tmp_path=TMP / "_t_flags"):
    st = fresh_settings(tmp_path)
    st.data_dir.mkdir(parents=True, exist_ok=True)
    # v1,v2 = "2024 02 24", v3 = "2024 02 25 Documentary", v4 = no date, v5 = invalid date
    st.overrides.write_text("video_id,override_date,force,ignored\n"
                            "v3,2023-05-05,yes,\n"                         # forced: v3 moves before v1/v2
                            "v4,,,yes\n"                                   # ignored: no date, would be in review
                            "v5,,,yes\n", encoding="utf-8")
    yt = PublishedYouTube()
    yt.published = {"v1": "2020-01-01T00:00:00Z"}                           # uploaded long before its title date
    gw = app.YouTubeGateway(yt, allow_writes=False, sleep=lambda s: None)
    outcome = app.run_scan(gw, st)
    cat = outcome.catalog
    assert [v.video_id for v in cat.plan] == ["v3", "v1", "v2"]            # force applied; warning did not reorder
    assert cat.review == [] and len(cat.ignored) == 2
    report = st.sync_report.read_text(encoding="utf-8")
    assert "FORCED OVERRIDE: v3" in report and "2023-05-05" in report
    assert "WARNING: v1" in report and "later than the upload date (2020-01-01)" in report
    assert "IGNORED: 2 video(s)" in report and "Videos ignored" in report
    assert "v4" not in st.review.read_text(encoding="utf-8-sig")


# ---- 3. later-than-upload warning --------------------------------------------------------------------
def test_title_date_later_than_upload_date_warns_but_never_reorders():
    early = "2024-01-10T08:00:00Z"
    rows = {"a": ("2024 03 01 recorded later", early), "b": ("2024 02 01 normal", early),
            "c": ("2024 01 10 same day", early)}
    cat = catalog(rows)
    assert [v.video_id for v in cat.plan] == ["c", "b", "a"]                # pure title-date order, untouched
    by = {v.video_id: v for v in cat.plan}
    assert "later than the upload date (2024-01-10)" in by["a"].warning
    assert "later than the upload date" in by["b"].warning
    assert by["c"].warning == ""                                            # same day is fine


def test_no_warning_when_the_upload_date_is_missing_or_unreadable():
    cat = catalog({"a": ("2024 03 01", ""), "b": ("2024 03 02", "garbage")})
    assert [v.warning for v in cat.plan] == ["", ""]


def test_later_than_upload_warning_joins_the_typo_warning():
    cat = catalog({"a": ("3000 01 01 typo", "2024-01-01T00:00:00Z")})
    w = cat.plan[0].warning
    assert "more than a year in the future" in w and "later than the upload date" in w


# ---- 4. upload-scan: files that may still be written -------------------------------------------------
def _file(folder: Path, name: str, age_s: float, data: bytes = b"x") -> Path:
    p = folder / name
    p.write_bytes(data)
    t = time.time() - age_s
    os.utime(p, (t, t))
    return p


def test_upload_scan_skips_recent_and_partial_files_and_lists_them(tmp_path):
    folder = tmp_path / "v"
    folder.mkdir()
    _file(folder, "2026-01-01 done.mp4", 3600)
    _file(folder, "2026-01-02 just now.mp4", 5)
    _file(folder, "2026-01-03 download.mp4.part", 3600)
    _file(folder, "2026-01-04 browser.mp4.crdownload", 3600)
    _file(folder, "2026-01-05 temp.mp4.tmp", 3600)
    _file(folder, "notes.txt", 3600)
    skipped: list = []
    items = app.scan_upload_folder(folder, skipped=skipped)
    assert [i.name for i in items] == ["2026-01-01 done.mp4"]
    names = {n for n, _why in skipped}
    assert names == {"2026-01-02 just now.mp4", "2026-01-03 download.mp4.part",
                     "2026-01-04 browser.mp4.crdownload", "2026-01-05 temp.mp4.tmp"}
    assert "notes.txt" not in names


def test_upload_scan_age_boundary_is_60_seconds(tmp_path):
    folder = tmp_path / "v"
    folder.mkdir()
    p = _file(folder, "2026-01-01 a.mp4", 0)
    now = p.stat().st_mtime + 59
    assert app.scan_upload_folder(folder, now=now) == []
    assert [i.name for i in app.scan_upload_folder(folder, now=now + 2)] == ["2026-01-01 a.mp4"]


def test_run_upload_scan_prints_and_records_still_being_written(tmp_path, capsys):
    st = fresh_settings(tmp_path / "s")
    folder = tmp_path / "v"
    folder.mkdir()
    _file(folder, "2026-01-01 done.mp4", 3600)
    _file(folder, "2026-01-02 busy.mp4", 1)
    _file(folder, "2026-01-03 dl.mp4.part", 3600)
    plan = app.run_upload_scan(st, folder)
    text = capsys.readouterr().out
    assert "Still being written (2)" in text and "busy.mp4" in text and "dl.mp4.part" in text
    assert [f["name"] for f in plan["files"]] == ["2026-01-01 done.mp4"]
    assert {e["name"] for e in plan["still_being_written"]} == {"2026-01-02 busy.mp4", "2026-01-03 dl.mp4.part"}
    assert app.load_upload_plan(st.upload_plan)["plan_id"] == plan["plan_id"]    # plan still verifies


# ---- 5. version ---------------------------------------------------------------------------------------
def test_engine_version_is_1_4():
    assert app.__version__ == "1.4"


# ---- --title-sort upload ------------------------------------------------------------------------------
def _same_day(mode, rows):
    refs = [app.UploadRef(vid, t) for vid, (t, _p) in rows.items()]
    return app.build_catalog(refs, details_for(rows), title_sort=mode, today=dt.date(2026, 12, 20))


SAME_DAY = {                                    # all share the title date 2024 05 05
    "a": ("2024 05 05 part 10", "2024-05-06T09:00:00Z"),
    "b": ("2024 05 05 part 2", "2024-05-07T09:00:00Z"),
    "c": ("2024 05 05 part 1", "2024-05-06T08:00:00Z"),
    "d": ("2024 05 05 zzz", ""),                # no upload time: last in upload mode
    "e": ("2024 05 05 aaa", "2024-05-06T08:00:00Z"),   # same upload time as c: video ID decides
}


def test_same_day_order_in_all_three_modes():
    order = lambda mode: [v.video_id for v in _same_day(mode, SAME_DAY).plan]
    assert order("natural") == ["e", "c", "b", "a", "d"]          # aaa, part 1, part 2, part 10, zzz
    assert order("lexicographic") == ["e", "c", "a", "b", "d"]                     # part 1 < part 10 < part 2
    assert order("upload") == ["c", "e", "a", "b", "d"]                            # 08:00 (c<e by id), 09:00, next day, none
    assert order("upload") == order("upload")                                      # deterministic


def test_upload_mode_ignores_the_title_and_never_beats_the_title_date():
    rows = {"x": ("2024 05 06 later date", "2020-01-01T00:00:00Z"), "y": ("2024 05 05 zzz", "2030-01-01T00:00:00Z")}
    assert [v.video_id for v in _same_day("upload", rows).plan] == ["y", "x"]      # title date stays primary
    tie = {"p": ("2024 05 05 zzz", "2024-01-01T00:00:00Z"), "q": ("2024 05 05 aaa", "2024-01-02T00:00:00Z")}
    assert [v.video_id for v in _same_day("upload", tie).plan] == ["p", "q"]       # upload time, not title


def test_plan_id_changes_when_the_sort_mode_changes_the_order():
    ids = lambda mode: [v.video_id for v in _same_day(mode, SAME_DAY).plan]
    pid = lambda mode: app.compute_plan_id("chan", "Chronological Archive", ids(mode))
    assert ids("natural") != ids("upload") and pid("natural") != pid("upload")
    assert pid("natural") == pid("natural")
    same = {"a": ("2024 05 05 a", "2024-05-05T00:00:00Z"), "b": ("2024 05 05 b", "2024-05-06T00:00:00Z")}
    assert ids("natural") and [v.video_id for v in _same_day("natural", same).plan] == \
        [v.video_id for v in _same_day("upload", same).plan]                       # same order -> same plan ID


def test_cli_accepts_title_sort_upload():
    args = app.build_parser().parse_args(["sync", "--title-sort", "upload"])
    assert args.title_sort == "upload"


# ---- Playlist page filter logic (Qt-free) -------------------------------------------------------------
ROWS = [
    {"position": "1", "title_date": "2024-01-01", "title": "Alpha trip", "video_id": "v1", "action": "ok", "warning": ""},
    {"position": "2", "title_date": "2024-01-02", "title": "Beta trip", "video_id": "v2", "action": "add",
     "warning": "title date is later than the upload date (2023-01-01) - check the title"},
    {"position": "3", "title_date": "2024-01-03", "title": "Gamma", "video_id": "v3", "action": "move", "warning": "  "},
    {"position": "4", "title_date": "2024-01-04", "title": "Delta trip", "video_id": "v4", "action": "ok", "warning": "x"},
]


def _ids(text="", action=""):
    return [r["video_id"] for r in ROWS if app.row_matches(r, text, action)]


def test_warning_filter_shows_only_rows_with_a_nonempty_warning():
    assert _ids(action="warn") == ["v2", "v4"]                  # blank/whitespace warning does not count
    assert _ids() == ["v1", "v2", "v3", "v4"]


def test_existing_chip_filters_are_unchanged():
    assert _ids(action="ok") == ["v1", "v4"] and _ids(action="add") == ["v2"] and _ids(action="move") == ["v3"]


def test_warning_chip_combines_with_the_search_box():
    assert _ids("trip", "warn") == ["v2", "v4"]
    assert _ids("beta", "warn") == ["v2"]
    assert _ids("alpha", "warn") == []                          # matches the text but has no warning
    assert _ids("trip beta") == ["v2"] and _ids("2024-01-04", "warn") == ["v4"]


# ---- date range used by "Set date for selected" and by suggestions -----------------------------------
def test_override_date_range_matches_the_suggestion_rules():
    today = dt.date(2026, 12, 20)
    ok = lambda d: app.override_date_in_range(d, today)
    assert ok(app.YOUTUBE_FIRST_UPLOAD) and ok(dt.date(2024, 2, 24)) and ok(today + dt.timedelta(days=366))
    assert not ok(app.YOUTUBE_FIRST_UPLOAD - dt.timedelta(days=1))
    assert not ok(today + dt.timedelta(days=367))
