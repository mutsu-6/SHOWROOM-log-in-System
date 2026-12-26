from datetime import datetime

from showroom_keeper import forecast_log
from showroom_keeper.research_store import Store

JST = forecast_log.JST


def _at(y, m, d, h):
    return datetime(y, m, d, h, 0, tzinfo=JST).timestamp()


def _setup(s, now):
    s.upsert_events([{"event_id": 1, "name": "開催中", "start": now - 3 * 86400, "end": now + 3 * 86400},
                     {"event_id": 2, "name": "終わった", "start": now - 9 * 86400, "end": now - 86400}])
    for e in (1, 2):
        s.set_event_rooms(e, [{"room_id": r, "point": 100 * r} for r in range(1, 16)], now)
    s.add_progress(1, [{"room_id": r, "point": 10 * r} for r in range(1, 16)], now - 7200)
    s.add_progress(1, [{"room_id": r, "point": 20 * r} for r in range(1, 16)], now - 600)
    s.add_progress(2, [{"room_id": r, "point": 20 * r} for r in range(1, 16)], now - 86400 - 600)
    s.conn.execute("INSERT INTO room_power(room_id, at, power, left_pt, people, guns, mains, data) VALUES (15, ?, 5000, 1200, 7, 2, 1, '[]')",
                   (now - 3600,))


def test_records_top_rooms_of_live_events_once_a_day_after_noon(tmp_path):
    noon = _at(2026, 12, 26, 12) + 60
    with Store(tmp_path) as s:
        _setup(s, noon)
        assert not forecast_log.step(s, _at(2026, 12, 26, 11))  # 正午より前は残さない
        assert forecast_log.step(s, noon)
        assert not forecast_log.step(s, noon + 3600)  # 同じ日は 1 回だけ
        rows = s.all("SELECT * FROM forecast_log ORDER BY point DESC")
        assert len(rows) == forecast_log.TOP  # 開催中のイベントの上位だけ (終わったイベントは入れない)
        assert {r["event_id"] for r in rows} == {1}
        top = rows[0]
        assert (top["room_id"], top["point"], top["block_id"], top["day"]) == (15, 300, -1, "2026-12-26")  # 最後の推移の値
        assert (top["power"], top["left_pt"], top["people"], top["guns"]) == (5000, 1200, 7, 2)
        assert rows[1]["power"] is None  # 地力の無いルームは空で残す
        s.add_progress(1, [{"room_id": r, "point": 30 * r} for r in range(1, 16)], noon + 86400 - 600)
        assert forecast_log.step(s, noon + 86400)  # 次の日はまた残す
        assert s.scalar("SELECT COUNT(DISTINCT day) FROM forecast_log") == 2


def test_blocks_are_ranked_separately(tmp_path):
    now = _at(2026, 12, 26, 13)
    with Store(tmp_path) as s:
        _setup(s, now)
        s.conn.execute("UPDATE room_events SET block_id = CASE WHEN room_id <= 3 THEN 7 ELSE 8 END WHERE event_id=1")
        forecast_log.record(s, "2026-12-26", now)
        assert s.scalar("SELECT COUNT(*) FROM forecast_log WHERE block_id=7") == 3
        assert s.scalar("SELECT COUNT(*) FROM forecast_log WHERE block_id=8") == forecast_log.TOP
