import threading
import json
import time
import urllib.error
from datetime import datetime

import pytest

from showroom_keeper import listing, research, sweep
from showroom_keeper.config import Config, apply_settings, save_settings
from showroom_keeper.gifts import record_gift
from showroom_keeper import research_store
from showroom_keeper.research_store import Store
from showroom_keeper.status import JST

NOW = time.time()


def http_error(code):
    return urllib.error.HTTPError("https://www.showroom-live.com/api", code, "error", {}, None)


class FakeTime:
    """sleep すると進む時計 (問い合わせの間隔を確かめる)。"""

    def __init__(self):
        self.now = 0.0
        self.waits = []

    def sleep(self, s):
        self.waits.append(s)
        self.now += s

    def clock(self):
        return self.now


def throttle(gap=1.0):
    t = FakeTime()
    return research.Throttle(gap, sleep=t.sleep, clock=t.clock), t


class FakeShowroom:
    """SHOWROOM の代わり。support (応援ルーム, room_id 1) と other (room_id 2) の 2 ルーム。"""

    def __init__(self, fail=()):
        self.calls = []
        self.fail = set(fail)

    def __call__(self, path):
        self.calls.append(path)
        if path in self.fail:
            raise http_error(503)
        if path == "/api/room/status?room_url_key=support":
            return {"room_id": 1, "room_name": "応援ルーム"}
        if path == "/api/room/status?room_url_key=other":
            return {"room_id": 2, "room_name": "ほかのルーム"}
        if path.startswith("/api/live/summary_ranking?room_id=1"):
            return {"ranking": [{"user_id": 10, "name": "ファン", "point": 5000, "visit_count": 30, "rank": 1}]}
        if path.startswith("/api/live/summary_ranking?room_id=2"):
            return {"ranking": [{"user_id": 10, "name": "ファン", "point": 800, "visit_count": 3, "rank": 2},
                                {"user_id": 20, "name": "大口", "point": 90000, "visit_count": 50, "rank": 1}]}
        if path == "/api/rooms/1/past_events?page=1":
            return {"events": [{"event_id": 100, "event_name": "秋のイベント", "started_at": NOW - 9 * 86400,
                                "ended_at": NOW - 7 * 86400, "event_type": "quest", "show_ranking": 1}], "next_page": None}
        if path == "/api/rooms/2/past_events?page=1":
            return {"events": [{"event_id": 100, "event_name": "秋のイベント", "started_at": NOW - 9 * 86400,
                                "ended_at": NOW - 7 * 86400, "event_type": "quest", "show_ranking": 1},
                               {"event_id": 101, "event_name": "順位なし", "show_ranking": 0, "ended_at": NOW - 86400},
                               {"event_id": 102, "event_name": "去年", "show_ranking": 1, "ended_at": NOW - 300 * 86400}],
                    "next_page": None}
        if path.startswith("/api/room/event_and_support?room_id=1"):
            return {"event": {"event_id": 200, "event_name": "開催中", "event_url": "https://www.showroom-live.com/event/now_ev",
                              "started_at": NOW - 86400, "ended_at": NOW + 86400, "show_ranking": 1}}
        if path.startswith("/api/room/event_and_support?room_id=2"):
            return {"event": None}
        if path == "/api/event/contribution_ranking?event_id=100&room_id=1":
            return {"ranking": [{"user_id": 10, "name": "ファン", "point": 3000, "rank": 1}]}
        if path == "/api/event/contribution_ranking?event_id=100&room_id=2":
            return {"ranking": [{"user_id": 20, "name": "大口", "point": 40000, "rank": 1},
                                {"user_id": 30, "name": "イベントだけ", "point": 700, "rank": 2},
                                {"user_id": 40, "name": "退会済みユーザー", "point": 500, "rank": 3}]}
        if path == "/api/event/contribution_ranking?event_id=102&room_id=2":
            return {"ranking": [{"user_id": 20, "name": "大口", "point": 5000, "rank": 1}]}
        if path == "/api/event/contribution_ranking?event_id=200&room_id=1":
            return {"ranking": [{"user_id": 10, "name": "ファン", "point": 100, "rank": 1}]}
        raise AssertionError(f"想定していない問い合わせ: {path}")


@pytest.fixture(autouse=True)
def fresh_caches(monkeypatch):
    monkeypatch.setattr(listing, "_names_cache", None)
    monkeypatch.setattr(listing, "_file_cache", {})
    monkeypatch.setattr(listing, "gift_catalog", lambda state_dir, rooms=None: {5: {"gift_name": "花", "point": 100, "free": False}})
    research.forget_analysis()


@pytest.fixture
def collected(tmp_path):
    get = FakeShowroom()
    th, t = throttle()
    result = research.Collector(tmp_path, get=get, throttle=th).collect(["support", "other"])
    return tmp_path, get, t.waits, result


def quiet_throttle():
    return research.Throttle(0, sleep=lambda s: None)


def test_collect_rooms_with_gaps_between_requests(collected):
    tmp_path, get, waits, result = collected
    assert result == {"rooms": 2, "events": 4, "requests": len(get.calls), "failures": 0}
    assert waits == [1.0] * (len(get.calls) - 1)  # 問い合わせの間は必ず空ける
    assert not any("event_id=101" in c for c in get.calls)  # 順位を公開していないイベントは取らない
    assert any("event_id=102" in c for c in get.calls)  # 古いイベントも取る (ギフトの量の移り変わりを見るため)
    rooms = research.load_rooms(tmp_path, ["support", "other"])
    assert rooms["support"]["events"][0] == {"event_id": 200, "name": "開催中", "key": "now_ev", "start": NOW - 86400,
                                             "end": NOW + 86400, "type": None, "show_ranking": True, "current": True}
    assert {r["user_id"]: r["visits"] for r in rooms["other"]["cumulative"]} == {20: 50, 10: 3}
    st = research.status(tmp_path, ["support", "other", "unknown"])
    assert [(r["name"], r["cumulative"], r["events"], r["rankings"]) for r in st] == [
        ("応援ルーム", 1, 2, 2), ("ほかのルーム", 2, 3, 2), ("unknown", 0, 0, 0)]


def test_finished_events_are_not_fetched_again(collected):
    tmp_path, get, _, _ = collected
    again = FakeShowroom()
    research.Collector(tmp_path, get=again, throttle=quiet_throttle()).collect(["support", "other"], force=True)
    assert not any("event_id=100" in c for c in again.calls)  # 終わったイベントは取り直さない
    assert any("event_id=200" in c for c in again.calls)  # 開催中のイベントは取り直す
    assert not any("room/status" in c for c in again.calls)  # room_id は覚えている
    quiet = FakeShowroom()
    research.Collector(tmp_path, get=quiet, throttle=quiet_throttle()).collect(["support", "other"])
    assert quiet.calls == []  # 取ったばかりなら問い合わせない


def test_refetching_a_ranking_replaces_the_points(collected):
    tmp_path, _, _, _ = collected
    with Store(tmp_path) as s:
        s.set_contributions(200, 1, [{"user_id": 10, "name": "ファン", "point": 250, "rank": 1}], NOW, False)
        assert s.scalar("SELECT events FROM user_room WHERE user_id=10 AND room_id=1") == 3000 + 250  # 100 は引いて 250 を足す


def test_one_failed_ranking_does_not_stop_the_room(tmp_path):
    get = FakeShowroom(fail={"/api/event/contribution_ranking?event_id=100&room_id=1"})
    result = research.Collector(tmp_path, get=get, throttle=quiet_throttle()).collect(["support"])
    assert result["rooms"] == 1 and result["failures"] == 1
    assert any("event_id=200" in c for c in get.calls)  # 失敗したイベントの次も取る
    retry = FakeShowroom()
    research.Collector(tmp_path, get=retry, throttle=quiet_throttle()).collect(["support"])
    assert retry.calls == ["/api/event/contribution_ranking?event_id=100&room_id=1"]  # 失敗した分だけ取り直す


def test_throttle_backs_off_and_pauses():
    th, t = throttle()

    def busy(path):
        raise http_error(429)

    for _ in range(research.PAUSE_AFTER - 1):
        with pytest.raises(urllib.error.HTTPError):
            th.call(busy, "/x")
    assert th.gap == 16 and t.waits == [2, 4, 8]  # 失敗するたびに間隔を倍に広げる
    with pytest.raises(urllib.error.HTTPError):
        th.call(busy, "/x")
    assert th.state()["paused"] == pytest.approx(research.PAUSE, abs=1)  # 続けて失敗したら止める
    t.waits.clear()
    assert th.call(lambda p: {"ok": 1}, "/x") == {"ok": 1}
    assert t.waits == [pytest.approx(research.PAUSE)]  # 止めている間は待つ
    before = th.gap
    th.call(lambda p: {}, "/x")
    assert th.gap < before and th.errors == 0  # 成功すると間隔を少しずつ戻す
    with pytest.raises(urllib.error.HTTPError):
        th.call(lambda p: (_ for _ in ()).throw(http_error(404)), "/x")
    assert th.errors == 0  # 無いもの (404) は失敗に数えない


def test_throttle_pauses_longer_each_time_and_recovers(tmp_path):
    th, t = throttle()

    def busy(path):
        raise http_error(403)

    def pause():
        for _ in range(research.PAUSE_AFTER):
            with pytest.raises(urllib.error.HTTPError):
                th.call(busy, "/x")
        return th.state()

    assert pause()["paused"] == pytest.approx(research.PAUSE, abs=1)
    st = pause()  # 再開してすぐにまた止められたら、倍の時間止める
    assert st["paused"] == pytest.approx(2 * research.PAUSE, abs=60) and st["pauses"] == 2
    assert [x["count"] for x in st["pause_log"]] == [2, 1] and st["pause_log"][0]["why"] == "HTTP 403"
    for _ in range(4):
        st = pause()
    assert st["paused"] <= research.MAX_PAUSE + 1 and st["next_pause"] == research.MAX_PAUSE  # 上限まで
    for _ in range(research.RECOVER_AFTER):  # 続けて成功したら、1 時間に戻す
        th.call(lambda p: {}, "/x")
    assert th.state()["pauses"] == 0 and th.state()["next_pause"] == research.PAUSE


def test_throttle_keeps_pause_across_restart(tmp_path):
    """止めた回数と休みは、起動し直しても消えない (休んでいる時にマージで起動し直しても、すぐに問い合わせない)。"""
    wall = {"now": 1_000_000.0}
    t = FakeTime()
    th = research.Throttle(1.0, sleep=t.sleep, clock=t.clock, wall=lambda: wall["now"])
    th.keep(tmp_path)  # 残したものが無い時は何もしない
    assert th.state()["pauses"] == 0 and th.state()["paused"] == 0

    def busy(path):
        raise http_error(403)

    for _ in range(research.PAUSE_AFTER):
        with pytest.raises(urllib.error.HTTPError):
            th.call(busy, "/x")
    assert th.state()["paused"] == pytest.approx(research.PAUSE, abs=60)

    # 10 分後に起動し直した: 新しい Throttle (時計は 0 から) でも、残り約 50 分休み、次に止める時間は倍
    wall["now"] += 600
    t2 = FakeTime()
    th2 = research.Throttle(1.0, sleep=t2.sleep, clock=t2.clock, wall=lambda: wall["now"])
    th2.keep(tmp_path)
    st = th2.state()
    assert st["paused"] == pytest.approx(research.PAUSE - 600, abs=60)
    assert st["pauses"] == 1 and st["next_pause"] == 2 * research.PAUSE and st["pause_log"][0]["why"] == "HTTP 403"
    th2.call(lambda p: {}, "/x")
    assert t2.waits[0] == pytest.approx(research.PAUSE - 600, abs=60)  # 休みの残りを待ってから問い合わせる

    # 続けて成功して止める時間を戻したことも残る。休みの終わりを過ぎてから起動し直しても、休まない
    for _ in range(research.RECOVER_AFTER):
        th2.call(lambda p: {}, "/x")
    wall["now"] += 2 * research.PAUSE
    th3 = research.Throttle(1.0, sleep=lambda s: None, clock=lambda: 0.0, wall=lambda: wall["now"])
    th3.keep(tmp_path)
    assert th3.state()["pauses"] == 0 and th3.state()["paused"] == 0


def test_throttle_keep_ignores_broken_file(tmp_path):
    (tmp_path / research.THROTTLE_FILE).write_text("{こわれた", encoding="utf-8")
    th = research.Throttle(0, sleep=lambda s: None)
    th.keep(tmp_path)  # 読めなくても起動を止めない
    assert th.state()["pauses"] == 0 and th.state()["paused"] == 0
    (tmp_path / research.THROTTLE_FILE).write_text('{"pauses": "x", "until": []}', encoding="utf-8")
    th.keep(tmp_path)
    assert th.state()["paused"] == 0


def test_analyze_candidates_fans_and_similar_rooms(collected):
    tmp_path, _, _, _ = collected
    record_gift(tmp_path, "other", 9, {"t": 2, "u": 20, "ac": "大口", "g": 5, "n": 3, "created_at": NOW - 3600})
    r = research.analyze(tmp_path, ["support"])
    assert [c["user_id"] for c in r["candidates"]] == [20, 30]  # 応援ルームに送っていない人を、多い順に
    big = r["candidates"][0]
    assert big["other_points"] == 90000 and big["top_rooms"][0]["name"] == "ほかのルーム"
    assert big["event_count"] == 2 and big["best_rank"] == 1 and big["habits"]["times"] == 1
    assert big["sources"] == ["cumulative", "events", "recorded"]
    assert [f["user_id"] for f in r["fans"]] == [10] and r["fans"][0]["support_points"] == 5000
    assert r["similar"] == [{"key": "other", "name": "ほかのルーム", "gifters": 4, "shared": 1,
                             "overlap": 0.25, "candidates": 3}]  # 退会したユーザーも重なりの数には入れる
    assert r["support"] == [{"key": "support", "name": "応援ルーム", "gifters": 1}] and r["gifter_count"] == 4
    # 結果はしばらく使い回す (全ルーム分は重いので、そのたびに数え直さない)
    record_gift(tmp_path, "other", 9, {"t": 2, "u": 50, "ac": "新しい人", "g": 5, "n": 1, "created_at": NOW - 60})
    assert research.analyze(tmp_path, ["support"]) is r
    assert 50 in [c["user_id"] for c in research.analyze(tmp_path, ["support"], max_age=0)["candidates"]]


def test_analysis_reuses_each_gifters_summary_for_a_while(collected, monkeypatch):
    """数え直しても、人ごとのまとめ (見るルームに関係ない分) は SUMMARY_TTL 秒使い回し、読み直さない。
    見るルームを変えても、使い回した分から作った結果は、読み直して作ったものと同じ。"""
    tmp_path = collected[0]
    first = research.analyze(tmp_path, ["support"])
    seen = {g["user_id"] for kind in ("candidates", "fans", "signup_candidates") for g in first[kind]}
    read = []
    real = research._event_stats
    monkeypatch.setattr(research, "_event_stats", lambda s, uids: read.append(list(uids)) or real(s, uids))
    drop = {"analyzed_at", "base_at", "analysis_seconds", "view_seconds"}
    again = {k: v for k, v in research.analyze(tmp_path, ["other"], max_age=0).items() if k not in drop}
    assert len(read) == 1 and seen and not seen & set(read[0]) and again["fans"]
    monkeypatch.setattr(research, "SUMMARY_TTL", 0)  # 使い回さない
    fresh = {k: v for k, v in research.analyze(tmp_path, ["other"], max_age=0).items() if k not in drop}
    assert read[-1] and fresh == again


def test_analysis_does_not_wait_to_add_new_gift_records(collected, monkeypatch):
    """分析は、記録したギフトの新しい分をその場で足さず、裏の仕事 (catchup) に頼む
    (その場で足すと、収集の書き込みのうしろで順番を待つ。サーバーで 1 回目に開いた画面が 1,100 秒。2026-10-22 に Cursor が測った)。"""
    from showroom_keeper import catchup, explore

    tmp_path = collected[0]
    asked = []
    monkeypatch.setattr(catchup, "WAIT", False)
    monkeypatch.setattr(catchup, "soon", lambda d: asked.append(d) or False)
    monkeypatch.setattr(explore, "update_all_gift_senders", lambda *a: pytest.fail("その場で書き足した"))
    assert research.analyze(tmp_path, ["support"], max_age=0)["candidates"]
    assert asked


def test_recorded_only_rooms_are_counted(tmp_path):
    record_gift(tmp_path, "nowhere", 9, {"t": 2, "u": 70, "ac": "記録だけ", "g": 5, "n": 2, "created_at": NOW - 60})
    r = research.analyze(tmp_path, [])
    # 有料 200 pt (元 pt) は、累計ランキングの物差し (2.5 倍) で 500 pt としてくらべる
    assert [(c["user_id"], c["other_points"], c["top_rooms"][0]["key"]) for c in r["candidates"]] == [(70, 500, "nowhere")]


def test_ranked_points_scale_only_paid_gifts():
    assert research.ranked_points(1000, 0) == 2500 and research.ranked_points(1000, 1000) == 1000
    assert research.ranked_points(1000, 400) == 1900 and research.ranked_points(0, 0) == 0
    assert research.room_score({"cumulative": 2000, "events": 0, "recorded": 1000, "recorded_ranked": 2500}) == 2500


def test_gifter_detail_and_habits(collected):
    tmp_path, _, _, _ = collected
    for hours_ago in (1, 2, 26):
        record_gift(tmp_path, "other", 9, {"t": 2, "u": 20, "ac": "大口", "g": 5, "n": 1, "created_at": NOW - hours_ago * 3600})
    d = research.gifter_detail(tmp_path, "20", ["support"])
    assert d["found"] and [r["key"] for r in d["rooms"]] == ["other"]
    assert d["rooms"][0]["cumulative"] == 90000 and d["rooms"][0]["recorded"] == 300
    assert d["events"][0]["room_name"] == "ほかのルーム" and d["events"][0]["event"] == "秋のイベント"
    assert d["habits"]["times"] == 3 and d["habits"]["avg_point"] == 100
    assert sum(d["habits"]["hour"]) == 300 and len(d["habits"]["weekday"]) == 7
    assert research.gifter_detail(tmp_path, "999", [])["found"] is False
    with pytest.raises(ValueError):
        research.gifter_detail(tmp_path, "abc", [])


def test_cumulative_history_and_monthly_timeline(collected):
    tmp_path, _, _, _ = collected
    later = NOW + 40 * 86400
    with Store(tmp_path) as s:
        s.set_cumulative(2, [{"user_id": 20, "name": "大口", "point": 93000, "visits": 52, "rank": 1},
                             {"user_id": 10, "name": "ファン", "point": 800, "visits": 3, "rank": 2}], later)
        s.set_cumulative(2, [{"user_id": 20, "name": "大口", "point": 95000, "visits": 53, "rank": 1}], later + 86400)
        # ルームごとに 25 日以上空けて残す (すぐ後の取り直しは残さない)
        assert [tuple(r) for r in s.all("SELECT user_id, point FROM cumulative_history WHERE room_id=2 ORDER BY user_id, at")] == [
            (10, 800), (10, 800), (20, 90000), (20, 93000)]
    record_gift(tmp_path, "other", 9, {"t": 2, "u": 20, "ac": "大口", "g": 5, "n": 2, "created_at": NOW - 3600})
    t = research.gifter_detail(tmp_path, 20, ["support"])["timeline"]
    months = {m["month"]: m for m in t["months"]}
    month = lambda at: research._month(at)  # noqa: E731
    assert months[month(NOW - 7 * 86400)]["events"] == {"total": 40000, "rooms": {"other": 40000}}
    assert months[month(NOW - 300 * 86400)]["events"]["total"] == 5000  # 古いイベントの分も
    assert months[month(NOW - 3600)]["recorded"]["total"] == 200
    assert months[month(later)]["cumulative"]["total"] == 3000  # 取り直した間に増えた分
    assert t["rooms"] == ["other"] and t["names"] == {"other": "ほかのルーム"}
    keys = [m["month"] for m in t["months"]]
    assert keys == sorted(keys) and len(keys) >= 11  # 送っていない月も並べる
    assert research.gifter_detail(tmp_path, 30, [])["timeline"]["months"][0]["events"]["total"] == 700


def test_signup_is_estimated_from_user_id_order():
    jan = lambda y: datetime(y, 1, 1, tzinfo=JST).timestamp()  # noqa: E731
    # ID 500 が 2020 年、ID 900 が 2022 年に初めて分かった (間の ID はその間に登録した)
    sg = research._Signup([[500, jan(2020)], [900, jan(2022)]])
    assert sg.at(700) == jan(2022) and sg.at(901) is None  # 遅くとも
    est, before, after = sg.guess(700)
    assert (before, after) == (jan(2020), jan(2022)) and est == jan(2020) + (jan(2022) - jan(2020)) / 2
    assert sg.guess(500)[0] == jan(2020) and sg.guess(901) is None
    assert sg.guess(1)[1] == research.SHOWROOM_START
    years = sg.years()
    assert years[0][0] == 2022 and years[-1][0] == 2013
    # 年ごとの ID の範囲はすき間なく続き、どの ID の推測もその年に入る
    assert years[-1][1] == 1 and years[0][2] == 900
    assert all(a[1] == b[2] + 1 for a, b in zip(years, years[1:]))
    for year, lo, hi, rough in years:
        assert rough  # 目印が 2 年おきなので大まか
        for uid in (lo, hi):
            assert datetime.fromtimestamp(sg.guess(uid)[0], JST).year == year


def test_analysis_lists_gifters_by_signup_year(collected):
    tmp_path, _, _, _ = collected
    d = research.analyze(tmp_path, [], max_age=0)
    every = {u["user_id"]: u for u in d["candidates"] + d["signup_candidates"]}
    assert all(u["signup_from"] <= u["signup_at"] <= u["signup_to"] for u in every.values())
    assert sum(y["count"] for y in d["signup_years"]) == d["candidate_count"]
    detail = research.gifter_detail(tmp_path, 20, [])
    assert detail["summary"]["signup_at"] == every[20]["signup_at"]


class FakeOldEvents:
    """登録時期の目印を集める時の SHOWROOM の代わり (番号 100〜250 の古いイベント)。"""

    def __init__(self):
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        if path.startswith("/api/event/search?status=4&page=1"):
            return {"event_list": [{"event_id": 250, "event_name": "最近", "started_at": NOW - 86400 * 9, "ended_at": NOW - 86400 * 8}],
                    "next_page": None}
        if path.startswith("/api/event/search"):
            return {"event_list": [], "next_page": None}
        if path.startswith("/api/event/room_list?event_id=100&"):
            return {"list": [{"room_id": r, "room_url_key": f"r{r}", "point": 1000 - r, "rank": r} for r in (1, 2, 3, 4)] +
                            [{"room_id": 9, "room_url_key": "r9", "point": 0, "rank": 9}], "next_page": None}
        if path.startswith("/api/event/room_list"):
            return {"list": [], "next_page": None}
        if path.startswith("/api/event/contribution_ranking?event_id=100&"):
            rid = int(path.rsplit("=", 1)[1])
            return {"event": {"event_name": "昔のイベント", "started_at": 1_440_000_000, "ended_at": 1_450_000_000, "show_ranking": 0},
                    "ranking": [{"user_id": 1000 + rid, "name": f"u{rid}", "point": 10, "rank": 1}]}
        raise AssertionError(f"想定していない問い合わせ: {path}")


def test_sweep_reads_old_events_first_as_signup_anchors(tmp_path, monkeypatch):
    get = FakeOldEvents()
    monkeypatch.setattr(sweep.Sweeper, "_onlives", lambda self, now: self.store.set_meta("live_at", now) or True)
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()), scan=False)
    for _ in range(6):  # 配信中のルーム・イベントの一覧のあと、目印を 4 つ
        sw.step()
    assert research.anchor_order(250) == [100, 200, 150, 250]
    assert [c.split("&")[0].rsplit("=", 1)[1] for c in get.calls if "room_list" in c] == ["100", "200", "150", "250"]
    # 上位・中ほど・下位の 3 ルームだけ取る (ポイントが 0 のルームは取らない)
    assert sorted(int(c.rsplit("=", 1)[1]) for c in get.calls if "contribution_ranking" in c) == [1, 3, 4]
    with Store(tmp_path) as s:
        e = s.one("SELECT name, end, show_ranking FROM events WHERE event_id=100")
        assert tuple(e) == ("昔のイベント", 1_450_000_000, 1)  # 番号で読んだ古いイベントの日付が分かる
        assert s.meta("anchor_done_at") is None
    sw.step()
    with Store(tmp_path) as s:
        assert s.meta("anchor_done_at")
    assert research.store_status(tmp_path)["anchor_total"] == 4
    with Store(tmp_path) as s:
        assert research._Signup.build(s, research._Recorded(tmp_path)).at(1004) == 1_450_000_000


def test_older_research_db_gets_new_columns(tmp_path):
    import sqlite3

    c = sqlite3.connect(tmp_path / "research.db")
    c.executescript("""CREATE TABLE rooms (room_id INTEGER PRIMARY KEY, key TEXT, name TEXT, followers INTEGER,
                         found_via TEXT, found_at REAL, live_at REAL, collected_at REAL);
                       CREATE TABLE events (event_id INTEGER PRIMARY KEY, key TEXT, name TEXT, start REAL, end REAL, type TEXT,
                         show_ranking INTEGER DEFAULT 1, rooms_at REAL);
                       CREATE TABLE room_events (room_id INTEGER, event_id INTEGER, ranking_at REAL, final INTEGER DEFAULT 0,
                         failures INTEGER DEFAULT 0, PRIMARY KEY (room_id, event_id));""")
    c.close()
    with Store(tmp_path) as s:
        s.set_event_rooms(7, [{"room_id": 1, "key": "a", "point": 10, "rank": 1}], NOW)
        assert tuple(s.one("SELECT point, rank FROM room_events")) == (10, 1)
        assert s.one("SELECT block_id FROM room_events")["block_id"] is None
        assert "blocks_at" in {r[1] for r in s.conn.execute("PRAGMA table_info(events)")}
        assert s.room(room_id=1)["retry_at"] is None


def test_old_json_files_are_imported(tmp_path):
    folder = tmp_path / "research"
    (folder / "rooms").mkdir(parents=True)
    (folder / "events").mkdir()
    (folder / "rooms" / "old.json").write_text(json.dumps({
        "key": "old", "room_id": 5, "name": "前のルーム", "at": NOW - 60,
        "cumulative": [{"user_id": 1, "name": "A", "point": 300, "visits": 2, "rank": 1}],
        "events": [{"event_id": 9, "name": "前のイベント", "key": None, "start": NOW - 99, "end": NOW - 50,
                    "type": None, "show_ranking": True, "current": False}]}), encoding="utf-8")
    (folder / "events" / "9_5.json").write_text(json.dumps({
        "event_id": 9, "room_id": 5, "room": "old", "name": "前のイベント", "at": NOW - 60, "final": True,
        "rows": [{"user_id": 1, "name": "A", "point": 400, "rank": 1}]}), encoding="utf-8")
    st = research.status(tmp_path, ["old"])
    assert st == [{"key": "old", "name": "前のルーム", "at": NOW - 60, "cumulative": 1, "events": 1, "rankings": 1}]
    assert research.gifter_detail(tmp_path, 1, [])["rooms"][0]["points"] == 400


class FakeAll:
    """全ルームの収集の SHOWROOM の代わり。"""

    def __init__(self):
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        if path == "/api/live/onlives":
            live = {"room_id": 3, "room_url_key": "live3", "main_name": "配信中", "follower_num": 10, "view_num": 25,
                    "started_at": NOW - 600}
            return {"onlives": [{"lives": [live]}, {"lives": [live]}]}  # まとめ枠にも同じルームが出る
        if path.startswith("/api/event/search?status=4&page=1"):
            return {"event_list": [{"event_id": 3, "event_name": "終わった", "event_url_key": "done_ev",
                                    "started_at": NOW - 5 * 86400, "ended_at": NOW - 2 * 86400, "show_ranking": True}],
                    "next_page": None}
        if path.startswith("/api/event/search"):
            return {"event_list": [], "next_page": None}
        if path == "/api/event/room_list?event_id=3&p=1":
            return {"list": [{"room_id": 4, "room_url_key": "ev4", "room_name": "参加", "point": 5000, "rank": 1,
                              "last_lived_at": NOW - 86400}], "next_page": 2}
        if path == "/api/event/room_list?event_id=3&p=2":
            return {"list": [{"room_id": 3, "room_url_key": "live3", "room_name": "配信中", "point": 10, "rank": 2},
                             {"room_id": 5, "room_url_key": "zero5", "room_name": "誰も送っていない", "point": 0}],
                    "next_page": None}
        if path == "/api/event/room_list?event_id=2&p=1":  # 過去のイベント (一覧には出てこない)
            return {"list": [{"room_id": 6, "room_url_key": "old6", "room_name": "昔のルーム", "point": 300, "rank": 1}],
                    "next_page": None}
        if path.startswith("/api/event/room_list"):
            return {"list": [], "next_page": None}
        if path.startswith("/api/event/contribution_ranking?event_id=3"):
            return {"ranking": [{"user_id": 77, "name": "参加者のファン", "point": 1200, "rank": 1}]}
        if path.startswith("/api/live/summary_ranking"):
            return {"ranking": []}
        if path.startswith("/api/rooms/"):
            return {"events": [], "next_page": None}
        if path.startswith("/api/room/event_and_support"):
            return {"event": None}
        if path == "/api/room/profile?room_id=1":
            return {"room_url_key": "scan1", "room_name": "番号で見つけた", "follower_num": 5, "is_onlive": False}
        if path.startswith("/api/room/profile"):
            raise http_error(404)
        if path.startswith("/api/active_fan/users?room_id=3&"):
            return {"users": [{"user_id": 77, "level": 8, "title_id": 2, "user_name": "常連"}], "total_user_count": 1, "fan_power": 5}
        if path.startswith("/api/active_fan/users"):
            return {"users": [], "total_user_count": 0}
        if path == "/api/user/profile?user_id=77":
            return {"room_profile": {"room_id": 4, "room_url_key": "ev4", "room_name": "参加"}}  # 77 はルーム 4 の配信者
        raise AssertionError(f"想定していない問い合わせ: {path}")


def test_sweep_finds_rooms_and_collects_rankings(tmp_path, monkeypatch):
    monkeypatch.setattr(sweep, "SCAN_MARGIN", 2)
    monkeypatch.setattr(sweep, "FANS_FIRST", "209901")  # 前の月のアクティブファンは読み足さない (この試しでは何年分も続くため)
    get = FakeAll()
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()))
    steps = 0
    while sw.step():
        steps += 1
        assert steps < 50
    assert get.calls[0] == "/api/live/onlives" and get.calls[1].startswith("/api/event/search")
    st = research.store_status(tmp_path)
    assert (st["rooms"], st["events"], st["rankings"], st["rankings_waiting"]) == (5, 2, 2, 0)
    assert st["scan_done_at"] and st["scan_next"] == 9  # 最大の番号 6 + 2 まで調べた
    assert st["collected"] == 5  # 配信中・イベント参加・番号で見つけたルームの累計ランキングなど
    # 参加した 2 ルームの分を 1 回ずつ (ポイントが 0 のルームは誰も送っていないので取らない)
    assert sum("contribution_ranking" in c for c in get.calls) == 2
    assert sum("room_list?event_id=1&" in c for c in get.calls) == 1  # 過去のイベントを番号で 1 までさかのぼる
    with Store(tmp_path) as s:
        assert tuple(s.one("SELECT point, rank FROM room_events WHERE room_id=4 AND event_id=3")) == (5000, 1)
        assert s.one("SELECT point FROM room_events WHERE room_id=6 AND event_id=2")[0] == 300  # 昔のイベントの成績
        assert s.room(room_id=4)["live_at"] == NOW - 86400  # 最後に配信した日時
        assert s.meta("history_done_at")
        daily = s.one("SELECT * FROM room_daily WHERE room_id=3")
        assert (daily["followers"], daily["lives"], daily["view_max"], daily["view_n"]) == (10, 1, 25, 1)
        assert "view_num" in s.meta("onlives_keys")
        assert s.meta("room_stats_upto") is True and s.meta("room_profile_at")  # ルームの分析も作った
        # 最近配信したルームのアクティブファン (ポイントに出ない常連も) と、配信者のアカウントとルームの結び付き
        assert [tuple(r) for r in s.all("SELECT room_id, user_id, level FROM active_fans")] == [(3, 77, 8)]
        assert s.one("SELECT fan_power, total FROM room_fans WHERE room_id=3")[:] == (5, 1)
        assert s.one("SELECT room_id FROM user_rooms WHERE user_id=77")[0] == 4
    with Store(tmp_path) as s:
        assert s.room(key="scan1")["found_via"] == "scan" and s.room(room_id=3)["found_via"] == "live"
    assert [c["user_id"] for c in research.analyze(tmp_path, [])["candidates"]] == [77]
    before = len(get.calls)
    assert sw.step() is False and len(get.calls) == before  # することが無ければ問い合わせない


def test_sweep_puts_off_rooms_and_events_that_keep_failing(tmp_path, monkeypatch):
    monkeypatch.setattr(sweep, "FANS_FIRST", "209901")  # 前の月のアクティブファンは読み足さない (この試しでは何年分も続くため)
    class Broken(FakeAll):
        def __call__(self, path):
            if path.startswith("/api/live/summary_ranking?room_id=4") or path.startswith("/api/event/room_list?event_id=3&"):
                self.calls.append(path)
                raise http_error(500)
            return super().__call__(path)

    get = Broken()
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()), scan=False)
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": 4, "key": "ev4"}], "event", NOW)
    steps = 0
    while sw.step():
        steps += 1
        assert steps < 20  # 失敗し続けるものを何度も問い合わせない
    assert sum("summary_ranking?room_id=4" in c for c in get.calls) == 1
    assert sum("room_list?event_id=3&" in c for c in get.calls) == 1
    assert "500" in sw.last_error
    with Store(tmp_path) as s:
        assert s.room(room_id=4)["retry_at"] > NOW and s.room(room_id=4)["collected_at"] is None


def test_events_keep_names_and_hidden_rankings(tmp_path):
    with Store(tmp_path) as s:
        s.upsert_events([research._event_info({"event_id": 5, "event_name": "名前", "show_ranking": 0})])
        s.upsert_events([research._event_info({"event_id": 5, "ended_at": NOW})])  # 名前などの無い取り方
        e = s.one("SELECT * FROM events WHERE event_id=5")
        assert (e["name"], e["show_ranking"], e["end"]) == ("名前", 0, NOW)
        s.upsert_events([research._event_info({"event_id": 6})])
        assert s.one("SELECT show_ranking FROM events WHERE event_id=6")[0] == 1


def test_block_ranking_keeps_room_list_points(tmp_path):
    calls = []

    def get(path):
        calls.append(path)
        if path.startswith("/api/event/room_list"):
            return {"list": [{"room_id": 1, "room_url_key": "a", "room_name": "高", "point": 900, "rank": 1},
                             {"room_id": 2, "room_url_key": "b", "room_name": "低", "point": 100, "rank": 2}], "next_page": None}
        if path.endswith("/ranking"):
            return {"event_block_list": [
                {"show_rank_label": "Gold", "block_list": [{"block_id": 0, "label": "総合"}, {"block_id": 11, "label": "1"}]},
                {"show_rank_label": "Silver", "block_list": [{"block_id": 21, "label": "1"}]},
            ]}
        if "block_id=11" in path:
            return {"block_ranking_list": [{"room_id": "1", "room_url_key": "a", "room_name": "高", "rank": 1, "point": 0}],
                    "total_entries": 1, "entries_per_page": 30}
        if "block_id=21" in path:
            return {"block_ranking_list": [
                {"room_id": "2", "rank": 1, "point": 0, "room_url_key": "b", "room_name": "低"},
                {"room_id": "9", "rank": 2, "point": 50, "room_url_key": "c", "room_name": "足す"},
            ], "total_entries": 2, "entries_per_page": 30}
        raise AssertionError(path)

    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()), scan=False)
    with Store(tmp_path) as s:
        s.upsert_events([{"event_id": 7, "key": "gold_ev", "name": "分け", "end": NOW}])
        s.upsert_event_info([{"event_id": 7, "is_event_block": True, "event_block_label": "全ライバー"}], NOW)
    sw._read_event_rooms(7, NOW)
    with Store(tmp_path) as s:
        assert tuple(s.one("SELECT point, block_id, block_rank FROM room_events WHERE event_id=7 AND room_id=1")) == (900, 11, 1)
        assert tuple(s.one("SELECT point, block_id FROM room_events WHERE event_id=7 AND room_id=2")) == (100, 21)
        assert s.one("SELECT point, block_rank FROM room_events WHERE event_id=7 AND room_id=9")[0] == 50
        assert s.room(room_id=9)["name"] == "足す"
        assert [r["label"] for r in s.all("SELECT label FROM event_blocks WHERE event_id=7 ORDER BY pos")] == ["1", "1"]
        assert s.scalar("SELECT COUNT(*) FROM event_blocks WHERE event_id=7 AND block_id=0") == 0
    assert any(c.endswith("/ranking") for c in calls)
    with Store(tmp_path) as s:
        s.conn.execute("UPDATE events SET blocks_at=NULL WHERE event_id=7")
    calls.clear()
    assert sw._next_blocks(NOW) is True
    assert calls and all("room_list" not in c for c in calls)

    def down(path):
        if path.startswith("/api/event/room_list"):
            return {"list": [{"room_id": 1, "point": 10, "rank": 1, "room_url_key": "a", "room_name": "高"}], "next_page": None}
        raise RuntimeError("down")

    sw.c._get = down
    with Store(tmp_path) as s:
        s.upsert_events([{"event_id": 8, "key": "miss", "name": "失敗", "end": NOW - 1}])
        s.upsert_event_info([{"event_id": 8, "is_event_block": True}], NOW)
    sw._read_event_rooms(8, NOW)
    with Store(tmp_path) as s:
        assert s.one("SELECT point FROM room_events WHERE event_id=8 AND room_id=1")[0] == 10
        assert s.one("SELECT blocks_at, blocks_retry FROM events WHERE event_id=8")[0] is None
        assert s.one("SELECT blocks_retry FROM events WHERE event_id=8")[0] == NOW + sweep.BLOCK_RETRY
    assert sw._next_blocks(NOW) is False  # 6 時間は待つ


def test_plain_event_does_not_read_blocks(tmp_path):
    calls = []

    def get(path):
        calls.append(path)
        if path.startswith("/api/event/room_list"):
            return {"list": [{"room_id": 1, "point": 10, "rank": 1}], "next_page": None}
        raise AssertionError(path)

    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()), scan=False)
    with Store(tmp_path) as s:
        s.upsert_events([{"event_id": 4, "key": "plain", "name": "普通", "end": NOW}])
        s.upsert_event_info([{"event_id": 4, "is_event_block": False, "event_block_label": "全ライバー"}], NOW)
    sw._read_event_rooms(4, NOW)
    assert calls == ["/api/event/room_list?event_id=4&p=1"]
    assert sw._next_blocks(NOW) is False


def test_old_event_info_marks_block_events(tmp_path):
    import sqlite3

    c = sqlite3.connect(tmp_path / "research.db")
    c.execute("""CREATE TABLE event_info (event_id INTEGER PRIMARY KEY, at REAL, parent_id INTEGER, reward_rank INTEGER,
                 block TEXT, leagues TEXT, required_level INTEGER, box INTEGER, official INTEGER, data TEXT)""")
    c.execute("INSERT INTO event_info(event_id, data) VALUES (1, ?)", ('{"is_event_block": true}',))
    c.execute("INSERT INTO event_info(event_id, data) VALUES (2, ?)", ('{"is_event_block": false}',))
    c.commit()
    c.close()
    with Store(tmp_path) as s:
        assert [tuple(r) for r in s.all("SELECT event_id, divided FROM event_info ORDER BY event_id")] == [(1, 1), (2, 0)]


def test_forbidden_counts_as_busy():
    th, _ = throttle()
    with pytest.raises(urllib.error.HTTPError):
        th.call(lambda p: (_ for _ in ()).throw(http_error(403)), "/x")
    assert th.errors == 1 and th.gap == 2


def test_sweep_takes_turns_between_jobs(tmp_path):
    get = FakeAll()
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()))
    for _ in range(14):
        sw.step()
    kinds = [c.split("?")[0].rsplit("/", 1)[-1] for c in get.calls]
    # 配信中 → イベント一覧のあとは、ルーム → 参加ルーム → ルーム番号 … と順番に回す (間に貢献ランキングを挟む)
    assert "profile" in kinds and "summary_ranking" in kinds and "room_list" in kinds


def _stub_jobs(sw, cost, done, rankings=True):
    """収集の仕事を、問い合わせを cost[name] 回使ったことにする偽物に置き換える。"""
    def job(name):
        def run(now):
            if name in ("_next_progress", "_next_blocks") or (name == "_next_ranking" and not rankings):
                return False
            done.append(name)
            sw.c.requests += cost.get(name, 1)
            return True
        return run
    for name in ("_next_progress", "_next_ranking", "_next_room", "_next_event_rooms", "_next_blocks", "_next_fans",
                 "_next_event_history", "_next_owner", "_next_event_page", "_next_notices", "_next_fans_history",
                 "_next_room_profile", "_next_scan", "_next_fans_closed"):
        setattr(sw, name, job(name))
    with Store(sw.state_dir) as s:
        s.set_meta("live_at", NOW)
        s.set_meta("events_at", NOW)
        s.set_meta("anchor_done_at", NOW)
    sw._clock = lambda: NOW


def test_sweep_gives_rankings_a_share_of_requests(tmp_path):
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=lambda p: {}, throttle=quiet_throttle()))
    done = []
    # ほかの仕事は 1 つで 5 回問い合わせる (ルームの取り直し・参加ルームのページなど)
    cost = {n: 5 for n in ("_next_room", "_next_event_rooms", "_next_fans", "_next_event_history", "_next_owner", "_next_scan")}
    _stub_jobs(sw, cost, done)
    for _ in range(400):
        sw.step()
    ranking = done.count("_next_ranking")
    other = sum(cost.get(n, 1) for n in done if n != "_next_ranking")
    assert 0.65 < ranking / (ranking + other) < 0.75  # 仕事の数ではなく、問い合わせの数で 7 割
    assert {"_next_room", "_next_event_rooms", "_next_scan"} <= set(done)  # ほかの仕事も止まらない


def test_sweep_runs_other_jobs_when_no_rankings_are_left(tmp_path):
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=lambda p: {}, throttle=quiet_throttle()))
    done = []
    _stub_jobs(sw, {}, done, rankings=False)
    for _ in range(20):
        assert sw.step()
    assert len(done) == 20 and "_next_ranking" not in done


def test_sweep_ranking_share_can_be_changed(tmp_path):
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=lambda p: {}, throttle=quiet_throttle()),
                       ranking_share=0.5)
    done = []
    _stub_jobs(sw, {}, done)
    for _ in range(10):
        sw.step()
    assert done.count("_next_ranking") == 5
    assert Config().research_ranking_share == 0.7


def test_sweep_saves_rankings_in_batches(tmp_path, monkeypatch):
    ranking = {"ranking": [{"user_id": 10, "name": "ファン", "point": 300, "rank": 1}]}
    c = research.Collector(tmp_path, get=lambda p: ranking, throttle=quiet_throttle(), clock=lambda: NOW)
    c.hold_rankings()
    saved = []
    real = Store.set_contributions_many
    monkeypatch.setattr(Store, "set_contributions_many", lambda self, items, now: saved.append(len(items)) or real(self, items, now))
    with Store(tmp_path) as s:
        s.upsert_events([{"event_id": e, "name": f"e{e}", "start": NOW - 9000, "end": NOW - 7200} for e in range(1, 41)])
    for e in range(1, 41):
        assert c.fetch_ranking(e, 1, final=True)
    assert saved == [research.HOLD_RANKINGS]  # 30 件たまったら、1 回でまとめて保存する
    assert len(c.held) == 10
    c.close()  # 止める時は、ためている分を保存する
    assert saved == [research.HOLD_RANKINGS, 10]
    with Store(tmp_path) as s:
        assert s.scalar("SELECT COUNT(*) FROM contributions") == 40
        assert s.scalar("SELECT events FROM user_room WHERE user_id=10 AND room_id=1") == 300 * 40


def test_held_rankings_are_saved_after_a_while(tmp_path):
    now = [NOW]
    c = research.Collector(tmp_path, get=lambda p: {"ranking": [{"user_id": 1, "point": 5}]}, throttle=quiet_throttle(),
                           clock=lambda: now[0])
    c.hold_rankings()
    c.fetch_ranking(1, 1, final=True)
    c.flush_rankings(due_only=True)
    assert len(c.held) == 1
    now[0] += research.HOLD_SECONDS
    c.flush_rankings(due_only=True)
    assert c.held == []
    with Store(tmp_path) as s:
        assert s.scalar("SELECT COUNT(*) FROM contributions") == 1


def test_same_name_is_not_rewritten(tmp_path):
    with Store(tmp_path) as s:
        s.set_contributions(1, 1, [{"user_id": 7, "name": "同じ", "point": 1}], NOW, True)
        s.conn.execute("DELETE FROM search_dirty")
        changes = s.conn.total_changes
        s.conn.execute("""INSERT INTO users(user_id, name) VALUES (7, '同じ')
                          ON CONFLICT(user_id) DO UPDATE SET name=excluded.name WHERE users.name IS NOT excluded.name""")
        assert s.conn.total_changes == changes  # 同じ名前なら書かない
        s.set_contributions(2, 1, [{"user_id": 7, "name": "変えた", "point": 1}], NOW, True)
        assert s.scalar("SELECT name FROM users WHERE user_id=7") == "変えた"
        assert s.scalar("SELECT COUNT(*) FROM user_names WHERE user_id=7 AND name='同じ'") == 1  # 前の名前は残る
        assert s.scalar("SELECT COUNT(*) FROM search_dirty WHERE kind='u' AND ref=7") == 1


def test_job_runs_one_at_a_time(tmp_path):
    job = research.ResearchJob()

    class Slow:
        def collect(self, keys, force=False, progress=None):
            assert job.run(tmp_path, keys, "重ねて") is None  # 実行中は重ねて動かない
            return {"rooms": len(keys), "events": 0, "requests": 0, "failures": 0}

    assert job.run(tmp_path, ["a"], "テスト", collector=Slow())["rooms"] == 1
    assert job.last["reason"] == "テスト" and not job.running


def test_support_and_research_rooms_from_env_and_settings(tmp_path):
    env = {"SHOWROOM_SUPPORT_ROOMS": "https://www.showroom-live.com/r/sup", "SHOWROOM_RESEARCH_ROOMS": "a,b",
           "SHOWROOM_STATE_FILE": str(tmp_path / "s.json"), "SHOWROOM_RESEARCH_ALL": "true",
           "SHOWROOM_RESEARCH_SCAN": "off", "SHOWROOM_RESEARCH_GAP": "1.5"}
    cfg = Config.load(None, env)
    assert (cfg.support_rooms, cfg.research_rooms) == (["sup"], ["sup", "a", "b"])  # 前の応援ルームは、調べるルームに移す
    assert (cfg.research_all, cfg.research_scan, cfg.research_gap) == (True, False, 1.5)
    assert Config.load(None, {}).research_all is False  # 全ルームの収集は .env で有効にしたときだけ
    # 前からある settings.json (応援ルームの項目が無い) は、.env の指定を消さない
    (tmp_path / "settings.json").write_text(json.dumps({"rooms": ["x"], "record_rooms": [], "events": []}), encoding="utf-8")
    assert apply_settings(cfg) and cfg.rooms == ["x"] and cfg.support_rooms == ["sup"]
    save_settings(cfg, {"rooms": ["x"], "support_rooms": ["new_sup"]})
    assert apply_settings(cfg) and cfg.support_rooms == ["new_sup"]


def test_switching_the_room_to_look_from_reuses_the_heavy_count(collected, monkeypatch):
    """見るルームを切り替えても、全部を読む重い集計 (土台) は数え直さない。見るルームごとの軽い集計だけ作る。"""
    tmp_path, _, _, _ = collected
    calls = []
    real = research._analyze_base
    monkeypatch.setattr(research, "_analyze_base", lambda *a: calls.append(a) or real(*a))
    a = research.analyze(tmp_path, ["support"])
    b = research.analyze(tmp_path, ["other"])
    c = research.analyze(tmp_path, [])
    assert len(calls) == 1 and a["analyzed_at"] == b["analyzed_at"] == c["analyzed_at"]
    assert [f["user_id"] for f in a["fans"]] == [10] and [c["user_id"] for c in a["candidates"]] == [20, 30]
    assert sorted(f["user_id"] for f in b["fans"]) == [10, 20, 30, 40] and b["candidate_count"] == 0  # 退会した人もギフターには入れる
    assert [x["key"] for x in b["similar"]] == ["support"] and b["support"][0]["gifters"] == 4
    assert c["mode"] == "all" and [x["user_id"] for x in c["candidates"]] == [20, 10, 30]
    assert research.analyze(tmp_path, ["support"]) is a  # 同じ土台から作ったものは使い回す
    research.analyze(tmp_path, ["support"], max_age=0)  # 「集計し直す」だけは、土台から数え直す
    assert len(calls) == 2


def test_analyze_without_support_room(collected):
    tmp_path, _, _, _ = collected
    r = research.analyze(tmp_path, [])
    assert r["mode"] == "all" and r["fans"] == [] and r["similar"] == []
    assert [c["user_id"] for c in r["candidates"]] == [20, 10, 30]  # 分かったギフター全員を、ポイントの多い順に
    assert r["candidates"][1]["room_count"] == 2 and r["multi_count"] == 1
    assert r["pairs"] == []  # 共通のギフターが 1 人だけの組は出さない (PAIR_MIN_SHARED)
    rooms = {x["key"]: x for x in r["rooms"]}
    assert rooms["other"]["gifters"] == 4 and rooms["other"]["top"]["user_id"] == 20 and rooms["other"]["multi"] == 1
    assert rooms["support"]["events"] == 2 and rooms["support"]["researched"]


def test_room_pairs_share_gifters(tmp_path, monkeypatch):
    monkeypatch.setattr(listing, "_names_cache", None)
    monkeypatch.setattr(listing, "_file_cache", {})
    monkeypatch.setattr(listing, "gift_catalog", lambda state_dir, rooms=None: {5: {"gift_name": "花", "point": 10, "free": False}})
    for room in ("a", "b", "c"):
        users = {"a": (1, 2, 3), "b": (1, 2), "c": (3,)}[room]
        for u in users:
            record_gift(tmp_path, room, 1, {"t": 2, "u": u, "ac": f"u{u}", "g": 5, "n": 1, "created_at": NOW})
    r = research.analyze(tmp_path, [])
    assert [(p["a"], p["b"], p["shared"]) for p in r["pairs"]] == [("a", "b", 2)]
    assert r["pairs"][0]["overlap"] == round(2 / 3, 3)


def test_sweep_records_points_of_ongoing_events_every_hour(tmp_path):
    class Ongoing(FakeAll):
        point = 100

        def __call__(self, path):
            if path.startswith("/api/event/search?status=1&page=1"):
                self.calls.append(path)
                return {"event_list": [{"event_id": 8, "event_name": "開催中", "event_url_key": "now_ev",
                                        "started_at": NOW - 86400, "ended_at": NOW + 86400, "show_ranking": True}],
                        "next_page": None}
            if path == "/api/event/room_list?event_id=8&p=1":
                self.calls.append(path)
                return {"list": [{"room_id": 4, "room_url_key": "ev4", "room_name": "参加", "point": self.point, "rank": 1},
                                 {"room_id": 9, "room_url_key": "ev9", "room_name": "まだ", "point": None}], "next_page": None}
            return super().__call__(path)

    clock = [NOW]
    get = Ongoing()
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()), scan=False,
                       clock=lambda: clock[0])
    for _ in range(40):
        if not sw.step():
            break
    first = sum("room_list?event_id=8&" in c for c in get.calls)
    with Store(tmp_path) as s:
        rows = s.all("SELECT room_id, point, rank FROM event_progress WHERE event_id=8")
    assert [tuple(r) for r in rows] == [(4, 100, 1)]  # ポイントの分からないルームは残さない
    for _ in range(5):
        sw.step()
    assert sum("room_list?event_id=8&" in c for c in get.calls) == first  # 1 時間たつまでは読み直さない
    clock[0] = NOW + 3601
    get.point = 250
    for _ in range(10):
        sw.step()
    with Store(tmp_path) as s:
        pts = [r[0] for r in s.all("SELECT point FROM event_progress WHERE event_id=8 AND room_id=4 ORDER BY at")]
    assert pts == [100, 250]
    st = research.store_status(tmp_path)
    assert st["progress_events"] == 1 and st["progress_rows"] == 2
    # 終わったあと、参加ルームを読み直した時の最終結果も、終わった時刻の値として推移に入れる
    clock[0] = NOW + 86400 * 3
    get.point = 900
    for _ in range(20):
        if not sw.step():
            break
    with Store(tmp_path) as s:
        last = s.one("SELECT at, point FROM event_progress WHERE event_id=8 AND room_id=4 ORDER BY at DESC LIMIT 1")
    assert last["point"] == 900 and last["at"] == pytest.approx(NOW + 86400)


def test_watch_list_with_memo(collected):
    tmp_path, _, _, _ = collected
    assert research.watch_list(tmp_path, []) == []
    research.set_watch(tmp_path, "20", True, "月末に大きく送る")
    research.set_watch(tmp_path, 10, True)
    w = {x["user_id"]: x for x in research.watch_list(tmp_path, ["support"])}
    assert w[20]["memo"] == "月末に大きく送る" and w[20]["other_points"] == 90000 and w[20]["name"] == "大口"
    assert w[10]["memo"] == "" and w[10]["support_points"] == 5000
    research.set_watch(tmp_path, 20, True)  # メモを渡さない時はメモを変えない
    assert research.gifter_detail(tmp_path, 20, [])["watch"]["memo"] == "月末に大きく送る"
    research.set_watch(tmp_path, 20, True, "")
    assert research.gifter_detail(tmp_path, 20, [])["watch"]["memo"] == ""
    research.set_watch(tmp_path, 20, False)
    assert research.gifter_detail(tmp_path, 20, [])["watch"] is None
    assert [x["user_id"] for x in research.watch_list(tmp_path, [])] == [10]
    with pytest.raises(ValueError):
        research.set_watch(tmp_path, "abc", True)
    with pytest.raises(ValueError):
        research.set_watch(tmp_path, 1, True, "あ" * 501)


def _monthly_events(s, months_back, points, now, pending_months=()):
    """months_back か月前から先月まで、月に 1 つずつ終わったイベントと貢献ランキングを入れる。"""
    s.upsert_rooms([{"room_id": 1, "key": "r1", "name": "ルーム"}], "settings", now)
    s.conn.execute("UPDATE rooms SET collected_at=?", (now,))
    s.set_meta("history_done_at", now)
    this = datetime.fromtimestamp(now, JST).replace(day=15, hour=12, minute=0, second=0, microsecond=0)
    for back in range(months_back, 0, -1):
        y, m = this.year, this.month - back
        while m <= 0:
            y, m = y - 1, m + 12
        end = this.replace(year=y, month=m).timestamp()
        eid = 1000 + back
        s.upsert_events([{"event_id": eid, "name": f"e{back}", "end": end, "show_ranking": True}])
        s.link([(1, eid)])
        if back in pending_months:
            continue  # まだ取っていない貢献ランキング
        s.set_contributions(eid, 1, [{"user_id": u, "point": f(back), "name": f"u{u}"} for u, f in points.items() if f(back)],
                            now, final=True)


def test_trend_compares_only_collected_months(tmp_path):
    with Store(tmp_path) as s:
        _monthly_events(s, 26, {
            1: lambda b: 20000 if b > 12 else 1000,  # 前の 12 か月は多く、最近は少ない → 離れつつある
            2: lambda b: 8000 if b <= 12 else 0,  # 最近から送り始めた → 伸びている
            3: lambda b: 5000,  # 変わらない
        }, NOW)
    cov = research.coverage(tmp_path, max_age=0)
    assert cov["complete_from"] is not None and all(m["complete"] for m in cov["months"][:-1])
    d = research.analyze(tmp_path, [], max_age=0)
    t = d["trend"]
    assert t["period"] == 12
    assert [u["user_id"] for u in t["falling"]] == [1] and t["falling"][0]["before"] == 240000
    assert [u["user_id"] for u in t["rising"]] == [2] and t["rising"][0]["recent"] == 96000
    assert t["falling"][0]["name"] == "u1"
    assert research.gifter_detail(tmp_path, 1, [])["coverage"]["complete_from"] == cov["complete_from"]


def test_trend_waits_for_older_months(tmp_path):
    # 古い月の貢献ランキングをまだ取っていない時は、そこまで比べない (取れている短い期間で比べる)
    with Store(tmp_path) as s:
        _monthly_events(s, 26, {1: lambda b: 20000}, NOW, pending_months=(9, 15))
    cov = research.coverage(tmp_path, max_age=0)
    assert not next(m for m in cov["months"] if m["pending"])["complete"]
    t = research.analyze(tmp_path, [], max_age=0)["trend"]
    assert t["period"] == 3 and t["falling"] == [] and t["rising"] == []
    # ルーム番号の調べで見つけた、取らないルーム (フォロワー 0 人・配信の記録なし) は数えない
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": n, "followers": 0} for n in range(100, 150)], "scan", NOW)
    assert research.coverage(tmp_path, max_age=0)["rooms"] == {"total": 1, "collected": 1, "ok": True}
    # ルームをまだ集め終わっていない時は、どの月も集め終わっていない扱い
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": n} for n in range(2, 10)], "live", NOW)
    assert research.coverage(tmp_path, max_age=0)["complete_from"] is None
    assert research.analyze(tmp_path, [], max_age=0)["trend"]["period"] is None


def test_user_month_is_built_from_earlier_rankings(tmp_path):
    with Store(tmp_path) as s:
        _monthly_events(s, 3, {1: lambda b: 100 * b}, NOW)
        s.conn.execute("DELETE FROM user_month")
        s.conn.execute("DELETE FROM meta WHERE k='user_month_upto'")  # user_month が無かったころの research.db
        assert s.build_user_month(step=2) is True
        assert s.build_user_month(step=2) is False
        assert s.scalar("SELECT SUM(points) FROM user_month WHERE user_id=1") == 600
        # 取り直したときは、前の分を引いてから足す
        s.set_contributions(1001, 1, [{"user_id": 1, "point": 150}], NOW, final=True)
        assert s.scalar("SELECT SUM(points) FROM user_month WHERE user_id=1") == 650


def test_sweep_stops_when_next_page_does_not_advance(tmp_path):
    calls = []

    def get(path):
        calls.append(path)
        if "room_list" in path:  # 次のページの番号が進まない (いつも 1 を返す) イベント
            return {"list": [{"room_id": 1, "point": 5, "rank": 1}], "next_page": 1}
        if "event/search" in path:
            return {"event_list": [], "next_page": 1}
        return {}

    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()), scan=False)
    assert len(sw._read_event_rooms(7, NOW)) == 1 and len(calls) == 1  # 同じページを読み続けない
    sw._event_list(NOW)
    assert sum("event/search" in c for c in calls) == 3  # 状態ごとに 1 ページだけ

    calls.clear()
    pages = {1: [1, 2], 2: [3], 3: [1, 2]}  # 最後のページより先を頼むと 1 ページ目が返ってくる

    def get2(path):
        calls.append(path)
        p = int(path.rsplit("=", 1)[1])
        return {"list": [{"room_id": r, "point": r} for r in pages.get(p, pages[1])], "next_page": p + 1}

    sw2 = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get2, throttle=quiet_throttle()), scan=False)
    assert [r["room_id"] for r in sw2._read_event_rooms(8, NOW)] == [1, 2, 3] and len(calls) == 3


def test_sweep_logs_where_it_is_stuck(tmp_path, monkeypatch, caplog):
    import threading

    monkeypatch.setattr(sweep, "STALL", 0)
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=lambda p: {}, throttle=quiet_throttle()), scan=False)
    gate = threading.Event()
    monkeypatch.setattr(sw, "step", lambda: gate.wait(10) and False)  # 仕事の途中で止まる
    waits = []
    real_wait = sw._stop.wait
    monkeypatch.setattr(sw._stop, "wait", lambda t=None: waits.append(t) or real_wait(0.05))
    t = threading.Thread(target=sw.run_forever, daemon=True)
    with caplog.at_level("WARNING", logger="research"):
        t.start()
        for _ in range(100):
            if any("続いています" in r.message for r in caplog.records):
                break
            time.sleep(0.05)
        assert sw.state()["busy_seconds"] >= 0 and sw.step_started_at
        gate.set()
        sw.stop()
        t.join(5)
    msg = next(r.message for r in caplog.records if "続いています" in r.message)
    assert "gate.wait" in msg or "wait" in msg  # どこで止まっているかが分かる
    assert sw.last_step_at and sw.step_started_at is None


def test_sweep_retries_live_progress_soon_after_a_failure(tmp_path):
    clock = [NOW]
    fail = [True]

    def get(path):
        if "room_list?event_id=8" in path:
            if fail[0]:
                raise urllib.error.HTTPError(path, 500, "busy", {}, None)
            return {"list": [{"room_id": 4, "point": 100, "rank": 1}], "next_page": None}
        return {}

    with Store(tmp_path) as s:
        s.upsert_events([{"event_id": 8, "name": "開催中", "start": NOW - 86400, "end": NOW + 86400}])
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()), scan=False,
                       clock=lambda: clock[0])
    assert sw._next_progress(NOW)  # 1 回失敗
    fail[0] = False
    assert not sw._next_progress(NOW + 60)  # すぐには読み直さない
    clock[0] = NOW + sweep.PROGRESS_RETRY + 1
    assert sw._next_progress(clock[0])  # 1 日ではなく、10 分ほどで読み直す
    with Store(tmp_path) as s:
        assert s.scalar("SELECT COUNT(*) FROM event_progress WHERE event_id=8") == 1


def test_sweep_stops_when_disk_is_almost_full(tmp_path, monkeypatch):
    class Usage:
        free = 100

    monkeypatch.setattr(sweep.shutil, "disk_usage", lambda path: Usage)
    calls = []
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=lambda p: calls.append(p) or {}, throttle=quiet_throttle()),
                       scan=False)
    assert sw.step() is False and calls == [] and sw.state()["disk_low"] == 100
    Usage.free = 10 << 30
    sw._disk_checked = 0
    assert sw.step() is True and sw.state()["disk_low"] is None  # 空きが戻ったら再開する


def test_falling_ignores_people_who_only_dropped_below_rank_100(tmp_path):
    with Store(tmp_path) as s:
        _monthly_events(s, 26, {
            1: lambda b: 20000 if b > 12 else 1000,  # 本当に減った
            2: lambda b: 20000 if b > 12 else 0,  # 最近は載っていない (101 位より下かもしれない)
        }, NOW)
        # 最近の期間のイベントは 100 人に届いていて、100 位は 12000 pt だった → 2 は 12000 pt 近く送っていたかもしれない
        s.conn.execute("""UPDATE room_events SET c_count=100, c_p100=12000 WHERE event_id IN
                          (SELECT event_id FROM events WHERE event_id < 1013)""")
    t = research.analyze(tmp_path, [], max_age=0)["trend"]
    assert [u["user_id"] for u in t["falling"]] == [1]
    assert [u["user_id"] for u in t["hidden"]] == [2] and t["hidden"][0]["recent_upper"] == 12 * 12000
    assert t["falling"][0]["reason"] == "本人が減った" and t["falling"][0]["name"] == "u1"


def test_falling_reason_when_main_room_stopped(tmp_path):
    with Store(tmp_path) as s:
        _monthly_events(s, 26, {1: lambda b: 20000 if b > 12 else 0}, NOW)
        # 最近の期間は、いちばん送っていたルームがイベントに出ていない (推しのルームが休んだ)
        s.conn.execute("DELETE FROM room_events WHERE event_id < 1013")
    t = research.analyze(tmp_path, [], max_age=0)["trend"]
    assert [u["user_id"] for u in t["falling"]] == [1] and t["falling"][0]["reason"] == "推しのルームが休んだ・消えた"
    assert t["falling_reasons"] == {"推しのルームが休んだ・消えた": 1}


def test_sweep_records_the_last_hours_finely(tmp_path):
    clock = [NOW]
    calls = []

    def get(path):
        calls.append(path)
        if "room_list?event_id=8&p=1" in path:
            return {"list": [{"room_id": 4, "point": int(clock[0] - NOW), "rank": 1}], "next_page": 2}
        return {}

    with Store(tmp_path) as s:
        s.upsert_events([{"event_id": 8, "name": "もうすぐ終わる", "start": NOW - 86400, "end": NOW + 3600}])
        s.conn.execute("UPDATE events SET progress_at=? WHERE event_id=8", (NOW,))
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()), scan=False,
                       clock=lambda: clock[0])
    assert sw._next_final(NOW) and not sw._next_final(NOW + 30)  # 1 分ごと
    assert sw._next_final(NOW + 61)
    assert sw._next_final(NOW + 3600 - 500) and sw._next_final(NOW + 3600 - 484)  # 終わる 10 分前からは 15 秒ごと
    assert not sw._next_final(NOW + 3600 - 480)
    assert sw._next_final(NOW + 3600 + 100)  # 終わったあとも少し読む
    assert not sw._next_final(NOW + 3600 + 2000)  # 15 分たったらやめる
    with Store(tmp_path) as s:
        rows = s.all("SELECT at, point FROM event_final WHERE event_id=8 ORDER BY at")
    assert len(rows) == 5 and all("p=1" in c for c in calls)  # 1 ページ目 (上位 30 ルーム) だけ


def test_sweep_reads_every_two_seconds_in_the_last_minute(tmp_path):
    def get(path):
        return {"list": [{"room_id": 4, "point": 1, "rank": 1}]}

    with Store(tmp_path) as s:
        s.upsert_events([{"event_id": 8, "name": "まもなく終了", "start": NOW - 86400, "end": NOW + 30}])
        s.conn.execute("UPDATE events SET progress_at=? WHERE event_id=8", (NOW,))
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()), scan=False)
    assert sw._next_final(NOW) and not sw._next_final(NOW + 1) and sw._next_final(NOW + 2)  # 最後の 1 分は 2 秒ごと


def test_event_details_pages_and_notices(tmp_path, monkeypatch):
    import json as _json
    import urllib.error

    from showroom_keeper import recorder

    DAY = 86400
    lst = {"event_list": [{"event_id": 7, "event_name": "大会", "event_url_key": "cup", "started_at": NOW - DAY, "ended_at": NOW + DAY,
                           "event_description": "説明", "parent_event_id": 3, "reward_rank": 5, "league_ids": [10, 20],
                           "event_block_label": "All Livers", "is_box_event": False, "image_m": "x.png"}]}
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=lambda p: lst if "status=1" in p else {},
                                                              throttle=quiet_throttle()), scan=False)
    sw._event_list(NOW)
    pages = {"/event/cup": "<html><script>x=1</script><h1>大会</h1><p>ポイントの数え方<br>有料ギフト 1.5 倍</p></html>"}

    def page(p):
        if p not in pages:
            raise urllib.error.HTTPError(p, 404, "Not Found", {}, None)
        return pages[p]

    sw.c._get_page = page
    assert sw._next_event_page(NOW)
    assert not sw._next_event_page(NOW)  # 1 回読んだら、終わるまで読まない
    sw._pages.clear()
    assert sw._next_event_page(NOW + 3 * DAY)  # 終わったあとに、もう 1 回読む
    sw._pages.clear()
    assert not sw._next_event_page(NOW + 4 * DAY)
    with Store(tmp_path) as s:
        info = s.one("SELECT * FROM event_info WHERE event_id=7")
        page_row = s.one("SELECT * FROM event_pages WHERE event_id=7")
    assert info["parent_id"] == 3 and info["reward_rank"] == 5 and info["block"] == "All Livers"
    assert _json.loads(info["leagues"]) == [10, 20] and "image_m" not in _json.loads(info["data"])
    assert _json.loads(info["data"])["event_description"] == "説明"
    assert page_row["status"] == 200 and research_store.unpack_text(page_row["text"]) == "大会\nポイントの数え方\n有料ギフト 1.5 倍"

    # お知らせ: ログイン状態が無ければ読まない
    assert sw._next_notices(NOW)
    with Store(tmp_path) as s:
        assert s.meta("notices_error") == "ログイン状態がありません"
    (tmp_path / "storage_state.json").write_text(_json.dumps({"cookies": [{"name": "sr", "value": "1", "domain": ".showroom-live.com"}]}))
    calls = []

    def get_json(path, cookie=None):
        calls.append(path)
        assert cookie == "sr=1"
        if path.startswith("/api/notices?"):
            return {"list": [{"notice_id": 2, "title": "メンテナンス", "label": "maintenance", "created_at": NOW},
                             {"notice_id": 1, "title": "新しいギフト", "created_at": NOW - DAY}], "current_page": 1, "last_page": 1}
        return {"notice_id": int(path.rsplit("/", 1)[1]), "contents": "<p>中身</p>"}

    monkeypatch.setattr(recorder, "get_json", get_json)
    with Store(tmp_path) as s:
        s.set_meta("notices_at", 0)
    assert sw._next_notices(NOW)
    with Store(tmp_path) as s:
        rows = s.all("SELECT notice_id, title, contents FROM notices ORDER BY notice_id")
        assert [tuple(r) for r in rows] == [(1, "新しいギフト", "<p>中身</p>"), (2, "メンテナンス", "<p>中身</p>")]
        assert s.meta("notices_error") is None
        s.set_meta("notices_at", 0)
    calls.clear()
    assert sw._next_notices(NOW)
    assert calls == ["/api/notices?count=50&page=1"]  # 前に読んだものばかりなら、中身は読まない


def test_rankings_wait_for_the_official_result(tmp_path):
    """正式な結果 (終わった次の日の正午) が出てから、貢献ランキングを取り、参加ルームを読み直す。"""
    end = datetime(2026, 10, 18, 21, 59, 59, tzinfo=JST).timestamp()
    with Store(tmp_path) as s:
        s.upsert_events([{"event_id": 1, "start": end - 7 * 86400, "end": end}])
        s.set_event_rooms(1, [{"room_id": 5, "point": 100, "rank": 1}], end + 7200)

        def pending(now):
            return s.scalar(f"SELECT COUNT(*) FROM room_events re JOIN events e USING(event_id) WHERE {research.PENDING_RANKING}",
                            (now - 3600, research.RANKING_RETRIES))

        assert pending(end + 7200) == 0
        assert pending(datetime(2026, 10, 19, 12, 30, tzinfo=JST).timestamp()) == 0  # 正午すぎ 1 時間は待つ
        assert pending(datetime(2026, 10, 19, 13, 1, tzinfo=JST).timestamp()) == 1
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=lambda p: {}, throttle=quiet_throttle()), scan=False)
    read = []
    sw._read_event_rooms = lambda eid, now: read.append(eid) or []
    assert not sw._next_event_rooms(end + 7200 + 60)
    assert sw._next_event_rooms(datetime(2026, 10, 19, 13, 1, tzinfo=JST).timestamp()) and read == [1]


def test_fans_history_reads_past_months_backwards(tmp_path):
    now = datetime(2026, 10, 18, 12, tzinfo=JST).timestamp()
    asked = []

    def get(path):
        asked.append(path)
        ym = path.split("ym=")[1].split("&")[0]
        if ym >= "202607":
            return {"fan_power": 100, "total_user_count": 1, "users": [{"user_id": 5, "level": 9, "user_name": "常連"}]}
        return {"fan_power": 0, "total_user_count": 0, "users": []}  # 2026-06 より前はルームが無い

    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()), scan=False)
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": 1, "key": "a", "name": "A", "followers": 10, "live_at": now}], "live", now)
        s.set_active_fans(1, "202610", 100, 1, [{"user_id": 5, "level": 9}], now - 100)  # 今の月はふつうに読んである
    while sw._next_fans_history(now):
        sw._fan_history.clear()
    yms = [p.split("ym=")[1].split("&")[0] for p in asked]
    assert yms == ["202609", "202608", "202607", "202606", "202605", "202604"]  # 3 か月続けて 0 人でやめる
    with Store(tmp_path) as s:
        assert s.one("SELECT fans_back FROM rooms WHERE room_id=1")[0] == "done"
        assert s.scalar("SELECT COUNT(*) FROM active_fans WHERE room_id=1") == 4  # 10・9・8・7 月
        assert s.one("SELECT fans_at FROM rooms WHERE room_id=1")[0] == now - 100  # 前の月を読んでも、読み直す時期は変えない


def test_fans_read_mid_month_are_read_again_after_the_month(tmp_path):
    """月の途中で読んだ前の月の名簿は、月が終わってから 1 回だけ全員分を読み直す (その月の名簿に居ない人を 0 と言うため)。"""
    now = datetime(2026, 10, 3, 12, tzinfo=JST).timestamp()
    asked = []

    def get(path):
        asked.append(path)
        return {"fan_power": 7, "total_user_count": 2, "users": [{"user_id": 5, "level": 9}, {"user_id": 6, "level": 1}]}

    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()), scan=False)
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": 1, "key": "a", "name": "A", "followers": 10, "live_at": now}], "live", now)
        s.set_active_fans(1, "202609", 5, 1, [{"user_id": 5, "level": 8}], now - 20 * 86400)  # 9/13 に読んだ
    assert sw._next_fans_closed(now)
    assert asked == ["/api/active_fan/users?room_id=1&ym=202609&offset=0&limit=50"]
    sw._fans_closed.clear()
    assert not sw._next_fans_closed(now)  # 読み直したので、もう読まない
    with Store(tmp_path) as s:
        r = s.one("SELECT total, at FROM room_fans WHERE room_id=1 AND ym='202609'")
        assert r["total"] == 2 and r["at"] == now
        assert s.scalar("SELECT COUNT(*) FROM active_fans WHERE room_id=1 AND ym='202609'") == 2
        assert s.one("SELECT fans_at FROM rooms WHERE room_id=1")[0] == now - 20 * 86400  # 今の月を読む時期は変えない


def test_fans_total_changing_between_pages_is_not_complete(tmp_path):
    """読んでいる間に総数が変わったら (ページの境目で抜ける人がいる)、いちばん大きい総数を残し、全員分とは見ない。"""
    now = datetime(2026, 10, 3, 12, tzinfo=JST).timestamp()
    pages = [{"total_user_count": 150, "users": [{"user_id": u, "level": 5} for u in range(1, 51)]},
             {"total_user_count": 100, "users": [{"user_id": u, "level": 5} for u in range(101, 151)]}]
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=lambda p: pages.pop(0), throttle=quiet_throttle()),
                       scan=False)
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": 1, "key": "a", "name": "A", "followers": 10, "live_at": now}], "live", now)
    assert sw._next_fans(now)
    with Store(tmp_path) as s:
        got = s.scalar("SELECT COUNT(*) FROM active_fans WHERE room_id=1 AND ym='202610'")
        total = s.one("SELECT total FROM room_fans WHERE room_id=1 AND ym='202610'")[0]
    assert (got, total) == (100, 150)
    from showroom_keeper import psyche
    assert not psyche.fans_complete("202610", total, datetime(2026, 11, 2, tzinfo=JST).timestamp(), got)


def test_fans_list_that_moved_while_reading_is_not_complete(tmp_path):
    """総数が 100 → 150 と変わった名簿は、読めた人数が総数に届いても全員分とは見ない (ページの境目で抜けた人がいるかもしれない)。"""
    now = datetime(2026, 10, 3, 12, tzinfo=JST).timestamp()
    pages = [{"total_user_count": 100, "users": [{"user_id": u, "level": 5} for u in range(1, 51)]},
             {"total_user_count": 150, "users": [{"user_id": u, "level": 5} for u in range(101, 151)]},
             {"total_user_count": 150, "users": [{"user_id": u, "level": 5} for u in range(151, 201)]}]
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=lambda p: pages.pop(0), throttle=quiet_throttle()),
                       scan=False)
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": 1, "key": "a", "name": "A", "followers": 10, "live_at": now}], "live", now)
    assert sw._next_fans(now)
    with Store(tmp_path) as s:
        r = s.one("SELECT total, shaky, (SELECT COUNT(*) FROM active_fans WHERE room_id=1) AS got FROM room_fans WHERE room_id=1")
    assert (r["got"], r["total"], r["shaky"]) == (150, 150, 1)
    from showroom_keeper import psyche
    assert not psyche.fans_complete("202610", r["total"], datetime(2026, 11, 2, tzinfo=JST).timestamp(), r["got"], r["shaky"])


def test_fans_reread_that_fails_keeps_the_mid_month_list_unknown(tmp_path):
    """月のあとの読み直しが読めなかったら、名簿も読んだ時刻もそのまま (分からないまま)。試したことだけ残し、もう選ばない。"""
    now = datetime(2026, 10, 2, 12, tzinfo=JST).timestamp()
    asked = []

    def get(path):
        asked.append(path)
        raise http_error(404)

    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()), scan=False)
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": 1, "key": "a", "name": "A", "followers": 10, "live_at": now}], "live", now)
        s.set_active_fans(1, "202609", 5, 1, [{"user_id": 5, "level": 8}], now - 8 * 86400)
        s.set_active_fans(2, "202609", 0, 0, [], now - 8 * 86400)  # 月の途中で 0 人だったルームも読み直す
        s.upsert_rooms([{"room_id": 2, "key": "b", "name": "B", "followers": 1, "live_at": now}], "live", now)
    assert sw._next_fans_closed(now) and sw._next_fans_closed(now)
    sw._fans_closed.clear()
    assert not sw._next_fans_closed(now) and len(asked) == 2
    with Store(tmp_path) as s:
        r = s.one("SELECT total, at, closed_at FROM room_fans WHERE room_id=1 AND ym='202609'")
        assert r["at"] == now - 8 * 86400 and r["closed_at"] == now
        assert s.scalar("SELECT COUNT(*) FROM active_fans WHERE room_id=1 AND ym='202609'") == 1
    from showroom_keeper import psyche
    assert not psyche.fans_complete("202609", r["total"], r["at"], 1)


def test_room_profile_is_read_weekly_and_each_month(tmp_path):
    now = datetime(2026, 10, 18, 12, tzinfo=JST).timestamp()
    prof = {"show_rank_subdivided": "B-5", "prev_show_rank_subdivided": "B-4", "league_id": 30, "next_league_id": 20,
            "room_grade_after_aggregation": "Gold", "live_continuous_days": 908, "broadcast_style": 1, "is_official": False,
            "follower_num": 1143, "image": "x.png", "banner_list": []}
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=lambda p: prof, throttle=quiet_throttle()), scan=False)
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": 1, "key": "a", "name": "A", "followers": 10, "live_at": now}], "live", now)
    assert sw._next_room_profile(now)
    sw._profiles.clear()
    assert not sw._next_room_profile(now + 86400)  # 1 週間は読み直さない
    sw._profiles.clear()
    assert sw._next_room_profile(datetime(2026, 11, 1, 1, tzinfo=JST).timestamp())  # 月が替わったら読み直す
    with Store(tmp_path) as s:
        r = s.one("SELECT * FROM room_info WHERE room_id=1")
        assert r["show_rank"] == "B-5" and r["league_id"] == 30 and r["next_league_id"] == 20 and r["continuous_days"] == 908
        assert "image" not in json.loads(r["data"])
        assert [x[0] for x in s.all("SELECT ym FROM room_rank_month WHERE room_id=1 ORDER BY ym")] == ["202610", "202611"]
        assert s.one("SELECT followers FROM rooms WHERE room_id=1")[0] == 1143


def test_gifter_visits_and_overlap(tmp_path):
    from showroom_keeper import live_events

    now = datetime.now(JST)
    at = now.replace(hour=21, minute=10, second=0, microsecond=0).timestamp()
    if at > now.timestamp():
        at -= 86400
    at -= 5 * 86400  # 配信の時間帯は直近 30 日だけ見るので、その中に入れる
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": 1, "key": "aaa", "name": "A"}], "live", at)
        s.set_cumulative(1, [{"user_id": 7, "name": "常連", "point": 10, "visits": 1, "rank": 1}], at)
        s.add_room_lives([{"room_id": 1, "started_at": int(at - 600)}], at + 3000)
    for k in range(3):
        live_events.append(tmp_path, "aaa", {"at": int(at + k * 86400 - 3 * 86400), "live_id": k, "user_id": 7, "kind": "visit", "n": 10 + k})
    d = research.gifter_detail(tmp_path, 7, [], "more")  # 来場・時間帯の重なりは、あとから読む分析
    v = d["visits"]
    assert v["times"] == 3 and v["top_hours"] == [21] and v["rooms"][0]["key"] == "aaa" and v["rooms"][0]["max_n"] == 12
    assert d["overlap"] and d["overlap"][0]["key"] == "aaa" and d["overlap"][0]["overlap"] > 0.5  # ギフトの記録が無いので来場でくらべる


def test_sweep_keeps_gift_daily_up_to_date(tmp_path):
    (tmp_path / "gifts").mkdir()
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "gift_catalog.json").write_text(json.dumps({"gifts": {"1": {"point": 100, "free": False}}}))
    # このファイルでは、ギフトの一覧はいつも「5 番 = 100 pt の有料ギフト」に差し替えている (上の fixture)
    (tmp_path / "gifts" / "aaa.jsonl").write_text(json.dumps({"at": NOW, "user_id": 7, "gift_id": 5, "num": 1}) + "\n")
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=lambda p: {}, throttle=quiet_throttle()), scan=False)
    sw._gift_daily(NOW)
    with Store(tmp_path) as s:
        assert s.scalar("SELECT SUM(paid_points) FROM room_gift_daily WHERE room_key='aaa'") == 100


def _morning(hour: int = 6) -> float:
    """日本時間の今日の hour 時 (土台を数え直してよい時間かどうかを決めるため)。"""
    from showroom_keeper.status import JST

    return datetime.now(JST).replace(hour=hour, minute=0, second=0, microsecond=0).timestamp()


def _join_analysis() -> None:
    for t in [t for t in threading.enumerate() if t.name == "analysis"]:
        t.join(30)


def test_old_analysis_is_not_counted_again_when_the_page_is_opened(collected, monkeypatch):
    """古くなった分析を開いても、裏で数え直さない (2026-12-28: 開くたびに 93 分の数え直しが始まり、全部のページが遅くなっていた)。
    前の結果をすぐ返し、数え直しは朝の空いている時間に base_step が始める。起動し直したあとは、ファイルに残した結果を使う。"""
    collected = collected[0]
    first = research.analyze(collected, [])
    research.forget_analysis()  # 集め終わった (古くなった)
    started = []
    real = research._refresh_analysis
    monkeypatch.setattr(research, "_refresh_analysis", lambda *a: started.append(a) or real(*a))
    again = research.analyze(collected, [])
    assert again.get("stale") is True and again["analyzed_at"] == first["analyzed_at"]
    _join_analysis()
    assert not started  # ページを開いただけでは数え直さない
    assert not research.base_step(collected, _morning(22))  # 夜は始めない
    assert research.base_step(collected, _morning(6))  # 朝は始める
    _join_analysis()
    assert started and research.analyze(collected, [])["analyzed_at"] > first["analyzed_at"]
    assert not research.base_step(collected, _morning(7))  # 新しいので数え直さない
    research._analysis.clear()  # 起動し直した
    assert research.analyze(collected, [])["candidate_count"] == 3 and research._analysis  # ファイルから読んだ


def test_counting_again_behind_also_prepares_the_last_opened_room(collected, monkeypatch):
    """裏で数え直したら、いちばん後に開いた見るルームの集計も続けて作っておく (次に開いた人が待たない)。"""
    collected = collected[0]
    research.analyze(collected, ["support"])
    research.forget_analysis()
    research.analyze(collected, ["support"])  # 前の結果をすぐ返す
    assert research.base_step(collected, _morning())
    _join_analysis()
    made = []
    real = research._analyze_view
    monkeypatch.setattr(research, "_analyze_view", lambda *a: made.append(a) or real(*a))
    again = research.analyze(collected, ["support"])
    assert not made and "stale" not in again and again["base_at"] == research._get_base(collected)[1]["at"]


def test_old_analysis_waits_while_memory_is_tight(collected, monkeypatch):
    """メモリの空きが少ない時 (視聴のブラウザと重なった時) は、朝でも数え直さず、前の結果を出し続ける。"""
    from showroom_keeper import memory

    collected = collected[0]
    first = research.analyze(collected, [])
    research.forget_analysis()
    started = []
    monkeypatch.setattr(research, "_refresh_analysis", lambda *a: started.append(a))
    monkeypatch.setattr(memory, "free_mb", lambda: 100.0)
    assert not research.base_step(collected, _morning())
    again = research.analyze(collected, [])
    assert again.get("stale") is True and again["analyzed_at"] == first["analyzed_at"] and not started
    assert research.analyze(collected, [], max_age=0)["analyzed_at"] > first["analyzed_at"]  # 「集計し直す」は待って数える
    monkeypatch.setattr(memory, "free_mb", lambda: 1500.0)
    research.forget_analysis()
    assert research.base_step(collected, _morning())
    assert started  # 空きが戻れば、朝に数え直す


@pytest.mark.parametrize("chunk", [1, 2, 3, 1000])
def test_pair_scan_merges_recorded_gifts_in_one_pass(tmp_path, chunk):
    """user_room を 1 回だけ読み、記録したギフト (人 → ルーム → pt) と大きい方を取って、人ごと・ルームごとにまとめる。
    chunk 行ずつ区切って読んでも (1 人の行が区切りより多くても) 同じになる。"""
    with Store(tmp_path) as s:
        s.conn.executemany("INSERT INTO user_room(user_id, room_id, cumulative, events) VALUES (?, ?, ?, ?)",
                           [(2, 10, 50, 0), (2, 11, 0, 30), (4, 10, 0, 0), (6, 11, 5, 0), (8, 10, 1, 0), (8, 11, 1, 0), (8, 13, 1, 0)])
        s.conn.execute("CREATE TEMP TABLE u (user_id INTEGER PRIMARY KEY, total INTEGER, n INTEGER)")
        # 1: 記録だけの人 (user_room より前)、2: 記録の方が大きい、5: 記録だけの人 (間)、7: 記録だけの人 (間)、9: 記録だけの人 (後)
        scan = research._PairScan(s, {1: {10: 7}, 2: {11: 40}, 5: {12: 3}, 7: {10: 50, 11: 1}, 9: {12: 2}}, chunk=chunk)
        u = {r[0]: tuple(r[1:]) for r in s.all("SELECT * FROM u")}
    assert u == {1: (7, 1), 2: (90, 2), 5: (3, 1), 6: (5, 1), 7: (51, 2), 8: (3, 3), 9: (2, 1)}
    assert scan.room(10) == [4, 108, 3, 2, 50]  # 50 pt は 2 と 7 が同じ。先 (ID の小さい 2) を取る
    assert scan.room(11) == [4, 47, 3, 2, 40]
    assert scan.room(13) == [1, 1, 1, 8, 1] and scan.room(12) == [2, 5, 0, 5, 3]
    assert list(scan.user_ends) == [2, 4, 7] and sorted(scan.user_rooms) == [10, 10, 10, 11, 11, 11, 13]


def test_old_user_room_is_read_by_a_covering_index(tmp_path):
    """前の形 (WITHOUT ROWID でない) の user_room には、読む欄を全部入れた索引を作り、土台はそれだけで読む (表の本体を飛び飛びに読まない)。"""
    import sqlite3

    from showroom_keeper import research_store

    path = research_store.db_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(path)) as c:
        c.execute("""CREATE TABLE user_room (user_id INTEGER, room_id INTEGER, cumulative INTEGER DEFAULT 0, cumulative_rank INTEGER,
                     visits INTEGER DEFAULT 0, events INTEGER DEFAULT 0, PRIMARY KEY (user_id, room_id))""")
    research_store._ready.discard(str(path))
    with Store(tmp_path) as s:
        plan = " ".join(r[3] for r in s.conn.execute("""EXPLAIN QUERY PLAN SELECT user_id, room_id, MAX(cumulative, events) FROM user_room
                                                         WHERE user_id >= ? AND MAX(cumulative, events) > 0
                                                         ORDER BY user_id, room_id LIMIT ?""", (0, 10)))
    assert "COVERING INDEX user_room_scan" in plan, plan
    research_store._ready.discard(str(path))
    with Store(tmp_path / "new") as s:  # 今の形の表には作らない
        assert s.scalar("SELECT COUNT(*) FROM sqlite_master WHERE name='user_room_scan'") == 0


def test_cumulative_from_is_remembered(tmp_path):
    """累計ランキングを残し始めた時刻は、一度数えたら research.db に覚えて、表を読み直さない。"""
    with Store(tmp_path) as s:
        assert research._cumulative_from(s) is None
        s.set_cumulative(1, [{"user_id": 7, "name": "a", "point": 10, "visits": 1, "rank": 1}], NOW - 86400)
        assert research._cumulative_from(s) == NOW - 86400
        s.conn.execute("DELETE FROM cumulative_history")
        assert research._cumulative_from(s) == NOW - 86400


def test_store_limits_wal_size(tmp_path):
    # research.db-wal は本体に移し終えたら縮める (無いと、たまった大きさのまま残る。サーバーで 607MB)
    from showroom_keeper.research_store import JOURNAL_SIZE_LIMIT

    for _ in range(2):  # 1 本目 (表を作る接続) も、2 本目からの接続も
        with Store(tmp_path) as s:
            assert s.scalar("PRAGMA journal_size_limit") == JOURNAL_SIZE_LIMIT


def test_throttle_max_wait_gives_up_instead_of_sleeping_through_a_pause():
    th, t = throttle()
    th.paused_until = t.now + research.PAUSE
    with pytest.raises(research.Busy):
        th.call(lambda p: pytest.fail("休んでいる時は問い合わせない"), "/x", max_wait=20)
    assert t.waits == [] and th.requests == 0  # 休みが終わるまで眠らない
    th.paused_until = 0
    assert th.call(lambda p: {"ok": 1}, "/x", max_wait=20) == {"ok": 1}  # 間隔だけなら待って問い合わせる


def test_throttle_max_wait_gives_up_while_another_request_holds_the_turn():
    import threading

    th, _ = throttle()
    entered, release = threading.Event(), threading.Event()

    def slow(path):  # 休みが始まって眠っている収集の問い合わせの代わり
        entered.set()
        release.wait(5)
        return {}

    other = threading.Thread(target=th.call, args=(slow, "/sweep"))
    other.start()
    entered.wait(5)
    try:
        with pytest.raises(research.Busy):
            th.call(lambda p: pytest.fail("順番が来ないうちは問い合わせない"), "/x", max_wait=0.05)
    finally:
        release.set()
        other.join(5)


def test_throttle_soft_requests_do_not_count_network_errors():
    th, _ = throttle()

    def timeout(path):
        raise TimeoutError("timed out")

    for _ in range(research.PAUSE_AFTER + 2):
        with pytest.raises(TimeoutError):
            th.call(timeout, "/x", soft=True)
    assert th.errors == 0 and th.state()["paused"] == 0  # ギフトの記録のタイムアウトでは、収集を止めない
    for _ in range(research.PAUSE_AFTER):
        with pytest.raises(urllib.error.HTTPError):
            th.call(lambda p: (_ for _ in ()).throw(http_error(429)), "/x", soft=True)
    assert th.state()["paused"] > 0  # SHOWROOM が断った (429 など) ものは数える


def _ranking_case(tmp_path, answer, rows=(), guessed=False, ended=True):
    """1 つのイベント・ルーム (event 900, room 9) に前の貢献ランキング rows がある所で、SHOWROOM が answer を返した時。"""
    def get(path):
        if isinstance(answer, Exception):
            raise answer
        return answer

    c = research.Collector(tmp_path, get=get, throttle=quiet_throttle(), clock=lambda: NOW)
    s = c.store
    s.upsert_events([{"event_id": 900, "name": "イベント", "start": NOW - 9 * 86400, "end": NOW - 7 * 86400, "show_ranking": 1}])
    s.set_event_rooms(900, [{"room_id": 9, "point": 5000, "rank": 1}], NOW - 7 * 86400)
    if rows:
        s.set_contributions(900, 9, [{"user_id": u, "name": f"u{u}", "point": p, "rank": i + 1, "guessed": guessed}
                                     for i, (u, p) in enumerate(rows)], NOW - 6 * 86400, final=True)
    ok = c.fetch_ranking(900, 9, final=ended)
    got = {"ok": ok, "rows": s.all("SELECT user_id, point FROM contributions WHERE event_id=900 AND room_id=9 ORDER BY user_id"),
           **dict(s.one("SELECT final, ranking_at, failures, c_count, try_status, ok_at, gone_at FROM room_events WHERE event_id=900 AND room_id=9"))}
    got["rows"] = [tuple(r) for r in got["rows"]]
    c.close()
    return got


def test_404_keeps_the_ranking_we_already_had(tmp_path):
    got = _ranking_case(tmp_path, http_error(404), rows=[(1, 300), (2, 100)])
    assert got["rows"] == [(1, 300), (2, 100)]  # 前に取れた分を消さない
    assert got["ok"] and got["final"] == 1 and got["try_status"] == "404" and got["gone_at"] == NOW
    assert got["ranking_at"] == NOW - 6 * 86400 and got["c_count"] == 2 and got["ok_at"] is None  # 前に取れた時刻と数字はそのまま


def test_404_with_nothing_before_is_an_empty_finished_ranking(tmp_path):
    got = _ranking_case(tmp_path, http_error(404))
    assert got["rows"] == [] and got["final"] == 1 and got["c_count"] == 0 and got["ranking_at"] == NOW  # 前と同じ (取り直さない)
    assert got["gone_at"] == NOW and got["ok_at"] is None  # 正常な空とは分けられる


def test_404_while_running_reads_again_later(tmp_path):
    got = _ranking_case(tmp_path, http_error(404), ended=False)
    assert got["final"] == 0 and got["gone_at"] == NOW


def test_404_keeps_guessed_rows(tmp_path):
    got = _ranking_case(tmp_path, http_error(404), rows=[(1, 300)], guessed=True)
    assert got["rows"] == [(1, 300)] and got["final"] == 1 and got["gone_at"] == NOW


def test_unexpected_answer_or_empty_does_not_erase_the_ranking(tmp_path):
    for i, answer in enumerate(({"error": "something"}, {"ranking": []}, None)):
        got = _ranking_case(tmp_path / str(i), answer, rows=[(1, 300)])
        assert not got["ok"] and got["rows"] == [(1, 300)] and got["failures"] == 1  # 一時の失敗と同じ (あとでもう一度読む)
        assert got["try_status"] == ("200-empty" if answer == {"ranking": []} else "shape") and got["ranking_at"] == NOW - 6 * 86400


def test_unexpected_answer_with_nothing_before_is_not_saved_as_empty(tmp_path):
    """前に何も無くても、形の違う答えは空の成功にしない (あとでもう一度読み、RANKING_RETRIES 回でやめる。Codex の受入例)。"""
    good = {"user_id": 1, "name": "u1", "point": 500, "rank": 1}
    for i, answer in enumerate(({"error": "synthetic"}, None, [good], "x", {"ranking": [good, {"name": "id なし"}]},
                                {"ranking": [good, "x"]}, {"ranking": [{**good, "point": "abc"}]}, {"ranking": None},
                                {"ranking": [{"user_id": 1, "name": "u1", "rank": 1}]}, {"ranking": [{**good, "point": None}]})):
        got = _ranking_case(tmp_path / str(i), answer)
        assert not got["ok"] and got["rows"] == [] and got["final"] == 0 and got["ranking_at"] is None, answer
        assert got["failures"] == 1 and got["try_status"] == "shape" and got["ok_at"] is None and got["c_count"] is None


def test_mixed_bad_rows_do_not_replace_the_ranking(tmp_path):
    good = {"user_id": 5, "name": "u5", "point": 900, "rank": 1}
    for i, bad in enumerate(({"point": 3}, {"user_id": 6, "name": "u6", "rank": 2})):  # id の無い行・pt の無い行 (0 pt とはしない)
        got = _ranking_case(tmp_path / str(i), {"ranking": [good, bad]}, rows=[(1, 300), (2, 100)])
        assert not got["ok"] and got["rows"] == [(1, 300), (2, 100)] and got["try_status"] == "shape"
        assert got["ranking_at"] == NOW - 6 * 86400 and got["c_count"] == 2 and got["failures"] == 1


def test_guessed_rows_keep_their_history_on_empty_or_unexpected_answers(tmp_path):
    got = _ranking_case(tmp_path / "a", {"ranking": []}, rows=[(1, 300)], guessed=True)
    assert got["ok"] and got["rows"] == [(1, 300)] and got["final"] == 1 and got["try_status"] == "200-empty"
    assert got["ranking_at"] == NOW - 6 * 86400 and got["failures"] == 0 and got["ok_at"] is None  # 取れたことにしない
    got = _ranking_case(tmp_path / "b", {"error": "synthetic"}, rows=[(1, 300)], guessed=True)
    assert not got["ok"] and got["rows"] == [(1, 300)] and got["try_status"] == "shape" and got["failures"] == 1
    assert got["ranking_at"] == NOW - 6 * 86400 and got["ok_at"] is None


def test_normal_answers_record_when_they_were_read(tmp_path):
    got = _ranking_case(tmp_path / "a", {"ranking": [{"user_id": 1, "name": "u1", "point": 500, "rank": 1}]}, rows=[(1, 300)])
    assert got["ok"] and got["rows"] == [(1, 500)] and got["try_status"] == "200" and got["ok_at"] == NOW and got["gone_at"] is None
    got = _ranking_case(tmp_path / "b", {"ranking": []})  # 前に何も無く、空の答え (どこまでの一覧かは確かめられない)
    assert got["ok"] and got["rows"] == [] and got["try_status"] == "200-empty" and got["ok_at"] is None and got["final"] == 1
    got = _ranking_case(tmp_path / "c", http_error(500), rows=[(1, 300)])
    assert not got["ok"] and got["rows"] == [(1, 300)] and got["try_status"] == "error" and got["failures"] == 1


def test_rows_from_before_the_new_columns_stay_unknown(tmp_path):
    with Store(tmp_path) as s:
        s.upsert_events([{"event_id": 900, "name": "イベント", "start": NOW - 9 * 86400, "end": NOW - 7 * 86400, "show_ranking": 1}])
        s.set_contributions(900, 9, [{"user_id": 1, "name": "u1", "point": 300, "rank": 1}], NOW, final=True)
        r = s.one("SELECT try_at, try_status, ok_at, gone_at FROM room_events WHERE event_id=900")
        assert tuple(r) == (None, None, None, None)  # 前に取れた分は、正常に取れたことにしない


def test_owner_profiles_are_picked_from_a_small_todo_table(tmp_path):
    """プロフィールを読む人は owner_todo から選ぶ (前は毎回 active_fans と user_rooms を全部結んでいた。サーバーで最長 307 秒)。"""
    now = time.time()
    with research_store.Store(tmp_path) as s:
        # 前の版で残したファン (owner_todo ができる前の分): 1 は未調査、2 は 100 日前に調べた、3 は昨日調べた
        s.conn.executemany("INSERT INTO active_fans(room_id, ym, user_id, level) VALUES (?, ?, ?, ?)",
                           [(9, "202609", 1, 3), (9, "202610", 1, 5), (9, "202610", 2, 9), (9, "202610", 3, 20)])
        s.conn.executemany("INSERT INTO user_rooms(user_id, room_id, checked_at, room_key) VALUES (?, NULL, ?, NULL)",
                           [(2, now - 100 * 86400), (3, now - 86400)])
        before = now - sweep.OWNER_EVERY
        assert s.fill_owner_todo(before, limit=1) is False  # 1 人ずつ進める
        assert s.fill_owner_todo(before, limit=1) is False
        assert s.fill_owner_todo(before, limit=1) is False
        assert s.fill_owner_todo(before, limit=1) is True  # 移し終えた
        assert [tuple(r) for r in s.all("SELECT user_id, level FROM owner_todo ORDER BY user_id")] == [(1, 5), (2, 9)]
        # 新しく残したファン: 調べていない 4 は足す、昨日調べた 3 は足さない
        s.set_active_fans(8, "202610", 1, 2, [{"user_id": 4, "level": 7}, {"user_id": 3, "level": 30}], now)
        assert [r[0] for r in s.all("SELECT user_id FROM owner_todo ORDER BY level DESC")] == [2, 4, 1]
        s.set_user_room(2, None, now)  # 読んだ人は消す
        assert [r[0] for r in s.all("SELECT user_id FROM owner_todo ORDER BY level DESC")] == [4, 1]
        # 3 は 90 日たつと読み直す (足した所を覚えるので、2 回目は足さない)
        before = now - 3600  # 89 日と 23 時間後に見た時の、読み直す境目 (2 は今調べたので、まだ読み直さない)
        assert s.queue_stale_owners(before, 100) == 1
        assert s.one("SELECT level FROM owner_todo WHERE user_id=3")[0] == 30
        s.set_user_room(3, None, now)
        assert s.queue_stale_owners(before, 100) == 0


def test_sweep_reads_owner_profiles_in_level_order(tmp_path):
    calls = []

    def get(path):
        calls.append(path)
        return {"room_profile": {"room_id": 5, "room_url_key": "own5", "room_name": "配信者"}} if path.endswith("=2") else {}

    now = time.time()
    with research_store.Store(tmp_path) as s:
        s.set_active_fans(9, "202610", 1, 2, [{"user_id": 1, "level": 3}, {"user_id": 2, "level": 8}], now)
    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=quiet_throttle()), scan=False)
    assert sw._next_owner(now) and sw._next_owner(now) and not sw._next_owner(now)
    assert calls == ["/api/user/profile?user_id=2", "/api/user/profile?user_id=1"]
    with research_store.Store(tmp_path) as s:
        assert s.one("SELECT room_id FROM user_rooms WHERE user_id=2")[0] == 5
        assert s.scalar("SELECT COUNT(*) FROM owner_todo") == 0


def test_period_ranking_by_year_and_month(tmp_path):
    """年は月の合計、月はその月だけ。退会した人と、これから先の月は出さない。"""
    with Store(tmp_path) as s:
        s.conn.executemany("INSERT INTO users(user_id, name) VALUES (?, ?)", [
            (1, "一年"), (2, "二年"), (3, "三年"), (4, "未来"), (5, "退会済みユーザー")])
        s.conn.executemany("INSERT INTO user_month(user_id, month, points) VALUES (?, ?, ?)", [
            (1, "2020-01", 100), (1, "2020-06", 50),
            (2, "2020-01", 80), (2, "2020-06", 200),
            (3, "2020-06", 10),
            (4, "2099-01", 99999),
            (5, "2020-01", 50000),
        ])
    empty = research.period_ranking(tmp_path)
    assert empty["period"] is None and empty["rows"] == []
    assert 2020 in empty["years"] and 2099 not in empty["years"]
    assert empty["months"]["2020"] == ["2020-01", "2020-06"]
    year = research.period_ranking(tmp_path, year="2020")
    assert [(r["user_id"], r["points"], r["rank"]) for r in year["rows"]] == [(2, 280, 1), (1, 150, 2), (3, 10, 3)]
    june = research.period_ranking(tmp_path, month="2020-06")
    assert [(r["user_id"], r["points"]) for r in june["rows"]] == [(2, 200), (1, 50), (3, 10)]
    jan = research.period_ranking(tmp_path, month="2020-01")
    assert [(r["user_id"], r["points"]) for r in jan["rows"]] == [(1, 100), (2, 80)]
    with pytest.raises(ValueError):
        research.period_ranking(tmp_path, year="20")
    with pytest.raises(ValueError):
        research.period_ranking(tmp_path, month="2020-13")
    # 同じ問い合わせは使い回す (年は 1 年分を数えるので)
    assert research.period_ranking(tmp_path, year="2020") is year


def test_room_period_ranking_by_year_and_month(tmp_path):
    """ルームの年・月の順位は、その期間に終わったイベントのポイント。開催中と、これから先は出さない。"""
    jan = datetime(2020, 1, 15, 12, tzinfo=JST).timestamp()
    june = datetime(2020, 6, 15, 12, tzinfo=JST).timestamp()
    old = datetime(2019, 12, 31, 23, tzinfo=JST).timestamp()
    future = datetime(2099, 1, 1, tzinfo=JST).timestamp()
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": r, "key": f"k{r}", "name": f"部屋{r}"} for r in range(1, 6)], "event", NOW)
        s.upsert_events([
            {"event_id": 1, "name": "一月", "start": jan - 86400, "end": jan},
            {"event_id": 2, "name": "六月", "start": june - 86400, "end": june},
            {"event_id": 3, "name": "大晦日", "start": old - 86400, "end": old},
            {"event_id": 4, "name": "未来", "start": future - 86400, "end": future},
            {"event_id": 5, "name": "開催中", "start": NOW - 86400, "end": NOW + 86400},
        ])
        s.set_event_rooms(1, [{"room_id": 1, "point": 100, "rank": 2}, {"room_id": 2, "point": 80, "rank": 3},
                              {"room_id": 5, "point": 0, "rank": 4}], NOW)
        s.set_event_rooms(2, [{"room_id": 1, "point": 50, "rank": 2}, {"room_id": 2, "point": 200, "rank": 1},
                              {"room_id": 3, "point": 10, "rank": 3}], NOW)
        s.set_event_rooms(3, [{"room_id": 5, "point": 500, "rank": 1}], NOW)
        s.set_event_rooms(4, [{"room_id": 4, "point": 99999, "rank": 1}], NOW)
        s.set_event_rooms(5, [{"room_id": 1, "point": 70000, "rank": 1}], NOW)
    empty = research.room_period_ranking(tmp_path)
    assert empty["period"] is None and empty["rows"] == []
    assert 2020 in empty["years"] and 2019 in empty["years"] and 2099 not in empty["years"]
    assert empty["months"]["2020"] == ["2020-01", "2020-06"]
    year = research.room_period_ranking(tmp_path, year="2020")
    assert [(r["room_id"], r["points"], r["events"], r["rank"]) for r in year["rows"]] == [
        (2, 280, 2, 1), (1, 150, 2, 2), (3, 10, 1, 3)]
    june_rows = research.room_period_ranking(tmp_path, month="2020-06")
    assert [(r["room_id"], r["points"]) for r in june_rows["rows"]] == [(2, 200), (1, 50), (3, 10)]
    jan_rows = research.room_period_ranking(tmp_path, month="2020-01")
    assert [(r["room_id"], r["points"]) for r in jan_rows["rows"]] == [(1, 100), (2, 80)]
    old_year = research.room_period_ranking(tmp_path, year="2019")
    assert [(r["name"], r["points"]) for r in old_year["rows"]] == [("部屋5", 500)]
    with pytest.raises(ValueError):
        research.room_period_ranking(tmp_path, year="20")
    with pytest.raises(ValueError):
        research.room_period_ranking(tmp_path, month="2020-13")
    assert research.room_period_ranking(tmp_path, year="2020") is year


def test_room_contributor_ranking_by_year_and_month(tmp_path):
    """ルームの貢献者は、そのルームで終わったイベントの貢献ポイント。ほかのルーム・開催中・退会した人は入れない。"""
    jan = datetime(2020, 1, 15, 12, tzinfo=JST).timestamp()
    june = datetime(2020, 6, 15, 12, tzinfo=JST).timestamp()
    old = datetime(2019, 12, 31, 23, 30, tzinfo=JST).timestamp()
    new_year = datetime(2020, 1, 1, 0, 30, tzinfo=JST).timestamp()
    future = datetime(2099, 1, 1, tzinfo=JST).timestamp()
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": 1, "key": "k1", "name": "部屋1"}, {"room_id": 2, "key": "k2", "name": "部屋2"}], "event", NOW)
        s.upsert_events([
            {"event_id": 1, "name": "一月", "start": jan - 86400, "end": jan},
            {"event_id": 2, "name": "六月", "start": june - 86400, "end": june},
            {"event_id": 3, "name": "大晦日", "start": old - 86400, "end": old},
            {"event_id": 4, "name": "元日", "start": new_year - 86400, "end": new_year},
            {"event_id": 5, "name": "未来", "start": future - 86400, "end": future},
            {"event_id": 6, "name": "開催中", "start": NOW - 86400, "end": NOW + 86400},
        ])
        s.set_contributions(1, 1, [
            {"user_id": 10, "name": "一年", "point": 100, "rank": 1},
            {"user_id": 11, "name": "六月だけ", "point": 0, "rank": 2},
            {"user_id": 12, "name": "退会済みユーザー", "point": 50000, "rank": 3},
        ], NOW, True)
        s.set_contributions(2, 1, [
            {"user_id": 10, "name": "一年", "point": 50, "rank": 2},
            {"user_id": 11, "name": "六月だけ", "point": 200, "rank": 1},
            {"user_id": 13, "name": "推測", "point": 10, "rank": 3, "guessed": True},
        ], NOW, True)
        s.set_contributions(3, 1, [{"user_id": 14, "name": "去年", "point": 500, "rank": 1}], NOW, True)
        s.set_contributions(4, 1, [{"user_id": 10, "name": "一年", "point": 7, "rank": 1}], NOW, True)
        s.set_contributions(5, 1, [{"user_id": 10, "name": "一年", "point": 99999, "rank": 1}], NOW, True)
        s.set_contributions(6, 1, [{"user_id": 10, "name": "一年", "point": 70000, "rank": 1}], NOW, False)
        s.set_contributions(1, 2, [{"user_id": 10, "name": "一年", "point": 8000, "rank": 1}], NOW, True)
    missing = research.room_contributor_ranking(tmp_path, "ない部屋", year="2020")
    assert missing["found"] is False
    empty = research.room_contributor_ranking(tmp_path, "k1")
    assert empty["found"] is True and empty["period"] is None and empty["rows"] == []
    assert empty["years"] == [2020, 2019] and 2099 not in empty["years"]
    assert empty["months"]["2020"] == ["2020-01", "2020-06"]
    assert empty["months"]["2019"] == ["2019-12"]
    year = research.room_contributor_ranking(tmp_path, "k1", year="2020")
    assert [(r["user_id"], r["points"], r["events"], r["rank"]) for r in year["rows"]] == [
        (11, 200, 1, 1), (10, 157, 3, 2), (13, 10, 1, 3)]
    assert year["total"] == 3
    june_rows = research.room_contributor_ranking(tmp_path, "k1", month="2020-06")
    assert [(r["user_id"], r["points"]) for r in june_rows["rows"]] == [(11, 200), (10, 50), (13, 10)]
    jan_rows = research.room_contributor_ranking(tmp_path, "1", month="2020-01")
    assert [(r["user_id"], r["points"], r["events"]) for r in jan_rows["rows"]] == [(10, 107, 2)]
    old_year = research.room_contributor_ranking(tmp_path, "k1", year="2019")
    assert [(r["name"], r["points"]) for r in old_year["rows"]] == [("去年", 500)]
    all_rows = research.room_contributor_ranking(tmp_path, "k1", year="all")
    assert [(r["user_id"], r["points"]) for r in all_rows["rows"]] == [(14, 500), (11, 200), (10, 157), (13, 10)]
    other = research.room_contributor_ranking(tmp_path, "k2", year="2020")
    assert [(r["user_id"], r["points"]) for r in other["rows"]] == [(10, 8000)]
    with pytest.raises(ValueError):
        research.room_contributor_ranking(tmp_path, "k1", year="20")
    with pytest.raises(ValueError):
        research.room_contributor_ranking(tmp_path, "k1", month="2020-13")
    with pytest.raises(ValueError):
        research.room_contributor_ranking(tmp_path, "")
    assert research.room_contributor_ranking(tmp_path, "k1", year="2020") is year


def test_weekly_numbers_for_the_report(tmp_path):
    """週の数字: 記録の大きさ・.gz の数・取得の結果の内訳を数え、報告に貼る文を作る。30 分は使い回す。"""
    now = time.time()
    (tmp_path / "gifts").mkdir()
    (tmp_path / "gifts" / "a.jsonl").write_text("x" * 100)
    (tmp_path / "gifts" / "a.202610.jsonl.gz").write_bytes(b"y" * 10)
    with Store(tmp_path) as s:
        s.upsert_events([{"event_id": 1, "name": "e", "start": now - 5 * 86400, "end": now - 86400}])
        s.set_event_rooms(1, [{"room_id": 1, "point": 10, "rank": 1}, {"room_id": 2, "point": 5, "rank": 2}], now)
        s.conn.execute("UPDATE room_events SET try_status='ok' WHERE room_id=1")
    research._weekly_cache.clear()
    d = research.weekly_numbers(tmp_path, now)
    assert d["sizes"]["gifts"] == 110 and d["packed"]["gifts"] == 1
    assert {t["status"]: t["count"] for t in d["tries"]} == {"ok": 1, "(記録なし)": 1}
    assert "サーバーの数字" in d["text"] and "ok 1" in d["text"]
    assert research.weekly_numbers(tmp_path, now + 60) is d


def test_coverage_splits_confirmed_and_unchecked_rankings(tmp_path):
    """集まり具合: 取り終えた回を、確かめて取れた・SHOWROOM に無かった・確かめていない (前からある行など) に分けて数える。"""
    now = time.time()
    with Store(tmp_path) as s:
        s.upsert_events([{"event_id": 1, "name": "e", "start": now - 9 * 86400, "end": now - 2 * 86400}])
        s.set_event_rooms(1, [{"room_id": r, "point": 10, "rank": r} for r in (1, 2, 3)], now)
        s.conn.execute("UPDATE room_events SET final=1")
        s.conn.execute("UPDATE room_events SET ok_at=? WHERE room_id=1", (now,))
        s.conn.execute("UPDATE room_events SET gone_at=? WHERE room_id=2", (now,))
        c = research._coverage(s, now)
    m = [x for x in c["months"] if x["done"]][0]
    assert (m["done"], m["confirmed"], m["gone"], m["unchecked"]) == (3, 1, 1, 1)
    assert [y for y in c["years"] if y["done"]][0]["unchecked"] == 1  # (年が変わったばかりの日は、今年の行に回が無い)


def test_base_is_counted_in_another_process_with_the_same_result(collected, monkeypatch):
    """土台を別のプロセスで数えても、このプロセスで数えた時と同じ結果になる (終われば、使ったメモリが全部戻る)。"""
    tmp_path = collected[0]
    # 別のプロセスには上の差し替え (ギフトの一覧) が届かないので、同じ一覧をファイルに置く
    (tmp_path / "cache").mkdir(exist_ok=True)
    (tmp_path / "cache" / "gift_catalog.json").write_text(
        json.dumps({"gifts": {"5": {"gift_name": "花", "point": 100, "free": False}}}), encoding="utf-8")
    here = research.analyze(tmp_path, [], max_age=0)
    monkeypatch.setattr(research, "BASE_IN_CHILD", True)
    there = research.analyze(tmp_path, [], max_age=0)
    base = research._get_base(tmp_path)[1]
    assert base["peak_mb"] is None or base["peak_mb"] > 0
    assert there["analyzed_at"] > here["analyzed_at"]
    for k in ("candidate_count", "gifter_count", "room_count", "multi_count"):
        assert here.get(k) is not None and there.get(k) == here.get(k), k
    assert [c["user_id"] for c in there["candidates"]] == [c["user_id"] for c in here["candidates"]]
    assert not list((tmp_path / "cache").glob("analysis-base-run-*"))  # 受け渡しのファイルは残さない
    assert len(list((tmp_path / "cache").glob("analysis-base-*.db"))) == 1  # 前の土台は消す


def test_base_in_another_process_reports_a_failure(tmp_path, monkeypatch):
    """別のプロセスが失敗したら、理由つきで知らせる (前の土台を使い続ける)。"""
    monkeypatch.setattr(research, "BASE_IN_CHILD", True)
    (tmp_path / "research.db").write_text("壊れた DB")
    with pytest.raises(RuntimeError, match="別のプロセス"):
        research._base_in_child(tmp_path, 300)
