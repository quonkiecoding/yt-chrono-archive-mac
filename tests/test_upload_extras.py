"""Offline tests for the uploader's extra safety: content fingerprints (a renamed copy is never sent twice), sidecar
<stem>.txt descriptions, and --max-mbps. A fake YouTube; no network."""
import datetime as dt
import os
import csv
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import yt_chrono_archive as app
from test_integration import FakeResource, fresh_settings
from test_upload import FakeInsert, FakeUploadYouTube, age



def mk(folder: Path, name: str, data: bytes) -> Path:
    p = folder / name
    p.write_bytes(data)
    age(p)
    return p


def gateway(yt, sleeps=None):
    return app.YouTubeGateway(yt, allow_writes=True, sleep=(sleeps.append if sleeps is not None else (lambda s: None)))


def env(tmp_path):
    st = fresh_settings(tmp_path / "s")
    folder = tmp_path / "v"
    folder.mkdir()
    return st, folder


def upload_all(st, folder, gw, **kw):
    plan = app.run_upload_scan(st, folder)
    return app.run_upload(gw, st, approve=plan["plan_id"], **kw)


DATA = bytes(range(256)) * 40


# ================================================================================ 1. content fingerprint
def test_fingerprint_is_size_plus_head_and_tail_and_ignores_the_name(tmp_path):
    a, b = tmp_path / "a.mp4", tmp_path / "renamed.mov"
    a.write_bytes(DATA)
    b.write_bytes(DATA)
    assert app.content_fingerprint(a) == app.content_fingerprint(b)
    assert app.content_fingerprint(a).startswith(f"{len(DATA)}:")
    big = bytearray(b"\x01" * (3 * 1024 * 1024))
    (tmp_path / "big").write_bytes(bytes(big))
    base = app.content_fingerprint(tmp_path / "big")
    big[1_500_000] ^= 0xFF                                      # middle byte: outside the first and last 1 MB
    (tmp_path / "mid").write_bytes(bytes(big))
    assert app.content_fingerprint(tmp_path / "mid") == base
    big[-1] ^= 0xFF                                             # last byte
    (tmp_path / "tail").write_bytes(bytes(big))
    assert app.content_fingerprint(tmp_path / "tail") != base
    (tmp_path / "short").write_bytes(bytes(big)[:-1])           # a different size never matches
    assert app.content_fingerprint(tmp_path / "short") != app.content_fingerprint(tmp_path / "tail")


def test_renamed_copy_is_held_back_and_the_flag_releases_it(tmp_path, capsys):
    st, folder = env(tmp_path)
    mk(folder, "2026-01-01 original.mp4", DATA)
    yt = FakeUploadYouTube()
    gw = gateway(yt)
    assert upload_all(st, folder, gw).uploaded == 1
    rec = next(iter(app.load_upload_state(st.upload_state)["uploaded"].values()))
    assert rec["fingerprint"] == app.content_fingerprint(folder / "uploaded" / "2026-01-01 original.mp4")
    assert rec["name"] == "2026-01-01 original.mp4"

    renamed = mk(folder, "2026-02-02 renamed copy.mp4", DATA)
    capsys.readouterr()
    res = upload_all(st, folder, gw)
    text = capsys.readouterr().out
    assert res.uploaded == 0 and res.held_content == 1 and len(yt.uploaded) == 1
    assert "Same content as 2026-01-01 original.mp4 uploaded" in text and "--allow-duplicate-content" in text
    assert renamed.exists()                                     # never moved, never deleted

    res = upload_all(st, folder, gw, allow_duplicate_content=True)
    assert res.uploaded == 1 and res.held_content == 0 and len(yt.uploaded) == 2


def test_two_identical_files_in_one_run_only_send_the_first(tmp_path):
    st, folder = env(tmp_path)
    mk(folder, "2026-01-01 first.mp4", DATA)
    mk(folder, "2026-01-02 second.mp4", DATA)
    yt = FakeUploadYouTube()
    res = upload_all(st, folder, gateway(yt))
    assert res.uploaded == 1 and res.held_content == 1 and len(yt.uploaded) == 1
    assert res.remaining == 0


def test_a_held_file_does_not_use_up_the_daily_cap(tmp_path):
    st, folder = env(tmp_path)
    mk(folder, "2026-01-01 first.mp4", DATA)
    mk(folder, "2026-01-02 second.mp4", DATA)
    upload_all(st, folder, gateway(FakeUploadYouTube()))
    assert app.uploads_today(app.load_upload_state(st.upload_state)) == 1


def test_files_already_in_uploaded_folder_are_compared_size_first(tmp_path, monkeypatch, capsys):
    st, folder = env(tmp_path)
    (folder / "uploaded").mkdir()
    (folder / "uploaded" / "2025-12-31 old upload.mp4").write_bytes(DATA)          # from before fingerprints existed
    (folder / "uploaded" / "2025-12-30 other size.mp4").write_bytes(b"zz" * 123)   # different size: never hashed
    mk(folder, "2026-03-03 new name.mp4", DATA)
    hashed = []
    real = app.content_fingerprint
    monkeypatch.setattr(app, "content_fingerprint", lambda p: (hashed.append(Path(p).name), real(p))[1])
    yt = FakeUploadYouTube()
    res = upload_all(st, folder, gateway(yt))
    assert res.uploaded == 0 and res.held_content == 1 and not yt.uploaded
    assert "Same content as 2025-12-31 old upload.mp4" in capsys.readouterr().out
    assert "2025-12-30 other size.mp4" not in hashed and "2025-12-31 old upload.mp4" in hashed


def test_old_state_and_old_log_without_the_column_still_load_and_get_upgraded(tmp_path):
    st, folder = env(tmp_path)
    st.data_dir.mkdir(parents=True, exist_ok=True)
    old_state = {"version": 1, "count": {"day": "", "attempts": 0},
                 "uploaded": {"x.mp4|5|1": {"video_id": "OLD1", "title": "x", "at": "2025-01-01T00:00:00+00:00",
                                            "moved_to": ""}}, "failed": {}, "inflight": {}, "blocked_until": "", "runs": []}
    st.upload_state.write_text(json.dumps(old_state), encoding="utf-8")
    st.upload_log.write_text("uploaded_at,file,title,video_id,url,size_bytes,privacy,moved_to\n"
                             "2025-01-01T00:00:00,x.mp4,x,OLD1,https://youtu.be/OLD1,5,private,\n", encoding="utf-8")
    assert "fingerprint" not in app.load_upload_state(st.upload_state)["uploaded"]["x.mp4|5|1"]
    mk(folder, "2026-01-01 new.mp4", DATA)
    assert upload_all(st, folder, gateway(FakeUploadYouTube())).uploaded == 1
    with open(st.upload_log, newline="", encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
        fh.seek(0)
        header = next(csv.reader(fh))
    assert header[-1] == "fingerprint" and header[:8] == app.UPLOAD_LOG_HEADER[:8]
    assert [r["video_id"] for r in rows][0] == "OLD1" and rows[0]["fingerprint"] == ""
    assert rows[1]["fingerprint"] == app.content_fingerprint(folder / "uploaded" / "2026-01-01 new.mp4")
    assert app.load_upload_state(st.upload_state)["uploaded"]["x.mp4|5|1"]["video_id"] == "OLD1"


def test_a_locked_log_file_never_interrupts_the_upload(tmp_path, monkeypatch):
    st, folder = env(tmp_path)
    mk(folder, "2026-01-01 a.mp4", DATA)
    monkeypatch.setattr(app, "atomic_write", lambda *a, **k: (_ for _ in ()).throw(PermissionError("locked")))
    st.data_dir.mkdir(parents=True, exist_ok=True)
    st.upload_log.write_text("uploaded_at,file\n", encoding="utf-8")
    real_open = open

    def refuse_append(path, mode="r", *a, **k):
        if str(path) == str(st.upload_log) and "a" in mode:
            raise PermissionError("locked")
        return real_open(path, mode, *a, **k)
    monkeypatch.setattr("builtins.open", refuse_append)
    app.append_upload_log(st, ["t", "f", "t", "v", "u", 1, "private", ""], "fp")   # must not raise


def test_cli_accepts_the_new_upload_flags():
    args = app.build_parser().parse_args(["upload", "--approve", "abc", "--allow-duplicate-content", "--max-mbps", "2.5"])
    assert args.allow_duplicate_content is True and args.max_mbps == 2.5
    args = app.build_parser().parse_args(["upload", "--approve", "abc"])
    assert args.allow_duplicate_content is False and args.max_mbps == 0.0


# ================================================================================ 2. sidecar descriptions
def test_read_sidecar_cleans_and_caps_the_text(tmp_path):
    v = tmp_path / "2026-01-01 trip.mp4"
    assert app.read_sidecar(v) is None
    (tmp_path / "2026-01-01 trip.txt").write_text("\n  Caf\u00e9 <b>trip</b> \u2013 day 1  \n\n", encoding="utf-8")
    assert app.read_sidecar(v) == "Caf\u00e9 btrip/b \u2013 day 1"
    (tmp_path / "2026-01-01 trip.txt").write_text("a" * 6000, encoding="utf-8")
    assert len(app.read_sidecar(v)) == app.UPLOAD_DESC_MAX == 5000


def test_scan_shows_the_description_and_writes_it_to_the_plan(tmp_path, capsys):
    st, folder = env(tmp_path)
    mk(folder, "2026-01-01 with text.mp4", DATA)
    mk(folder, "2026-01-02 without.mp4", DATA + b"1")
    (folder / "2026-01-01 with text.txt").write_text("Holiday in the Ardennes\nsecond line", encoding="utf-8")
    plan = app.run_upload_scan(st, folder)
    text = capsys.readouterr().out
    assert "description from 2026-01-01 with text.txt (35 characters): Holiday in the Ardennes" in text
    withs, without = plan["files"]
    assert withs["description"] == "Holiday in the Ardennes\nsecond line"
    assert withs["description_sha256"] == hashlib.sha256(withs["description"].encode()).hexdigest()
    assert "description" not in without and "description_sha256" not in without       # old shape when no sidecar
    assert app.load_upload_plan(st.upload_plan)["plan_id"] == plan["plan_id"]


def test_plan_id_is_unchanged_without_a_sidecar_and_changes_with_one(tmp_path):
    st, folder = env(tmp_path)
    mk(folder, "2026-01-01 a.mp4", DATA)
    plan = app.run_upload_scan(st, folder)
    f = plan["files"][0]
    old_format = json.dumps([str(folder.resolve()), "private", "default",
                             [[f["name"], f["size"], f["mtime_ns"], f["title"]]]], ensure_ascii=False,
                            separators=(",", ":"))
    assert plan["plan_id"] == hashlib.sha256(old_format.encode("utf-8")).hexdigest()[:12]
    (folder / "2026-01-01 a.txt").write_text("first", encoding="utf-8")
    with_side = app.run_upload_scan(st, folder)["plan_id"]
    assert with_side != plan["plan_id"]
    (folder / "2026-01-01 a.txt").write_text("second", encoding="utf-8")
    assert app.run_upload_scan(st, folder)["plan_id"] not in (plan["plan_id"], with_side)


def test_the_description_is_sent_with_the_video(tmp_path):
    st, folder = env(tmp_path)
    mk(folder, "2026-01-01 a.mp4", DATA)
    (folder / "2026-01-01 a.txt").write_text("Hello <world>", encoding="utf-8")
    yt = FakeUploadYouTube()
    assert upload_all(st, folder, gateway(yt)).uploaded == 1
    assert yt.uploaded[0]["snippet"]["description"] == "Hello world\n\n" + app.UPLOAD_FOOTER


def test_a_sidecar_edited_after_the_dry_run_invalidates_the_approval(tmp_path, capsys):
    st, folder = env(tmp_path)
    mk(folder, "2026-01-01 edited.mp4", DATA)
    mk(folder, "2026-01-02 added.mp4", DATA + b"1")
    mk(folder, "2026-01-03 removed.mp4", DATA + b"22")
    mk(folder, "2026-01-04 untouched.mp4", DATA + b"333")
    for stem in ("edited", "removed", "untouched"):
        day = {"edited": "01", "removed": "03", "untouched": "04"}[stem]
        (folder / f"2026-01-{day} {stem}.txt").write_text("v1", encoding="utf-8")
    plan = app.run_upload_scan(st, folder)
    (folder / "2026-01-01 edited.txt").write_text("v2", encoding="utf-8")                 # edited
    (folder / "2026-01-02 added.txt").write_text("new", encoding="utf-8")                 # appeared
    (folder / "2026-01-03 removed.txt").unlink()                                         # disappeared
    yt = FakeUploadYouTube()
    capsys.readouterr()
    res = app.run_upload(gateway(yt), st, approve=plan["plan_id"])
    text = capsys.readouterr().out
    assert res.uploaded == 1 and [b["snippet"]["title"] for b in yt.uploaded] == ["2026 01 04 untouched"]
    assert text.count("description file") == 3 and "changed, appeared or disappeared" in text
    for name in ("2026-01-01 edited.mp4", "2026-01-02 added.mp4", "2026-01-03 removed.mp4"):
        assert (folder / name).exists()                                                  # still waiting, untouched


def test_a_tampered_description_in_the_plan_file_is_refused(tmp_path):
    st, folder = env(tmp_path)
    mk(folder, "2026-01-01 a.mp4", DATA)
    (folder / "2026-01-01 a.txt").write_text("approved text", encoding="utf-8")
    app.run_upload_scan(st, folder)
    plan = json.loads(st.upload_plan.read_text(encoding="utf-8"))
    plan["files"][0]["description"] = "something else"
    st.upload_plan.write_text(json.dumps(plan), encoding="utf-8")
    with pytest.raises(app.SetupError):
        app.load_upload_plan(st.upload_plan)


def test_the_txt_moves_with_the_video_and_never_overwrites_or_deletes(tmp_path):
    st, folder = env(tmp_path)
    (folder / "uploaded").mkdir()
    (folder / "uploaded" / "2026-01-01 a.txt").write_text("OLD NOTES", encoding="utf-8")
    mk(folder, "2026-01-01 a.mp4", DATA)
    (folder / "2026-01-01 a.txt").write_text("NEW NOTES", encoding="utf-8")
    assert upload_all(st, folder, gateway(FakeUploadYouTube())).uploaded == 1
    assert (folder / "uploaded" / "2026-01-01 a.txt").read_text(encoding="utf-8") == "OLD NOTES"
    assert (folder / "uploaded" / "2026-01-01 a (2).txt").read_text(encoding="utf-8") == "NEW NOTES"
    assert not (folder / "2026-01-01 a.txt").exists() and not (folder / "2026-01-01 a.mp4").exists()


def test_a_shared_sidecar_stays_until_its_last_video_is_moved(tmp_path):
    folder = tmp_path / "v"
    folder.mkdir()
    (folder / "clip.mp4").write_bytes(b"1")
    (folder / "clip.mov").write_bytes(b"2")
    (folder / "clip.txt").write_text("shared", encoding="utf-8")
    assert app.move_video_to_uploaded(folder, "clip.mp4") is not None
    assert (folder / "clip.txt").exists()
    assert app.move_video_to_uploaded(folder, "clip.mov") is not None
    assert not (folder / "clip.txt").exists() and (folder / "uploaded" / "clip.txt").exists()


# ================================================================================ 3. --max-mbps
class SlowInsert(FakeInsert):
    """FakeInsert that also reports resumable_progress like googleapiclient's request does."""

    def __init__(self, yt, body, size):
        super().__init__(yt, body)
        self.size, self.resumable_progress = size, 0

    def next_chunk(self):
        status, response = super().next_chunk()
        self.resumable_progress = self.size if response is not None else int(self.size * self.step / 3)
        return status, response


class SlowYouTube(FakeUploadYouTube):
    def videos(self):
        yt, listing = self, FakeResource(list=self._videos_list)

        class Videos:
            list = staticmethod(listing.list)

            @staticmethod
            def insert(part, body, media_body):
                return SlowInsert(yt, body, media_body.size())
        return Videos


def test_max_mbps_paces_the_chunks_through_the_gateway_sleep(tmp_path):
    f = tmp_path / "v.mp4"
    f.write_bytes(b"x" * 3_000_000)                     # 3 chunks of 1,000,000 bytes in the fake
    sleeps: list = []
    gw = gateway(SlowYouTube(), sleeps)
    assert gw.upload_video(f, title="t", max_mbps=8.0).startswith("vid")       # 8 Mbit/s = 1,000,000 bytes/s
    waits = [x for x in sleeps if x > 0]
    assert 2.8 < sum(waits) <= 3.0 and max(waits) <= 1.0                       # about 3 s, in slices of <= 1 s
    sleeps.clear()
    gateway(SlowYouTube(), sleeps).upload_video(f, title="t2", max_mbps=0)      # 0 = unlimited: no pacing at all
    assert [x for x in sleeps if x > 0] == []
    assert 0 in sleeps                                                          # the per-chunk Stop check remains


def test_max_mbps_slower_limit_waits_longer(tmp_path):
    f = tmp_path / "v.mp4"
    f.write_bytes(b"x" * 3_000_000)
    total = {}
    for mbps in (4.0, 16.0):
        sleeps: list = []
        gateway(SlowYouTube(), sleeps).upload_video(f, title=f"t{mbps}", max_mbps=mbps)
        total[mbps] = sum(x for x in sleeps if x > 0)
    assert total[4.0] == pytest.approx(total[16.0] * 4, rel=0.05)


def test_stop_during_a_throttle_wait_stops_the_upload(tmp_path):
    f = tmp_path / "v.mp4"
    f.write_bytes(b"x" * 3_000_000)

    def stop_now(seconds):
        if seconds > 0:
            raise KeyboardInterrupt()                    # what the app's Stop button does from its sleep
    gw = app.YouTubeGateway(SlowYouTube(), allow_writes=True, sleep=stop_now)
    with pytest.raises(KeyboardInterrupt):
        gw.upload_video(f, title="t", max_mbps=1.0)


def test_run_upload_passes_max_mbps_to_the_gateway(tmp_path):
    st, folder = env(tmp_path)
    mk(folder, "2026-01-01 a.mp4", DATA)
    seen = []
    gw = gateway(FakeUploadYouTube())
    orig = gw.upload_video
    gw.upload_video = lambda *a, **k: (seen.append(k.get("max_mbps")), orig(*a, **k))[1]
    upload_all(st, folder, gw, max_mbps=3.5)
    assert seen == [3.5]
    seen.clear()
    mk(folder, "2026-01-02 b.mp4", DATA + b"1")
    upload_all(st, folder, gw, max_mbps=-2)               # nonsense is treated as unlimited
    assert seen == [0.0]


def test_footer_is_added_and_stays_within_youtubes_limit():
    assert app.final_description("") == app.UPLOAD_FOOTER
    long = app.final_description("\u00e9" * 5000)
    assert long.endswith(app.UPLOAD_FOOTER) and len(long.encode("utf-8")) <= app.UPLOAD_DESC_MAX


def test_a_typed_description_is_part_of_the_approval():
    ids = {app.compute_upload_plan_id("f", "private", "default", [], d) for d in ("", "one", "two")}
    assert len(ids) == 3


def test_titles_from_modified_date_leave_the_files_alone(tmp_path):
    for name in ("b.mp4", "a.mp4"):
        (tmp_path / name).write_bytes(b"x")
        os.utime(tmp_path / name, (1_700_000_000, 1_700_000_000))
    stamp = dt.datetime.fromtimestamp(1_700_000_000).strftime("%Y %m %d %H %M %S")
    items = app.scan_upload_folder(tmp_path, from_modified=True)
    assert [i.title for i in items] == [stamp, stamp + " (2)"]
    assert all(not i.warning for i in items)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.mp4", "b.mp4"]
