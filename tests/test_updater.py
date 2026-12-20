"""Offline tests for the release updater (no network: GitHub is faked)."""
import io
import json
import zipfile
from pathlib import Path

import pytest

import yt_chrono_updater as up


def test_version_compare():
    assert up.is_newer("v2.1.0", "2.0.0")
    assert up.is_newer("2.0.1", "2.0")
    assert not up.is_newer("v2.0.0", "2.0")
    assert not up.is_newer("v1.0.0", "2.0.0")          # an older release is never offered
    assert not up.is_newer("2.1.0-beta", "2.1.0")       # pre-release < final
    assert up.is_newer("2.1.0", "2.1.0-rc1")


def test_protected_paths():
    for rel in ("secrets/token_read.json", "data/x.csv", "yt_chrono_gui_settings.json", "client_secret_1.json",
                "overrides.csv", "app.log", ".update_backup/a/b.py", "installed_release.json"):
        assert up.is_protected(rel), rel
    for rel in ("yt_chrono_archive.py", "assets/app_icon.png", "docs/usage.md", "overrides.example.csv"):
        assert not up.is_protected(rel), rel


def _release_zip(top="owner-repo-abc123", extra=None) -> bytes:
    buf = io.BytesIO()
    files = {"yt_chrono_archive.py": "__version__='9.9.9'\n", "yt_chrono_archive_gui.py": "GUI_VERSION='3.0.0'\n",
             "docs/usage.md": "new docs\n", "secrets/evil.json": "{}", "yt_chrono_gui_settings.json": "{\"theme\":\"reset\"}"}
    files.update(extra or {})
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(f"{top}/{name}", text)
    return buf.getvalue()


def _fake_download(payload: bytes):
    def dl(url, dest, ua, progress):
        Path(dest).write_bytes(payload)
    return dl


def _app(tmp_path: Path) -> Path:
    app = tmp_path / "app"
    (app / "data").mkdir(parents=True)
    (app / "secrets").mkdir()
    (app / "yt_chrono_archive.py").write_text("__version__='1.0.0'\n")
    (app / "yt_chrono_archive_gui.py").write_text("GUI_VERSION='1.0.0'\n")
    (app / "yt_chrono_gui_settings.json").write_text("{\"theme\":\"mine\"}")
    (app / "secrets" / "token_read.json").write_text("SECRET")
    (app / "data" / "state.json").write_text("STATE")
    (app / "my_notes.txt").write_text("not in release")
    return app


def test_apply_update_keeps_user_info(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "_download", _fake_download(_release_zip()))
    app = _app(tmp_path)
    rel = up.ReleaseInfo(tag="v3.0.0", version="3.0.0", zip_url="https://api.github.com/x")
    out = up.apply_update(app, rel)
    assert "3.0.0" in (app / "yt_chrono_archive_gui.py").read_text()
    assert (app / "docs" / "usage.md").read_text() == "new docs\n"
    assert (app / "yt_chrono_gui_settings.json").read_text() == "{\"theme\":\"mine\"}"
    assert (app / "secrets" / "token_read.json").read_text() == "SECRET"
    assert not (app / "secrets" / "evil.json").exists()
    assert (app / "data" / "state.json").read_text() == "STATE"
    assert (app / "my_notes.txt").exists()
    assert (Path(out["backup"]) / "yt_chrono_archive_gui.py").read_text() == "GUI_VERSION='1.0.0'\n"
    assert up.installed_version(app, "1.0.0") == "3.0.0"
    assert json.loads((app / up.INSTALLED_FILE).read_text())["tag"] == "v3.0.0"


def test_broken_release_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "_download", _fake_download(_release_zip(extra={"yt_chrono_archive_gui.py": "def (:\n"})))
    app = _app(tmp_path)
    with pytest.raises(up.UpdateError):
        up.apply_update(app, up.ReleaseInfo(tag="v3", version="3", zip_url="https://api.github.com/x"))
    assert (app / "yt_chrono_archive_gui.py").read_text() == "GUI_VERSION='1.0.0'\n"
    assert not (app / up.INSTALLED_FILE).exists()


def test_zip_slip_rejected(tmp_path, monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("top/../../escape.py", "x")
    monkeypatch.setattr(up, "_download", _fake_download(buf.getvalue()))
    with pytest.raises(up.UpdateError):
        up.apply_update(_app(tmp_path), up.ReleaseInfo(tag="v3", version="3", zip_url="https://api.github.com/x"))


def _atom(*tags) -> bytes:
    entries = "".join(
        f'<entry><link rel="alternate" type="text/html" href="https://github.com/{up.REPO}/releases/tag/{t}"/>'
        f"<title>{t}</title><content type=\"html\">&lt;p&gt;notes {t}&lt;/p&gt;</content></entry>" for t in tags)
    return f'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">{entries}</feed>'.encode()


def _fake_get(monkeypatch, api=None, atom=None):
    """api: JSON-able list (or an UpdateError to raise); atom: bytes for the public feeds."""
    def get(url, ua, timeout, accept="x"):
        if url == up.API_RELEASES:
            if isinstance(api, Exception):
                raise api
            return json.dumps(api).encode()
        if atom is None:
            raise up.UpdateError("Couldn't reach GitHub.")
        return atom
    monkeypatch.setattr(up, "_get", get)


def test_check_states_api(monkeypatch):
    rel = lambda tag, **k: {"tag_name": tag, "body": "n", **k}
    _fake_get(monkeypatch, api=[rel("v1.0.0")])
    assert up.check_for_update("2.0.0").state == "up_to_date"
    _fake_get(monkeypatch, api=[rel("v1.3"), rel("v1.31"), rel("v1.4-beta", prerelease=True), rel("v9", draft=True)])
    r = up.check_for_update("1.3")
    assert r.state == "available" and r.latest.version == "1.31"       # highest final release wins
    assert up.check_for_update("1.31").state == "up_to_date"
    assert up.check_for_update("1.31.0").state == "up_to_date"


def test_gui_version_is_not_what_releases_are_compared_with():
    # the old bug: the GUI version (2.0.0) was compared with v1.x release tags, so no release ever looked newer
    assert not up.is_newer("v1.31", "2.0.0")
    assert up.is_newer("v1.31", "1.3")


def test_falls_back_to_public_feed_when_api_is_rate_limited(monkeypatch):
    _fake_get(monkeypatch, api=up.UpdateError("GitHub is rate-limiting update checks right now."), atom=_atom("v1.3", "v1.31"))
    r = up.check_for_update("1.3")
    assert r.state == "available" and r.latest.tag == "v1.31"
    assert r.latest.zip_url == f"https://github.com/{up.REPO}/archive/refs/tags/v1.31.zip"
    assert "notes v1.31" in r.latest.notes


def test_no_release_vs_unreachable(monkeypatch):
    _fake_get(monkeypatch, api=[], atom=_atom())
    assert up.check_for_update("1.0").state == "no_release"
    _fake_get(monkeypatch, api=up.UpdateError("Couldn't reach GitHub."), atom=None)
    with pytest.raises(up.UpdateError):
        up.check_for_update("1.0")


def test_pick_asset_prefers_windows_zip_and_skips_source():
    assets = [("Source code (zip)", "u0"), ("notes.txt", "u1"), ("YT-Chrono-Archive-v1.31-windows.zip", "u2"), ("v1.3.zip", "u3")]
    assert up.pick_asset(assets) == "u2"
    assert up.pick_asset([("v1.3.zip", "u3")]) == "u3"
    assert up.pick_asset([("notes.txt", "u1")]) is None


def test_pick_asset_never_picks_the_mac_package():
    assets = [("YT-Chrono-Archive-macOS-arm64.zip", "m1"), ("YT-Chrono-Archive-v1.32-windows.zip", "w1")]
    assert up.pick_asset(assets) == "w1"
    assert up.pick_asset([("YT-Chrono-Archive-macOS-arm64.zip", "m1")]) is None


def test_only_github_over_https_is_allowed():
    for bad in ("http://github.com/x", "https://evil.example.com/x.zip", "https://github.com.evil.io/x"):
        with pytest.raises(up.UpdateError):
            up._check_url(bad)
    up._check_url(f"https://github.com/{up.REPO}/releases/download/v1/x.zip")
    up._check_url("https://release-assets.githubusercontent.com/abc")


def _exe_zip(top="v1.31") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"{top}/YT Chrono Archive.exe", b"MZ" + b"\0" * 1_100_000)
        z.writestr(f"{top}/overrides.example.csv", "a,b\n")
        z.writestr(f"{top}/secrets/readme.txt", "x")
        z.writestr(f"{top}/yt_chrono_gui_settings.json", "{\"theme\":\"reset\"}")
    return buf.getvalue()


def test_frozen_update_swaps_exe_and_keeps_user_files(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "_download", _fake_download(_exe_zip()))
    app = tmp_path / "app"
    (app / "secrets").mkdir(parents=True)
    exe = app / "My Renamed.exe"
    exe.write_bytes(b"MZ-old")
    (app / "yt_chrono_gui_settings.json").write_text("{\"theme\":\"mine\"}")
    (app / "secrets" / "token_read.json").write_text("SECRET")
    rel = up.ReleaseInfo(tag="v1.31", version="1.31", asset_url="https://github.com/x/releases/download/v1.31/a.zip")
    out = up.apply_update(app, rel, frozen=True, exe_path=exe)
    assert exe.read_bytes().startswith(b"MZ\0") and exe.stat().st_size > 1_000_000      # the new program is in place
    assert (app / "My Renamed.exe.old").read_bytes() == b"MZ-old"                       # the running one is kept aside
    assert not (app / "YT Chrono Archive.exe").exists()                                  # no stray second copy
    assert (app / "yt_chrono_gui_settings.json").read_text() == "{\"theme\":\"mine\"}"
    assert (app / "secrets" / "token_read.json").read_text() == "SECRET"
    assert (app / "overrides.example.csv").exists() and not (app / "secrets" / "readme.txt").exists()
    assert up.installed_version(app, "1.3") == "1.31" and out["version"] == "1.31"
    up.cleanup_old_exe(exe)
    assert not (app / "My Renamed.exe.old").exists()


def test_frozen_update_rejects_a_non_exe(tmp_path, monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("v/YT Chrono Archive.exe", "not a program")
    monkeypatch.setattr(up, "_download", _fake_download(buf.getvalue()))
    app = tmp_path / "app"
    app.mkdir()
    exe = app / "a.exe"
    exe.write_bytes(b"MZ-old")
    rel = up.ReleaseInfo(tag="v2", version="2", asset_url="https://github.com/x/a.zip")
    with pytest.raises(up.UpdateError):
        up.apply_update(app, rel, frozen=True, exe_path=exe)
    assert exe.read_bytes() == b"MZ-old"
