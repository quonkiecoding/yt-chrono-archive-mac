"""Offline tests for `index` (archive_index.html / .md): grouping, escaping, empty data. No network."""
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import yt_chrono_archive as app
from test_integration import fresh_settings

EVIL = '<b>&"x</b><script>alert(1)</script>'


def seed(st, proposed, review=()):
    st.data_dir.mkdir(parents=True, exist_ok=True)
    app.write_csv(st.proposed, app.ORDER_COLUMNS, [[p, d, v, t, "", "", "", ""] for p, d, v, t in proposed])
    app.write_csv(st.review, app.REVIEW_COLUMNS, [[v, t, c, "", "", "", "", "", "", "", ""] for v, t, c in review])


def test_html_groups_by_year_then_month_with_links_and_header(tmp_path):
    st = fresh_settings(tmp_path)
    seed(st, [(1, "2023-12-31", "a1", "Old year"), (2, "2024-01-05", "b1", "Jan one"), (3, "2024-01-20", "b2", "Jan two"),
              (4, "2024-03-02", "c1", "March")], [("z1", "no date here", "NO_DATE")])
    path = app.run_index(st)
    text = path.read_text(encoding="utf-8")
    assert path == st.archive_index and path.name == "archive_index.html"
    order = [text.index(x) for x in ("<h2>2023</h2>", "December 2023", "<h2>2024</h2>", "January 2024", "March 2024",
                                       "<h2>No usable date</h2>")]
    assert order == sorted(order)
    assert text.index("Jan one") < text.index("Jan two") < text.index("March")
    assert 'href="https://youtu.be/b1"' in text and "2024-01-05" in text
    assert "4 videos with a date, 1 without a usable date" in text
    assert "(NO_DATE)" in text and "no date here" in text
    assert "Channel:" in text and "Generated:" in text


def test_html_is_self_contained_and_theme_aware(tmp_path):
    st = fresh_settings(tmp_path)
    seed(st, [(1, "2024-01-05", "a", "T")])
    text = app.run_index(st).read_text(encoding="utf-8")
    assert "prefers-color-scheme:dark" in text and 'name="color-scheme"' in text
    assert "<script" not in text.lower() and "<link" not in text.lower() and "@import" not in text
    assert not re.search(r"(src|href)=\"(?!https://youtu\.be/)", text)          # only YouTube links, nothing external
    assert "default-src 'none'" in text


def test_titles_are_escaped_in_html_and_markdown(tmp_path):
    st = fresh_settings(tmp_path)
    seed(st, [(1, "2024-01-05", "a", EVIL)], [("u", EVIL, 'NO_"DATE')])
    html_text = app.run_index(st).read_text(encoding="utf-8")
    assert "<b>" not in html_text and "<script>" not in html_text and "alert(1)</script>" not in html_text
    assert "&lt;b&gt;&amp;&quot;x&lt;/b&gt;" in html_text and "NO_&quot;DATE" in html_text
    md = app.run_index(st, "md").read_text(encoding="utf-8")
    assert "<b>" not in md and "<script>" not in md and '\\<b\\>\\&"x\\<' in md
    assert (st.data_dir / "archive_index.md").exists()


def test_a_hostile_video_id_cannot_break_out_of_the_link(tmp_path):
    st = fresh_settings(tmp_path)
    seed(st, [(1, "2024-01-05", 'x"><script>1</script>', "T")])
    text = app.run_index(st).read_text(encoding="utf-8")
    assert "<script>1" not in text and 'href="https://youtu.be/x%22%3E%3Cscript%3E1%3C%2Fscript%3E"' in text


def test_invalid_dates_go_to_the_last_section_and_nothing_is_listed_twice(tmp_path):
    st = fresh_settings(tmp_path)
    seed(st, [(1, "2024-13-45", "bad", "Bad date"), (2, "", "none", "No date"), (3, "2024-02-02", "ok", "Fine")],
         [("bad", "Bad date", "INVALID_DATE")])
    text = app.run_index(st).read_text(encoding="utf-8")
    assert text.count("Bad date") == 1 and text.index("Fine") < text.index("No usable date") < text.index("Bad date")


def test_empty_data_gives_a_clear_setup_error(tmp_path):
    st = fresh_settings(tmp_path)
    with pytest.raises(app.SetupError, match="Run `sync` first"):
        app.run_index(st)
    st.data_dir.mkdir(parents=True, exist_ok=True)
    app.write_csv(st.proposed, app.ORDER_COLUMNS, [])
    with pytest.raises(app.SetupError):
        app.run_index(st)
    assert not st.archive_index.exists()


def test_cli_index_needs_no_sign_in_or_network(tmp_path):
    st = fresh_settings(tmp_path)
    seed(st, [(1, "2024-01-05", "a", "T")])
    args = ["index", "--format", "md", "--data-dir", str(st.data_dir), "--secrets-dir", str(st.secrets_dir)]
    assert app.build_parser().parse_args(["index"]).format == "html"
    assert app.main(args) == app.EXIT_OK and (st.data_dir / "archive_index.md").exists()
