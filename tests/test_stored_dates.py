import yt_chrono_archive as engine


class Gateway:
    def get_stored_dates(self, ids):
        self.asked = ids
        return {"a": {"fileDetails": {"creationTime": "2023-05-04T10:11:12"},
                      "recordingDetails": {"recordingDate": "2023-05-03T00:00:00.000Z"}},
                "b": {"fileDetails": {"creationTime": "1970-01-01"}}}


def test_every_undated_video_is_looked_up(tmp_path):
    st = engine.Settings(data_dir=tmp_path, secrets_dir=tmp_path)
    rows = [("a", "NO_DATE", ""), ("b", "NO_DATE", ""), ("in", "NO_DATE", "yes"), ("gone", "UNAVAILABLE", "")]
    engine.write_csv(st.review, engine.REVIEW_COLUMNS,
                     [[v, v, c, "", "", "2026-01-01T00:00:00Z", "", "", "", "", p] for v, c, p in rows])
    gw = Gateway()
    found = {r[0]: (r[3], r[4]) for r in engine.run_stored_dates(gw, st)}
    assert gw.asked == ["a", "b", "in"]
    assert found == {"a": ("2023-05-04", "2023-05-03"), "b": ("", ""), "in": ("", "")}
    assert st.stored_dates.exists()
