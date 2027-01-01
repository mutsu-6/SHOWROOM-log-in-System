"""Python が少しずつ大きくなる原因を、どの行が持ち続けているかで突き止める (1 日 1 回・10 分だけ)。

2026-12-30〜2027-01-01 の自己点検 (mem_history) で、本体の Python は管理画面を使っていない時間も 1 時間に約 35MB ずつ増え、
増えていたのは Python のもの (数が 9 時間で 3.6 倍) だった。名前の付いた使い回しの入れ物は増えておらず、どこが持っているかは
件数だけでは分からない。そこで、Python の標準の道具 tracemalloc を短い間だけ動かし、その間に作られて、終わりにまだ残っている
ものを、作った行ごとに数える (ため込んでいる行が上に来る。その時に使っている途中のものも入るので、何日か続けて上に出る行が疑わしい)。

視聴を止めないための歯止め:
- 動かすのは日本時間 HOURS の間、前の測定から EVERY 秒たった時だけ。メモリの空きが MIN_FREE_MB より少ない時・自己点検が
  サーバーが重いとして後回しにしている時・重い集計が動いている時は始めない
- 呼び出しの記録は 1 段だけ (FRAMES)。動いている間はメモリの確保が遅くなり、1 つにつき数十バイト余分に使う
  (手元で、本体に近い 400 万個のものがある状態で測った: 小さな dict を作る速さが約 13 分の 1、視聴の代わりの 10 ミリ秒ごとの処理の遅れは最大 0.13 秒、
  記録の最大 73MB・メモリ +120MB、写しを取る 0.09 秒・数える 0.04 秒。2027-01-01)
- 途中でも、空きが STOP_FREE_MB を切るか、記録が MAX_TRACED_MB を超えるか、サーバーが重くなれば、そこで止めて、それまでの分を残す
- 数えた結果は cache/memtrace.json に書き、自己点検の画面 (selfcheck.json の memtrace) に出す。利用者の手作業は要らない
"""

from __future__ import annotations

import json
import logging
import threading
import time
import tracemalloc
from datetime import datetime
from pathlib import Path
from typing import Any

from . import memory
from .status import JST

log = logging.getLogger(__name__)

FILE = "memtrace.json"
HOURS = (13, 17)  # 始めてよい時間 (日本時間。この時から、この時の前まで。朝の分析の作り直しと、夜の配信の多い時間を避ける)
EVERY = 20 * 3600  # 前の測定からこれだけたったら、また測る (秒)
WINDOW = 600  # 測る長さ (秒)
POLL = 15  # 歯止めを確かめる間隔 (秒)
FRAMES = 1  # 呼び出しの記録の段の数 (多いほど重い)
MIN_FREE_MB = 500  # これより空きが少なければ始めない
STOP_FREE_MB = 300  # 途中でこれより空きが少なくなれば止める
MAX_TRACED_MB = 150  # 記録したものがこれより大きくなれば止める
TOP = 30  # 残す行の数

ENABLED = True  # テストでは止める (conftest)
_lock = threading.Lock()
_running = False


def _path(state_dir: Path) -> Path:
    return Path(state_dir) / "cache" / FILE


def last(state_dir: Path) -> dict[str, Any] | None:
    """前の測定の結果 (無ければ None)。"""
    try:
        data = json.loads(_path(state_dir).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def due(state_dir: Path, now: float) -> str | None:
    """今始めてよければ None、だめなら理由。"""
    hour = datetime.fromtimestamp(now, JST).hour
    if not HOURS[0] <= hour < HOURS[1]:
        return "時間の外"
    prev = last(state_dir)
    if prev is not None and now - float(prev.get("at") or 0) < EVERY:
        return "前の測定から間がない"
    if _running or tracemalloc.is_tracing():
        return "測っている最中"
    free = memory.free_mb()
    if free is not None and free < MIN_FREE_MB:
        return "メモリの空きが少ない"
    if memory.holding() > 0:
        return "サーバーが重い"
    if memory.heavy_holder():
        return "重い集計が動いている"
    return None


def maybe_start(state_dir: Path, now: float | None = None) -> bool:
    """測ってよい時なら、裏のスレッドで 1 回測る (自己点検が 5 分ごとに呼ぶ)。始めたら True。"""
    global _running
    now = time.time() if now is None else now
    if not ENABLED or due(state_dir, now) is not None:
        return False
    with _lock:
        if _running:
            return False
        _running = True
    threading.Thread(target=run, args=(Path(state_dir),), name="memtrace", daemon=True).start()
    return True


def _stop_reason(traced_mb: float) -> str | None:
    free = memory.free_mb()
    if free is not None and free < STOP_FREE_MB:
        return f"メモリの空きが {free:.0f}MB になった"
    if traced_mb > MAX_TRACED_MB:
        return f"記録が {traced_mb:.0f}MB になった"
    if memory.holding() > 0:
        return "サーバーが重くなった"
    return None


MARKS = (0.4, 0.7, 1.0)  # 写しを取る時 (測る長さに対する割合)。写しの間ごとに、行ごとの増え方をくらべる


def _filtered(snap: Any) -> Any:
    return snap.filter_traces((tracemalloc.Filter(False, tracemalloc.__file__),))


def _where(st: Any) -> str:
    return f"{Path(st.traceback[0].filename).name}:{st.traceback[0].lineno}"


def _growing(diffs: list[dict[str, tuple[int, int]]]) -> list[dict[str, Any]]:
    """どの写しの間でも、ものの数が増え続けた行 (ため込んでいる疑いが強い)。増えた数の合計の多い順。

    終わりに残っているもの (top) には、上限のある使い回しを作り直した分も入り、少しずつため込む分 (1 時間 35MB なら 10 分で約 6MB) が
    埋もれる。作り直しは増えたり減ったりするが、ため込みはどの間でも増える (2027-01-01 の 1 回目の結果を見て足した)。"""
    if len(diffs) < 2:
        return []
    keys = set(diffs[0])
    for d in diffs[1:]:
        keys &= set(d)
    rows = []
    for k in keys:
        counts = [d[k][0] for d in diffs]
        if min(counts) > 0:
            rows.append({"where": k, "count": sum(counts), "mb": round(sum(d[k][1] for d in diffs) / 2**20, 3),
                         "steps": counts})
    rows.sort(key=lambda r: -r["count"])
    return rows[:TOP]


def run(state_dir: Path, window: float = WINDOW, poll: float = POLL) -> dict[str, Any]:
    """WINDOW 秒だけ tracemalloc を動かし、終わりに残っているものを作った行ごとに数えて、ファイルに書く。"""
    global _running
    started = time.time()
    before = memory.py_mb()
    reason = None
    peak = 0.0
    try:
        tracemalloc.start(FRAMES)
        marks = [window * f for f in MARKS]  # 途中の写しを取る時 (測り始めからの秒)
        diffs: list[dict[str, tuple[int, int]]] = []  # 写しと写しの間に、行ごとに増えた (数, バイト)
        prev = None
        snap_seconds = 0.0
        while True:
            elapsed = time.time() - started
            if marks and elapsed >= marks[0]:
                marks.pop(0)
                t0 = time.perf_counter()
                cur = _filtered(tracemalloc.take_snapshot())
                snap_seconds = max(snap_seconds, time.perf_counter() - t0)
                if prev is not None:
                    diffs.append({_where(st): (st.count_diff, st.size_diff) for st in cur.compare_to(prev, "lineno")})
                prev = cur
            if elapsed >= window:
                break
            time.sleep(min(poll, max(0.05, (marks[0] if marks else window) - elapsed)))
            traced, top_traced = tracemalloc.get_traced_memory()
            peak = max(peak, top_traced / 2**20)
            reason = _stop_reason(traced / 2**20)
            if reason:
                break
        snap = prev if prev is not None and not reason else _filtered(tracemalloc.take_snapshot())
        tracemalloc.stop()  # 記録をすぐ捨てる (数えるのは写しで)
        t0 = time.perf_counter()
        stats = snap.statistics("lineno")
        count_seconds = time.perf_counter() - t0
        total = sum(st.size for st in stats)
        out = {"at": time.time(), "started": started, "seconds": round(time.time() - started), "stopped": reason,
               "py_mb_before": round(before) if before is not None else None,
               "py_mb_after": round(memory.py_mb() or 0) or None,
               "kept_mb": round(total / 2**20, 1), "traced_peak_mb": round(peak, 1),
               "snapshot_seconds": round(snap_seconds, 2), "count_seconds": round(count_seconds, 2),
               "top": [{"where": _where(st), "file": st.traceback[0].filename, "mb": round(st.size / 2**20, 2), "count": st.count}
                       for st in stats[:TOP]],
               "growing": _growing(diffs)}
        del snap, stats, prev
    except Exception as e:  # noqa: BLE001 - 測れなくても本体は止めない
        if tracemalloc.is_tracing():
            tracemalloc.stop()
        out = {"at": time.time(), "started": started, "error": f"{type(e).__name__}: {e}"}
    finally:
        with _lock:
            _running = False
    memory.release()
    try:
        p = _path(state_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except OSError as e:
        log.warning("メモリの測定の結果を書けませんでした: %s", e)
    top = out.get("top") or []
    log.info("メモリの測定 (%s 秒%s): 残った %s MB・いちばん多い行 %s", out.get("seconds"),
             f"・途中で止めた: {reason}" if reason else "", out.get("kept_mb"),
             f"{top[0]['where']} ({top[0]['mb']} MB)" if top else "-")
    return out
