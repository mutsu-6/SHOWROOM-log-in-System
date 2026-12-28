from showroom_keeper import event_analysis as ea
from showroom_keeper.research_store import Store

DAY = 86400
NOW = 1_800_000_000.0


def test_series_key_drops_the_numbers():
    assert ea.series_key("華金ハッピーナイト 〜木曜0時からの48時間〜Vol.54") == ea.series_key("華金ハッピーナイト 〜木曜0時からの48時間〜Vol.53")
    assert ea.series_key("やってはいけないことができる！『REEAST ROOM』イメージガール決定戦 第12弾") == \
        ea.series_key("やってはいけないことができる！『REEAST ROOM』イメージガール決定戦 第11弾")
    assert ea.series_key("【10月第2週】みんなで祝おう！誕生日パーティー♪") == ea.series_key("【11月第1週】みんなで祝おう！誕生日パーティー♪")
    assert ea.series_key("サイトモデル&SeAによるアバター制作Vol.22") != ea.series_key("日本酒の魅力を発信！")
    assert ea.series_key("vol.3") is None


def test_needed_points_from_past_events_and_projection(tmp_path):
    with Store(tmp_path) as s:
        for i, eid in enumerate((1, 2, 3)):  # 前の回 3 つ
            start, end = NOW - (30 - i * 7) * DAY, NOW - (23 - i * 7) * DAY
            s.upsert_events([{"event_id": eid, "name": f"花火大会 Vol.{eid}", "start": start, "end": end}])
            s.set_event_rooms(eid, [{"room_id": 10 + r, "point": (1000 + 100 * i) * (4 - r), "rank": r} for r in (1, 2, 3)], end + 1)
            for r in (1, 2, 3):  # 半分が過ぎた時に、最後の 4 分の 1
                s.add_progress(eid, [{"room_id": 10 + r, "point": (1000 + 100 * i) * (4 - r) // 4}], start + (end - start) / 2)
        s.upsert_events([{"event_id": 9, "name": "花火大会 Vol.9", "start": NOW - 3 * DAY, "end": NOW + 3 * DAY}])
        s.set_event_rooms(9, [{"room_id": 50, "point": 900, "rank": None}, {"room_id": 51, "point": 500, "rank": None}], NOW)
        s.upsert_events([{"event_id": 20, "name": "ちがうイベント", "start": NOW - 9 * DAY, "end": NOW - 8 * DAY}])
        n = ea.needed_points(s, 9, NOW)
    assert n["similar"] == 3
    first = next(r for r in n["ranks"] if r["rank"] == 1)
    assert first == {"rank": 1, "events": 3, "min": 3000, "median": 3300, "max": 3600}
    cur = {r["rank"]: r for r in n["current"]["ranks"]}
    assert cur[1]["now"] == 900 and cur[1]["growth"] == 4 and cur[1]["projected"] == 3600
    assert cur[2]["now"] == 500 and cur[3]["now"] is None


def test_needed_points_stay_inside_the_same_block(tmp_path):
    with Store(tmp_path) as s:
        # 総合の 1 位は Silver。Gold の必要ポイントは Gold の前の回だけを見る
        for eid, end, gold, silver in ((1, NOW - 10 * DAY, 1000, 9000), (9, NOW - DAY, 4000, 8000)):
            s.upsert_events([{"event_id": eid, "name": f"分け Vol.{eid}", "start": end - 7 * DAY, "end": end}])
            s.set_event_rooms(eid, [{"room_id": eid * 10 + 1, "point": gold, "rank": 2},
                                    {"room_id": eid * 10 + 2, "point": silver, "rank": 1}], end + 1)
            s.set_room_blocks(eid, [{"block_id": 11, "group_label": "Gold", "label": "1", "pos": 1},
                                    {"block_id": 21, "group_label": "Silver", "label": "1", "pos": 2}],
                              {eid * 10 + 1: (11, 1, gold), eid * 10 + 2: (21, 1, silver)}, end + 1)
        n = ea.needed_points(s, 9, NOW)
        gold = next(b for b in n["blocks"] if b["name"] == "Gold 1")
        silver = next(b for b in n["blocks"] if b["name"] == "Silver 1")
        st = ea.event_strength(s, 9, NOW, [91])
        room = next(r for r in st["rooms"] if r["room_id"] == 91)
    assert n["similar"] == 1 and next(r for r in n["ranks"] if r["rank"] == 1)["median"] == 9000
    assert gold["similar"] == 1 and gold["ranks"][0] == {"rank": 1, "events": 1, "min": 1000, "median": 1000, "max": 1000}
    assert gold["top"] == 4000 and silver["top"] == 8000
    assert room["place"] == 2 and room["block"] == "Gold 1" and room["block_place"] == 1 and room["block_of"] == 1
    assert st["focus"][0]["block_place"] == 1


def test_strength_and_event_choice(tmp_path):
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": r, "key": f"k{r}", "name": f"ルーム{r}"} for r in (1, 2, 3, 4)], "event", NOW)
        # 前のイベント (7 日間): ルーム 1 は 7000 pt (1 日 1000)、2 は 3500、3 は 700。4 (応援ルーム) は 2 日間で 4000 (1 日 2000)
        s.upsert_events([{"event_id": 1, "name": "前", "start": NOW - 20 * DAY, "end": NOW - 13 * DAY},
                         {"event_id": 2, "name": "短い", "start": NOW - 12 * DAY, "end": NOW - 10 * DAY}])
        s.set_event_rooms(1, [{"room_id": 1, "point": 7000, "rank": 1}, {"room_id": 2, "point": 3500, "rank": 2},
                              {"room_id": 3, "point": 700, "rank": 3}], NOW - 13 * DAY + 1)
        s.set_event_rooms(2, [{"room_id": 4, "point": 4000, "rank": 1}], NOW - 10 * DAY + 1)
        s.upsert_events([{"event_id": 9, "name": "これから", "start": NOW + DAY, "end": NOW + 8 * DAY}])
        s.set_event_rooms(9, [{"room_id": r, "point": 0, "rank": None} for r in (1, 2, 3)], NOW)
        s.upsert_event_info([{"event_id": 9, "reward_rank": 1}], NOW)
        st = ea.event_strength(s, 9, NOW, [4, 3])
        assert [r["room_id"] for r in st["rooms"]] == [1, 2, 3] and st["rooms"][0]["per_day"] == 1000
        four = st["focus"][0]
        assert four["place"] == 1 and four["of"] == 4 and not four["joined"]  # 出たら 1 位くらい
        assert st["focus"][1]["place"] == 3 and st["focus"][1]["joined"]
        ch = ea.event_choice(s, [4], NOW)
    assert [e["event_id"] for e in ch["events"]] == [9] and ch["events"][0]["focus"][0]["place"] == 1
    assert ch["events"][0]["reward_rank"] == 1


def test_league_decides_if_the_room_can_enter(tmp_path):
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": r, "key": f"k{r}", "name": f"ルーム{r}"} for r in (1, 2)], "event", NOW)
        s.upsert_events([{"event_id": 9, "name": "B と C だけ", "start": NOW + DAY, "end": NOW + 2 * DAY}])
        s.set_event_rooms(9, [{"room_id": 1, "point": 0, "rank": None}], NOW)
        s.upsert_event_info([{"event_id": 9, "league_ids": [30, 40]}], NOW)
        s.set_room_info(1, {"show_rank_subdivided": "B-3", "league_id": 30, "next_league_id": 30}, NOW, "203701")
        s.set_room_info(2, {"show_rank_subdivided": "A-1", "league_id": 20, "next_league_id": 20}, NOW, "203701")
        st = ea.event_strength(s, 9, NOW, [1, 2])
    by = {f["room_id"]: f for f in st["focus"]}
    assert by[1]["can_enter"] is True and by[1]["league"] == "B"
    assert by[2]["can_enter"] is False and by[2]["league"] == "A"
    assert st["leagues"] == ["B", "C"]


def test_api_lag(tmp_path):
    from showroom_keeper import live_events

    t = NOW - 1000
    for k in range(5):  # 1 秒に 10 pt ずつ伸びている
        live_events.append(tmp_path, "r", {"at": t + k * 100, "live_id": 1, "kind": "p5", "p": 10000 + k * 1000})
    live_events.append(tmp_path, "r", {"at": t + 201, "live_id": 1, "kind": "lag", "ws_at": t + 200, "ws": 12000, "api": 11400})
    live_events.append(tmp_path, "r", {"at": t + 301, "live_id": 1, "kind": "lag", "ws_at": t + 300, "ws": 13000, "api": 13000})
    lag = ea.api_lag(tmp_path, NOW)
    assert lag["samples"] == 2 and lag["behind"] == 0.5 and lag["median_s"] == 60 and lag["timed"] == 1


def test_api_lag_soon_counts_behind_and_keeps_the_result(tmp_path):
    """画面用は待たせない: 初めは None を返して裏で数え、次からはその結果 (ファイルにも残す) を返す。"""
    import threading
    import time

    from showroom_keeper import live_events

    now = time.time()
    t = now - 1000
    for k in range(5):  # 1 秒に 10 pt ずつ伸びている
        live_events.append(tmp_path, "r", {"at": t + k * 100, "live_id": 1, "kind": "p5", "p": 10000 + k * 1000})
    live_events.append(tmp_path, "r", {"at": t + 201, "live_id": 1, "kind": "lag", "ws_at": t + 200, "ws": 12000, "api": 11400})
    ea._lag.clear()
    assert ea.api_lag_soon(tmp_path, now) is None  # まだ数えていない (ページは待たない)
    for th in [th for th in threading.enumerate() if th.name == "api-lag"]:
        th.join(30)
    assert ea.api_lag_soon(tmp_path, now + 1)["median_s"] == 60
    ea._lag.clear()  # 起動し直した
    assert ea.api_lag_soon(tmp_path, now + 2)["samples"] == 1  # ファイルに残した結果を使う
    assert not [th for th in threading.enumerate() if th.name == "api-lag"]  # 新しいので数え直さない
