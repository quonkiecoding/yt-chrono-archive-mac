"""End-to-end tests of the playlist sync/reorder feature against a fake YouTube API (no network, no
credentials, nothing real is touched). The fake mimics what the real API documents: playlistItems.update
moves an item in place; setting a position needs Manual sort (else 400 manualSortRequired); every write is
logged in `yt.writes` so tests can prove that dry runs write NOTHING."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import yt_chrono_archive as app
from test_integration import FakeYouTube, FakeHttpError, fresh_settings, TMP

ROOT = TMP / "sync"
PID = "PLarchive"


def env(name, titles, playlist=None, privacy="private", description=None):
    """A fake channel with `titles` {id: title}, and optionally an existing archive playlist holding `playlist`."""
    st = fresh_settings(ROOT / name)
    yt = FakeYouTube()
    yt.titles = {vid: (t if isinstance(t, tuple) else (t, "private")) for vid, t in titles.items()}
    if playlist is not None:
        yt.playlists_meta[PID] = {"title": "Chronological Archive", "privacy": privacy,
                                  "description": description or app.PLAYLIST_DESCRIPTION}
        yt.playlist[PID] = list(playlist)
    return st, yt


def gw(yt, write=False):
    return app.YouTubeGateway(yt, allow_writes=write, sleep=lambda s: None)


def scan(st, yt, **kw):
    n = len(yt.writes)
    res = app.run_scan(gw(yt), st, **kw)
    assert len(yt.writes) == n, "a scan/sync dry run must never write"
    return res


def apply(st, yt, code, **kw):
    return app.run_apply(gw(yt, True), st, approve=code, **kw)


def full_order(yt):
    """The expected chronological order of every dated video."""
    rows = []
    for vid, (title, _p) in yt.titles.items():
        r = app.extract_title_date(title)
        if r.status == app.OK:
            rows.append((r.date, app.natural_key(app.normalize_title(title)), vid))
    return [v for _, _, v in sorted(rows)]


TITLES = {
    "a": "2022 03 01", "b": "2023 05 10", "c": "2023 05 10 part 2", "d": "2024 01 01",
    "e": "2024 06 30", "f": "2025 02 02", "nodate": "holiday clip", "bad": "2024 13 45",
}


def test_old_dated_video_uploaded_later_is_inserted_in_the_right_place():
    # The archive is complete up to 2025; now a video dated 2023 appears. It must land in the middle.
    st, yt = env("old_date", {**TITLES, "late2023": "2023 08 08"}, ["a", "b", "c", "d", "e", "f"])
    res = scan(st, yt)
    an = res.analysis
    assert [x["video_id"] for x in an.to_add] == ["late2023"] and an.to_add[0]["target_position"] == 4
    assert an.misplaced == [] and len(an.ops) == 1
    out = apply(st, yt, res.plan_id)
    assert out.stop_reason == "complete" and out.inserted == 1 and out.moved == 0
    assert yt.playlist[PID] == full_order(yt) == ["a", "b", "c", "late2023", "d", "e", "f"]
    assert yt.update_calls == 0 and [w[0] for w in yt.writes] == ["insert"]


def test_wrong_position_videos_are_moved_in_place_and_nothing_is_lost():
    st, yt = env("wrong", TITLES, ["a", "d", "c", "b", "f", "e"])
    res = scan(st, yt)
    assert len(res.analysis.misplaced) >= 1 and not res.analysis.to_add
    before = sorted(yt.playlist[PID])
    out = apply(st, yt, res.plan_id)
    assert yt.playlist[PID] == ["a", "b", "c", "d", "e", "f"]
    assert sorted(yt.playlist[PID]) == before                       # same videos, no loss, no duplicate
    assert out.moved == len(res.analysis.misplaced) and out.inserted == 0
    assert not any(w[0] in ("insert", "delete", "playlist") for w in yt.writes)
    assert out.verification["complete"] and out.exit_code == app.EXIT_OK


def test_existing_playlist_is_reused_never_recreated_and_privacy_is_preserved():
    st, yt = env("reuse", TITLES, ["a", "b"], privacy="unlisted")
    res = scan(st, yt, privacy="private")                            # even a mismatching --playlist-privacy
    apply(st, yt, res.plan_id)
    assert list(yt.playlists_meta) == [PID]                          # no second playlist
    assert yt.playlists_meta[PID]["privacy"] == "unlisted"           # untouched
    assert yt.playlists_meta[PID]["description"] == app.PLAYLIST_DESCRIPTION
    assert not [w for w in yt.writes if w[0] == "playlist"]
    assert app.load_state(st.state)["playlist"]["id"] == PID


def test_scan_creates_no_playlist_and_reports_it_would_create_one():
    st, yt = env("noplaylist", TITLES)
    res = scan(st, yt)
    assert yt.playlists_meta == {} and res.analysis.playlist_id.startswith("(")
    assert "will" in res.playlist_note or "would" in res.playlist_note
    out = apply(st, yt, res.plan_id)
    assert list(yt.playlists_meta) == ["PL1"] and yt.playlist["PL1"] == full_order(yt)
    assert all(w[0] in ("playlist", "insert") for w in yt.writes)    # filling an empty playlist = appends only


def test_dates_missing_or_invalid_go_to_manual_review_never_into_the_playlist():
    st, yt = env("review", TITLES, ["a"])
    res = scan(st, yt)
    review = {v.video_id: v.status for v in res.catalog.review}
    assert review == {"nodate": app.NO_DATE, "bad": app.INVALID_DATE}
    apply(st, yt, res.plan_id)
    assert "nodate" not in yt.playlist[PID] and "bad" not in yt.playlist[PID]
    report = st.sync_report.read_text(encoding="utf-8")
    assert "holiday clip" in report and "2024 13 45" in report


def test_same_date_videos_get_a_deterministic_order_whatever_the_current_order():
    titles = {"x2": "2024 05 05 b", "x1": "2024 05 05 a", "x3": "2024 05 05 a", "y": "2024 05 04"}
    expected = ["y", "x1", "x3", "x2"]                                # date, then title, then video id
    for start in (["x2", "x3", "x1", "y"], ["y", "x1", "x2", "x3"], []):
        st, yt = env("ties_" + "".join(start), titles, start)
        res = scan(st, yt)
        apply(st, yt, res.plan_id)
        assert yt.playlist[PID] == expected
        assert scan(st, yt).analysis.ops == []                        # and it is stable on the next scan


def test_dry_run_report_lists_everything_requested():
    st, yt = env("report", {**TITLES, "new1": "2021 01 01", "new2": "2023 07 07"}, ["a", "c", "b", "d", "e"])
    res = scan(st, yt)
    md = st.sync_report.read_text(encoding="utf-8")
    assert len(res.analysis.to_add) == 3                              # new1, new2 and the missing 'f'
    for needle in ("New videos to add (3)", "wrong position", "in the order they will be done",
                   "missing or uncertain date", "Complete proposed order", f"`{res.plan_id}`", "Nothing has been changed"):
        assert needle in md, needle
    adds = st.to_add_csv.read_text(encoding="utf-8-sig")
    assert "new1" in adds and "new2" in adds
    assert "belongs_after" in st.wrong_position_csv.read_text(encoding="utf-8-sig")
    assert "step" in st.operations_csv.read_text(encoding="utf-8-sig")
    proposed = st.proposed.read_text(encoding="utf-8-sig")
    assert "current_position" in proposed and "add" in proposed
    assert len(proposed.strip().splitlines()) == 1 + len(res.catalog.plan)   # complete proposed order
    assert yt.writes == []


def test_limit_applies_a_small_test_then_resumes_without_loss_or_duplicates():
    st, yt = env("limit", {**TITLES, "n1": "2021 01 01", "n2": "2023 07 07", "n3": "2026 01 01"},
                 ["f", "e", "d", "b", "a"])
    res = scan(st, yt)
    total = len(res.analysis.ops)
    assert total >= 5
    originals = set(yt.playlist[PID])
    out1 = apply(st, yt, res.plan_id, limit=2)
    assert out1.stop_reason == "limit" and out1.inserted + out1.moved == 2
    assert len(yt.writes) == 2 and originals <= set(yt.playlist[PID])
    assert len(yt.playlist[PID]) == len(set(yt.playlist[PID]))
    out2 = apply(st, yt, res.plan_id, limit=1)
    assert out2.inserted + out2.moved == 1
    out3 = apply(st, yt, res.plan_id)
    assert out3.stop_reason == "complete" and out1.inserted + out1.moved + out2.inserted + out2.moved \
        + out3.inserted + out3.moved == total                        # no operation repeated, none skipped
    assert yt.playlist[PID] == full_order(yt)
    assert apply(st, yt, res.plan_id).inserted == 0                  # idempotent
    assert len(yt.writes) == total


def test_every_stopping_point_keeps_all_videos():
    st, yt = env("prefix", TITLES, ["f", "e", "d", "c", "b", "a"])
    res = scan(st, yt)
    originals = sorted(yt.playlist[PID])
    for _ in range(len(res.analysis.ops)):
        apply(st, yt, res.plan_id, limit=1)
        assert sorted(yt.playlist[PID]) == originals
    assert yt.playlist[PID] == full_order(yt)


def test_quota_exhaustion_mid_reorder_stops_cleanly_and_resumes():
    st, yt = env("quota", TITLES, ["f", "e", "d", "c", "b", "a"])
    res = scan(st, yt)
    yt.update_script["c"] = [FakeHttpError(403, "quotaExceeded")]
    yt.update_script["d"] = [FakeHttpError(403, "quotaExceeded")]
    yt.update_script["e"] = [FakeHttpError(403, "quotaExceeded")]
    yt.update_script["b"] = [FakeHttpError(403, "quotaExceeded")]
    yt.update_script["a"] = [FakeHttpError(403, "quotaExceeded")]
    yt.update_script["f"] = [FakeHttpError(403, "quotaExceeded")]
    out1 = apply(st, yt, res.plan_id)
    assert out1.stop_reason == "quota" and out1.exit_code == app.EXIT_INCOMPLETE
    assert sorted(yt.playlist[PID]) == ["a", "b", "c", "d", "e", "f"]
    out2 = apply(st, yt, res.plan_id)                                # "next day": the scripted errors are used up
    while out2.stop_reason == "quota":
        out2 = apply(st, yt, res.plan_id)
    assert out2.stop_reason == "complete" and yt.playlist[PID] == ["a", "b", "c", "d", "e", "f"]
    assert app.load_state(st.state)["quota"]["units"] > 0           # daily usage is recorded


def test_max_units_caps_the_run_before_quota_is_used():
    st, yt = env("maxunits", TITLES, ["f", "e", "d", "c", "b", "a"])
    res = scan(st, yt)
    out = apply(st, yt, res.plan_id, max_units=120)
    assert out.stop_reason == "max_units" and len(yt.writes) <= 2


def test_playlist_not_in_manual_sort_order_stops_safely_when_a_position_is_needed():
    st, yt = env("manual", {**TITLES, "late": "2023 08 08"}, ["a", "b", "c", "d", "e", "f"])
    yt.manual_sort = False
    res = scan(st, yt)
    before = list(yt.playlist[PID])
    out = apply(st, yt, res.plan_id)
    assert out.stop_reason == "manual_sort" and "Manual" in out.message and out.exit_code == app.EXIT_SETUP
    assert yt.playlist[PID] == before and yt.writes == []            # nothing changed
    yt.manual_sort = True                                            # the user switches the playlist to Manual
    out = apply(st, yt, res.plan_id)
    assert out.stop_reason == "complete" and yt.playlist[PID] == full_order(yt)


def test_appends_still_work_when_the_playlist_is_not_in_manual_sort_order():
    st, yt = env("appendonly", {**TITLES, "g": "2026 05 05"}, ["a", "b", "c", "d", "e", "f"])
    yt.manual_sort = False
    res = scan(st, yt)
    out = apply(st, yt, res.plan_id)
    assert out.stop_reason == "complete" and yt.playlist[PID][-1] == "g"
    assert yt.writes == [("insert", "g", None)]                      # no position sent for a plain append


def test_unexpected_position_from_youtube_stops_the_run():
    st, yt = env("unexpected", TITLES, ["f", "a", "b", "c", "d", "e"])
    res = scan(st, yt)
    yt.reject_next_update_position = 1                               # YouTube "ignores" the requested position
    out = apply(st, yt, res.plan_id)
    assert out.stop_reason == "unexpected_position" and out.exit_code == app.EXIT_MISMATCH
    assert sorted(yt.playlist[PID]) == ["a", "b", "c", "d", "e", "f"]    # still every video


def test_duplicates_are_reported_but_only_removed_on_explicit_opt_in():
    st, yt = env("dups", TITLES, ["a", "b", "b", "c", "d"])
    res = scan(st, yt)
    assert [d["video_id"] for d in res.analysis.duplicates] == ["b"]
    out = apply(st, yt, res.plan_id)
    assert yt.playlist[PID].count("b") == 2 and not [w for w in yt.writes if w[0] == "delete"]
    assert any("more than once" in p for p in out.verification["problems"])
    # opt in: a different plan code, and only the extra copy goes
    res2 = scan(st, yt, remove_duplicates=True)
    assert res2.plan_id != res.plan_id
    out2 = apply(st, yt, res2.plan_id)
    assert out2.deleted == 1 and yt.playlist[PID].count("b") == 1
    assert yt.playlist[PID] == ["a", "b", "c", "d", "e", "f"]       # one copy of b stays; only the extra went


def test_the_plain_approval_code_cannot_authorise_deleting_duplicates():
    st, yt = env("dupcode", TITLES, ["a", "b", "b"])
    plain = scan(st, yt).plan_id
    res = scan(st, yt, remove_duplicates=True)                       # plan.json now belongs to the delete plan
    try:
        apply(st, yt, plain)
        assert False, "must refuse"
    except app.SetupError:
        pass
    assert yt.writes == []


def test_items_that_are_not_eligible_stay_exactly_where_they_are():
    st, yt = env("unmanaged", {**TITLES, "other": ("somebody else's clip", "private")},
                 ["b", "other", "a", "c"])
    res = scan(st, yt)
    assert [u["video_id"] for u in res.analysis.unmanaged] == ["other"]
    apply(st, yt, res.plan_id)
    assert "other" in yt.playlist[PID]
    assert [v for v in yt.playlist[PID] if v != "other"] == full_order(yt)
    assert not [w for w in yt.writes if w[1] == "other"]


def test_wrong_or_missing_approval_code_changes_nothing():
    st, yt = env("approval", TITLES, ["b", "a"])
    scan(st, yt)
    for bad in ("", "wrong", "000000000000"):
        try:
            apply(st, yt, bad)
            assert False
        except app.SetupError:
            pass
    assert yt.writes == [] and yt.playlist[PID] == ["b", "a"]


def test_apply_with_a_read_only_connection_is_refused():
    st, yt = env("readonly", TITLES, ["b", "a"])
    res = scan(st, yt)
    try:
        app.run_apply(gw(yt, write=False), st, approve=res.plan_id)
        assert False
    except RuntimeError as exc:
        assert "read-only" in str(exc)
    assert yt.writes == []


def test_a_new_video_uploaded_after_the_scan_is_not_added_without_a_new_approval():
    st, yt = env("stale", TITLES, ["a", "b", "c", "d", "e", "f"])
    res = scan(st, yt)
    yt.titles["surprise"] = ("2022 01 01", "private")                # uploaded after the dry run
    apply(st, yt, res.plan_id)
    assert "surprise" not in yt.playlist[PID]


def test_same_named_playlist_that_is_not_ours_is_never_adopted_or_modified():
    st, yt = env("foreign", TITLES, ["x"], description="my own playlist")
    res = scan(st, yt)
    assert res.analysis is None and "already exists" in res.playlist_note
    assert not st.sync_report.exists()
    try:
        apply(st, yt, res.plan_id)
        assert False
    except app.SetupError:
        pass
    assert yt.playlist[PID] == ["x"] and list(yt.playlists_meta) == [PID] and yt.writes == []
    # the user confirms it is the archive playlist
    res = scan(st, yt, use_playlist=PID)
    assert res.analysis is not None


def test_a_video_youtube_refuses_is_recorded_and_the_rest_continues_in_the_right_order():
    st, yt = env("refused", {**TITLES, "n1": "2023 07 07", "n2": "2023 09 09"}, ["a", "b", "c", "d", "e", "f"])
    res = scan(st, yt)
    yt.insert_script["n1"] = [FakeHttpError(404, "videoNotFound")]
    out = apply(st, yt, res.plan_id)
    assert out.failed == 1 and "n1" in app.load_state(st.state)["failed"]
    assert yt.playlist[PID] == ["a", "b", "c", "n2", "d", "e", "f"]   # n2 still lands at the correct place
    out = apply(st, yt, res.plan_id)                                   # failed video is skipped unless asked
    assert out.inserted == 0
    out = apply(st, yt, res.plan_id, retry_failed=True)
    assert out.inserted == 1 and yt.playlist[PID] == full_order(yt)


def test_backup_of_the_playlist_is_written_before_the_first_change():
    st, yt = env("backup", TITLES, ["b", "a"])
    res = scan(st, yt)
    out = apply(st, yt, res.plan_id)
    snap = app.read_json(Path(out.backup))
    assert [i["video_id"] for i in snap["items"]] == ["b", "a"] and snap["playlist_id"] == PID


def test_no_work_means_no_writes_and_a_complete_verification():
    st, yt = env("nothing", TITLES, ["a", "b", "c", "d", "e", "f"])
    res = scan(st, yt)
    assert res.analysis.ops == []
    out = apply(st, yt, res.plan_id)
    assert out.stop_reason == "complete" and yt.writes == [] and out.verification["complete"]
    assert "nothing to do" in st.sync_report.read_text(encoding="utf-8").lower()


def test_pagination_of_a_large_playlist_and_a_large_reorder():
    titles = {f"v{i:03d}": f"2020 01 {1 + i % 28:02d} clip {i:03d}" for i in range(0, 60)}
    titles.update({f"w{i:03d}": f"2021 02 {1 + i % 28:02d} clip {i:03d}" for i in range(0, 60)})
    order = full_order(type("Y", (), {"titles": {k: (v, "private") for k, v in titles.items()}})())
    import random
    rng = random.Random(7)
    shuffled = [v for v in order if rng.random() < 0.8]
    rng.shuffle(shuffled)
    st, yt = env("large", titles, shuffled)
    res = scan(st, yt)
    assert len(res.analysis.live) == len(shuffled)                    # every page of the playlist was read
    out = apply(st, yt, res.plan_id)
    assert out.stop_reason == "complete" and yt.playlist[PID] == order
    assert len(set(yt.playlist[PID])) == len(yt.playlist[PID]) == len(order)
    assert out.moved + out.inserted == len(res.analysis.ops)


def test_cli_end_to_end_sync_then_limited_apply_then_full_apply():
    import unittest.mock as mock
    st, yt = env("cli", {**TITLES, "late": "2023 08 08"}, ["f", "e", "d", "b", "a"])

    def fake_connect(settings, *, write, no_browser=False, delay=0.5):
        return app.YouTubeGateway(yt, allow_writes=write, sleep=lambda s: None)

    common = ["--data-dir", str(st.data_dir), "--secrets-dir", str(st.secrets_dir)]
    with mock.patch.object(app, "connect", fake_connect):
        assert app.main(["sync"] + common) == app.EXIT_OK
        assert yt.writes == []
        code = app.read_json(st.plan)["plan_id"]
        assert app.main(["apply", "--approve", "nope"] + common) == app.EXIT_SETUP
        assert yt.writes == []
        rc = app.main(["apply", "--approve", code, "--limit", "2"] + common)
        assert rc == app.EXIT_INCOMPLETE and len(yt.writes) == 2
        rc = app.main(["apply", "--approve", code] + common)
        assert rc == app.EXIT_OK
        assert app.main(["verify"] + common) == app.EXIT_OK
    assert yt.playlist[PID] == full_order(yt)


if __name__ == "__main__":
    tests = [f for name, f in list(globals().items()) if name.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception as e:
            failed += 1
            import traceback
            print(f"FAIL {t.__name__}: {e}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
