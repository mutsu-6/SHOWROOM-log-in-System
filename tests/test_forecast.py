import time

from showroom_keeper import explore, forecast
from showroom_keeper.research_store import Store


def _setup(s, now, points):
    s.upsert_events([{"event_id": 1, "name": "開催中", "start": now - 3 * 86400, "end": now + 86400},
                     {"event_id": 2, "name": "終わった", "start": now - 9 * 86400, "end": now - 86400}])
    rooms = [{"room_id": r, "point": p} for r, p in points.items()]
    for e in (1, 2):
        s.set_event_rooms(e, rooms, now)
    s.add_progress(1, rooms, now - 600)
    s.add_progress(2, rooms, now - 86400 - 600)


def test_chances_follow_the_gap_and_the_elapsed_part():
    early = forecast.chances([1000, 900, 500], 0.2, False)
    late = forecast.chances([1000, 900, 500], 0.9, False)
    assert abs(sum(early) - 1) < 1e-9
    assert early[0] > early[1] > early[2]
    assert late[0] > early[0]  # 終わりに近いほど、今の 1 位が勝ちやすい
    assert sum(forecast.chances([1000, 900], 0.2, True)) < 1  # 上位の外から 1 位が出る分を引く
    assert forecast.stay(0.9, 1000, 400) > forecast.stay(0.9, 1000, 990) > forecast.stay(0.3, 1000, 990) - 0.2


def test_races_of_live_events_with_blocks_and_reward_line(tmp_path):
    now = time.time()
    with Store(tmp_path) as s:
        _setup(s, now, {r: 100 * r for r in range(1, 13)})
        s.conn.execute("INSERT INTO event_info(event_id, at, reward_rank) VALUES (1, ?, 3)", (now,))
        s.conn.execute("INSERT INTO room_power(room_id, at, power, left_pt, people, guns, mains, data) VALUES (12, ?, 5000, 1200, 7, 2, 1, '[]')",
                       (now,))
        rows = forecast.races(s, now)
        assert [r["event_id"] for r in rows] == [1]  # 終わったイベントは出さない
        r = rows[0]
        assert len(r["rooms"]) == forecast.TOP and r["rooms_total"] == 12
        assert [x["room_id"] for x in r["rooms"][:2]] == [12, 11]
        assert r["rooms"][0]["power"] == 5000 and r["rooms"][1]["power"] is None
        assert r["line"]["rank"] == 3 and r["line"]["room_id"] == 10 and r["line"]["gap"] == 100
        assert 0.5 < r["elapsed"] < 0.9 and r["block"] is None
        assert r["grew"] == 0  # 1 日前の推移が無い時は印を付けない
        s.add_progress(1, [{"room_id": r, "point": 50 * r} for r in range(1, 9)], now - 86400 - 600)
        assert forecast.races(s, now)[0]["grew"] == 4  # 1 日で 8 → 12 ルーム
        s.conn.execute("""INSERT INTO event_blocks(event_id, block_id, group_label, label) VALUES (1, 7, 'A', 'A'), (1, 8, 'B', 'B')""")
        s.conn.execute("UPDATE room_events SET block_id = CASE WHEN room_id <= 6 THEN 7 ELSE 8 END WHERE event_id=1")
        rows = forecast.races(s, now)
        assert sorted(len(r["rooms"]) for r in rows) == [6, 6]
        assert {r["block"] for r in rows} == {"A", "B"}


def test_event_forecast_filters_by_event_and_caches(tmp_path):
    now = time.time()
    with Store(tmp_path) as s:
        _setup(s, now, {1: 500, 2: 400})
    forecast._cache.clear()
    d = explore.event_forecast(tmp_path, 1)
    assert len(d["races"]) == 1 and d["method"]["cases"] == forecast.CASES
    assert explore.event_forecast(tmp_path, 99)["races"] == []
    with Store(tmp_path) as s:
        s.conn.execute("DELETE FROM event_progress")
    assert len(explore.event_forecast(tmp_path)["races"]) == 1  # TTL のあいだは使い回す
    forecast._cache.clear()
