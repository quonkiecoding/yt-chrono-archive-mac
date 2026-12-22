import json

import pytest

gui = pytest.importorskip("yt_chrono_archive_gui")


@pytest.mark.parametrize("saved,expected", [
    ({"accent_hue": 215, "accent_sat": 0}, 70),                   # old gray default: upgraded
    ({"accent_hue": 215, "accent_sat": 0, "palette": 2}, 0),      # gray chosen since: kept
    ({"accent_hue": 30, "accent_sat": 0}, 0),                     # customised: kept
])
def test_accent_migration(tmp_path, saved, expected):
    path = tmp_path / "s.json"
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert gui.GuiSettings(path)["accent_sat"] == expected


def test_cool_tint_reaches_untouched_installs(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"bg_hue": 230, "bg_tint": 0, "palette": 2}), encoding="utf-8")
    assert gui.GuiSettings(path)["bg_tint"] == 16
