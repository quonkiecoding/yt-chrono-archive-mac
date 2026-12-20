import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import yt_chrono_archive as app


def test_plain_date():
    r = app.extract_title_date("2024 02 24")
    assert r.status == app.OK and r.date == dt.date(2024, 2, 24)


def test_new_december_date():
    r = app.extract_title_date("2026 12 13")
    assert r.status == app.OK and r.date == dt.date(2026, 12, 13)


def test_date_embedded_in_longer_title():
    r = app.extract_title_date("Daily Archive - 2024 02 24 | Documentary")
    assert r.status == app.OK and r.date == dt.date(2024, 2, 24)


def test_date_with_unicode_dash_elsewhere_in_title():
    r = app.extract_title_date("Cam1 \u2013 2024 02 24 final cut")
    assert r.status == app.OK and r.date == dt.date(2024, 2, 24)


def test_invalid_calendar_date():
    r = app.extract_title_date("recording 2024 02 30 backup")
    assert r.status == app.INVALID_DATE


def test_invalid_calendar_date_2026():
    r = app.extract_title_date("2026 02 30")
    assert r.status == app.INVALID_DATE


def test_no_date():
    r = app.extract_title_date("random clip final cut")
    assert r.status == app.NO_DATE


def test_ambiguous_two_dates():
    r = app.extract_title_date("2024 02 24 to 2024 03 01 trip")
    assert r.status == app.AMBIGUOUS


def test_time_like_digits_after_date_are_ignored():
    # Old-format titles that used to read "2024-07-07 17-57-36" now arrive dash-stripped as
    # "2024 07 07 17 57 36": only the date is recognised, the trailing time-like digits are not
    # extracted or interpreted as a time, and they must not trigger AMBIGUOUS or any other status.
    r = app.extract_title_date("2024 07 07 17 57 36")
    assert r.status == app.OK and r.date == dt.date(2024, 7, 7)


def test_date_result_has_no_time_fields():
    # Time parsing is removed entirely: DateResult no longer carries any time information.
    r = app.extract_title_date("2024 02 24")
    assert not hasattr(r, "time") and not hasattr(r, "time_raw")


def test_video_has_no_title_time_field():
    v = app.Video(video_id="v1", title="2024 02 24")
    assert not hasattr(v, "title_time")


def test_sort_orders_by_date_then_title_deterministically():
    mk = lambda i, title: app.Video(video_id=f"v{i}", title=title)
    videos = [mk(1, "2024 02 24 part 10"), mk(2, "2024 02 24 part 2"), mk(3, "2024 02 23 clip")]
    for v in videos:
        app.classify(v)
    plan = sorted(videos, key=app.sort_key)
    # 02-23 first; among the two 02-24 videos (no time exists anymore), natural (numeric-aware)
    # title order applies, so "part 2" sorts before "part 10".
    assert [v.video_id for v in plan] == ["v3", "v2", "v1"]


def test_sort_same_date_same_title_breaks_tie_by_video_id():
    mk = lambda i: app.Video(video_id=f"v{i}", title="2024 02 24")
    videos = [mk(2), mk(1)]
    for v in videos:
        app.classify(v)
    plan = sorted(videos, key=app.sort_key)
    # Identical date and title: the only thing left to make the order deterministic is the video ID.
    assert [v.video_id for v in plan] == ["v1", "v2"]


def test_build_catalog_classifies_sorts_and_numbers():
    refs = [app.UploadRef("b", "2024 01 02"), app.UploadRef("a", "2024 01 01"), app.UploadRef("x", "no date here")]
    details = {vid: {"id": vid, "snippet": {"title": t, "publishedAt": "2099-01-01T00:00:00Z"},
                     "status": {"privacyStatus": "private", "uploadStatus": "processed"}, "contentDetails": {}}
               for vid, t in [("b", "2024 01 02"), ("a", "2024 01 01"), ("x", "no date here")]}
    cat = app.build_catalog(refs, details)
    assert [v.video_id for v in cat.plan] == ["a", "b"]
    assert [v.position for v in cat.plan] == [1, 2]
    assert [v.video_id for v in cat.review] == ["x"] and cat.review[0].status == app.NO_DATE


def test_only_privacy_filter_excludes_but_keeps_visible():
    refs = [app.UploadRef("pub", "2024 01 01"), app.UploadRef("priv", "2024 01 02")]
    details = {
        "pub": {"id": "pub", "snippet": {"title": "2024 01 01"}, "status": {"privacyStatus": "public"}, "contentDetails": {}},
        "priv": {"id": "priv", "snippet": {"title": "2024 01 02"}, "status": {"privacyStatus": "private"}, "contentDetails": {}},
    }
    cat = app.build_catalog(refs, details, only_privacy={"private", "unlisted"})
    assert [v.video_id for v in cat.plan] == ["priv"]
    excluded = [v for v in cat.review if v.video_id == "pub"][0]
    assert excluded.status == app.EXCLUDED_PRIVACY


def test_duplicate_upload_ref_counted_once():
    refs = [app.UploadRef("a", "2024 01 01"), app.UploadRef("a", "2024 01 01")]
    details = {"a": {"id": "a", "snippet": {"title": "2024 01 01"}, "status": {"privacyStatus": "private"}, "contentDetails": {}}}
    cat = app.build_catalog(refs, details)
    assert len(cat.videos) == 1 and cat.notes


def test_overrides_applied_only_when_needed():
    # overrides.csv is typed by hand, not read from a YouTube title, so it still uses the classic
    # dashed YYYY-MM-DD format; that is independent of the title parser changed above.
    refs = [app.UploadRef("a", "no date")]
    details = {"a": {"id": "a", "snippet": {"title": "no date"}, "status": {"privacyStatus": "private"}, "contentDetails": {}}}
    cat = app.build_catalog(refs, details, overrides={"a": dt.date(2020, 5, 1)})
    assert cat.plan[0].video_id == "a" and cat.plan[0].date_source == "override"


def test_plan_id_stable_and_order_sensitive():
    id1 = app.compute_plan_id("c", "Chronological Archive", ["a", "b"])
    id2 = app.compute_plan_id("c", "Chronological Archive", ["a", "b"])
    id3 = app.compute_plan_id("c", "Chronological Archive", ["b", "a"])
    assert id1 == id2 and id1 != id3


def test_classify_http_quota_vs_rate_vs_transient():
    assert app.classify_http(403, ["quotaExceeded"]) == app.QUOTA
    assert app.classify_http(429, ["rateLimitExceeded"]) == app.RATE
    assert app.classify_http(503, []) == app.TRANSIENT
    assert app.classify_http(401, ["authError"]) == app.AUTH
    assert app.classify_http(409, ["videoAlreadyInPlaylist"]) == app.DUPLICATE


def test_playlist_consistency_detects_foreign_and_disorder():
    plan_ids = ["a", "b", "c"]
    assert app.check_playlist_consistency(plan_ids, ["a", "b"]) == []
    assert app.check_playlist_consistency(plan_ids, ["b", "a"]) != []
    assert app.check_playlist_consistency(plan_ids, ["a", "zzz"]) != []
    assert app.check_playlist_consistency(plan_ids, ["a", "a"]) != []


def test_redact_hides_tokens():
    secret = "ya29.a0ARW5m7abcdEFGH12345_-verylongtoken"
    text = f"access_token: {secret} refresh_token='1//0g-abcdefghijklmnop' client_secret=GOCSPX-abc123XYZ"
    red = app.redact(text)
    assert secret not in red and "GOCSPX-abc123XYZ" not in red and "[REDACTED]" in red


if __name__ == "__main__":
    import inspect
    tests = [f for name, f in list(globals().items()) if name.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
