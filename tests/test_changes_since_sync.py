"""Offline tests: 'Changes since last sync' (snapshots of all_videos.csv, the report section) with the fake API."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import yt_chrono_archive as app
from test_integration import FakeYouTube, fresh_settings


def sync(yt, st):
    return app.run_scan(app.YouTubeGateway(yt, allow_writes=False, sleep=lambda s: None), st)


def test_first_sync_has_no_changes_section_and_no_snapshot(tmp_path):
    st, yt = fresh_settings(tmp_path), FakeYouTube()
    sync(yt, st)
    assert "Changes since last sync" not in st.sync_report.read_text(encoding="utf-8")
    assert not st.snapshots_dir.exists()


def test_second_sync_reports_a_deleted_video_first_and_an_edited_title(tmp_path, capsys):
    st, yt = fresh_settings(tmp_path), FakeYouTube()
    sync(yt, st)
    first_csv = st.all_videos.read_text(encoding="utf-8")
    old_title = yt.titles["v3"][0]
    del yt.titles["v2"]                                                # removed on YouTube, outside this tool
    yt.titles["v3"] = (old_title + " (edited)", yt.titles["v3"][1])    # title edited in Studio
    yt.titles["v1"] = (yt.titles["v1"][0], "public")                    # privacy changed
    capsys.readouterr()
    sync(yt, st)
    text = st.sync_report.read_text(encoding="utf-8")
    assert "## Changes since last sync" in text
    section = text.split("## Changes since last sync")[1].split("\n| | Videos |")[0]
    assert "WARNING: 1 video(s)" in section and "**GONE:** `v2`" in section
    assert section.index("GONE") < section.index("Changed titles")      # the vanished video comes first
    assert f"{old_title} -> {old_title} (edited)" in section and "### Changed titles (1)" in section
    assert "`v1`" in section and "private -> public" in section
    assert text.index("## Changes since last sync") < text.index("| | Videos |")
    assert "NO LONGER THERE" in capsys.readouterr().out
    snaps = sorted(st.snapshots_dir.glob("allvideos*.csv"))
    assert len(snaps) == 1 and snaps[0].read_text(encoding="utf-8") == first_csv      # exact copy of the previous file


def test_a_third_sync_with_nothing_new_says_so_and_a_new_video_is_listed(tmp_path):
    st, yt = fresh_settings(tmp_path), FakeYouTube()
    sync(yt, st)
    sync(yt, st)
    assert "No video was added, removed or changed" in st.sync_report.read_text(encoding="utf-8")
    yt.titles["v9"] = ("2025 01 02 brand new", "private")
    sync(yt, st)
    text = st.sync_report.read_text(encoding="utf-8")
    assert "### New videos (1)" in text and "`v9`" in text and "GONE" not in text
    assert len(list(st.snapshots_dir.glob("allvideos*.csv"))) == 2


def test_only_the_newest_ten_snapshots_are_kept_and_other_files_are_never_pruned(tmp_path):
    st = fresh_settings(tmp_path)
    st.data_dir.mkdir(parents=True, exist_ok=True)
    st.snapshots_dir.mkdir()
    keep_me = st.snapshots_dir / "notes.txt"
    keep_me.write_text("mine", encoding="utf-8")
    other = st.snapshots_dir / "important.csv"
    other.write_text("mine", encoding="utf-8")
    for n in range(14):
        st.all_videos.write_text(f"video_id,title,title_date,privacy\nv{n},t{n},2024-01-01,private\n", encoding="utf-8")
        assert app.take_snapshot(st)[0]["video_id"] == f"v{n}"
    snaps = sorted(p.name for p in st.snapshots_dir.glob("allvideos*.csv"))
    assert len(snaps) == app.SNAPSHOT_KEEP == 10
    assert keep_me.exists() and other.exists()
    newest = (st.snapshots_dir / snaps[-1]).read_text(encoding="utf-8")
    assert "v13" in newest and not any("v0," in (st.snapshots_dir / n).read_text(encoding="utf-8") for n in snaps)


def test_changes_since_last_sync_is_pure_and_ignores_unreadable_videos():
    prev = [{"video_id": "a", "title": "2024 01 01 A", "title_date": "2024-01-01", "privacy": "private"},
            {"video_id": "b", "title": "B", "title_date": "2024-01-02", "privacy": "private"},
            {"video_id": "gone", "title": "G", "title_date": "2024-01-03", "privacy": "public"}]
    cat = app.build_catalog(
        [app.UploadRef(i, t) for i, t in (("a", "2024 01 01 A"), ("b", "2024 05 05 B moved"), ("new", "2025 01 01 N"))],
        {i: {"id": i, "snippet": {"title": t, "publishedAt": "2099-01-01T00:00:00Z"},
             "status": {"privacyStatus": "private", "uploadStatus": "processed"}, "contentDetails": {}}
         for i, t in (("a", "2024 01 01 A"), ("b", "2024 05 05 B moved"), ("new", "2025 01 01 N"))},
        today=app.dt.date(2026, 12, 20))
    ch = app.changes_since_last_sync(prev, cat.videos)
    assert [d["video_id"] for d in ch["vanished"]] == ["gone"] and [d["video_id"] for d in ch["new"]] == ["new"]
    assert [d["video_id"] for d in ch["titles"]] == ["b"] and ch["dates"][0]["new"] == "2024-05-05"
    assert ch["total"] == 4 and ch["privacy"] == []
    assert app.changes_since_last_sync(prev, cat.videos) == ch                  # deterministic


# ---- playlist size information ------------------------------------------------------------------------
def test_playlist_slots_warns_from_4500_and_never_stops_anything():
    assert app.playlist_slots(100, 20) == (120, "")
    assert app.playlist_slots(4000, 499) == (4499, "")
    used, w = app.playlist_slots(4000, 500)
    assert used == 4500 and "4,500 of 5,000" in w and "500 left" in w
    used, w = app.playlist_slots(5000, 0)
    assert used == 5000 and "0 left" in w
    used, w = app.playlist_slots(4990, 30)
    assert used == 5020 and "20 of the videos to add will be refused" in w


def test_scan_output_and_report_show_the_slot_count(tmp_path, capsys):
    st, yt = fresh_settings(tmp_path), FakeYouTube()
    sync(yt, st)
    text = capsys.readouterr().out
    assert "Playlist slots used" in text and "of 5,000" in text and "WARNING: The playlist is getting full" not in text
    report = st.sync_report.read_text(encoding="utf-8")
    assert "| Playlist slots used after adding (limit 5,000) |" in report and "WARNING" not in report.split("| | Videos |")[0]


def test_near_the_limit_the_report_starts_with_a_warning(tmp_path, monkeypatch, capsys):
    st, yt = fresh_settings(tmp_path), FakeYouTube()
    monkeypatch.setattr(app, "PLAYLIST_SLOT_WARN", 3)           # the fake channel has 5 videos: 5 slots >= 3
    sync(yt, st)
    assert "WARNING: The playlist is getting full" in capsys.readouterr().out
    head = st.sync_report.read_text(encoding="utf-8").split("| | Videos |")[0]
    assert "> **WARNING: The playlist is getting full" in head
