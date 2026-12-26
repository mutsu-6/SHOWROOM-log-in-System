"""記録のファイル (ギフト・来場) の新しい分を表に足す仕事と、上の検索欄の索引の足し分を、裏で 1 本だけ行う。

ページを開く時は書き足さず、前に足した分で返して、ここに頼む (soon)。
前は、ギフターのページ・お知らせ・話題・検索・ルームのページが、開くたびに書き足していた。書き込みは 1 本ずつなので、
収集の書き込みのうしろに並んで待ち、管理画面の要求が 11 本同時に動いて、ディスク待ちが 66〜69% になっていた
(2026-10-20 に Cursor が py-spy で見た)。ふだんは収集の合間 (10 分ごと) にも足している。
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from . import memory

log = logging.getLogger(__name__)

GAP = 60  # 前に頼まれてから、次に足すまで空ける秒数 (何枚もページを開いても、続けて足さない)
WAIT = False  # True なら、頼まれたその場で足し終えてから戻る (テストで、足したあとの値を確かめるため)

_lock = threading.Lock()
_running = False
_last: dict[str, float] = {}


def soon(state_dir: Path) -> bool:
    """裏で新しい分を足す (動いている時・GAP 秒以内に足した時・自己点検が後回しにしている時は何もしない)。始めたら True。"""
    global _running
    key = str(Path(state_dir))
    if WAIT:
        _run(Path(state_dir), mark=False)
        return True
    with _lock:
        if _running or time.time() - _last.get(key, 0.0) < GAP or memory.holding():
            return False  # 後回しの間は、視聴を先にする (収集の合間にも足すので、10 分ほどで追いつく)
        _running = True
        _last[key] = time.time()
    threading.Thread(target=_run, args=(Path(state_dir),), name="catch-up", daemon=True).start()
    return True


def _run(state_dir: Path, mark: bool = True) -> None:
    global _running
    from . import comment_counts, explore, gifts, listing, live_events, packed, search_index, shrink, stage_ranks
    from .research_store import Store

    try:
        with Store(state_dir) as s:
            explore.ensure_room_totals(s)
            files = listing._record_files(state_dir)
            try:
                explore.ensure_gift_event_indexes(s, memory.holding)  # 1 回だけ (作り終えれば何もしない)
            except Exception as e:  # noqa: BLE001 - できなくても、新しい分は足す
                log.warning("ギフトの表の索引を作り替えられませんでした: %s", e)
            for key in files:
                for fn in (explore.update_gift_senders, explore.update_gift_daily):  # 送り主の表は、ギフト 1 件ずつの表と一緒に足す
                    try:
                        fn(state_dir, s, key, files)
                    except Exception as e:  # noqa: BLE001 - 1 つのルームの失敗で、ほかを止めない
                        log.debug("%s の新しいギフトを足せませんでした: %s", key, e)
            try:
                explore.update_all_live_visits(state_dir, s)
                search_index.refresh(s)
                explore.fill_search_cache(s)
            except Exception as e:  # noqa: BLE001 - 足せなくても、次に頼まれた時にまた足す
                log.debug("来場・検索の索引を足せませんでした: %s", e)
            try:
                shrink.step(s, memory.holding)  # データを消さずに research.db を小さくする (少しずつ。終われば表を見るだけ)
            except Exception as e:  # noqa: BLE001 - できなくても、次にまた続ける
                log.warning("research.db を小さくする仕事が進みませんでした: %s", e)
            # 記録のファイルの 2 日より前の分を xz にしまう (別のスレッドで少しずつ)
            packed.soon([gifts.gift_dir(state_dir), live_events.event_dir(state_dir),
                         stage_ranks.rank_dir(state_dir)], memory.holding)
            comment_counts.pack_saved(state_dir, memory.holding)
    except Exception as e:  # noqa: BLE001
        log.debug("新しい分を足せませんでした: %s", e)
    finally:
        if mark:
            with _lock:
                _running = False
