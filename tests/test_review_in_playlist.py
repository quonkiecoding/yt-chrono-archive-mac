import csv

import yt_chrono_archive as engine


def test_review_rows_say_whether_the_playlist_already_holds_them(tmp_path):
    videos = [engine.Video("dated", "2025 01 01"), engine.Video("inside", "no date"), engine.Video("outside", "none")]
    for v in videos:
        engine.classify(v)
    cat = engine.Catalog(videos, videos[:1], videos[1:], [])
    videos[0].position = 1
    live = [engine.LiveItem("inside", "item1")]
    analysis = engine.analyze_playlist(
        [{"video_id": "dated", "title": "2025 01 01", "title_date": "2025-01-01"}], live,
        known_videos={v.video_id: v for v in videos})
    st = engine.Settings(data_dir=tmp_path, secrets_dir=tmp_path)
    engine.write_reports(st, cat, analysis)
    with st.review.open(encoding="utf-8-sig", newline="") as f:
        assert {r["video_id"]: r["in_playlist"] for r in csv.DictReader(f)} == {"inside": "yes", "outside": ""}
