import json
import time

import pytest

from showroom_keeper import listing
from showroom_keeper.gifts import record_gift


def _setup(tmp_path, monkeypatch):
    # 他のテストの読み込み結果を持ち越さない
    monkeypatch.setattr(listing, "_names_cache", None)
    monkeypatch.setattr(listing, "_file_cache", {})
    monkeypatch.setattr(listing, "_event_cache", None)
    monkeypatch.setattr(listing, "_live_cache", None)
    monkeypatch.setattr(listing, "_search_cache", {})
    monkeypatch.setattr(listing, "_user_cache", {})
    monkeypatch.setattr(listing, "_name_misses", {})
    monkeypatch.setattr(listing, "LISTENERS_TTL", 0)  # 一覧を使い回さない (テストの中で記録を足して、すぐ確かめるため)
    monkeypatch.setattr(listing, "WARM_EVERY", 0)  # 先に数えておく間隔も空けない
    monkeypatch.setattr(listing, "WARM_IDLE", 0)
    monkeypatch.setattr(listing, "gift_catalog", lambda state_dir, rooms=None: {
        1: {"gift_name": "星", "point": 1, "free": True}, 100: {"gift_name": "花火", "point": 100, "free": False}})
    now = time.time()
    record_gift(tmp_path, "room_a", 1, {"t": 2, "u": 7, "ac": "たろう", "g": 100, "n": 2, "created_at": now - 3600})
    record_gift(tmp_path, "room_a", 1, {"t": 2, "u": 8, "ac": "はなこ", "g": 1, "n": 10, "created_at": now - 60})
    record_gift(tmp_path, "room_b", 2, {"t": 2, "u": 7, "ac": "タロウ改", "g": 1, "n": 5, "created_at": now - 10 * 86400})
    return now


def test_room_names_are_remembered_only_when_changed(tmp_path, monkeypatch):
    monkeypatch.setattr(listing, "_names_cache", None)
    listing.remember_rooms(tmp_path, {"room_a": ("Aの部屋", 11)})
    path = tmp_path / "gifts" / "_rooms.json"
    first = path.stat().st_mtime_ns
    listing.remember_rooms(tmp_path, {"room_a": ("Aの部屋", 11)})  # 同じなら書き込まない
    assert path.stat().st_mtime_ns == first
    listing.remember_rooms(tmp_path, {"room_a": (None, None), "room_b": ("Bの部屋", 22)})  # 分からない値で消さない
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "room_a": {"name": "Aの部屋", "room_id": 11}, "room_b": {"name": "Bの部屋", "room_id": 22}}


def test_list_rooms_combines_settings_records_and_live(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    listing.remember_rooms(tmp_path, {"room_a": ("Aの部屋", 11)})
    rooms = {r["key"]: r for r in listing.list_rooms(
        tmp_path, {"rooms": ["watched"], "record_rooms": ["room_b"]}, live={"watched": "見てる部屋"})}
    assert set(rooms) == {"watched", "room_a", "room_b"}
    assert rooms["watched"]["is_live"] and rooms["watched"]["name"] == "見てる部屋" and rooms["watched"]["records"] == 0
    assert rooms["room_a"]["name"] == "Aの部屋" and rooms["room_a"]["records"] == 2
    assert rooms["room_b"]["tags"] == ["record", "has_records"]


def test_listeners_are_aggregated_across_rooms_with_period_and_room_filters(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    every = {u["user_id"]: u for u in listing.list_listeners(tmp_path)["listeners"]}
    taro = every[7]
    assert (taro["points"], taro["paid_points"], taro["free_points"], taro["times"], taro["room_count"]) == (205, 200, 5, 2, 2)
    assert taro["name"] == "たろう" and taro["names"] == ["たろう", "タロウ改"]  # 最近の名前が先
    week = {u["user_id"] for u in listing.list_listeners(tmp_path, days=7)["listeners"]}
    assert week == {7, 8}
    assert [u["points"] for u in listing.list_listeners(tmp_path, days=7)["listeners"]] == [200, 10]
    only_b = listing.list_listeners(tmp_path, room="room_b")["listeners"]
    assert [(u["user_id"], u["points"]) for u in only_b] == [(7, 5)]


def test_listener_detail_shows_every_room(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    d = listing.listener_detail(tmp_path, "7")
    assert d["found"] and d["total"]["points"] == 205
    assert [(r["key"], r["points"]) for r in d["rooms"]] == [("room_a", 200), ("room_b", 5)]
    assert d["history"][0]["gift"] == "花火" and len(d["history"]) == 2
    assert listing.listener_detail(tmp_path, "999")["found"] is False


def test_listener_pages_read_only_the_needed_files(tmp_path, monkeypatch):
    """ギフターのページはギフト 1 件ずつの表、ギフターの一覧 (すべての期間) は送り主の表だけを読み、記録のファイルを読まない
    (前は開くたびに記録のファイルを読んでいた)。表にまだ足していないルームは、ファイルを読む。"""
    now = _setup(tmp_path, monkeypatch)
    record_gift(tmp_path, "room_c", 3, {"t": 2, "u": 8, "ac": "はなこ", "g": 100, "n": 1, "created_at": now - 30})
    read = []
    real = listing._load_file
    monkeypatch.setattr(listing, "_load_file", lambda path: read.append(path.stem) or real(path))
    assert listing.listener_detail(tmp_path, "7")["total"]["points"] == 205
    assert read == []
    read.clear()
    every = {u["user_id"]: u for u in listing.list_listeners(tmp_path)["listeners"]}
    assert read == [] and every[8]["points"] == 110 and every[8]["room_count"] == 2
    # 新しく増えたルーム (まだ表に足していない) は、ファイルを読んで出す
    monkeypatch.setattr("showroom_keeper.catchup.soon", lambda *a, **k: False)
    record_gift(tmp_path, "room_d", 4, {"t": 2, "u": 7, "ac": "たろう", "g": 100, "n": 1, "created_at": now - 10})
    assert listing.listener_detail(tmp_path, "7")["total"]["points"] == 305
    assert {u["user_id"]: u for u in listing.list_listeners(tmp_path)["listeners"]}[7]["points"] == 305


def test_listeners_in_a_period_come_from_the_gift_events_table(tmp_path, monkeypatch):
    """期間を決めたギフターの一覧は、ギフト 1 件ずつの表 (gift_events) から出し、ファイルを読まない
    (前は、その間に送りのあったルームのファイルを全部読んでいた。サーバーで 41〜44 秒・メモリ +520MB)。"""
    now = _setup(tmp_path, monkeypatch)
    record_gift(tmp_path, "room_c", 3, {"t": 2, "u": 7, "ac": "たろう", "g": 1, "n": 3, "created_at": now - 30})
    listing.list_listeners(tmp_path)  # 表に足す
    read = []
    real = listing._load_file
    monkeypatch.setattr(listing, "_load_file", lambda path: read.append(path.stem) or real(path))
    week = {u["user_id"]: u for u in listing.list_listeners(tmp_path, days=7)["listeners"]}
    assert read == []
    taro, hana = week[7], week[8]
    assert (taro["points"], taro["paid_points"], taro["free_points"], taro["count"], taro["times"], taro["room_count"]) == (203, 200, 3, 5, 2, 2)
    assert taro["name"] == "たろう" and taro["names"] == ["たろう"]  # 10 日前の名前 (タロウ改) は出さない
    assert [r["key"] for r in taro["rooms"]] == ["room_a", "room_c"]
    assert (hana["points"], hana["count"], hana["name"]) == (10, 10, "はなこ")
    assert taro["first_at"] == pytest.approx(now - 3600) and taro["last_at"] == pytest.approx(now - 30)
    # まだ表に足していないルームは、ファイルを読んで足す
    monkeypatch.setattr("showroom_keeper.catchup.soon", lambda *a, **k: False)
    record_gift(tmp_path, "room_d", 4, {"t": 2, "u": 7, "ac": "たろう", "g": 100, "n": 1, "created_at": now - 10})
    assert {u["user_id"]: u for u in listing.list_listeners(tmp_path, days=7)["listeners"]}[7]["points"] == 303
    assert read == ["room_d"]


def test_listener_detail_charts_show_when_where_and_how_much(tmp_path, monkeypatch):
    from datetime import datetime

    from showroom_keeper.status import JST

    _setup(tmp_path, monkeypatch)
    start = datetime(2026, 10, 12, 21, 0, tzinfo=JST).timestamp()  # 月曜 21 時
    record_gift(tmp_path, "room_c", 9, {"t": 2, "u": 99, "ac": "べつ", "g": 1, "n": 1, "created_at": start})
    record_gift(tmp_path, "room_c", 9, {"t": 2, "u": 5, "ac": "じろう", "g": 100, "n": 3, "created_at": start + 25 * 60})
    record_gift(tmp_path, "room_c", 9, {"t": 2, "u": 5, "ac": "じろう", "g": 1, "n": 10, "created_at": start + 5 * 3600})
    record_gift(tmp_path, "room_c", 10, {"t": 2, "u": 5, "ac": "じろう", "g": 1, "n": 2, "created_at": start + 2 * 86400})
    record_gift(tmp_path, "room_c", None, {"t": 2, "u": 5, "ac": "じろう", "g": 1, "n": 1, "created_at": start + 2 * 86400 + 3600})
    from showroom_keeper.research_store import Store

    with Store(tmp_path) as s:  # 配信の始まりは、配信中の一覧 (room_lives) から
        s.upsert_rooms([{"room_id": 300, "key": "room_c"}], "live", start)
        s.conn.executemany("INSERT INTO room_lives(room_id, started_at, live_id, last_seen) VALUES (300, ?, ?, ?)",
                           [(start, 9, start + 5 * 3600 + 60), (start + 2 * 86400, 10, start + 2 * 86400 + 600)])
    c = listing.listener_detail(tmp_path, 5)["charts"]
    assert sum(t["paid"] + t["free"] for t in c["timing"]) == 3  # どの配信か分からない (配信が終わったあとの) 1 回は数えない
    assert [d["day"] for d in c["daily"]] == ["2026-10-12", "2026-10-13", "2026-10-14"]  # 送らなかった日も 0 で出す
    assert c["daily"][0] == {"day": "2026-10-12", "paid": 300, "free": 0, "rooms": {"room_c": 300}}
    assert c["daily"][1]["free"] == 10 and c["daily"][2]["free"] == 3
    assert c["heatmap"]["paid"][0][21] == 300 and c["heatmap"]["free"][1][2] == 10  # 26 時 = 火曜 2 時
    timing = {t["from"]: t for t in c["timing"]}
    assert timing[20]["paid"] == 1  # 配信が始まってから 25 分後
    assert timing[180]["free"] == 1  # 180 分以降はまとめる
    assert timing[0]["free"] == 1  # 別の配信では、その配信の始まり
    sizes = {s["from"]: s for s in c["sizes"]}
    assert sizes[100]["paid"] == 1 and sizes[10]["free"] == 1 and sizes[1]["free"] == 2
    assert c["rooms"] == ["room_c"]


def test_events_list_marks_state_recording_and_cached_ranking(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    now = time.time()
    pages = {
        "/api/event/search?status=1&page=1": {"event_list": [
            {"event_url_key": "now", "event_id": 1, "event_name": "開催中", "started_at": now - 100, "ended_at": now + 100}],
            "next_page": 2},
        "/api/event/search?status=1&page=2": {"event_list": [], "next_page": None},
        "/api/event/search?status=3&page=1": {"event_list": [
            {"event_url_key": "soon", "event_id": 2, "event_name": "これから", "started_at": now + 100, "ended_at": now + 200}],
            "next_page": None},
        "/api/event/search?status=4&page=1": {"event_list": [
            {"event_url_key": "past", "event_id": 4, "event_name": "終わった", "started_at": now - 900, "ended_at": now - 800}],
            "next_page": None},
        "/api/event/mine/abstraction": {"event_id": 3, "title": "設定済み", "event_start_at": now - 300, "event_end_at": now - 200},
    }
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "contribution_1.json").write_text("{}", encoding="utf-8")
    events = {e["key"]: e for e in listing.list_events(tmp_path, ["mine"], get=pages.__getitem__)}
    assert (events["now"]["state"], events["soon"]["state"], events["mine"]["state"]) == ("ongoing", "upcoming", "ended")
    assert events["past"]["state"] == "ended" and events["past"]["title"] == "終わった"
    assert events["mine"]["recording"] and not events["now"]["recording"]
    assert events["now"]["official_cached"] and not events["soon"]["official_cached"]


def test_unknown_room_names_are_looked_up_once(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    calls = []

    def get(path):
        calls.append(path)
        if "offline_room" in path:
            return {"room_id": 33, "room_name": "配信していない部屋", "is_live": False}
        raise OSError("down")

    rooms = {r["key"]: r for r in listing.list_rooms(tmp_path, {"record_rooms": ["offline_room"]}, lookup=get)}
    assert rooms["offline_room"]["name"] == "配信していない部屋" and rooms["offline_room"]["room_id"] == 33
    assert rooms["room_a"]["name"] == "room_a"  # 取れなかったものは room_url_key のまま
    before = len(calls)
    listing.list_rooms(tmp_path, {"record_rooms": ["offline_room"]}, lookup=get)
    assert not any("offline_room" in c for c in calls[before:])  # 覚えた名前は問い合わせ直さない


def test_rooms_include_every_live_room_and_showroom_search(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    listing.remember_rooms(tmp_path, {"room_a": ("Aの部屋", 11)})
    calls = []

    def get(path):
        calls.append(path)
        if path == "/api/live/onlives":
            return {"onlives": [
                {"genre_id": 0, "genre_name": "人気", "lives": [
                    {"room_url_key": "live_x", "main_name": "配信中X", "room_id": 5, "view_num": 300, "follower_num": 50, "genre_id": 102}]},
                {"genre_id": 102, "genre_name": "アイドル", "lives": [
                    {"room_url_key": "live_x", "main_name": "配信中X", "room_id": 5, "view_num": 300, "follower_num": 50, "genre_id": 102},
                    {"room_url_key": "room_a", "main_name": "Aの部屋", "room_id": 11, "view_num": 10, "genre_id": 102}]}]}
        if path.startswith("/api/search/room?word="):
            return {"result": [{"room_url_key": "found", "name": "検索で見つかった部屋", "room_id": 9, "is_online": False,
                                "follower_num": 1000, "genre_name": "idol"}]}
        if path == "/api/room/status?room_url_key=typed_key":
            return {"room_id": 12, "room_name": "URLで入れた部屋"}
        raise OSError("down")

    plain = {r["key"] for r in listing.list_rooms(tmp_path, {}, get=get)}
    assert plain == {"room_a", "room_b"} and not calls  # showroom を付けない時は SHOWROOM に問い合わせない
    rooms = {r["key"]: r for r in listing.list_rooms(tmp_path, {}, showroom=True, get=get)}
    x = rooms["live_x"]
    assert x["is_live"] and (x["viewers"], x["followers"], x["genre"]) == (300, 50, "アイドル") and not x["registered"]
    assert rooms["room_a"]["is_live"] and rooms["room_a"]["records"] == 2 and rooms["room_a"]["name"] == "Aの部屋"
    found = {r["key"]: r for r in listing.list_rooms(tmp_path, {}, showroom=True, q="検索", get=get)}
    assert found["found"]["hit"] and found["found"]["followers"] == 1000 and not found["live_x"]["hit"]
    typed = {r["key"]: r for r in listing.list_rooms(tmp_path, {}, showroom=True, q="https://www.showroom-live.com/r/typed_key",
                                                     lookup=get, get=get)}
    assert typed["typed_key"]["hit"] and typed["typed_key"]["name"] == "URLで入れた部屋"


def test_rooms_still_listed_when_showroom_is_down(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)

    def down(path):
        raise OSError("down")

    rooms = {r["key"] for r in listing.list_rooms(tmp_path, {"rooms": ["w"]}, showroom=True, q="なにか", get=down)}
    assert rooms == {"w", "room_a", "room_b"}


def test_lookup_user_by_id(monkeypatch):
    import urllib.error

    monkeypatch.setattr(listing, "_user_cache", {})
    calls = []

    def get(path):
        calls.append(path)
        if path.endswith("=5"):
            return {"name": "みる", "avatar_url": "https://static.showroom-live.com/a.png", "fan_level": 30, "description": "こんにちは"}
        raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)

    assert listing.lookup_user("5", get=get) == {"user_id": 5, "name": "みる", "avatar": "https://static.showroom-live.com/a.png",
                                                 "level": 30, "description": "こんにちは"}
    assert listing.lookup_user(404, get=get) is None
    listing.lookup_user(5, get=get)
    assert len(calls) == 2  # 調べた結果は使い回す


def test_gift_catalog_is_refreshed_after_each_scheduled_update(tmp_path, monkeypatch):
    monkeypatch.setattr(listing, "_names_cache", None)
    from showroom_keeper.schedule import previous_time

    now = time.time()
    last = previous_time(now, listing.GIFT_UPDATE_SLOTS)
    assert listing.catalog_is_stale(last - 60, now)  # 予定の時刻より前に取った表は古い
    assert not listing.catalog_is_stale(max(last, now - 60) + 1, now)
    assert listing.catalog_is_stale(now - 2 * 86400, now)

    listing.remember_rooms(tmp_path, {"a": ("A", 1), "b": ("B", 2)})
    for key in ("a", "b"):  # 予定の時刻には、記録のあるルームの一覧を取り直す
        record_gift(tmp_path, key, 1, {"t": 2, "u": 7, "ac": "たろう", "g": 10, "n": 1, "created_at": now})
    tables = {1: {10: {"gift_name": "星", "point": 1, "free": True}},
              2: {10: {"gift_name": "星", "point": 1, "free": True}, 20: {"gift_name": "花火", "point": 100, "free": False}}}
    r = listing.refresh_gift_catalog(tmp_path, get_catalog=tables.__getitem__, live_room_ids=[])
    assert r == {"ok": True, "count": 2, "added": [], "changed": [], "first": True}  # ルームごとの一覧を合わせる
    tables[2][20] = {"gift_name": "花火", "point": 300, "free": False}
    tables[2][30] = {"gift_name": "新作", "point": 500, "free": False}
    r = listing.refresh_gift_catalog(tmp_path, get_catalog=tables.__getitem__, live_room_ids=[])
    assert (r["added"], r["changed"]) == (["新作"], ["花火"])
    assert listing.gift_catalog(tmp_path)[20]["point"] == 300  # 取り直した直後は保存した表を使う

    def down(room_id):
        raise OSError("down")

    assert listing.refresh_gift_catalog(tmp_path, get_catalog=down, live_room_ids=[])["ok"] is False
    assert listing.gift_catalog(tmp_path)[30]["gift_name"] == "新作"  # 取れなくても前の表は残す


async def test_keeper_refreshes_gifts_at_start(monkeypatch, tmp_path):
    import asyncio

    from conftest import REAL_GIFT_UPDATES
    from showroom_keeper.config import Config
    from showroom_keeper.keeper import Keeper

    calls = []
    monkeypatch.setattr(listing, "GIFT_UPDATE_SLOTS", listing.GIFT_UPDATE_SLOTS)  # テストのあとに戻す
    monkeypatch.setattr(listing, "refresh_gift_catalog",
                        lambda state_dir: calls.append(state_dir) or {"ok": True, "count": 1, "added": ["新作"], "changed": []})
    k = Keeper(Config(state_file=tmp_path / "s.json", web_port=1, gift_update_days="mon", gift_update_times="0:00"))
    task = asyncio.ensure_future(REAL_GIFT_UPDATES(k))
    for _ in range(100):
        if calls:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    assert calls == [tmp_path] and listing.GIFT_UPDATE_SLOTS == [(0, 0, 0)]


def test_gift_catalog_merges_every_room_and_reuses_fetched_rooms(tmp_path, monkeypatch):
    monkeypatch.setattr(listing, "_names_cache", None)
    listing.remember_rooms(tmp_path, {"room_a": ("A", 11), "room_b": ("B", 22)})
    calls = []
    lists = {11: {1: {"gift_name": "星", "point": 1, "free": True}},
             22: {1: {"gift_name": "星", "point": 1, "free": True}, 500: {"gift_name": "B だけ", "point": 500, "free": False}}}

    def fetch(room_id):
        calls.append(room_id)
        return lists[room_id]

    monkeypatch.setattr(listing, "fetch_catalog", fetch)
    assert set(listing.gift_catalog(tmp_path, ["room_a"])) == {1}
    assert set(listing.gift_catalog(tmp_path, ["room_a", "room_b"])) == {1, 500}  # ルームだけのギフトも数える
    assert calls == [11, 22]  # 取ったルームは取り直さない
    assert set(listing.gift_catalog(tmp_path, ["room_a"])) == {1, 500} and calls == [11, 22]


def test_gift_catalog_retries_failed_room_only_after_a_day(tmp_path, monkeypatch):
    monkeypatch.setattr(listing, "_names_cache", None)
    listing.remember_rooms(tmp_path, {"room_a": ("A", 11)})
    calls = []

    def down(room_id):
        calls.append(room_id)
        raise OSError("down")

    monkeypatch.setattr(listing, "fetch_catalog", down)
    assert listing.gift_catalog(tmp_path, ["room_a"]) == {}
    listing.gift_catalog(tmp_path, ["room_a"])
    assert calls == [11]


def test_missing_rooms_are_not_looked_up_every_time(tmp_path, monkeypatch):
    import urllib.error

    monkeypatch.setattr(listing, "_names_cache", None)
    monkeypatch.setattr(listing, "_name_misses", {})
    calls = []

    def get(path):
        calls.append(path)
        raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)

    listing.fill_unknown_names(tmp_path, ["gone"], get=get)
    listing.fill_unknown_names(tmp_path, ["gone"], get=get)
    assert len(calls) == 1
    monkeypatch.setattr(listing, "_name_misses", {"gone": time.time() - 1})  # 時間が経てば問い合わせ直す
    listing.fill_unknown_names(tmp_path, ["gone"], get=get)
    assert len(calls) == 2


def test_room_names_written_by_another_process_are_kept(tmp_path, monkeypatch):
    import os

    monkeypatch.setattr(listing, "_names_cache", None)
    listing.remember_rooms(tmp_path, {"room_a": ("A", 11)})
    path = tmp_path / "gifts" / "_rooms.json"
    path.write_text(json.dumps({"room_a": {"name": "A", "room_id": 11}, "other": {"name": "別", "room_id": 5}}),
                    encoding="utf-8")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))  # 別のプロセスが後から書いた
    listing.remember_rooms(tmp_path, {"room_b": ("B", 22)})
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {"room_a", "other", "room_b"}


def test_rooms_fetched_before_scheduled_update_are_fetched_again(tmp_path, monkeypatch):
    from showroom_keeper.schedule import previous_time

    monkeypatch.setattr(listing, "_names_cache", None)
    listing.remember_rooms(tmp_path, {"room_a": ("A", 11)})
    calls = []
    monkeypatch.setattr(listing, "fetch_catalog", lambda rid: calls.append(rid) or {1: {"gift_name": "星", "point": 1, "free": True}})
    listing.gift_catalog(tmp_path, ["room_a"])
    listing.gift_catalog(tmp_path, ["room_a"])
    assert calls == [11]
    path = tmp_path / "cache" / "gift_catalog.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["rooms"]["11"] = previous_time(time.time(), listing.GIFT_UPDATE_SLOTS) - 60  # 予定の時刻の前に取った
    path.write_text(json.dumps(data), encoding="utf-8")
    listing.gift_catalog(tmp_path, ["room_a"])
    assert calls == [11, 11]


def test_file_cache_forgets_old_files(tmp_path, monkeypatch):
    from showroom_keeper import listing

    monkeypatch.setattr(listing, "FILE_CACHE_ROWS", 3)
    monkeypatch.setattr(listing, "_file_cache", {})
    paths = []
    for name in ("a", "b", "c"):
        p = tmp_path / f"{name}.jsonl"
        p.write_text("".join(json.dumps({"at": i, "gift_id": 1}) + "\n" for i in range(2)))
        paths.append(p)
    for p in paths:
        assert len(listing._load_file(p)) == 2  # 忘れても、読み直して返す
    assert list(listing._file_cache) == [paths[2]]  # 上限 3 行なので、最後に読んだ 1 ファイル (2 行) だけ覚える


def test_gifter_page_reads_gifts_from_the_table_not_the_files(tmp_path, monkeypatch):
    """ギフターのページは、ギフト 1 件ずつを表 (gift_events) から引き、記録のファイルを読み直さない (新しい分だけ足す)。"""
    from pathlib import Path

    from showroom_keeper import once, research
    from showroom_keeper.research_store import Store

    now = _setup(tmp_path, monkeypatch)
    research.gifter_detail(tmp_path, 7, [])  # 表に足す
    with Store(tmp_path) as s:
        assert s.scalar("SELECT COUNT(*) FROM gift_events") == 3
    opened = []
    real = Path.open
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: opened.append(self.name) or real(self, *a, **k))
    d = research.gifter_detail(tmp_path, 7, [], "more")  # 記録したギフトの型は、あとから読む分析
    assert not [n for n in opened if n.endswith(".jsonl") and n.startswith("room_")]
    assert d["habits"] and sum(r["points"] for r in d["recorded_types"]["stars"]) == 205
    # 新しく増えた分は、その分だけ足して出る (あとから読む分析は GIFTER_MORE_TTL 秒使い回すので、使い回しを忘れてから見る)
    record_gift(tmp_path, "room_a", 1, {"t": 2, "u": 7, "ac": "たろう", "g": 100, "n": 1, "created_at": now})
    assert sum(r["points"] for r in research.gifter_detail(tmp_path, 7, [], "more")["recorded_types"]["stars"]) == 205
    once.forget(lambda k: k[0] == "gifter-more")
    d = research.gifter_detail(tmp_path, 7, [], "more")
    assert sum(r["points"] for r in d["recorded_types"]["stars"]) == 305


def test_warm_listeners_waits_while_memory_is_tight(tmp_path, monkeypatch):
    """メモリの空きが少ない時は、前の結果があれば、ギフターの一覧を先に数え直さない (次の機会に回す)。"""
    from showroom_keeper import memory

    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(listing, "_listeners_cache", {})
    calls = []
    real = listing._list_listeners
    monkeypatch.setattr(listing, "_list_listeners", lambda *a: calls.append(a) or real(*a))
    monkeypatch.setattr(memory, "free_mb", lambda: 100.0)
    listing.warm_listeners(tmp_path)  # 前の結果が無ければ、空きが少なくても数える
    listing.warm_listeners(tmp_path)
    assert len(calls) == 1
    monkeypatch.setattr(memory, "free_mb", lambda: 1500.0)
    listing.warm_listeners(tmp_path)
    assert len(calls) == 2


def test_release_memory_does_not_fail():
    from showroom_keeper import memory

    memory.release()
    memory.release()


def test_warm_listeners_does_not_wait_for_other_heavy_work(tmp_path, monkeypatch):
    """ほかの重い集計 (分析など) が動いている時は、前の結果があれば待たずに次の機会に回す (収集を止めない)。"""
    import threading

    from showroom_keeper import memory

    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(listing, "_listeners_cache", {})
    listing.warm_listeners(tmp_path)
    calls = []
    monkeypatch.setattr(listing, "_list_listeners", lambda *a: calls.append(a) or {})
    held, done = threading.Event(), threading.Event()

    def other():
        with memory.heavy():
            held.set()
            done.wait(10)

    t = threading.Thread(target=other)
    t.start()
    held.wait(10)
    listing.warm_listeners(tmp_path)
    done.set()
    t.join(10)
    assert calls == []
    listing.warm_listeners(tmp_path)
    assert len(calls) == 1


def test_list_from_table_skips_senders_added_between_reads():
    """合計を読んだあとに裏で足された送り主が、多いルームの行にだけいても止まらない (2026-10-20 に「listeners」が KeyError で止まった)。"""
    from showroom_keeper import listing

    totals = [(1, 3, 300, 0, 10.0, 20.0, "a", 1)]
    top = [(1, "k1", 300), (2, "k1", 50)]  # 2 は合計に無い
    r = listing._from_table([totals, top], [], {}, {})
    assert [u["user_id"] for u in r["listeners"]] == [1] and r["listeners"][0]["rooms"][0]["points"] == 300


def test_listener_lists_are_kept_as_json_and_only_a_few(tmp_path, monkeypatch):
    """ギフターの一覧は JSON のバイト列で、LISTENERS_KEEP 個まで覚える。「すべての期間」の一覧は忘れない。"""
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(listing, "LISTENERS_TTL", 60)
    monkeypatch.setattr(listing, "_listeners_cache", {})
    monkeypatch.setattr(listing, "LISTENERS_KEEP", 2)
    every = listing.listeners_json(tmp_path)
    assert isinstance(every, bytes) and json.loads(every)["total"] == 2
    for days in (1, 7, 30):
        listing.listeners_json(tmp_path, days)
    assert sorted(k[1] or 0 for k in listing._listeners_cache) == [0, 30]
    assert listing.list_listeners(tmp_path)["total"] == 2


def test_warm_listeners_only_hourly_when_viewed_and_rarely_when_not(tmp_path, monkeypatch):
    """ギフターの一覧を先に数えるのは、最近開いていれば 1 時間ごと、開いていなければ 5 時間ごと (前は 10 分ごとで、
    そのたびに本体で一時的に最大 281MB 使っていた。2027-01-01)。"""
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(listing, "_listeners_cache", {})
    monkeypatch.setattr(listing, "WARM_EVERY", 3600)
    monkeypatch.setattr(listing, "WARM_IDLE", 5 * 3600)
    monkeypatch.setattr(listing, "_listeners_viewed", 0.0)
    calls = []
    real = listing._list_listeners
    monkeypatch.setattr(listing, "_list_listeners", lambda *a: calls.append(a) or real(*a))
    now = time.time()
    listing.warm_listeners(tmp_path, now)  # 前の結果が無いので数える
    listing.warm_listeners(tmp_path, now + 2 * 3600)  # 開いていないので 5 時間までは数えない
    assert len(calls) == 1
    listing.warm_listeners(tmp_path, now + 5 * 3600 + 1)
    assert len(calls) == 2
    monkeypatch.setattr(listing, "LISTENERS_TTL", 60)
    listing.listeners_json(tmp_path)  # 開いた (前の結果をすぐ返す)
    at = listing._listeners_cache[(str(tmp_path), None, None)][0]
    listing.warm_listeners(tmp_path, at + 600)  # 10 分では数えない
    assert len(calls) == 2
    listing.warm_listeners(tmp_path, at + 3601)  # 開いていれば 1 時間で数える
    assert len(calls) == 3
