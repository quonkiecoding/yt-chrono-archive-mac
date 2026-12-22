import datetime as dt

import yt_chrono_archive as engine


def rows(*dates):
    return [{"title_date": d, "video_id": str(i)} for i, d in enumerate(dates)]


def ids(found):
    return [r["video_id"] for r in found]


def test_same_day_earlier_years_newest_first_keeping_order():
    data = rows("2019-12-22", "2024-12-22", "2024-12-22", "2026-12-22", "2027-12-22", "2024-12-21", "", "bad")
    assert ids(engine.on_this_day(data, dt.date(2026, 12, 22))) == ["1", "2", "0"]


def test_leap_day():
    data = rows("2024-02-29", "2024-02-28")
    assert ids(engine.on_this_day(data, dt.date(2026, 2, 28))) == ["0", "1"]
    assert ids(engine.on_this_day(data, dt.date(2028, 2, 28))) == ["1"]
    assert ids(engine.on_this_day(data, dt.date(2028, 2, 29))) == ["0"]


def test_duration_seconds():
    assert engine.duration_seconds("PT1H2M3S") == 3723
    assert engine.duration_seconds("P1DT1S") == 86401
    assert engine.duration_seconds("") == engine.duration_seconds("junk") == 0


def test_thumbnail_url_only_uses_youtube_image_hosts():
    good = "https://i9.ytimg.com/vi/abc/mqdefault.jpg?sqp=x"
    assert engine.thumbnail_url("abc", good) == good
    for bad in ("", "http://i.ytimg.com/x.jpg", "https://evil.example/x.jpg", "file:///etc/passwd"):
        assert engine.thumbnail_url("abc", bad) == "https://i.ytimg.com/vi/abc/mqdefault.jpg"
