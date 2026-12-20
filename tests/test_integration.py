"""End-to-end tests against a fake YouTube API (no network/credentials). Exercises scan -> apply ->
verify -> report -> resume -> sync, through the REAL YouTubeGateway, to catch bugs that pure unit
tests on the sorting/parsing logic alone would miss."""
import datetime as dt
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import yt_chrono_archive as app

TMP = Path(tempfile.gettempdir()) / "yt_tests"      # scratch folder for test output (system temp dir)

TITLES = {  # video_id -> (title, privacy). YouTube strips dashes from titles, so dates are
            # space-separated (YYYY MM DD); there is no time component anymore.
    "v1": ("2024 02 24", "private"),
    "v2": ("2024 02 24", "unlisted"),           # same date as v1: order must still be deterministic
    "v3": ("2024 02 25 Documentary", "private"),
    "v4": ("random clip no date", "private"),
    "v5": ("2024 02 30 oops", "private"),       # invalid calendar date
}


class FakeHttpError(Exception):
    """Mimics googleapiclient.errors.HttpError's shape: .resp.status and .content (JSON bytes)."""
    def __init__(self, status, reason, message=""):
        super().__init__(f"{status} {reason}")
        self.resp = type("Resp", (), {"status": status})()
        body = {"error": {"errors": [{"reason": reason}], "message": message or reason}}
        import json
        self.content = json.dumps(body).encode("utf-8")


class FakeRequest:
    def __init__(self, fn, kwargs):
        self.fn, self.kwargs = fn, kwargs

    def execute(self):
        return self.fn(**self.kwargs)


class FakeResource:
    def __init__(self, **methods):
        self._methods = methods

    def __getattr__(self, name):
        fn = self._methods[name]
        return lambda **kwargs: FakeRequest(fn, kwargs)


class FakeYouTube:
    """A minimal stand-in for the googleapiclient `youtube` service object."""

    def __init__(self):
        self.playlist = {}            # playlist_id -> [video_id, ...] (ground truth "on YouTube")
        self.playlists_meta = {}      # playlist_id -> {"title":..., "description":...}
        self._next_pid = 1
        self.insert_script = {}       # video_id -> list of exceptions to raise before succeeding
        self.insert_calls = 0
        self.playlist_list_script = {}   # playlist_id -> list of exceptions to raise (then fall through)
        self.playlist_list_calls = Counter()   # playlist_id -> number of playlistItems.list calls made
        self.titles = dict(TITLES)    # per-instance copy: tests can add/rename videos
        self.manual_sort = True       # False -> setting a position fails with manualSortRequired (like YouTube)
        self.update_script = {}       # video_id -> list of exceptions to raise before update succeeds
        self.writes = []              # every write the app made: ("insert"|"update"|"delete"|"playlist", ...)
        self.update_calls = 0
        self.reject_next_update_position = None   # simulate YouTube ignoring a requested position

    # ---- channels -----------------------------------------------------------------
    def channels(self):
        return FakeResource(list=self._channels_list)

    def _channels_list(self, part, mine):
        return {"items": [{"id": "UCtest123", "snippet": {"title": "My Archive Channel"},
                           "contentDetails": {"relatedPlaylists": {"uploads": "UUuploads123"}},
                           "statistics": {"videoCount": "5"}}]}

    # ---- videos ---------------------------------------------------------------------
    def videos(self):
        return FakeResource(list=self._videos_list)

    def _videos_list(self, part, id):
        items = []
        for vid in id.split(","):
            title, privacy = self.titles[vid]
            items.append({"id": vid, "snippet": {"title": title, "publishedAt": "2099-01-01T00:00:00Z"},
                         "status": {"privacyStatus": privacy, "uploadStatus": "processed"},
                         "contentDetails": {"duration": "PT1M"}})
        return {"items": items}

    # ---- playlistItems (uploads listing + inserts into OUR playlist) ----------------
    def playlistItems(self):
        return FakeResource(list=self._pi_list, insert=self._pi_insert, update=self._pi_update,
                            delete=self._pi_delete)

    @staticmethod
    def _item_ids(lst, pid):
        """Item IDs for a list of video IDs; a second copy of a video gets its own distinct ID."""
        seen, ids = Counter(), []
        for v in lst:
            n = seen[v]
            seen[v] += 1
            ids.append(f"item-{pid}-{v}" + (f"-dup{n}" if n else ""))
        return ids

    def _pi_list(self, part, playlistId=None, maxResults=50, pageToken=None, videoId=None, id=None):
        if id is not None:                                    # lookup of one item by its own ID
            for pid, lst in self.playlist.items():
                for n, (iid, v) in enumerate(zip(self._item_ids(lst, pid), lst)):
                    if iid == id:
                        return {"items": [{"id": iid, "snippet": {"position": n, "resourceId": {"videoId": v}},
                                           "contentDetails": {"videoId": v}}]}
            return {"items": []}
        if playlistId == "UUuploads123":                      # the channel's uploads
            ids = list(self.titles)
            if videoId:
                ids = [v for v in ids if v == videoId]
            page = ids[(pageToken or 0): (pageToken or 0) + 2]       # force multi-page pagination
            resp = {"items": [{"id": f"pi-{v}", "snippet": {"title": self.titles[v][0], "position": i,
                               "resourceId": {"videoId": v}}, "contentDetails": {"videoId": v}}
                              for i, v in enumerate(page, pageToken or 0)],
                    "pageInfo": {"totalResults": len(ids)}}
            nxt = (pageToken or 0) + 2
            if nxt < len(ids):
                resp["nextPageToken"] = nxt
            return resp
        self.playlist_list_calls[playlistId] += 1
        script = self.playlist_list_script.get(playlistId) or []
        if script:
            raise script.pop(0)
        if playlistId not in self.playlists_meta:
            # Simulates both: (a) a playlist that was just created and is not yet visible to reads
            # (caller is expected to retry), and (b) a playlist that genuinely does not exist.
            raise FakeHttpError(404, "playlistNotFound")
        current = self.playlist.get(playlistId, [])
        iids = self._item_ids(current, playlistId)
        rows = [(i, v, iids[i]) for i, v in enumerate(current) if (videoId is None or v == videoId)]
        start = pageToken or 0
        page = rows[start:start + 3]                           # small pages: exercises pagination of the playlist
        resp = {"items": [{"id": iid, "snippet": {"position": i, "resourceId": {"videoId": v}},
                           "contentDetails": {"videoId": v}} for i, v, iid in page],
                "pageInfo": {"totalResults": len(rows)}}
        if start + 3 < len(rows):
            resp["nextPageToken"] = start + 3
        return resp

    def _pi_insert(self, part, body):
        vid = body["snippet"]["resourceId"]["videoId"]
        pid = body["snippet"]["playlistId"]
        self.insert_calls += 1
        script = self.insert_script.get(vid, [])
        if script:
            raise script.pop(0)
        if vid in self.playlist.get(pid, []):
            raise FakeHttpError(409, "videoAlreadyInPlaylist")
        pos = body["snippet"].get("position")
        lst = self.playlist.setdefault(pid, [])
        if pos is not None and not self.manual_sort:
            raise FakeHttpError(400, "manualSortRequired")
        if pos is not None and not (0 <= pos <= len(lst)):
            raise FakeHttpError(400, "invalidPlaylistItemPosition")
        self.writes.append(("insert", vid, pos))
        if pos is None:
            lst.append(vid)
            at = len(lst) - 1
        else:
            lst.insert(pos, vid)
            at = pos
        return {"id": self._item_ids(lst, pid)[at], "snippet": {"position": at,
                "resourceId": {"videoId": vid}}, "contentDetails": {"videoId": vid}}

    def _locate_item(self, item_id):
        for pid, lst in self.playlist.items():
            for n, iid in enumerate(self._item_ids(lst, pid)):
                if iid == item_id:
                    return pid, n
        raise FakeHttpError(404, "playlistItemNotFound")

    def _pi_update(self, part, body):
        self.update_calls += 1
        item_id, sn = body["id"], body["snippet"]
        vid = sn["resourceId"]["videoId"]
        script = self.update_script.get(vid, [])
        if script:
            raise script.pop(0)
        if not self.manual_sort:
            raise FakeHttpError(400, "manualSortRequired")
        pid, idx = self._locate_item(item_id)
        lst = self.playlist[pid]
        assert lst[idx] == vid and sn["playlistId"] == pid and part == "snippet"
        want = sn["position"]
        if not (0 <= want < len(lst)):
            raise FakeHttpError(400, "invalidPlaylistItemPosition")
        if self.reject_next_update_position is not None:
            want, self.reject_next_update_position = self.reject_next_update_position, None
        self.writes.append(("update", vid, sn["position"]))
        lst.pop(idx)
        lst.insert(want, vid)
        return {"id": item_id, "snippet": {"position": want, "resourceId": {"videoId": vid}},
                "contentDetails": {"videoId": vid}}

    def _pi_delete(self, id):
        pid, idx = self._locate_item(id)
        self.writes.append(("delete", self.playlist[pid][idx], None))
        self.playlist[pid].pop(idx)
        return {}

    # ---- playlists --------------------------------------------------------------------
    def playlists(self):
        return FakeResource(list=self._pl_list, insert=self._pl_insert)

    def _pl_list(self, part, mine=None, maxResults=50, pageToken=None):
        items = [{"id": pid, "snippet": {"title": m["title"], "description": m["description"]},
                 "status": {"privacyStatus": m.get("privacy", "private")},
                 "contentDetails": {"itemCount": len(self.playlist.get(pid, []))}}
                for pid, m in self.playlists_meta.items()]
        return {"items": items, "pageInfo": {"totalResults": len(items)}}

    def _pl_insert(self, part, body):
        pid = f"PL{self._next_pid}"
        self._next_pid += 1
        self.playlists_meta[pid] = {"title": body["snippet"]["title"], "description": body["snippet"]["description"],
                                    "privacy": body["status"]["privacyStatus"]}
        self.writes.append(("playlist", pid, None))
        self.playlist[pid] = []
        return {"id": pid}


def fresh_settings(tmp_root: Path) -> app.Settings:
    if tmp_root.exists():
        shutil.rmtree(tmp_root)
    st = app.Settings(data_dir=tmp_root / "data", secrets_dir=tmp_root / "secrets")
    app.setup_logging(st.data_dir)
    return st


def test_full_happy_path_scan_apply_verify_report(tmp_path=TMP / "_t1"):
    st = fresh_settings(tmp_path)
    yt = FakeYouTube()
    gw = app.YouTubeGateway(yt, allow_writes=False, sleep=lambda s: None)
    outcome = app.run_scan(gw, st)
    assert outcome.plan_id and len(outcome.catalog.plan) == 3   # v1, v2, v3 classified; v4 no date; v5 invalid

    gw_w = app.YouTubeGateway(yt, allow_writes=True, sleep=lambda s: None)
    res = app.run_apply(gw_w, st, approve=outcome.plan_id)
    assert res.stop_reason == "complete" and res.inserted == 3 and res.failed == 0
    assert res.verification["complete"] and res.verification["consistent"]

    pid = res.playlist_id
    assert yt.playlist[pid] == ["v1", "v2", "v3"]              # chronological: date order (v1/v2 tie broken
                                                                 # deterministically by video ID); invalid/no-date excluded

    ver = app.verify_playlist(gw_w, app.load_plan(st.plan), app.load_state(st.state))
    assert ver["complete"]

    report = app.build_report(st)
    assert "3 |" in report or "| 3 |" in report
    assert pid in report


def test_apply_is_idempotent_on_rerun(tmp_path=TMP / "_t2"):
    st = fresh_settings(tmp_path)
    yt = FakeYouTube()
    gw = app.YouTubeGateway(yt, allow_writes=False, sleep=lambda s: None)
    outcome = app.run_scan(gw, st)
    gw_w = app.YouTubeGateway(yt, allow_writes=True, sleep=lambda s: None)
    r1 = app.run_apply(gw_w, st, approve=outcome.plan_id)
    assert r1.inserted == 3
    r2 = app.run_apply(gw_w, st, approve=outcome.plan_id)       # re-run: nothing new to add, no duplicates
    assert r2.inserted == 0 and r2.stop_reason == "complete"
    assert len(yt.playlist[r1.playlist_id]) == 3


def test_quota_stop_and_resume(tmp_path=TMP / "_t3"):
    st = fresh_settings(tmp_path)
    yt = FakeYouTube()
    gw = app.YouTubeGateway(yt, allow_writes=False, sleep=lambda s: None)
    outcome = app.run_scan(gw, st)
    yt.insert_script["v2"] = [FakeHttpError(403, "quotaExceeded")]   # 2nd video hits quota
    gw_w = app.YouTubeGateway(yt, allow_writes=True, sleep=lambda s: None)
    r1 = app.run_apply(gw_w, st, approve=outcome.plan_id)
    assert r1.stop_reason == "quota" and r1.inserted == 1
    assert yt.playlist[r1.playlist_id] == ["v1"]

    gw_w2 = app.YouTubeGateway(yt, allow_writes=True, sleep=lambda s: None)    # next "day": retry succeeds
    r2 = app.run_apply(gw_w2, st, approve=outcome.plan_id)
    assert r2.stop_reason == "complete" and r2.inserted == 2
    assert yt.playlist[r1.playlist_id] == ["v1", "v2", "v3"]


def test_transient_error_is_retried_then_succeeds(tmp_path=TMP / "_t4"):
    st = fresh_settings(tmp_path)
    yt = FakeYouTube()
    gw = app.YouTubeGateway(yt, allow_writes=False, sleep=lambda s: None)
    outcome = app.run_scan(gw, st)
    yt.insert_script["v1"] = [FakeHttpError(503, "backendError"), FakeHttpError(503, "backendError")]
    gw_w = app.YouTubeGateway(yt, allow_writes=True, sleep=lambda s: None)
    res = app.run_apply(gw_w, st, approve=outcome.plan_id)
    assert res.stop_reason == "complete" and res.inserted == 3
    assert yt.playlist[res.playlist_id] == ["v1", "v2", "v3"]


def test_existing_playlist_with_same_name_blocks_apply(tmp_path=TMP / "_t5"):
    st = fresh_settings(tmp_path)
    yt = FakeYouTube()
    yt.playlists_meta["PLfoo"] = {"title": "Chronological Archive", "description": "someone else's playlist"}
    yt.playlist["PLfoo"] = []
    gw = app.YouTubeGateway(yt, allow_writes=False, sleep=lambda s: None)
    outcome = app.run_scan(gw, st)
    gw_w = app.YouTubeGateway(yt, allow_writes=True, sleep=lambda s: None)
    try:
        app.run_apply(gw_w, st, approve=outcome.plan_id)
        assert False, "should have refused"
    except app.SetupError:
        pass
    assert yt.playlist["PLfoo"] == []                          # untouched


def test_bad_approval_code_is_rejected(tmp_path=TMP / "_t6"):
    st = fresh_settings(tmp_path)
    yt = FakeYouTube()
    gw = app.YouTubeGateway(yt, allow_writes=False, sleep=lambda s: None)
    app.run_scan(gw, st)
    gw_w = app.YouTubeGateway(yt, allow_writes=True, sleep=lambda s: None)
    try:
        app.run_apply(gw_w, st, approve="wrong-code")
        assert False, "should have refused"
    except app.SetupError:
        pass
    assert yt.playlist == {}                                    # nothing created


def test_cli_main_full_flow_without_network(tmp_path=TMP / "_t7", monkeypatch=None):
    # Drives main() itself (argv -> exit code), patching only the network-touching `connect`.
    import unittest.mock as mock
    st = fresh_settings(tmp_path)
    yt = FakeYouTube()

    def fake_connect(settings, *, write, no_browser=False, delay=0.5):
        return app.YouTubeGateway(yt, allow_writes=write, sleep=lambda s: None)

    with mock.patch.object(app, "connect", fake_connect):
        rc = app.main(["scan", "--data-dir", str(st.data_dir), "--secrets-dir", str(st.secrets_dir)])
        assert rc == app.EXIT_OK
        plan = app.read_json(st.plan)
        rc = app.main(["apply", "--approve", plan["plan_id"], "--data-dir", str(st.data_dir),
                      "--secrets-dir", str(st.secrets_dir)])
        assert rc == app.EXIT_OK
        rc = app.main(["verify", "--data-dir", str(st.data_dir), "--secrets-dir", str(st.secrets_dir)])
        assert rc == app.EXIT_OK
        rc = app.main(["report", "--data-dir", str(st.data_dir), "--secrets-dir", str(st.secrets_dir)])
        assert rc == app.EXIT_OK
    assert st.report.exists()


def test_lookup_succeeds_right_after_creation(tmp_path=TMP / "_t9"):
    """Regression test: playlist creation immediately followed by a successful lookup. No script is
    set, so this is the plain, no-delay happy path -- must not be affected by the patient retry."""
    st = fresh_settings(tmp_path)
    yt = FakeYouTube()
    gw = app.YouTubeGateway(yt, allow_writes=False, sleep=lambda s: None)
    app.run_scan(gw, st)
    gw_w = app.YouTubeGateway(yt, allow_writes=True, sleep=lambda s: None)
    plan = app.read_json(st.plan)
    pid = gw_w.create_playlist(plan["playlist"]["title"], app.PLAYLIST_DESCRIPTION, "private")
    items = gw_w.list_playlist_items_patient(pid)                 # must succeed on the very first try
    assert items == []
    assert yt.playlist_list_calls[pid] == 1


def test_apply_recovers_from_temporary_playlist_not_found(tmp_path=TMP / "_t10"):
    """Regression test for the reported bug: the playlist was just created, but the first read(s)
    of it come back 404 (read-after-write propagation delay). `apply` must retry a bounded number
    of times and then proceed normally -- same playlist ID, no duplicate playlist, no duplicate
    videos, and the existing approval/--limit safeguards still apply."""
    st = fresh_settings(tmp_path)
    yt = FakeYouTube()
    gw = app.YouTubeGateway(yt, allow_writes=False, sleep=lambda s: None)
    outcome = app.run_scan(gw, st)
    gw_w = app.YouTubeGateway(yt, allow_writes=True, sleep=lambda s: None)

    # Patch create_playlist's return value into the script *after* we know the ID: run resolve via
    # run_apply, but first pre-register the NOT_FOUND script keyed by the ID that will be created.
    # Since FakeYouTube hands out IDs sequentially ("PL1", "PL2", ...) and this is the first playlist
    # created in this test, we know it will be "PL1".
    yt.playlist_list_script["PL1"] = [FakeHttpError(404, "playlistNotFound"),
                                      FakeHttpError(404, "playlistNotFound")]
    res = app.run_apply(gw_w, st, approve=outcome.plan_id, limit=5)

    assert res.stop_reason == "complete" and res.inserted == 3 and res.failed == 0
    assert res.playlist_id == "PL1"
    assert len(yt.playlists_meta) == 1                            # no duplicate playlist was created
    assert yt.playlist["PL1"] == ["v1", "v2", "v3"]                # all videos landed, no duplicates
    assert yt.playlist_list_calls["PL1"] >= 3                      # 2 failures + at least 1 success

    state = app.load_state(st.state)
    assert state["playlist"]["id"] == "PL1"                       # state.json keeps the same ID

    # Re-running apply must not re-add anything or create a second playlist (idempotent resume).
    res2 = app.run_apply(gw_w, st, approve=outcome.plan_id)
    assert res2.inserted == 0 and len(yt.playlists_meta) == 1


def test_apply_reports_genuine_missing_playlist_without_recreating(tmp_path=TMP / "_t11"):
    """A playlist ID recorded in state.json that never existed (or was actually deleted) must, after
    the bounded retries are exhausted, be reported as a clear, actionable error -- and must NOT cause
    a replacement playlist to be created, and must NOT change the ID recorded in state.json."""
    st = fresh_settings(tmp_path)
    yt = FakeYouTube()
    gw = app.YouTubeGateway(yt, allow_writes=False, sleep=lambda s: None)
    outcome = app.run_scan(gw, st)

    # Simulate a prior run that recorded a playlist ID which was never actually created on YouTube
    # (e.g. the user deleted it, or it was lost) -- state.json already has this ID, same shape as the
    # bug report.
    app.write_json(st.state, {"version": 1, "playlist": {"id": "PLghost", "title": "Chronological Archive",
                                                          "privacy": "private", "created_at": app.now_iso()},
                              "processed": {}, "failed": {}, "runs": [], "channel_id": "UCtest123"})

    gw_w = app.YouTubeGateway(yt, allow_writes=True, sleep=lambda s: None)
    try:
        app.run_apply(gw_w, st, approve=outcome.plan_id)
        assert False, "should have raised SetupError"
    except app.SetupError as exc:
        msg = str(exc)
        assert "PLghost" in msg and "no replacement playlist was created" in msg

    assert yt.playlists_meta == {}                                 # no replacement playlist was created
    assert yt.playlist_list_calls["PLghost"] == app.PLAYLIST_LOOKUP_RETRIES + 1   # bounded, not infinite
    state = app.load_state(st.state)
    assert state["playlist"]["id"] == "PLghost"                    # state.json's ID was left untouched


def test_cli_sync_auto_is_refused_and_writes_nothing(tmp_path=TMP / "_t8"):
    """`sync --auto` (apply without approval) was removed: it must refuse and touch nothing."""
    import unittest.mock as mock
    st = fresh_settings(tmp_path)
    yt = FakeYouTube()

    def fake_connect(settings, *, write, no_browser=False, delay=0.5):
        return app.YouTubeGateway(yt, allow_writes=write, sleep=lambda s: None)

    with mock.patch.object(app, "connect", fake_connect):
        rc = app.main(["sync", "--auto", "--data-dir", str(st.data_dir), "--secrets-dir", str(st.secrets_dir)])
        assert rc == app.EXIT_SETUP
        assert yt.writes == [] and yt.playlist == {}
        rc = app.main(["sync", "--data-dir", str(st.data_dir), "--secrets-dir", str(st.secrets_dir)])   # dry run
        assert rc == app.EXIT_OK
    assert yt.writes == [] and yt.playlist == {}


if __name__ == "__main__":
    tests = [f for name, f in list(globals().items()) if name.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception as e:
            failed += 1
            import traceback
            print(f"FAIL {t.__name__}: {e}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
