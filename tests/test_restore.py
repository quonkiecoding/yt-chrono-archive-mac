"""Offline tests for `restore`: put the playlist back in the order of a local backup. Moves only; a video that has left
the playlist is reported and never re-added; wrong IDs are refused. Uses the fake YouTube API."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import yt_chrono_archive as app
from test_integration import FakeYouTube, fresh_settings


def gw_for(yt, write):
    return app.YouTubeGateway(yt, allow_writes=write, sleep=lambda s: None)


def setup(tmp_path):
    """An applied archive playlist [v1, v2, v3] plus a backup of exactly that order."""
    st, yt = fresh_settings(tmp_path), FakeYouTube()
    read, write = gw_for(yt, False), gw_for(yt, True)
    scan = app.run_scan(read, st)
    res = app.run_apply(write, st, approve=scan.plan_id)
    pid = res.playlist_id
    assert yt.playlist[pid] == ["v1", "v2", "v3"]
    live = [app.LiveItem(i.video_id, i.item_id) for i in read.list_playlist_items(pid)]
    backup = Path(app.save_backup(st, pid, live))
    return st, yt, read, write, pid, backup, scan


def kinds(yt):
    return [w[0] for w in yt.writes]


def test_restore_returns_to_the_backup_order_using_only_moves(tmp_path):
    st, yt, read, write, pid, backup, _ = setup(tmp_path)
    before = len(yt.writes)
    yt.playlist[pid] = ["v3", "v1", "v2"]                       # the order got changed by hand in YouTube Studio
    plan = app.run_restore_scan(read, st, "latest")
    assert plan["kind"] == "restore" and plan["moves"] >= 1 and plan["vanished"] == [] and len(plan["plan_id"]) == 12
    assert st.restore_plan.exists() and st.restore_report.exists() and yt.playlist[pid] == ["v3", "v1", "v2"]
    assert len(yt.writes) == before                             # the dry run wrote nothing

    write = gw_for(yt, True)                                    # a fresh gateway: its call counters start at zero
    res = app.run_restore(write, st, approve=plan["plan_id"])
    assert res.stop_reason == "complete" and res.exit_code == app.EXIT_OK and res.verification["complete"]
    assert yt.playlist[pid] == ["v1", "v2", "v3"]
    new = kinds(yt)[before:]
    assert new and set(new) == {"update"}                       # zero inserts, zero deletes
    assert write.calls["playlistItems.insert"] == 0 and write.calls["playlistItems.delete"] == 0
    assert res.backup and Path(res.backup).exists() and Path(res.backup) != backup      # fresh backup before writing
    assert json.loads(backup.read_text(encoding="utf-8"))["items"][0]["video_id"] == "v1"   # source untouched
    assert "Result of the last run" in st.restore_report.read_text(encoding="utf-8")


def test_a_vanished_video_is_reported_and_never_re_added(tmp_path):
    st, yt, read, write, pid, backup, _ = setup(tmp_path)
    before = len(yt.writes)
    yt.playlist[pid] = ["v3", "vNEW", "v1"]                     # v2 is gone, vNEW was added after the backup
    plan = app.run_restore_scan(read, st, backup.name)
    assert plan["vanished"] == ["v2"] and plan["extras"] == ["vNEW"]
    assert plan["target"] == ["v1", "v3", "vNEW"]               # backup order first, extras at the end
    assert "https://youtu.be/v2" in st.restore_report.read_text(encoding="utf-8")
    yt.playlist[pid].remove("v3")                               # another video leaves between dry run and apply
    write = gw_for(yt, True)
    res = app.run_restore(write, st, approve=plan["plan_id"])
    assert res.stop_reason == "complete"
    assert yt.playlist[pid] == ["v1", "vNEW"]                   # nothing re-added
    assert set(kinds(yt)[before:]) <= {"update"} and write.calls["playlistItems.insert"] == 0


def test_a_playlist_with_duplicates_is_refused(tmp_path):
    st, yt, read, write, pid, backup, _ = setup(tmp_path)
    yt.playlist[pid] = ["v1", "v2", "v1", "v3"]
    with pytest.raises(app.SetupError, match="more than once"):
        app.run_restore_scan(read, st, "latest")
    assert not st.restore_plan.exists()


def test_wrong_or_foreign_ids_are_refused_and_nothing_is_written(tmp_path):
    st, yt, read, write, pid, backup, scan = setup(tmp_path)
    yt.playlist[pid] = ["v3", "v2", "v1"]
    before = len(yt.writes)
    plan = app.run_restore_scan(read, st, "latest")
    for bad in ("000000000000", "", scan.plan_id):              # scan.plan_id is the ID of an APPLY plan
        with pytest.raises(app.SetupError):
            app.run_restore(write, st, approve=bad)
    with pytest.raises(app.SetupError):                        # and a restore ID can never run an apply
        app.run_apply(write, st, approve=plan["plan_id"])
    assert len(yt.writes) == before and yt.playlist[pid] == ["v3", "v2", "v1"]
    assert plan["plan_id"] != scan.plan_id


def test_a_tampered_plan_or_changed_backup_is_refused(tmp_path):
    st, yt, read, write, pid, backup, _ = setup(tmp_path)
    yt.playlist[pid] = ["v2", "v3", "v1"]
    plan = app.run_restore_scan(read, st, "latest")
    doc = json.loads(st.restore_plan.read_text(encoding="utf-8"))
    doc["target"] = ["v3", "v2", "v1"]
    st.restore_plan.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(app.SetupError, match="modified or damaged"):
        app.run_restore(write, st, approve=plan["plan_id"])
    st.restore_plan.write_text(json.dumps(plan), encoding="utf-8")                      # plan restored ...
    data = json.loads(backup.read_text(encoding="utf-8"))
    data["items"].reverse()
    backup.write_text(json.dumps(data), encoding="utf-8")                                # ... but the backup changed
    with pytest.raises(app.SetupError, match="missing or changed"):
        app.run_restore(write, st, approve=plan["plan_id"])
    assert yt.playlist[pid] == ["v2", "v3", "v1"]


def test_limit_stops_cleanly_and_the_same_id_resumes(tmp_path):
    st, yt, read, write, pid, backup, _ = setup(tmp_path)
    yt.playlist[pid] = ["v3", "v2", "v1"]
    plan = app.run_restore_scan(read, st, "latest")
    assert plan["moves"] >= 2
    r1 = app.run_restore(write, st, approve=plan["plan_id"], limit=1)
    assert r1.stop_reason == "limit" and r1.moved == 1 and r1.exit_code == app.EXIT_INCOMPLETE
    r2 = app.run_restore(gw_for(yt, True), st, approve=plan["plan_id"])
    assert r2.stop_reason == "complete" and yt.playlist[pid] == ["v1", "v2", "v3"]
    r3 = app.run_restore(gw_for(yt, True), st, approve=plan["plan_id"])                  # nothing left to do
    assert r3.moved == 0 and r3.stop_reason == "complete" and r3.backup == ""


def test_quota_stop_is_resumable(tmp_path):
    st, yt, read, write, pid, backup, _ = setup(tmp_path)
    yt.playlist[pid] = ["v3", "v2", "v1"]
    plan = app.run_restore_scan(read, st, "latest")
    from test_integration import FakeHttpError
    yt.update_script["v1"] = [FakeHttpError(403, "quotaExceeded")]
    yt.update_script["v3"] = [FakeHttpError(403, "quotaExceeded")]
    yt.update_script["v2"] = [FakeHttpError(403, "quotaExceeded")]
    r1 = app.run_restore(write, st, approve=plan["plan_id"])
    assert r1.stop_reason == "quota" and r1.exit_code == app.EXIT_INCOMPLETE and r1.moved == 0
    yt.update_script.clear()                                    # "the next day": the quota is back
    r2 = app.run_restore(gw_for(yt, True), st, approve=plan["plan_id"])
    assert r2.stop_reason == "complete" and yt.playlist[pid] == ["v1", "v2", "v3"]


def test_manual_sort_required_stops_without_changes(tmp_path):
    st, yt, read, write, pid, backup, _ = setup(tmp_path)
    yt.playlist[pid] = ["v3", "v2", "v1"]
    plan = app.run_restore_scan(read, st, "latest")
    yt.manual_sort = False
    res = app.run_restore(write, st, approve=plan["plan_id"])
    assert res.stop_reason == "manual_sort" and res.exit_code == app.EXIT_SETUP
    assert yt.playlist[pid] == ["v3", "v2", "v1"]


def test_a_position_that_is_not_the_expected_one_stops_the_run(tmp_path):
    st, yt, read, write, pid, backup, _ = setup(tmp_path)
    yt.playlist[pid] = ["v3", "v2", "v1"]
    plan = app.run_restore_scan(read, st, "latest")
    yt.reject_next_update_position = 1
    res = app.run_restore(write, st, approve=plan["plan_id"])
    assert res.stop_reason in ("unexpected_position", "mismatch") and res.exit_code == app.EXIT_MISMATCH


def test_already_in_order_means_nothing_to_do(tmp_path, capsys):
    st, yt, read, write, pid, backup, _ = setup(tmp_path)
    plan = app.run_restore_scan(read, st, "latest")
    assert plan["moves"] == 0 and "Nothing to do" in capsys.readouterr().out


def test_find_backup_latest_name_and_outside_paths(tmp_path):
    st = fresh_settings(tmp_path)
    with pytest.raises(app.SetupError, match="no backup"):
        app.find_backup(st, "latest")
    st.backups_dir.mkdir(parents=True)
    a = st.backups_dir / "playlist_P_20260101T000000Z.json"
    b = st.backups_dir / "playlist_P_20260102T000000Z.json"
    c = st.backups_dir / "playlist_P_20260102T000000Z-2.json"
    for f in (a, b, c):
        f.write_text(json.dumps({"playlist_id": "P", "items": []}), encoding="utf-8")
    assert app.find_backup(st, "latest") == c and app.find_backup(st, a.name) == a and app.find_backup(st, str(b)) == b
    outside = tmp_path / "x.json"
    outside.write_text("{}", encoding="utf-8")
    with pytest.raises(app.SetupError):
        app.find_backup(st, str(outside))
    with pytest.raises(app.SetupError):
        app.read_backup(outside)


def test_save_backup_never_overwrites_an_earlier_one(tmp_path):
    st = fresh_settings(tmp_path)
    first = [app.save_backup(st, "P", [app.LiveItem("a", "i1")]) for _ in range(3)]
    assert len(set(first)) == 3 and all(Path(p).exists() for p in first)


def test_restore_target_order_rules():
    live = [app.LiveItem(v, f"i-{v}") for v in ("c", "x", "a", "y")]
    target, vanished, extras = app.restore_target(["a", "b", "c"], live)
    assert target == ["a", "c", "x", "y"] and vanished == ["b"] and extras == ["x", "y"]


def test_restore_plan_id_depends_on_the_marker_backup_and_order():
    base = app.compute_restore_plan_id("C", "P", "b.json", "h", ["a", "b"])
    assert base == app.compute_restore_plan_id("C", "P", "b.json", "h", ["a", "b"])
    assert base != app.compute_restore_plan_id("C", "P", "b.json", "h", ["b", "a"])
    assert base != app.compute_restore_plan_id("C", "P", "other.json", "h", ["a", "b"])
    assert base != app.compute_restore_plan_id("C", "P", "b.json", "h2", ["a", "b"])
    assert base != app.compute_plan_id("C", "P", ["a", "b"])                 # never equal to an apply plan's ID


def test_cli_restore_parses_and_dry_run_is_the_default():
    a = app.build_parser().parse_args(["restore"])
    assert a.backup == "latest" and a.approve is None
    a = app.build_parser().parse_args(["restore", "--backup", "f.json", "--approve", "abc", "--limit", "5"])
    assert a.backup == "f.json" and a.approve == "abc" and a.limit == 5
