"""Offline tests for the uploader (upload-scan / upload): batches of 15, the daily cap, the channel's own limit,
failure handling and moving finished files into the 'uploaded' sub-folder. A fake YouTube; no network."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import yt_chrono_archive as app
from test_integration import FakeHttpError, FakeResource, FakeYouTube, TMP, fresh_settings


class FakeProgress:
    def __init__(self, f):
        self.f = f

    def progress(self):
        return self.f


class FakeInsert:
    """What videos().insert(...) returns: next_chunk() reports progress twice, then the finished video."""

    def __init__(self, yt, body):
        self.yt, self.body, self.step, self.title = yt, body, 0, body["snippet"]["title"]

    def next_chunk(self):
        script = self.yt.upload_script.get(self.title) or []
        if script:
            raise script.pop(0)
        self.step += 1
        if self.step < 3:
            return FakeProgress(self.step / 3), None
        self.yt.uploaded.append(self.body)
        return None, {"id": f"vid{len(self.yt.uploaded):03d}"}


class FakeUploadYouTube(FakeYouTube):
    def __init__(self):
        super().__init__()
        self.uploaded = []              # request bodies of every finished upload
        self.upload_script = {}         # title -> exceptions to raise from next_chunk before it works
        self.long_uploads = "allowed"

    def videos(self):
        yt, listing = self, FakeResource(list=self._videos_list)

        class Videos:                                       # insert() returns a resumable request, list() a plain one
            list = staticmethod(listing.list)

            @staticmethod
            def insert(part, body, media_body):
                return FakeInsert(yt, body)
        return Videos

    def _channels_list(self, part, mine):
        if part == "status":
            return {"items": [{"status": {"longUploadsStatus": self.long_uploads}}]}
        return super()._channels_list(part, mine)


def make_folder(root: Path, n: int, start_day: int = 1, ext: str = ".mp4") -> Path:
    folder = root / "videos"
    folder.mkdir(parents=True)
    for i in range(n):
        (folder / f"2026-01-{start_day + i % 28:02d} clip {i:03d}{ext}").write_bytes(b"x" * (10 + i))
    return folder


def setup(tmp: Path, n: int, **scan):
    st = fresh_settings(tmp)
    folder = make_folder(tmp, n)
    plan = app.run_upload_scan(st, folder, **scan)
    yt = FakeUploadYouTube()
    sleeps = []
    gw = app.YouTubeGateway(yt, allow_writes=True, sleep=sleeps.append)
    return st, folder, plan, yt, gw, sleeps


# ---- titles and scanning ------------------------------------------------------------------------
def test_title_from_filename_fixes_dashed_dates_and_cleans():
    assert app.title_from_filename("2026-12-13 Family trip") == "2026 12 13 Family trip"
    assert app.title_from_filename("2026.12.13_x") == "2026 12 13_x"
    assert app.title_from_filename("2026-12-13 Family", fix_dates=False) == "2026-12-13 Family"
    assert app.title_from_filename("a <b>  c") == "a b c"
    assert len(app.title_from_filename("x" * 300)) == app.UPLOAD_TITLE_MAX


def test_scan_ignores_subfolders_and_non_videos_and_sorts_by_title_date(tmp_path=TMP / "_u1"):
    st = fresh_settings(tmp_path)
    folder = tmp_path / "v"
    (folder / "uploaded").mkdir(parents=True)
    (folder / "uploaded" / "2020-01-01 old.mp4").write_bytes(b"1")
    (folder / "2026-03-02 b.mp4").write_bytes(b"1")
    (folder / "2026-03-01 a.mov").write_bytes(b"1")
    (folder / "notes.txt").write_bytes(b"1")
    (folder / "empty.mp4").write_bytes(b"")
    (folder / "no date here.mp4").write_bytes(b"1")
    items = app.scan_upload_folder(folder)
    assert [i.name for i in items] == ["2026-03-01 a.mov", "2026-03-02 b.mp4", "no date here.mp4"]
    assert items[0].title == "2026 03 01 a" and items[0].warning == ""
    assert "no usable" in items[2].warning


def test_scan_missing_folder(tmp_path=TMP / "_u2"):
    with pytest.raises(app.SetupError):
        app.scan_upload_folder(tmp_path / "nope")


def test_dry_run_writes_plan_and_touches_nothing(tmp_path=TMP / "_u3", capsys=None):
    st, folder, plan, yt, gw, _ = setup(tmp_path, 5)
    assert st.upload_plan.exists() and len(plan["files"]) == 5
    assert yt.uploaded == [] and not (folder / "uploaded").exists()
    assert app.load_upload_plan(st.upload_plan)["plan_id"] == plan["plan_id"]


def test_plan_id_depends_on_files_and_privacy(tmp_path=TMP / "_u4"):
    st, folder, plan, *_ = setup(tmp_path, 3)
    other = app.run_upload_scan(st, folder, privacy="public")
    assert other["plan_id"] != plan["plan_id"]
    (folder / "2026-02-01 new.mp4").write_bytes(b"zz")
    assert app.run_upload_scan(st, folder)["plan_id"] != plan["plan_id"]


def test_damaged_plan_is_refused(tmp_path=TMP / "_u5"):
    st, folder, plan, *_ = setup(tmp_path, 2)
    data = app.read_json(st.upload_plan)
    data["files"][0]["title"] = "tampered"
    app.write_json(st.upload_plan, data)
    with pytest.raises(app.SetupError):
        app.load_upload_plan(st.upload_plan)


# ---- approval ---------------------------------------------------------------------------------
def test_wrong_approval_uploads_nothing(tmp_path=TMP / "_u6"):
    st, folder, plan, yt, gw, _ = setup(tmp_path, 3)
    with pytest.raises(app.SetupError):
        app.run_upload(gw, st, approve="000000000000")
    assert yt.uploaded == [] and not (folder / "uploaded").exists()


def test_read_only_connection_cannot_upload(tmp_path=TMP / "_u7"):
    st, folder, plan, yt, _, _ = setup(tmp_path, 1)
    gw = app.YouTubeGateway(yt, allow_writes=False, sleep=lambda s: None)
    with pytest.raises(RuntimeError):
        gw.upload_video(folder / sorted(p.name for p in folder.iterdir())[0], title="t")


# ---- batches, daily cap ---------------------------------------------------------------------------
def test_full_run_in_batches_of_15_moves_files_and_logs(tmp_path=TMP / "_u8"):
    st, folder, plan, yt, gw, sleeps = setup(tmp_path, 40)
    res = app.run_upload(gw, st, approve=plan["plan_id"], batch_pause=7)
    assert (res.uploaded, res.batches, res.stop_reason, res.remaining) == (40, 3, "complete", 0)
    assert len(yt.uploaded) == 40
    assert [p for p in sleeps if p == 7] == [7, 7]                       # a pause between batches, none after the last
    assert not [p for p in folder.iterdir() if p.is_file()]              # everything moved out
    assert len(list((folder / "uploaded").iterdir())) == 40
    rows = st.upload_log.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 41 and rows[0].startswith("uploaded_at,file,title,video_id")
    assert app.load_upload_state(st.upload_state)["count"]["attempts"] == 40


def test_batch_sizes_are_15_15_10(tmp_path=TMP / "_u9", capsys=None):
    st, folder, plan, yt, gw, _ = setup(tmp_path, 40)
    seen = []
    orig = gw.upload_video

    def spy(*a, **k):
        seen.append(len(seen))
        return orig(*a, **k)
    gw.upload_video = spy
    app.run_upload(gw, st, approve=plan["plan_id"], batch_size=15)
    state = app.read_json(st.upload_state)
    assert state["runs"][-1]["batches"] == 3 and len(seen) == 40


def test_daily_cap_stops_mid_batch_and_resumes_next_day(tmp_path=TMP / "_u10", monkeypatch=None):
    st, folder, plan, yt, gw, _ = setup(tmp_path, 40)
    res = app.run_upload(gw, st, approve=plan["plan_id"], daily_limit=20)
    assert (res.uploaded, res.batches, res.stop_reason, res.remaining) == (20, 2, "daily_limit", 20)   # 15 + 5
    assert len(list((folder / "uploaded").iterdir())) == 20 and len([p for p in folder.iterdir() if p.is_file()]) == 20
    again = app.run_upload(gw, st, approve=plan["plan_id"], daily_limit=20)           # same day: nothing more
    assert again.uploaded == 0 and again.stop_reason == "daily_limit" and len(yt.uploaded) == 20
    real = app.pacific_day
    app.pacific_day = lambda: "2999-01-01"                                              # tomorrow
    try:
        nxt = app.run_upload(gw, st, approve=plan["plan_id"], daily_limit=20)
    finally:
        app.pacific_day = real
    assert nxt.uploaded == 20 and nxt.stop_reason == "complete" and len(yt.uploaded) == 40


def test_default_daily_cap_is_100(tmp_path=TMP / "_u11"):
    st, folder, plan, yt, gw, sleeps = setup(tmp_path, 120)
    res = app.run_upload(gw, st, approve=plan["plan_id"], batch_pause=0)
    assert res.uploaded == 100 and res.stop_reason == "daily_limit" and res.remaining == 20 and res.batches == 7


def test_limit_option(tmp_path=TMP / "_u12"):
    st, folder, plan, yt, gw, _ = setup(tmp_path, 30)
    res = app.run_upload(gw, st, approve=plan["plan_id"], limit=4)
    assert res.uploaded == 4 and res.stop_reason == "limit" and res.exit_code == app.EXIT_OK


# ---- channel limit, failures, retries -------------------------------------------------------------
def test_channel_limit_stops_and_blocks_until_tomorrow(tmp_path=TMP / "_u13"):
    st, folder, plan, yt, gw, _ = setup(tmp_path, 10)
    titles = [i["title"] for i in plan["files"]]
    yt.upload_script[titles[3]] = [FakeHttpError(400, "uploadLimitExceeded", "The user has exceeded the number of videos")]
    res = app.run_upload(gw, st, approve=plan["plan_id"])
    assert res.uploaded == 3 and res.stop_reason == "channel_limit" and res.exit_code == app.EXIT_INCOMPLETE
    assert app.parse_blocked(app.read_json(st.upload_state)["blocked_until"]) is not None
    blocked = app.run_upload(gw, st, approve=plan["plan_id"])
    assert blocked.stop_reason == "blocked" and blocked.uploaded == 0
    assert app.run_upload(gw, st, approve=plan["plan_id"], ignore_block=True).uploaded == 7


def test_three_failures_in_a_row_stop_and_files_stay(tmp_path=TMP / "_u14"):
    st, folder, plan, yt, gw, _ = setup(tmp_path, 8)
    titles = [i["title"] for i in plan["files"]]
    for t in titles[:3]:
        yt.upload_script[t] = [FakeHttpError(400, "invalidVideoMetadata", "bad")]
    res = app.run_upload(gw, st, approve=plan["plan_id"])
    assert (res.failed, res.uploaded, res.stop_reason) == (3, 0, "failures")
    assert len([p for p in folder.iterdir() if p.is_file()]) == 8
    skipped = app.run_upload(gw, st, approve=plan["plan_id"])                          # failed ones are skipped...
    assert skipped.uploaded == 5
    retried = app.run_upload(gw, st, approve=plan["plan_id"], retry_failed=True)       # ...until asked to retry
    assert retried.uploaded == 3 and len(yt.uploaded) == 8


def test_one_failure_does_not_stop_the_batch(tmp_path=TMP / "_u15"):
    st, folder, plan, yt, gw, _ = setup(tmp_path, 5)
    yt.upload_script[plan["files"][1]["title"]] = [FakeHttpError(400, "invalidVideoMetadata", "bad")]
    res = app.run_upload(gw, st, approve=plan["plan_id"])
    assert (res.uploaded, res.failed, res.stop_reason) == (4, 1, "complete")


def test_transient_error_resumes_without_a_duplicate(tmp_path=TMP / "_u16"):
    st, folder, plan, yt, gw, sleeps = setup(tmp_path, 2)
    yt.upload_script[plan["files"][0]["title"]] = [FakeHttpError(503, "backendError"), FakeHttpError(500, "internalError")]
    res = app.run_upload(gw, st, approve=plan["plan_id"])
    assert res.uploaded == 2 and len(yt.uploaded) == 2 and res.failed == 0


def test_quota_error_stops_cleanly(tmp_path=TMP / "_u17"):
    st, folder, plan, yt, gw, _ = setup(tmp_path, 4)
    yt.upload_script[plan["files"][2]["title"]] = [FakeHttpError(403, "quotaExceeded")]
    res = app.run_upload(gw, st, approve=plan["plan_id"])
    assert res.uploaded == 2 and res.stop_reason == "quota" and res.exit_code == app.EXIT_INCOMPLETE


# ---- moving files -----------------------------------------------------------------------------
def test_name_collision_in_uploaded_folder_is_never_overwritten(tmp_path=TMP / "_u18"):
    st = fresh_settings(tmp_path)
    folder = tmp_path / "v"
    (folder / "uploaded").mkdir(parents=True)
    (folder / "uploaded" / "2026-01-01 a.mp4").write_bytes(b"OLD")
    (folder / "2026-01-01 a.mp4").write_bytes(b"NEW")
    plan = app.run_upload_scan(st, folder)
    gw = app.YouTubeGateway(FakeUploadYouTube(), allow_writes=True, sleep=lambda s: None)
    assert app.run_upload(gw, st, approve=plan["plan_id"]).uploaded == 1
    assert (folder / "uploaded" / "2026-01-01 a.mp4").read_bytes() == b"OLD"
    assert (folder / "uploaded" / "2026-01-01 a (2).mp4").read_bytes() == b"NEW"


def test_failed_move_is_recorded_and_never_reuploaded(tmp_path=TMP / "_u19"):
    st, folder, plan, yt, gw, _ = setup(tmp_path, 2)
    real = app.move_to_uploaded
    app.move_to_uploaded = lambda folder, name: None
    try:
        res = app.run_upload(gw, st, approve=plan["plan_id"])
    finally:
        app.move_to_uploaded = real
    assert res.uploaded == 2 and res.unmoved == 2 and len([p for p in folder.iterdir() if p.is_file()]) == 2
    again = app.run_upload(gw, st, approve=plan["plan_id"])                            # moves them now, no new upload
    assert again.uploaded == 0 and len(yt.uploaded) == 2
    assert len(list((folder / "uploaded").iterdir())) == 2


def test_files_added_or_changed_after_the_dry_run_are_left_alone(tmp_path=TMP / "_u20"):
    st, folder, plan, yt, gw, _ = setup(tmp_path, 3)
    (folder / "2026-05-05 late addition.mp4").write_bytes(b"new")
    changed = folder / plan["files"][0]["name"]
    changed.write_bytes(b"different size now")
    res = app.run_upload(gw, st, approve=plan["plan_id"])
    assert res.uploaded == 2
    assert (folder / "2026-05-05 late addition.mp4").exists() and changed.exists()


# ---- request content -------------------------------------------------------------------------------
def test_request_body_privacy_and_kids_setting(tmp_path=TMP / "_u21"):
    st, folder, plan, yt, gw, _ = setup(tmp_path, 1)
    app.run_upload(gw, st, approve=plan["plan_id"])
    body = yt.uploaded[0]
    assert body["status"] == {"privacyStatus": "private"}              # made-for-kids is NOT declared unless asked
    assert body["snippet"]["title"].startswith("2026 01 01")           # dashed file date became the archive's format
    st2, folder2, plan2, yt2, gw2, _ = setup(tmp_path / "b", 1, privacy="unlisted", made_for_kids="no")
    app.run_upload(gw2, st2, approve=plan2["plan_id"])
    assert yt2.uploaded[0]["status"] == {"privacyStatus": "unlisted", "selfDeclaredMadeForKids": False}


def test_eligibility_check_values(tmp_path=TMP / "_u23"):
    yt = FakeUploadYouTube()
    gw = app.YouTubeGateway(yt, allow_writes=True, sleep=lambda s: None)
    assert app.check_channel_eligibility(gw) == "allowed"
    yt.long_uploads = "eligible"
    assert app.check_channel_eligibility(gw) == "eligible"
    assert app.check_channel_eligibility(app.YouTubeGateway(FakeYouTube(), allow_writes=True)) == "unknown"


def test_warning_is_printed_without_full_feature_access(tmp_path=TMP / "_u24"):
    st, folder, plan, yt, gw, _ = setup(tmp_path, 1)
    yt.long_uploads = "eligible"
    lines = []
    real = app.out
    app.out = lambda text="": lines.append(text)
    try:
        app.run_upload(gw, st, approve=plan["plan_id"])
    finally:
        app.out = real
    assert any("does NOT have full feature access" in l for l in lines)


# ---- CLI --------------------------------------------------------------------------------------------
def test_cli_scan_then_upload_end_to_end(tmp_path=TMP / "_u25"):
    st = fresh_settings(tmp_path)
    folder = make_folder(tmp_path, 3)
    common = ["--data-dir", str(st.data_dir), "--secrets-dir", str(st.secrets_dir)]
    assert app.main(["upload-scan", "--folder", str(folder)] + common) == app.EXIT_OK
    plan_id = app.read_json(st.upload_plan)["plan_id"]
    assert app.main(["upload", "--approve", "bad"] + common) == app.EXIT_SETUP       # refused before any sign-in
    yt = FakeUploadYouTube()
    real = app.connect
    app.connect = lambda st_, *, write, no_browser=False, delay=0.5: app.YouTubeGateway(yt, allow_writes=write, sleep=lambda s: None)
    try:
        assert app.main(["upload", "--approve", plan_id, "--batch-pause", "0"] + common) == app.EXIT_OK
    finally:
        app.connect = real
    assert len(yt.uploaded) == 3 and len(list((folder / "uploaded").iterdir())) == 3


# ---- the real Google client over the real resumable-upload protocol (loopback server, no internet) ---------------
def _resumable_server(total_size):
    """A tiny local server that behaves like YouTube's resumable endpoint: 308 + Range for every unfinished chunk,
    200 + the video resource only once every byte has arrived."""
    import json as _json
    import re as _re
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen = {"bytes": 0, "puts": 0, "meta": None}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            seen["meta"] = _json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            self.send_response(200)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/session/1")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_PUT(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            m = _re.match(r"bytes (\d+)-(\d+)/(\d+)", self.headers.get("Content-Range", ""))
            seen["puts"] += 1
            if m:
                seen["bytes"] = int(m.group(2)) + 1
                if seen["bytes"] < int(m.group(3)):
                    self.send_response(308)
                    self.send_header("Range", f"bytes=0-{int(m.group(2))}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            ok = seen["bytes"] == total_size
            body = _json.dumps({"id": "VIDEO123"} if ok else {}).encode()
            self.send_response(200 if ok else 400)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


def test_multi_chunk_upload_works_through_the_apps_own_service_builder(tmp_path, monkeypatch):
    """Regression: build_service() used a bare httplib2.Http, which treats YouTube's '308 Resume Incomplete' as a
    redirect, so every video bigger than one chunk failed. Uses the real google-api-python-client, no mocks."""
    import re
    import httplib2
    import google.auth.credentials as gac

    size = 3 * app.UPLOAD_CHUNK_BYTES // 2          # one full chunk + a half chunk = 2 requests
    server, seen = _resumable_server(size)
    video = tmp_path / "2026 12 13 big.mp4"
    video.write_bytes(b"\0" * size)

    class Creds(gac.Credentials):
        valid = True

        def refresh(self, request):
            pass

        def apply(self, headers, token=None):
            pass

        def before_request(self, request, method, url, headers):
            pass

    real_http = httplib2.Http

    class Local(real_http):                          # only the destination changes; redirect handling is untouched
        def request(self, uri, *a, **k):
            return super().request(re.sub(r"^https://[a-z.]*googleapis\.com", f"http://127.0.0.1:{server.server_port}", uri), *a, **k)

    monkeypatch.setattr(httplib2, "Http", Local)
    gw = app.YouTubeGateway(app.build_service(Creds()), allow_writes=True, sleep=lambda s: None)
    monkeypatch.setattr(httplib2, "Http", real_http)
    try:
        assert gw.upload_video(video, title="2026 12 13 big", privacy="private") == "VIDEO123"
    finally:
        server.shutdown()
    assert seen["bytes"] == size and seen["puts"] == 2
    assert seen["meta"]["status"] == {"privacyStatus": "private"}


def test_build_service_never_treats_308_as_a_redirect(monkeypatch):
    import google.auth.credentials as gac
    import googleapiclient.discovery as disc
    captured = {}
    monkeypatch.setattr(disc, "build", lambda *a, **k: captured.update(http=k["http"]) or object())

    class Creds(gac.Credentials):
        def refresh(self, request):
            pass

    app.build_service(Creds())
    assert 308 not in captured["http"].http.redirect_codes


def test_video_file_is_closed_right_after_upload_so_it_can_be_moved(tmp_path):
    f = tmp_path / "a.mp4"
    f.write_bytes(b"x" * 10)
    handles = []

    class FakeRequest:
        def next_chunk(self):
            return None, {"id": "V1"}

    class FakeService:
        def videos(self):
            return self

        def insert(self, part, body, media_body):
            handles.append(media_body._fd)
            return FakeRequest()

    gw = app.YouTubeGateway(FakeService(), allow_writes=True, sleep=lambda s: None)
    assert gw.upload_video(f, title="t") == "V1"
    assert handles[0].closed


# ---- "every video exactly once": lost answers, Stop, crashes and videos that are already on the channel ----------
class LandingInsert:
    """Like FakeInsert, but the finished video really appears on the (fake) channel. `yt.lose_answer[title]` makes the
    server store the video and then fail the answer (a timeout), which is how a retry creates a duplicate."""

    def __init__(self, yt, body):
        self.yt, self.title, self.step = yt, body["snippet"]["title"], 0

    def next_chunk(self):
        self.step += 1
        if self.step < 3:
            return FakeProgress(self.step / 3), None
        vid = f"vid{len(self.yt.landed) + 1:03d}"
        self.yt.landed.append(vid)
        self.yt.titles[vid] = (self.title, "private")
        self.yt.added[vid] = app.now_iso()
        self.yt.uploaded.append({"id": vid, "title": self.title})
        mode = self.yt.after_store.pop(self.title, None)
        if mode == "timeout":
            raise TimeoutError("timed out")            # stored, but the answer never arrived
        if mode == "stop":
            raise KeyboardInterrupt()                    # the user pressed Stop / the PC crashed right after
        return None, {"id": vid}


class LandingYouTube(FakeUploadYouTube):
    def __init__(self):
        super().__init__()
        self.landed, self.added, self.after_store = [], {}, {}

    def videos(self):
        yt, base = self, super().videos()

        class Videos:
            list = staticmethod(base.list)

            @staticmethod
            def insert(part, body, media_body):
                return LandingInsert(yt, body)
        return Videos

    def _pi_list(self, part, playlistId=None, maxResults=50, pageToken=None, videoId=None, id=None):
        resp = super()._pi_list(part, playlistId, maxResults, pageToken, videoId, id)
        if playlistId == "UUuploads123":
            for it in resp["items"]:
                added = self.added.get(it["contentDetails"]["videoId"])
                if added:
                    it["snippet"]["publishedAt"] = added
        return resp


def landing_setup(tmp: Path, n: int):
    st = fresh_settings(tmp)
    folder = make_folder(tmp, n)
    plan = app.run_upload_scan(st, folder)
    yt = LandingYouTube()
    sleeps = []
    return st, folder, plan, yt, app.YouTubeGateway(yt, allow_writes=True, sleep=sleeps.append), sleeps


def test_a_lost_answer_never_creates_a_second_copy(tmp_path=TMP / "_u20"):
    """YouTube stored the video but the answer timed out: the old code called that a failure and (on --retry-failed or a
    re-run) uploaded the file again. Now the channel is checked and the video is recognised."""
    st, folder, plan, yt, gw, _ = landing_setup(tmp_path, 2)
    first = plan["files"][0]["title"]
    yt.after_store[first] = "timeout"
    res = app.run_upload(gw, st, approve=plan["plan_id"], batch_pause=0)
    assert res.uploaded == 2 and res.failed == 0 and res.recovered == 1
    assert len(yt.uploaded) == 2                                         # one copy of each, not three
    assert sorted(p.name for p in (folder / "uploaded").iterdir()) == sorted(f["name"] for f in plan["files"])
    again = app.run_upload(gw, st, approve=plan["plan_id"], batch_pause=0, retry_failed=True)
    assert again.uploaded == 0 and len(yt.uploaded) == 2


def test_stop_or_crash_right_after_the_video_arrived_does_not_upload_it_again(tmp_path=TMP / "_u21"):
    st, folder, plan, yt, gw, _ = landing_setup(tmp_path, 3)
    yt.after_store[plan["files"][0]["title"]] = "stop"
    with pytest.raises(KeyboardInterrupt):
        app.run_upload(gw, st, approve=plan["plan_id"], batch_pause=0)
    assert len(yt.uploaded) == 1                                          # arrived, but nothing was recorded yet
    assert app.load_upload_state(st.upload_state)["inflight"]            # ...except the journal entry
    res = app.run_upload(gw, st, approve=plan["plan_id"], batch_pause=0)
    assert res.recovered == 1 and res.uploaded == 2
    assert len(yt.uploaded) == 3 and len({u["title"] for u in yt.uploaded}) == 3
    assert not app.load_upload_state(st.upload_state)["inflight"]


def test_an_attempt_that_never_reached_youtube_is_simply_retried(tmp_path=TMP / "_u22"):
    st, folder, plan, yt, gw, _ = landing_setup(tmp_path, 1)
    title = plan["files"][0]["title"]
    state = app.load_upload_state(st.upload_state)
    sig = app.file_signature(plan["files"][0]["name"], plan["files"][0]["size"], plan["files"][0]["mtime_ns"])
    state["inflight"][sig] = {"name": plan["files"][0]["name"], "title": title, "size": 1, "started": app.now_iso()}
    app.write_json(st.upload_state, state)                               # a Stop that happened BEFORE the video arrived
    res = app.run_upload(gw, st, approve=plan["plan_id"], batch_pause=0)
    assert res.recovered == 0 and res.uploaded == 1 and len(yt.uploaded) == 1


def test_a_title_already_on_the_channel_is_held_back_unless_allowed(tmp_path=TMP / "_u23"):
    st, folder, plan, yt, gw, _ = landing_setup(tmp_path, 2)
    held = plan["files"][0]["title"]
    yt.titles["old1"] = (held, "private")                                 # e.g. a copy from an earlier, unrecorded attempt
    res = app.run_upload(gw, st, approve=plan["plan_id"], batch_pause=0)
    assert res.uploaded == 1 and res.held == 1 and [u["title"] for u in yt.uploaded] != [held]
    assert (folder / plan["files"][0]["name"]).exists()                   # the held file is left where it is
    res = app.run_upload(gw, st, approve=plan["plan_id"], batch_pause=0, allow_existing_titles=True)
    assert res.uploaded == 1 and len(yt.uploaded) == 2


def test_two_different_files_with_the_same_title_are_still_both_uploaded(tmp_path=TMP / "_u24"):
    st = fresh_settings(tmp_path)
    folder = tmp_path / "videos"
    folder.mkdir(parents=True)
    (folder / "2026-01-01 trip.mp4").write_bytes(b"a" * 10)
    (folder / "2026-01-01 trip.mov").write_bytes(b"b" * 11)               # same title, different clip (the scan warns)
    plan = app.run_upload_scan(st, folder)
    yt = LandingYouTube()
    gw = app.YouTubeGateway(yt, allow_writes=True, sleep=lambda s: None)
    res = app.run_upload(gw, st, approve=plan["plan_id"], batch_pause=0)
    assert res.uploaded == 2 and res.held == 0 and len(yt.uploaded) == 2


def test_if_the_channel_cannot_be_read_nothing_is_uploaded(tmp_path=TMP / "_u25"):
    st, folder, plan, yt, gw, _ = landing_setup(tmp_path, 2)
    yt.playlist_list_script["UUuploads123"] = []
    orig = yt._pi_list

    def broken(*a, **k):
        raise FakeHttpError(500, "backendError")
    yt._pi_list = broken
    res = app.run_upload(gw, st, approve=plan["plan_id"], batch_pause=0)
    yt._pi_list = orig
    assert res.uploaded == 0 and yt.uploaded == [] and res.exit_code == app.EXIT_ERROR
