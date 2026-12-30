"""配信中のコメントとギフトを、その場で見る画面 (/timeline) の下ごしらえ。

軽くするための決まり (2026-12-30):
- リアルタイム通信 (WebSocket) は、見ている人のブラウザが SHOWROOM に直接つなぐ。サーバーは知らせを受け取らず、保存もしない
- サーバーがするのは、ルームを開く時の数回の問い合わせだけ (配信の印・ギフトの一覧・イベント・直前のコメントとギフト)。
  見ている間は、サーバーにも SHOWROOM の API にも問い合わせない (切れた時と、配信が始まるのを待つ時だけ確かめ直す)
- 配信中の一覧は、入室・ギフトの記録が取ったもの (onlives) を使い回す。一覧に載っているルームは、配信の印もそこから取る
- 読んだ結果はメモリに少しだけ置いて使い回す。ディスクにも research.db にも書かない
- 問い合わせはログインの Cookie を付けずに (訪問の回数を進めない)、research.THROTTLE を通す。
  休んでいる時は読まない。この画面から出す問い合わせは BUDGET 回 / BUDGET_WINDOW 秒まで
"""

from __future__ import annotations

import gzip
import re
import threading
import time
import urllib.error
import urllib.parse
from collections import deque
from pathlib import Path
from typing import Any, Callable

from . import onlives

PAGE = Path(__file__).with_name("timeline.html")
WS_ORIGIN = "wss://online.showroom-live.com"
# この画面だけ、SHOWROOM のリアルタイム通信への接続を許す (管理画面の本体は 'self' のまま)
CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
       f"img-src 'self' data: https://static.showroom-live.com; connect-src 'self' {WS_ORIGIN}")

LIST_TTL = 120  # 配信中の一覧を使い回す秒数
ROOM_TTL = 30  # ルームの配信状況
CHECK_TTL = 20  # 確かめ直し (つなぎ直し・配信待ち)
HISTORY_TTL = 20  # 直前のコメントとギフト
EVENT_TTL = 60
CATALOG_TTL = 6 * 3600  # ギフトの一覧はあまり変わらない
KEEP = 8  # メモリに置くルームの数 (種類ごと)
KEEP_KEYS = 500  # room_id → room_url_key を覚える数
MAX_WAIT = 8  # 問い合わせの順番を待つ上限 (秒)
BUDGET, BUDGET_WINDOW = 120, 600  # この画面から SHOWROOM に出す問い合わせの上限
MINE_MAX = 100
MINE_KEYS = ("rooms", "support_rooms", "record_rooms", "research_rooms", "enter_rooms")

IMG = "https://static.showroom-live.com/"
GIFT_IMG = IMG + "image/gift/"
_KEY = re.compile(r"[A-Za-z0-9_\-]{1,100}")
_WS_KEY = re.compile(r"[A-Za-z0-9_\-:]{1,100}")

_cache: dict[str, dict[Any, tuple[float, Any]]] = {}
_keys: dict[int, str] = {}
_spent: deque[float] = deque()
_lock = threading.Lock()  # 同じ時に 2 つ開いても、2 回は読まない
_page: dict[str, Any] = {"key": None, "raw": b"", "gz": b""}


class Unavailable(RuntimeError):
    """今は SHOWROOM に問い合わせない (休んでいる・上限)。"""


def forget() -> None:
    with _lock:
        _cache.clear()
        _keys.clear()
        _spent.clear()


def page_bytes() -> tuple[bytes, bytes]:
    st = PAGE.stat()
    key = (st.st_mtime_ns, st.st_size)
    if _page["key"] != key:
        raw = PAGE.read_bytes()
        _page.update(raw=raw, gz=gzip.compress(raw, 6, mtime=0), key=key)
    return _page["raw"], _page["gz"]


def _default_get(path: str) -> Any:
    from .gifts import _get
    from .research import THROTTLE, Busy

    try:
        return THROTTLE.call(_get, path, max_wait=MAX_WAIT, soft=True)
    except Busy as e:
        raise Unavailable(str(e)) from e


def _paused() -> bool:
    from .research import THROTTLE

    return THROTTLE.state()["paused"] > 0


class _Fetch:
    def __init__(self, get: Callable[[str], Any] | None, now: float | None):
        self.now = time.time() if now is None else now
        self._get = get

    def __call__(self, path: str) -> dict[str, Any]:
        if self._get is None and _paused():
            raise Unavailable("SHOWROOM への問い合わせを休んでいます")
        while _spent and self.now - _spent[0] >= BUDGET_WINDOW:
            _spent.popleft()
        if len(_spent) >= BUDGET:
            raise Unavailable(f"この画面からの問い合わせが {BUDGET_WINDOW // 60} 分で {BUDGET} 回に達しました。少し待ってください")
        _spent.append(self.now)
        data = (self._get or _default_get)(path)
        return data if isinstance(data, dict) else {}


def _cached(kind: str, key: Any, ttl: float, now: float, make: Callable[[], Any], keep: int = KEEP) -> Any:
    box = _cache.setdefault(kind, {})
    hit = box.get(key)
    if hit is not None and 0 <= now - hit[0] < ttl:
        return hit[1]
    value = make()
    box[key] = (now, value)
    for old in sorted(box, key=lambda k: box[k][0])[:-keep]:
        del box[old]
    return value


def _int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _img(v: Any) -> str:
    return v if isinstance(v, str) and v.startswith(IMG) else ""


def _ws_key(v: Any) -> str:
    return v if isinstance(v, str) and _WS_KEY.fullmatch(v) else ""


def _room_id(v: Any) -> int:
    s = str(v or "").strip()
    if not re.fullmatch(r"[0-9]{1,12}", s) or int(s) <= 0:
        raise ValueError("ルーム番号は数字で指定してください")
    return int(s)


def _missing(e: BaseException) -> bool:
    return isinstance(e, urllib.error.HTTPError) and e.code in (400, 404)


def _remember(room_id: int, key: str) -> None:
    if room_id and key:
        _keys.pop(room_id, None)
        _keys[room_id] = key
        while len(_keys) > KEEP_KEYS:
            del _keys[next(iter(_keys))]


# ------------------------------------------------------------------ 配信中の一覧
def _compact(data: dict[str, Any]) -> dict[str, Any]:
    rooms: dict[int, dict[str, Any]] = {}
    genres = []
    for g in data.get("onlives") or []:
        if not isinstance(g, dict):
            continue
        gid = _int(g.get("genre_id"))
        n = 0
        for x in g.get("lives") or []:
            if not isinstance(x, dict) or x.get("premium_room_type"):
                continue
            rid, key = _int(x.get("room_id")), str(x.get("room_url_key") or "")
            if not rid or not _KEY.fullmatch(key):
                continue
            r = rooms.get(rid)
            if r is None:
                r = rooms[rid] = {"id": rid, "key": key, "name": str(x.get("main_name") or key).strip(),
                                  "img": _img(x.get("image_square") or x.get("image")), "telop": str(x.get("telop") or "")[:80],
                                  "genre": str(x.get("genre_name") or ""), "start": _int(x.get("started_at")),
                                  "views": _int(x.get("view_num")), "g": [],
                                  "live_id": _int(x.get("live_id")), "ws": _ws_key(x.get("bcsvr_key"))}
            if gid:
                r["g"].append(gid)
            n += 1
        if gid and n:
            genres.append({"id": gid, "name": str(g.get("genre_name") or gid), "n": n})
    return {"genres": genres, "rooms": list(rooms.values())}


def _lives(f: _Fetch) -> dict[str, Any]:
    def make() -> dict[str, Any]:
        data = onlives.get(lambda: f(onlives.PATH), max_age=LIST_TTL)
        if not isinstance(data, dict) or not isinstance(data.get("onlives"), list):
            raise RuntimeError("配信中の一覧を読めませんでした")
        return {**_compact(data), "at": f.now, "src": onlives._cache["at"]}

    return _cached("list", 0, LIST_TTL, f.now, make, keep=1)


def _known_lives(now: float) -> list[dict[str, Any]]:
    """問い合わせずに分かる、配信中のルーム。終わった配信につながないよう、新しい一覧だけ使う。"""
    data = onlives.fresh()
    if data is None:
        return []
    src = onlives._cache["at"]
    hit = _cache.get("list", {}).get(0)
    if hit is not None and hit[1]["src"] == src:
        return hit[1]["rooms"]
    return _cached("list", 0, 0, now, lambda: {**_compact(data), "at": now, "src": src}, keep=1)["rooms"]


def rooms(settings: dict[str, list[str]], state_dir: Path | None = None, get: Callable[[str], Any] | None = None,
          now: float | None = None) -> dict[str, Any]:
    """配信中のルームと、設定してあるルーム。"""
    f = _Fetch(get, now)
    names: dict[str, Any] = {}
    if state_dir is not None:
        from .listing import room_names

        names = room_names(state_dir)
    why = ""
    with _lock:
        try:
            lives = _lives(f)
        except Exception as e:  # noqa: BLE001 - 一覧が無くても、ルームを指定して開ける
            hit = _cache.get("list", {}).get(0)
            lives = hit[1] if hit else {"genres": [], "rooms": [], "at": None}
            why = str(e) or type(e).__name__
    by_key = {r["key"]: r for r in lives["rooms"]}
    mine = []
    for key in list(dict.fromkeys(k for s in MINE_KEYS for k in settings.get(s) or []))[:MINE_MAX]:
        r = by_key.get(key)
        known = names.get(key) if isinstance(names.get(key), dict) else {}
        mine.append({"key": key, "id": r["id"] if r else _int(known.get("room_id")),
                     "name": r["name"] if r else str(known.get("name") or key), "live": r is not None})
    mine.sort(key=lambda m: not m["live"])
    return {"at": lives["at"], "genres": lives["genres"], "mine": mine, "why": why,
            "rooms": [{k: v for k, v in r.items() if k not in ("ws", "live_id")} for r in lives["rooms"]]}


# ------------------------------------------------------------------ ルームを開く
def _view(r: dict[str, Any]) -> dict[str, Any]:
    return {"id": r["id"], "key": r["key"], "name": r["name"], "img": r["img"], "telop": r.get("telop", ""),
            "genre": r.get("genre", ""), "live": True, "live_id": r["live_id"], "start": r["start"], "ws": r["ws"]}


def _status(f: _Fetch, key: str, ttl: float) -> dict[str, Any]:
    def make() -> dict[str, Any]:
        try:
            d = f("/api/room/status?" + urllib.parse.urlencode({"room_url_key": key}))
        except urllib.error.HTTPError as e:
            if _missing(e):
                raise LookupError(f"ルーム {key} が見つかりません") from None
            raise
        rid = _int(d.get("room_id"))
        if not rid:
            raise LookupError(f"ルーム {key} が見つかりません")
        live = bool(d["is_live"]) if d.get("is_live") is not None else d.get("live_status") == 2
        ws = _ws_key(d.get("broadcast_key")) if live else ""
        if live and not ws:
            info = f(f"/api/live/live_info?room_id={rid}")
            if info.get("premium_room_type"):
                raise ValueError("この配信 (プレミアムルーム) は、この画面では読めません")
            ws = _ws_key(info.get("bcsvr_key"))
        if live and not ws:
            raise ValueError("この配信のリアルタイム通信の印が見つかりません")
        return {"id": rid, "key": str(d.get("room_url_key") or key), "name": str(d.get("room_name") or key).strip(),
                "img": _img(d.get("image_s")), "telop": "", "genre": "", "live": live,
                "live_id": _int(d.get("live_id")) if live else 0, "start": _int(d.get("started_at")) if live else 0, "ws": ws}

    out = _cached("room", key, ttl, f.now, make)
    _remember(out["id"], out["key"])
    return out


def _key_of(f: _Fetch, rid: int) -> str:
    if rid in _keys:
        return _keys[rid]
    try:
        d = f(f"/api/room/profile?room_id={rid}")
    except urllib.error.HTTPError as e:
        if _missing(e):
            raise LookupError(f"ルーム番号 {rid} が見つかりません") from None
        raise
    key = str(d.get("room_url_key") or "")
    if not _KEY.fullmatch(key):
        raise LookupError(f"ルーム番号 {rid} が見つかりません")
    _remember(rid, key)
    return key


def room(q: dict[str, str], get: Callable[[str], Any] | None = None, now: float | None = None) -> dict[str, Any]:
    """ルームの配信状況と、リアルタイム通信の印。key=room_url_key、id=ルーム番号、room=人が入れた文字 (URL・key・番号)。
    check=1 は確かめ直し (つなぎ直し・配信待ち) で、古い一覧を使わない。"""
    from .config import normalize_room_key

    f = _Fetch(get, now)
    check = q.get("check") == "1"
    ttl = CHECK_TTL if check else ROOM_TTL
    key, rid, typed = (q.get("key") or "").strip(), 0, False
    if key:
        if not _KEY.fullmatch(key):
            raise ValueError(f"不正なルーム指定です: {key!r}")
    elif q.get("id"):
        rid = _room_id(q["id"])
    else:
        text = (q.get("room") or "").strip()[:300]
        if not text:
            raise ValueError("ルームの URL かルーム番号を入れてください")
        m = re.search(r"showroom-live\.com/.*[?&]room_id=([0-9]{1,12})", text)
        if m:
            rid = _room_id(m.group(1))
        elif re.fullmatch(r"[0-9]{1,12}", text) and int(text) > 0:
            rid, typed = int(text), True
        else:
            key = normalize_room_key(text.split("#", 1)[0])
    with _lock:
        lives = [] if check else _known_lives(f.now)
        hit = next((r for r in lives if r["ws"] and ((key and r["key"] == key) or (typed and r["key"] == str(rid)))), None)
        if hit is None and rid:
            hit = next((r for r in lives if r["ws"] and r["id"] == rid), None)
        if hit is not None:
            _remember(hit["id"], hit["key"])
            return {**_view(hit), "now": f.now}
        if rid:
            try:
                key = _key_of(f, rid)
            except LookupError:
                if not typed:
                    raise
                key = str(rid)  # 数字だけの room_url_key もある
        return {**_status(f, key, ttl), "now": f.now}


# ------------------------------------------------------------------ ギフトの一覧とイベント
def _catalog(f: _Fetch, rid: int) -> dict[str, list[Any]]:
    d = f(f"/api/live/gift_list?room_id={rid}")
    out: dict[str, list[Any]] = {}
    for group in ("normal", "enquete"):
        for g in d.get(group) or []:
            if not isinstance(g, dict) or not _int(g.get("gift_id")):
                continue
            gid = _int(g["gift_id"])
            img = _img(g.get("image"))
            short = img[len(GIFT_IMG):].split("?", 1)[0] if img.startswith(GIFT_IMG) else ""
            name = str(g.get("gift_name") or f"ギフト{gid}")
            row: list[Any] = [f"投票 {name}" if group == "enquete" else name, _int(g.get("point")), 1 if g.get("free") else 0]
            if short and short != f"{gid}_s.png":
                row.append(short)
            out[str(gid)] = row
    if not out:
        raise RuntimeError("ギフトの一覧が空でした")
    return out


def _event(f: _Fetch, rid: int) -> dict[str, Any] | None:
    e = f(f"/api/room/event_and_support?room_id={rid}").get("event")
    if not isinstance(e, dict) or not e.get("event_id"):
        return None
    start, end = _int(e.get("started_at")), _int(e.get("ended_at"))
    if (start and start > f.now) or (end and end <= f.now):
        return None
    rk = e.get("ranking") if isinstance(e.get("ranking"), dict) else {}
    point = rk.get("point")
    if point is None:
        quest = e.get("quest") if isinstance(e.get("quest"), dict) else {}
        sup = quest.get("support") if isinstance(quest.get("support"), dict) else {}
        point = sup.get("current_point")
    url = str(e.get("event_url") or "")
    return {"id": _int(e["event_id"]), "name": str(e.get("event_name") or ""), "start": start, "end": end,
            "point": None if point is None else _int(point), "rank": _int(rk.get("rank")) or None,
            "url": url if url.startswith("https://www.showroom-live.com/") else ""}


def setup(room_id: Any, get: Callable[[str], Any] | None = None, now: float | None = None) -> dict[str, Any]:
    """ギフトの一覧 ({gift_id: [名前, 単価, 無料なら 1, 画像]}) と、開催中のイベント。片方が読めなくても、もう片方は返す。"""
    rid, f = _room_id(room_id), _Fetch(get, now)
    out: dict[str, Any] = {"gifts": {}, "event": None, "failed": []}
    with _lock:
        for kind, field, ttl, make in (("catalog", "gifts", CATALOG_TTL, _catalog), ("event", "event", EVENT_TTL, _event)):
            try:
                out[field] = _cached(kind, rid, ttl, f.now, lambda: make(f, rid))
            except Exception:  # noqa: BLE001
                out["failed"].append(field)
    return out


# ------------------------------------------------------------------ 直前のコメントとギフト
def _history(f: _Fetch, rid: int) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    failed = []
    for name in ("comment_log", "gift_log"):
        try:
            items = f(f"/api/live/{name}?room_id={rid}").get(name) or []
        except Exception:  # noqa: BLE001
            failed.append(name)
            continue
        for x in items[:200]:
            if not isinstance(x, dict) or not _int(x.get("created_at")):
                continue
            row = {"at": _int(x["created_at"]), "u": _int(x.get("user_id")), "name": str(x.get("name") or ""),
                   "av": _int(x.get("avatar_id")), "cl": _int(x.get("class_level"))}
            if name == "comment_log":
                row.update(k="c", text=str(x.get("comment") or ""))
            else:
                row.update(k="g", g=_int(x.get("gift_id")), n=_int(x.get("num")) or 1)
            rows.append(row)
    if len(failed) == 2:
        raise Unavailable("直前のコメントとギフトを読めませんでした")
    rows.sort(key=lambda r: r["at"])
    return {"rows": rows, "failed": failed, "at": f.now}


def history(room_id: Any, get: Callable[[str], Any] | None = None, now: float | None = None) -> dict[str, Any]:
    rid, f = _room_id(room_id), _Fetch(get, now)
    with _lock:
        return _cached("history", rid, HISTORY_TTL, f.now, lambda: _history(f, rid))


def handle(path: str, q: dict[str, str], settings: dict[str, list[str]], state_dir: Path) -> dict[str, Any]:
    if path == "/api/timeline/rooms":
        return rooms(settings, state_dir)
    if path == "/api/timeline/room":
        return room(q)
    if path == "/api/timeline/setup":
        return setup(q.get("id"))
    if path == "/api/timeline/history":
        return history(q.get("id"))
    raise LookupError("見つかりません")
