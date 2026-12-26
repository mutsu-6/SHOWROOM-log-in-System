"""開催中のイベントの勝敗予想を、あとで答え合わせ・検証できるように、毎日 1 回その時の材料を残す (SHOWROOM には問い合わせない)。

2026-12-26 の検証 (全イベントの勝敗予想) で、過去の記録から測れる材料 (直近の伸び・ルームの過去の強さ・終盤の伸び方など 14 種) は、
今の pt の差より先を読めなかった。効きそうなのに確かめられなかったのが「残弾」(room_power: 主なギフターが勝負の時に出せる量と、
今月の残り)。room_power は作り直すたびに上書きされ、過去の値が残らない。そこで、毎日 1 回、開催中のイベントの上位のルームについて、
その時の pt と room_power を forecast_log に写しておく。1 か月ためれば、数百の勝負で「残弾の大きい 2 位は逆転しやすいか」を確かめられる。

- 時刻: 日本時間の正午を過ぎて最初の回に、その日の分を 1 回だけ (朝の写し・毎日の収集と重ならない時間)
- 読むもの: 開催中のイベント (events)、その推移の最後の 1 時間ぶん (event_progress を event_id と時刻の索引で)、参加ルームのブロック
  (room_events を event_id の索引で)、room_power (主キー)。全部読む表は無い
- 残すもの: イベント (ブロックがあればブロック) ごとに pt の多い TOP ルームだけ。1 日 1,000 行ほど (1 年で 20MB ほど)
- 全ルームの収集のスレッド (sweep) の小さな仕事として動く。視聴の処理 (asyncio) とは別のスレッドで、書き込みは 1 回の短いトランザクション
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .research_store import Store

log = logging.getLogger(__name__)

JST = timezone(timedelta(hours=9))
HOUR = 12  # 日本時間のこの時を過ぎたら、その日の分を残す
TOP = 12  # イベント (ブロック) ごとに残すルームの数
WINDOW = 4 * 3600  # 推移の最後の値を探す幅 (秒。推移は 1 時間ごと)
MAX_DAYS = 60  # これより長いイベントは数えない (期間の決まっていない常設のもの)


def due_day(now: float) -> str | None:
    """残す日 (日本時間の日付)。正午より前なら None。"""
    t = datetime.fromtimestamp(now, JST)
    return t.strftime("%Y-%m-%d") if t.hour >= HOUR else None


def step(s: Store, now: float | None = None) -> bool:
    """その日の分をまだ残していなければ残す。何かしたら True。"""
    now = time.time() if now is None else now
    day = due_day(now)
    if day is None or s.meta("forecast_log_day") == day:
        return False
    n = record(s, day, now)
    s.set_meta("forecast_log_day", day)
    log.info("勝敗予想の材料を残しました (%s・%d 行)", day, n)
    return True


def _latest(s: Store, eid: int, now: float) -> dict[int, tuple[float, int]]:
    """イベントの推移の、ルームごとの最後の値 (時刻, pt)。"""
    out: dict[int, tuple[float, int]] = {}
    for r in s.all("SELECT room_id, at, point FROM event_progress WHERE event_id=? AND at BETWEEN ? AND ?",
                   (eid, now - WINDOW, now)):
        if r["point"] and (r["room_id"] not in out or r["at"] > out[r["room_id"]][0]):
            out[r["room_id"]] = (r["at"], r["point"])
    return out


def record(s: Store, day: str, now: float) -> int:
    """開催中のイベントごとに、上位 TOP ルームの pt と room_power を forecast_log に残す (戻り値は行の数)。"""
    rows: list[tuple[Any, ...]] = []
    events = s.all("SELECT event_id FROM events WHERE end > ? AND start < ? AND end - start < ?",
                   (now, now, MAX_DAYS * 86400))
    for e in events:
        eid = e["event_id"]
        last = _latest(s, eid, now)
        if not last:
            continue
        groups: dict[int, list[tuple[int, float, int]]] = {}
        for r in s.all("SELECT room_id, block_id FROM room_events WHERE event_id=?", (eid,)):
            hit = last.get(r["room_id"])
            if hit is not None:
                bid = r["block_id"] if r["block_id"] is not None else -1
                groups.setdefault(bid, []).append((r["room_id"], hit[0], hit[1]))
        for bid, members in groups.items():
            members.sort(key=lambda x: -x[2])
            for rid, at, point in members[:TOP]:
                p = s.one("SELECT at, power, left_pt, people, guns FROM room_power WHERE room_id=?", (rid,))
                rows.append((day, eid, rid, bid, at, point,
                             *((p["power"], p["left_pt"], p["people"], p["guns"], p["at"]) if p is not None else (None,) * 5)))
    with s.tx() as c:
        c.executemany("""INSERT OR REPLACE INTO forecast_log(day, event_id, room_id, block_id, at, point, power, left_pt, people,
                         guns, power_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", rows)
    return len(rows)
