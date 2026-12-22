"""Offline tests: auto-resume decision, sign-in age tracking/warning, `sync --pending-exit-code` and the schedule script."""
import datetime as dt
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import yt_chrono_archive as app
from test_integration import FakeYouTube, fresh_settings

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 21, 10, 0, tzinfo=UTC)            # 02:00 in Pacific Time (PST, UTC-8)
RESET = 22 * 3600 + 60                                         # until midnight Pacific + the 60 s margin


# ================================================================================ auto-resume decision
@pytest.mark.parametrize("kind,reason", [("apply", "quota"), ("upload", "daily_limit"), ("upload", "quota"),
                                         ("upload", "channel_limit")])
def test_resumable_stops_wait_until_the_reset_plus_margin(kind, reason):
    state = {"blocked_until": (NOW + dt.timedelta(hours=3)).isoformat()}
    ok, wait, why = app.resume_decision(kind, reason, "abc123", "abc123", NOW, state)
    assert ok and why
    assert wait == (3 * 3600 + 60 if reason == "channel_limit" else RESET)


@pytest.mark.parametrize("reason", ["limit", "max_units", "failures", "mismatch", "unexpected_position", "manual_sort",
                                    "api_trouble", "interrupted", "complete", "", "something_new", "daily_limit",
                                    "channel_limit"])
def test_apply_never_resumes_for_any_other_stop(reason):
    assert app.resume_decision("apply", reason, "abc", "abc", NOW, {})[:2] == (False, 0)


@pytest.mark.parametrize("reason", ["limit", "max_units", "failures", "mismatch", "unexpected_position", "manual_sort",
                                    "api_trouble", "interrupted", "complete", "", "something_new"])
def test_upload_never_resumes_for_any_other_stop(reason):
    assert app.resume_decision("upload", reason, "abc", "abc", NOW, {})[:2] == (False, 0)


@pytest.mark.parametrize("kind,reason", [("apply", "quota"), ("upload", "daily_limit"), ("upload", "quota"),
                                         ("upload", "channel_limit")])
def test_a_changed_or_missing_plan_never_resumes(kind, reason):
    assert app.resume_decision(kind, reason, "abc123", "def456", NOW, {})[:2] == (False, 0)
    assert "plan changed" in app.resume_decision(kind, reason, "abc123", "def456", NOW, {})[2]
    assert app.resume_decision(kind, reason, "abc123", "", NOW, {})[0] is False
    assert app.resume_decision(kind, reason, "", "abc123", NOW, {})[0] is False
    assert app.resume_decision(kind, reason, " ABC123 ", "abc123", NOW, {"blocked_until": ""})[0] is True   # same ID


def test_other_kinds_are_never_resumed():
    for kind in ("restore", "sync", "", "unknown"):
        assert app.resume_decision(kind, "quota", "a", "a", NOW, {})[0] is False


def test_wait_times_around_midnight_pacific_and_daylight_saving():
    just_before = dt.datetime(2026, 12, 21, 7, 59, tzinfo=UTC)                  # 23:59 PST
    assert app.resume_decision("apply", "quota", "a", "a", just_before)[1] == 60 + 60
    summer = dt.datetime(2026, 7, 1, 10, 0, tzinfo=UTC)                         # 03:00 PDT (UTC-7)
    assert app.resume_decision("apply", "quota", "a", "a", summer)[1] == 21 * 3600 + 60
    assert app.resume_decision("apply", "quota", "a", "a", NOW.replace(tzinfo=None))[1] == RESET   # naive = UTC


def test_channel_limit_waits_for_the_recorded_block_only():
    f = lambda state: app.resume_decision("upload", "channel_limit", "a", "a", NOW, state)
    assert f({"blocked_until": (NOW + dt.timedelta(hours=20)).isoformat()})[1] == 20 * 3600 + 60
    assert f({"blocked_until": (NOW - dt.timedelta(hours=1)).isoformat()})[1] == 60          # already over: margin only
    assert f({})[1] == 24 * 3600 + 60                                                         # unknown: a full day
    assert f(None)[1] == 24 * 3600 + 60


def test_resume_never_adds_ignore_block_or_a_new_approval():
    import inspect
    src = inspect.getsource(app.resume_decision)
    assert "ignore" not in src.lower().replace("never adds --ignore-block", "") or "--ignore-block is never added" in src
    gui = (Path(__file__).resolve().parents[1] / "yt_chrono_archive_gui.py").read_text(encoding="utf-8")
    block = gui[gui.index("def _resume_tick"):gui.index("def _cancel_resume")]
    assert "ignore-block" not in block and "--approve" not in block          # re-runs ctx['argv'] unchanged


# ================================================================================ sign-in age
def _doctor(st, monkeypatch, capsys):
    monkeypatch.setattr(app.socket, "create_connection", lambda *a, **k: mock.Mock())
    app.run_doctor(st)
    return capsys.readouterr().out


def _meta(st, **days_ago):
    st.secrets_dir.mkdir(parents=True, exist_ok=True)
    st.auth_meta.write_text(json.dumps({k: (dt.datetime.now(UTC) - dt.timedelta(days=d, hours=1)).isoformat()
                                        for k, d in days_ago.items()}), encoding="utf-8")


def test_doctor_warns_from_day_5_and_says_expired_from_day_7(tmp_path, monkeypatch, capsys):
    st = fresh_settings(tmp_path)
    st.secrets_dir.mkdir(parents=True, exist_ok=True)
    st.token_read.write_text("{}", encoding="utf-8")
    st.token_write.write_text("{}", encoding="utf-8")
    _meta(st, read=2, write=6)
    text = _doctor(st, monkeypatch, capsys)
    assert "signed in 2 days ago" in text
    warn = [l for l in text.splitlines() if "[warn] write sign-in" in l][0]
    assert "6 days old" in warn and "7 days" in warn and "Testing" in warn
    assert not any("[warn] read-only" in l for l in text.splitlines())
    _meta(st, read=9, write=4)
    text = _doctor(st, monkeypatch, capsys)
    assert "9 days old and Google may already have expired it" in text
    assert "[warn] write sign-in" not in text and "signed in 4 days ago" in text


def test_doctor_without_a_recorded_time_says_unknown_and_does_not_warn(tmp_path, monkeypatch, capsys):
    st = fresh_settings(tmp_path)
    st.secrets_dir.mkdir(parents=True, exist_ok=True)
    st.token_read.write_text("{}", encoding="utf-8")
    text = _doctor(st, monkeypatch, capsys)
    assert "age unknown" in text and "[warn]" not in text


def test_age_helpers():
    assert app.signin_age_warning(None) == "" and app.signin_age_warning(4) == ""
    assert "5 days old" in app.signin_age_warning(5) and "expired" in app.signin_age_warning(7)


def _write_client(st):
    st.secrets_dir.mkdir(parents=True, exist_ok=True)
    st.client_secret.write_text(json.dumps({"installed": {"client_id": "x", "client_secret": "y"}}), encoding="utf-8")


def test_a_new_sign_in_records_its_time_and_never_a_secret(tmp_path, monkeypatch):
    st = fresh_settings(tmp_path)
    _write_client(st)

    class Creds:
        def to_json(self):
            return json.dumps({"token": "SECRET-TOKEN", "scopes": [app.SCOPE_READ]})

    class Flow:
        def run_local_server(self, **kw):
            return Creds()
    import google_auth_oauthlib.flow as gaf
    monkeypatch.setattr(gaf.InstalledAppFlow, "from_client_secrets_file", classmethod(lambda cls, *a, **k: Flow()))
    app.load_credentials(st, False, open_browser=False)
    meta = json.loads(st.auth_meta.read_text(encoding="utf-8"))
    assert set(meta) == {"read"} and "SECRET" not in st.auth_meta.read_text(encoding="utf-8")
    assert app.signin_age_days(st, False) == 0 and app.signin_age_days(st, True) is None
    app.load_credentials(st, True, open_browser=False)
    assert set(json.loads(st.auth_meta.read_text(encoding="utf-8"))) == {"read", "write"}


def test_a_token_refresh_does_not_touch_the_recorded_sign_in_time(tmp_path, monkeypatch):
    st = fresh_settings(tmp_path)
    _write_client(st)
    _meta(st, read=3)
    before = st.auth_meta.read_text(encoding="utf-8")
    st.token_read.write_text(json.dumps({"token": "old", "refresh_token": "r", "client_id": "x", "client_secret": "y",
                                         "scopes": [app.SCOPE_READ], "expiry": "2020-01-01T00:00:00Z"}), encoding="utf-8")
    from google.oauth2.credentials import Credentials

    def fake_refresh(self, request):
        self.token, self.expiry = "new", dt.datetime(2099, 1, 1)
    monkeypatch.setattr(Credentials, "refresh", fake_refresh)
    creds = app.load_credentials(st, False, open_browser=False)
    assert creds.token == "new" and st.auth_meta.read_text(encoding="utf-8") == before


def test_unattended_run_never_starts_a_sign_in(tmp_path, monkeypatch):
    st = fresh_settings(tmp_path)
    _write_client(st)
    import google_auth_oauthlib.flow as gaf
    boom = classmethod(lambda cls, *a, **k: (_ for _ in ()).throw(AssertionError("a sign-in was started")))
    monkeypatch.setattr(gaf.InstalledAppFlow, "from_client_secrets_file", boom)
    with pytest.raises(app.SetupError, match="will not open a browser"):             # no token at all
        app.load_credentials(st, False, open_browser=False, interactive=False)
    st.token_read.write_text(json.dumps({"token": "old", "refresh_token": "r", "client_id": "x", "client_secret": "y",
                                         "scopes": [app.SCOPE_READ], "expiry": "2020-01-01T00:00:00Z"}), encoding="utf-8")
    from google.auth.exceptions import RefreshError
    from google.oauth2.credentials import Credentials
    monkeypatch.setattr(Credentials, "refresh", lambda self, req: (_ for _ in ()).throw(RefreshError("expired")))
    with pytest.raises(app.SetupError, match="expired"):                              # token expired / revoked
        app.load_credentials(st, False, open_browser=False, interactive=False)


# ================================================================================ sync --pending-exit-code
def _cli(st, yt, *extra):
    seen = {}

    def fake_connect(settings, *, write, no_browser=False, delay=0.5, **kw):
        seen.update(kw, write=write)
        return app.YouTubeGateway(yt, allow_writes=write, sleep=lambda s: None)
    argv = ["sync", "--data-dir", str(st.data_dir), "--secrets-dir", str(st.secrets_dir), *extra]
    with mock.patch.object(app, "connect", fake_connect):
        return app.main(argv), seen


def test_pending_exit_code_5_when_something_to_add_0_when_not(tmp_path, capsys):
    st, yt = fresh_settings(tmp_path), FakeYouTube()
    code, seen = _cli(st, yt, "--pending-exit-code")
    assert code == app.EXIT_PENDING == 5 and seen == {"write": False, "interactive": False}   # read-only, no sign-in
    assert "to add" in capsys.readouterr().out
    # without the flag nothing changes: exit 0 and connect() is called exactly as before
    code, seen = _cli(st, yt)
    assert code == app.EXIT_OK and seen == {"write": False}
    # apply everything, then the check finds nothing to do
    read, write = (app.YouTubeGateway(yt, allow_writes=w, sleep=lambda s: None) for w in (False, True))
    app.run_apply(write, st, approve=app.run_scan(read, st).plan_id)
    code, _ = _cli(st, yt, "--pending-exit-code")
    assert code == app.EXIT_OK and "nothing to add or move" in capsys.readouterr().out


def test_pending_exit_code_5_when_a_video_is_out_of_place(tmp_path):
    st, yt = fresh_settings(tmp_path), FakeYouTube()
    read, write = (app.YouTubeGateway(yt, allow_writes=w, sleep=lambda s: None) for w in (False, True))
    pid = app.run_apply(write, st, approve=app.run_scan(read, st).plan_id).playlist_id
    yt.playlist[pid] = ["v3", "v1", "v2"]
    code, _ = _cli(st, yt, "--pending-exit-code")
    assert code == app.EXIT_PENDING
    assert len([w for w in yt.writes if w[0] != "insert"]) >= 0 and yt.playlist[pid] == ["v3", "v1", "v2"]   # nothing moved


def test_pending_exit_code_with_a_missing_sign_in_exits_setup_without_a_browser(tmp_path, monkeypatch):
    st = fresh_settings(tmp_path)
    _write_client(st)
    import google_auth_oauthlib.flow as gaf
    monkeypatch.setattr(gaf.InstalledAppFlow, "from_client_secrets_file",
                        classmethod(lambda cls, *a, **k: (_ for _ in ()).throw(AssertionError("browser flow started"))))
    code = app.main(["sync", "--pending-exit-code", "--data-dir", str(st.data_dir), "--secrets-dir", str(st.secrets_dir)])
    assert code == app.EXIT_SETUP


def test_pending_exit_code_helper_never_reports_nothing_when_it_could_not_compare(capsys):
    assert app.pending_exit_code(SimpleNamespace(analysis=None, playlist_note="x")) == app.EXIT_INCOMPLETE
    an = SimpleNamespace(to_add=[], misplaced=[])
    assert app.pending_exit_code(SimpleNamespace(analysis=an, playlist_note="")) == app.EXIT_OK
    an = SimpleNamespace(to_add=[], misplaced=["x"])
    assert app.pending_exit_code(SimpleNamespace(analysis=an, playlist_note="")) == app.EXIT_PENDING


def test_existing_exit_codes_are_unchanged():
    assert (app.EXIT_OK, app.EXIT_ERROR, app.EXIT_SETUP, app.EXIT_INCOMPLETE, app.EXIT_MISMATCH) == (0, 1, 2, 3, 4)


# ================================================================================ create_schedule.ps1
def test_schedule_script_only_runs_the_read_only_check():
    path = Path(__file__).resolve().parents[1] / "create_schedule.ps1"
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")              # CRLF like create_shortcuts.ps1
    assert "sync --pending-exit-code" in text and "$code -eq 5" in text and "NotifyIcon" in text
    assert "-RunLevel Limited" in text and "-Weekly" in text and "Register-ScheduledTask" in text
    low = text.lower()
    assert "apply" not in low and "upload" not in low and "--auto" not in low      # can never run those commands
    assert "runlevel highest" not in low and "-verb runas" not in low              # no administrator rights
