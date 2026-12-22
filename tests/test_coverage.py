import datetime as dt

import yt_chrono_archive as engine

D = dt.date


def test_videos_by_day_skips_unusable_dates():
    rows = [{"title_date": "2025-01-02"}, {"title_date": "2025-01-02"}, {"title_date": ""}, {"title_date": "x"}]
    assert {d: len(v) for d, v in engine.videos_by_day(rows).items()} == {D(2025, 1, 2): 2}


def test_gaps_longest_first_including_up_to_today():
    days = [D(2025, 1, 1), D(2025, 1, 2), D(2025, 1, 5), D(2025, 1, 20), D(2030, 1, 1)]
    assert engine.coverage_gaps(days, D(2025, 1, 25)) == [
        (D(2025, 1, 6), D(2025, 1, 19), 14), (D(2025, 1, 21), D(2025, 1, 25), 5), (D(2025, 1, 3), D(2025, 1, 4), 2)]


def test_no_gaps():
    assert engine.coverage_gaps([], D(2025, 1, 1)) == []
    assert engine.coverage_gaps([D(2025, 1, 1)], D(2025, 1, 1)) == []
