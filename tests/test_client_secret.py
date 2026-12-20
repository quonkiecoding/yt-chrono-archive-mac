import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import yt_chrono_archive as app

GOOD = {"installed": {"client_id": "abc.apps.googleusercontent.com", "project_id": "my-proj", "client_secret": "s3cret",
                      "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                      "token_uri": "https://oauth2.googleapis.com/token", "redirect_uris": ["http://localhost"]}}


def test_desktop_client_is_accepted():
    info = app.inspect_client_secret(json.dumps(GOOD))
    assert info.ok and info.kind == "installed" and info.project == "my-proj" and not info.problem


def test_bom_from_windows_editors_is_ignored():
    assert app.inspect_client_secret("\ufeff" + json.dumps(GOOD)).ok


@pytest.mark.parametrize("text,kind", [
    ("not json at all", "invalid"),
    ("[1, 2, 3]", "invalid"),
    (json.dumps({"web": {"client_id": "a", "client_secret": "b"}}), "web"),
    (json.dumps({"type": "service_account", "project_id": "p"}), "service_account"),
    (json.dumps({"refresh_token": "r", "token": "t"}), "token"),
    (json.dumps({"something": {}}), "unknown"),
    (json.dumps({"installed": {"client_id": "a"}}), "installed"),
])
def test_unusable_files_are_explained(text, kind):
    info = app.inspect_client_secret(text)
    assert not info.ok and info.kind == kind and info.problem


def test_problem_text_never_contains_the_secret():
    info = app.inspect_client_secret(json.dumps({"web": {"client_id": "a", "client_secret": "TOPSECRET"}}))
    assert "TOPSECRET" not in info.problem


def test_install_writes_the_file_next_to_nothing_else(tmp_path):
    dest = tmp_path / "new folder" / "secrets" / "client_secret.json"      # folders are created on demand
    info = app.install_client_secret(json.dumps(GOOD), dest)
    assert info.ok and json.loads(dest.read_text(encoding="utf-8")) == GOOD
    assert [p.name for p in dest.parent.iterdir()] == ["client_secret.json"]  # no temp file left behind


def test_install_refuses_a_wrong_file_and_keeps_the_old_one(tmp_path):
    dest = tmp_path / "secrets" / "client_secret.json"
    app.install_client_secret(json.dumps(GOOD), dest)
    with pytest.raises(app.SetupError):
        app.install_client_secret(json.dumps({"web": {"client_id": "a", "client_secret": "b"}}), dest)
    assert json.loads(dest.read_text(encoding="utf-8")) == GOOD


def test_installed_file_is_what_the_engine_looks_for(tmp_path):
    st = app.Settings(data_dir=tmp_path / "data", secrets_dir=tmp_path / "secrets")
    assert not st.client_secret.exists()
    app.install_client_secret(json.dumps(GOOD), st.client_secret)
    assert st.client_secret.exists()
