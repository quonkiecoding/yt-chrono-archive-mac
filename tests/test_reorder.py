"""Offline tests for the reorder engine (pure logic, no API, no files)."""
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import yt_chrono_archive as app

L = app.LiveItem


def live(*vids):
    return [L(v, f"i-{v}") for v in vids]


def run_naive(live_items, ops):
    """Independent executor of the ops with the documented semantics ('to_position' = final 0-based index)."""
    lst = [(it.video_id, it.item_id) for it in live_items]
    for op in ops:
        if op["op"] == "insert":
            row = (op["video_id"], f"new:{op['video_id']}")
            lst.append(row) if op["append"] else lst.insert(op["to_position"], row)
        elif op["op"] == "move":
            idx = next(i for i, r in enumerate(lst) if r[1] == op["item_id"])
            assert idx == op["from_position"]
            lst.insert(op["to_position"], lst.pop(idx))
        else:
            idx = next(i for i, r in enumerate(lst) if r[1] == op["item_id"])
            assert idx == op["from_position"]
            lst.pop(idx)
    return lst


def test_lis_basic_and_deterministic():
    assert app.longest_increasing_subsequence([]) == []
    assert app.longest_increasing_subsequence([5]) == [0]
    seq = [3, 1, 2, 5, 4, 6]
    idx = app.longest_increasing_subsequence(seq)
    assert len(idx) == 4 and [seq[i] for i in idx] == sorted(seq[i] for i in idx)
    assert idx == app.longest_increasing_subsequence(seq)


def test_new_older_video_is_inserted_in_the_middle_with_no_moves():
    target = ["a", "b", "c", "d"]                     # 'b' is a late-uploaded video from an older date
    ops, info = app.plan_operations(target, live("a", "c", "d"))
    assert ops == [{"op": "insert", "video_id": "b", "to_position": 1, "append": False}]


def test_new_newest_video_is_appended_without_a_position():
    ops, _ = app.plan_operations(["a", "b", "c"], live("a", "b"))
    assert ops == [{"op": "insert", "video_id": "c", "to_position": 2, "append": True}]


def test_new_oldest_video_goes_to_position_zero():
    ops, _ = app.plan_operations(["a", "b", "c"], live("b", "c"))
    assert ops == [{"op": "insert", "video_id": "a", "to_position": 0, "append": False}]


def test_empty_playlist_is_filled_by_pure_appends():
    ops, _ = app.plan_operations(["a", "b", "c"], [])
    assert [o["video_id"] for o in ops] == ["a", "b", "c"] and all(o["append"] for o in ops)


def test_one_misplaced_video_needs_exactly_one_move():
    ops, info = app.plan_operations(["a", "b", "c", "d"], live("d", "a", "b", "c"))     # d belongs last
    assert len(ops) == 1 and ops[0]["op"] == "move" and ops[0]["video_id"] == "d"
    assert [r[0] for r in run_naive(live("d", "a", "b", "c"), ops)] == ["a", "b", "c", "d"]


def test_already_correct_playlist_needs_nothing():
    ops, _ = app.plan_operations(["a", "b", "c"], live("a", "b", "c"))
    assert ops == []


def test_unmanaged_items_are_never_touched():
    target = ["a", "b", "c"]
    lv = live("a", "x", "c", "y")                      # x, y are not eligible videos
    ops, _ = app.plan_operations(target, lv)
    res = run_naive(lv, ops)
    ids = [r[0] for r in res]
    assert [v for v in ids if v in target] == target
    assert ids.index("x") < ids.index("y") and {"x", "y"} <= set(ids)
    assert all(o["video_id"] not in ("x", "y") for o in ops)


def test_duplicates_kept_by_default_and_second_copy_deleted_on_request():
    lv = [L("a", "i-a"), L("b", "i-b"), L("a", "i-a2")]
    ops, _ = app.plan_operations(["a", "b"], lv)
    assert not [o for o in ops if o["op"] == "delete"]
    assert sorted(r[1] for r in run_naive(lv, ops)) == ["i-a", "i-a2", "i-b"]       # nothing lost, nothing added
    ops, _ = app.plan_operations(["a", "b"], lv, remove_duplicates=True)
    assert [(o["op"], o["item_id"]) for o in ops] == [("delete", "i-a2")]
    assert [r[0] for r in run_naive(lv, ops)] == ["a", "b"]


def test_target_with_repeated_video_is_refused():
    try:
        app.plan_operations(["a", "a"], [])
        assert False
    except app.SetupError:
        pass


def test_random_playlists_always_end_in_order_with_minimum_moves_and_no_loss():
    rng = random.Random(1234)
    for trial in range(400):
        n = rng.randint(0, 30)
        target = [f"v{i:02d}" for i in range(n)]
        present = [v for v in target if rng.random() < 0.7]
        rng.shuffle(present) if rng.random() < 0.6 else None
        lv = live(*present)
        for k in range(rng.randint(0, 3)):                                  # unmanaged items
            lv.insert(rng.randint(0, len(lv)), L(f"x{k}", f"i-x{k}"))
        if present and rng.random() < 0.3:                                  # a second copy, somewhere after the first
            first_idx = next(i for i, it in enumerate(lv) if it.video_id == present[0])
            lv.insert(rng.randint(first_idx + 1, len(lv)), L(present[0], "i-dup"))
        for remove in (False, True):
            ops, info = app.plan_operations(target, lv, remove_duplicates=remove)
            res = run_naive(lv, ops)
            managed_first = []
            for vid, iid in res:
                if vid in set(target) and iid != "i-dup" and vid not in managed_first:
                    managed_first.append(vid)
            assert managed_first == target, (trial, ops)
            before = {it.item_id for it in lv}
            after = {r[1] for r in res if not r[1].startswith("new:")}
            gone = {o["item_id"] for o in ops if o["op"] == "delete"}
            assert after == before - gone                                     # no item lost except deleted dups
            # minimum number of moves = present - longest correctly ordered run
            first_seen = [it.video_id for i, it in enumerate(lv) if it.video_id in set(target)
                          and it.item_id != "i-dup"]
            ranks = [target.index(v) for v in first_seen]
            want_moves = len(ranks) - len(app.longest_increasing_subsequence(ranks))
            assert sum(o["op"] == "move" for o in ops) <= want_moves
            assert sum(o["op"] == "insert" for o in ops) == len(set(target) - set(first_seen))
            # every prefix of the ops keeps all original items
            for cut in range(len(ops) + 1):
                part = run_naive(lv, ops[:cut])
                assert {r[1] for r in part if not r[1].startswith("new:")} >= before - gone - {
                    o["item_id"] for o in ops[cut:] if o["op"] == "delete"}


def test_plan_is_deterministic():
    lv = live("c", "a", "e", "b")
    t = ["a", "b", "c", "d", "e"]
    assert app.plan_operations(t, lv)[0] == app.plan_operations(t, lv)[0]


def entry(vid, date, title=None):
    return {"video_id": vid, "title": title or f"{date.replace('-', ' ')} {vid}", "title_date": date}


def test_analyze_separates_wrong_position_from_merely_shifted():
    entries = [entry("a", "2020-01-01"), entry("n", "2020-06-01"), entry("b", "2021-01-01"),
               entry("c", "2022-01-01"), entry("d", "2023-01-01")]
    an = app.analyze_playlist(entries, live("a", "b", "d", "c"), playlist_id="PL", privacy="private")
    assert [a["video_id"] for a in an.to_add] == ["n"] and an.to_add[0]["target_position"] == 2
    assert len(an.misplaced) == 1                                     # only one of c/d is really misplaced
    assert an.in_order == 3 and an.shifted >= 1                       # b (at least) just shifts down one place
    assert len(an.ops) == 2 and an.privacy == "private"


def test_analyze_reports_duplicates_and_unmanaged():
    entries = [entry("a", "2020-01-01")]
    lv = [L("a", "i1"), L("zzz", "i2"), L("a", "i3")]
    an = app.analyze_playlist(entries, lv, playlist_id="PL")
    assert [d["video_id"] for d in an.duplicates] == ["a"] and an.duplicates[0]["copies"] == 2
    assert [u["video_id"] for u in an.unmanaged] == ["zzz"]


def test_plan_id_unchanged_format_and_deletion_is_part_of_the_approval():
    plain = app.compute_plan_id("c", "T", ["a", "b"])
    assert plain == app.compute_plan_id("c", "T", ["a", "b"], False)
    assert plain != app.compute_plan_id("c", "T", ["a", "b"], True)    # approving a plan never approves deletions


def test_compare_playlist_counts_misordered_and_unmanaged_without_calling_it_a_problem():
    r = app.compare_playlist(["a", "b", "c"], set(), ["b", "a", "zzz"], {"a": "1", "b": "2", "c": "3"})
    assert r["misordered_count"] == 1 and r["unmanaged_count"] == 1 and r["consistent"] and not r["complete"]
    r = app.compare_playlist(["a", "b"], set(), ["a", "a", "b"], {})
    assert not r["consistent"] and r["problems"]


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
