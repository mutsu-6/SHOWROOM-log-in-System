"""開催中のイベントの勝敗予想 (1 位になる確率と、特典の順位に残る確率)。SHOWROOM には問い合わせない。

作り方 (2026-12-26 に、過去 100 日の 753 イベント・6,312 件で決めて確かめた。docs/分析の見方.md「勝敗予想と、その材料の記録」):
- 材料は「期間の何割が過ぎたか (f)」と、各ルームの pt の 1 位との比 (log) だけ。イベント (ブロックがあればブロック) ごとに、
  pt の多い TOP ルームの間で 1 位になる確率を softmax で出す。重み W は過去の全件で合わせ、T で少し丸める
  (80% 以上が高めに出る癖があったため。T=1.15 で予想の確率と実際の割合がそろった)
- 足して試した 14 種の材料 (直近の伸び・ルームの過去の強さ・過去の 1 位の回数・終盤の伸び方・参加ルームの数・イベントの種類など) は、
  期間をずらした 5 回の検証で 1 位の的中を上げなかったので入れていない
- 上位 TOP の外から 1 位が出た割合 (ABSENT) の分だけ、確率を引く (イベントの初めほど多い)
- 特典の境目: 今その順位にいるルームが最後まで特典の順位に残った割合を、期間と、すぐ下との差 (その順位の pt に対する割合) ごとに数えた表 (STAY)
- 確かめた的中 (HIT): 途中の 1 位がそのまま 1 位だった割合。画面に「この時点の予想が当たった割合」として出す
- 参加ルームが増えている (途中から参加できる) イベントは当たりにくい。12/26 の予想の答え合わせで、終わった時の参加ルームが
  予想の時より多かった組は 13 組中 4 組しか当たらず、6 組はあとから見えたルームが 1 位だった (全部見えていた組は 59 組中 44 組)。
  直近 1 日の推移のルームの数が GROW_MIN 以上増えた組に印を付ける (12/26 の予想に当てはめると、印の付く組は 25 組中 14 組、
  付かない組は 47 組中 34 組が的中。1 回分なので参考)
- 残弾 (room_power) は参考として並べるだけで、確率には入れない (過去の値が残っておらず確かめていない。forecast_log が毎日ためている)

読むもの: 開催中のイベント (events)、推移の最後の 4 時間 (event_progress を event_id と時刻で)、参加ルーム (room_events を event_id で)、
ルームの名前・room_power・event_info・event_blocks (主キー)。サーバーで全部のイベントを 0.2 秒ほど。TTL のあいだ使い回す。
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

from .forecast_log import MAX_DAYS, _latest
from .research_store import Store

TOP = 8  # 確率を出すルームの数 (イベント・ブロックごと)
W = (1.266, 2.429, 0.254)  # log(pt / 1 位の pt)、それ × f、1 位かどうか
T = 1.15
ABSENT = ((0.2, 0.13), (0.36, 0.09), (0.52, 0.04), (0.64, 0.024), (0.77, 0.014), (0.89, 0.011), (1.01, 0.007))  # f まで: 上位の外から 1 位
HIT = ((0.2, 0.55), (0.36, 0.62), (0.52, 0.68), (0.64, 0.72), (0.77, 0.75), (0.89, 0.77), (1.01, 0.79))  # f まで: 途中の 1 位が勝った割合
GAPS = (0.05, 0.1, 0.2, 0.35)  # 特典の境目の差の区切り (その順位の pt に対する割合)
STAY = ((0.52, (0.36, 0.39, 0.51, 0.58, 0.82)), (0.77, (0.43, 0.43, 0.58, 0.69, 0.89)), (1.01, (0.53, 0.58, 0.70, 0.84, 0.93)))
CASES = 6312  # 確かめた件数
GROW_WINDOW = 86400  # 参加ルームがこの間に GROW_MIN 以上増えていたら印を付ける
GROW_MIN = 3
TTL = 600
_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def _pick(table: tuple[tuple[float, Any], ...], f: float) -> Any:
    return next(v for x, v in table if f <= x)


def chances(points: list[int], f: float, more: bool) -> list[float]:
    """pt の多い順の points から、それぞれが 1 位になる確率。more はこの外にもルームがいるか。"""
    p0 = points[0]
    z = [(W[0] * math.log(p / p0) + W[1] * math.log(p / p0) * f + (W[2] if i == 0 else 0.0)) / T for i, p in enumerate(points)]
    top = max(z)
    e = [math.exp(v - top) for v in z]
    total = sum(e)
    keep = 1 - _pick(ABSENT, f) if more else 1.0
    return [v / total * keep for v in e]


def stay(f: float, inside: int, outside: int) -> float:
    """今 K 位 (pt inside) のルームが、K+1 位 (outside) より上で特典の順位に残る割合。"""
    gap = (inside - outside) / inside if inside else 0.0
    i = next((k for k, g in enumerate(GAPS) if gap < g), len(GAPS))
    return _pick(STAY, f)[i]


def _rooms_before(s: Store, eid: int, at: float) -> int:
    """at の少し前に残した推移の、ルームの数 (無ければ大きな数を返して「増えた」としない)。"""
    hit = s.one("SELECT MAX(at) AS at FROM event_progress WHERE event_id=? AND at BETWEEN ? AND ?", (eid, at - 4 * 3600, at))
    if hit is None or hit["at"] is None:
        return 10**9
    return s.scalar("SELECT COUNT(*) FROM event_progress WHERE event_id=? AND at=?", (eid, hit["at"])) or 0


def races(s: Store, now: float) -> list[dict[str, Any]]:
    """開催中のイベント (ブロックごと) の勝敗予想。"""
    out: list[dict[str, Any]] = []
    events = s.all("""SELECT e.event_id, e.name, e.start, e.end, e.show_ranking, i.reward_rank FROM events e
                      LEFT JOIN event_info i USING(event_id) WHERE e.end > ? AND e.start < ? AND e.end - e.start < ?""",
                   (now, now, MAX_DAYS * 86400))
    for e in events:
        eid = e["event_id"]
        last = _latest(s, eid, now)
        if not last:
            continue
        f = (now - e["start"]) / (e["end"] - e["start"])
        grew = len(last) - _rooms_before(s, eid, now - GROW_WINDOW)
        groups: dict[int, list[tuple[int, int, float]]] = {}
        counts: dict[int, int] = {}
        for r in s.all("SELECT room_id, block_id FROM room_events WHERE event_id=?", (eid,)):
            bid = r["block_id"] if r["block_id"] is not None else -1
            counts[bid] = counts.get(bid, 0) + 1
            hit = last.get(r["room_id"])
            if hit is not None:
                groups.setdefault(bid, []).append((r["room_id"], hit[1], hit[0]))
        if len(groups) > 1:  # ブロックのあるイベントで、ブロックの分からないルームは数えない
            groups.pop(-1, None)
        names = {}
        if any(b != -1 for b in groups):
            from .event_analysis import block_name

            names = {b["block_id"]: block_name(b["group_label"], b["label"])
                     for b in s.all("SELECT block_id, group_label, label FROM event_blocks WHERE event_id=?", (eid,))}
        reward = e["reward_rank"]
        for bid, members in groups.items():
            members.sort(key=lambda x: -x[1])
            top = members[:TOP]
            probs = chances([p for _, p, _ in top], f, len(members) > len(top))
            rooms = []
            for (rid, point, at), prob in zip(top, probs):
                info = s.one("SELECT key, name FROM rooms WHERE room_id=?", (rid,))
                pw = s.one("SELECT power, left_pt FROM room_power WHERE room_id=?", (rid,))
                rooms.append({"room_id": rid, "key": (info["key"] if info is not None else None) or str(rid),
                              "name": (info["name"] if info is not None else None) or str(rid), "point": point, "chance": prob,
                              "power": pw["power"] if pw is not None else None, "left_pt": pw["left_pt"] if pw is not None else None})
            line = None
            if reward and reward > 1 and len(members) > reward:
                inside, outside = members[reward - 1][1], members[reward][1]
                line = {"rank": reward, "room_id": members[reward - 1][0], "gap": inside - outside, "stay": stay(f, inside, outside)}
            out.append({"event_id": eid, "name": e["name"], "start": e["start"], "end": e["end"], "ranking": bool(e["show_ranking"]),
                        "block_id": None if bid == -1 else bid, "block": names.get(bid) if bid != -1 else None,
                        "rooms_total": counts.get(bid, len(members)), "rooms_seen": len(members),
                        "grew": grew if grew >= GROW_MIN else 0, "elapsed": f,
                        "hit": _pick(HIT, f), "at": max(at for _, _, at in top), "reward_rank": reward, "line": line, "rooms": rooms})
    out.sort(key=lambda r: (r["end"], r["rooms"][0]["chance"] if r["rooms"] else 1))
    return out


def all_races(state_dir: Path, now: float | None = None) -> list[dict[str, Any]]:
    """races を TTL のあいだ使い回す (画面を開くたびに数え直さない)。"""
    now = time.time() if now is None else now
    key = str(state_dir)
    hit = _cache.get(key)
    if hit is None or now - hit[0] > TTL:
        with Store(state_dir) as s:
            hit = _cache[key] = (now, races(s, now))
    return hit[1]


def summary() -> dict[str, Any]:
    """画面に出す、作り方と確かめた当たり方。"""
    return {"cases": CASES, "hit": [{"until": x, "rate": v} for x, v in HIT], "checked": "2026-12-26"}
