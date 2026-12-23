"""ルームのオリジナルアバターを、アカウントの一覧と手元の一覧へつなぐブリッジ。

SHOWROOM の持ち物一覧へ入る公式の道は、そのルームが配信しているあいだにギフトが受理されること。
配信が終わるとギフトは送れない。プロフィールの画像は配信していなくても残ることがあるので、
一覧へ入れられない分は画像を手元へ写し、管理画面の一覧で見られるようにする。

守ること:
- 有料ギフトは送らない。無料ギフトを 1 ルーム 1 配信につき 1 個だけ
- gift_send が off の間は練習で、送らない
- 同じ配信へは、返事が分からなくても送り直さない
- 星の残りが keep_stars 以下なら送らない。1 時間の上限もある
- 問い合わせは research.THROTTLE を通す。視聴とログインの維持より後回し
- 一度保存した画像は消さない。ディスクの空きが少ない時は画像を増やさない
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Awaitable, Callable

from .api import BASE_URL
from .entrance import Session
from .gift_plan import FAILED, PRACTICE, SENT, UNKNOWN, judge
from .research import THROTTLE

log = logging.getLogger("avatar_bridge")

STATE_FILE = "avatar_bridge.json"
AVATAR_DIR = "avatars"
IMAGE_HOST = "static.showroom-live.com"
IMAGE_PATH = re.compile(r"^/image/avatar/(\d+)\.png$")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_BYTES = 200_000
DISK_MIN = 3 << 30
OWNED_REFRESH = 3600.0
POLL = 5.0
LIVE_PER_STEP = 2
KEEP_GIFTS = 100
SENDING = "送信中"
SKIPPED = "見送り"

_LOCK = threading.Lock()

Get = Callable[[str], Any]
Post = Callable[[str, dict[str, Any], str], tuple[int, str]]
Fetch = Callable[[str], bytes]


def state_path(state_dir: Path) -> Path:
    return Path(state_dir) / STATE_FILE


def avatar_dir(state_dir: Path) -> Path:
    return Path(state_dir) / AVATAR_DIR


def image_path(state_dir: Path, avatar_id: int) -> Path:
    return avatar_dir(state_dir) / f"{int(avatar_id)}.png"


def parse_avatar_url(url: str) -> tuple[int, str] | None:
    if not isinstance(url, str) or not url:
        return None
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.netloc != IMAGE_HOST:
        return None
    m = IMAGE_PATH.match(parts.path)
    if not m:
        return None
    return int(m.group(1)), urllib.parse.urlunsplit(("https", IMAGE_HOST, parts.path, "", ""))


def avatar_urls(profile: dict[str, Any] | None) -> list[tuple[int, str]]:
    if not isinstance(profile, dict):
        return []
    avatar = profile.get("avatar")
    raw = avatar.get("list") if isinstance(avatar, dict) else None
    out: list[tuple[int, str]] = []
    seen: set[int] = set()
    for item in raw or []:
        parsed = parse_avatar_url(item if isinstance(item, str) else "")
        if parsed and parsed[0] not in seen:
            seen.add(parsed[0])
            out.append(parsed)
    return out


def live_rooms(onlives: dict[str, Any] | None) -> list[dict[str, Any]]:
    rooms = []
    if not isinstance(onlives, dict):
        return rooms
    for genre in onlives.get("onlives") or []:
        for room in (genre or {}).get("lives") or []:
            if isinstance(room, dict) and room.get("room_id"):
                rooms.append(room)
    return rooms


def pick_star(free_gifts: dict[str, Any] | None) -> dict[str, Any] | None:
    items = (free_gifts or {}).get("free_gifts") if isinstance(free_gifts, dict) else None
    usable = [g for g in items or [] if isinstance(g, dict) and int(g.get("num") or 0) > 0 and g.get("gift_id") is not None]
    if not usable:
        return None
    for g in usable:
        name = str(g.get("name") or "").lower()
        if "star" in name or "星" in str(g.get("name") or ""):
            return g
    return usable[0]


def empty_state() -> dict[str, Any]:
    return {
        "owned": [],
        "owned_at": 0.0,
        "owned_total": 0,
        "stars": 0,
        "seen": {},
        "rooms": {},
        "gifts": [],
        "offline_cursor": 0,
        "sending": None,
        "doing": "",
        "last_error": "",
        "updated_at": 0.0,
    }


def load(state_dir: Path) -> dict[str, Any]:
    data = empty_state()
    try:
        raw = json.loads(state_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return data
    if isinstance(raw, dict):
        data.update(raw)
    data["owned"] = [int(x) for x in data.get("owned") or [] if str(x).isdigit() or isinstance(x, int)]
    data["seen"] = {str(k): v for k, v in (data.get("seen") or {}).items() if isinstance(v, dict)}
    data["rooms"] = {str(k): v for k, v in (data.get("rooms") or {}).items() if isinstance(v, dict)}
    data["gifts"] = [g for g in data.get("gifts") or [] if isinstance(g, dict)]
    return data


def save(state_dir: Path, data: dict[str, Any]) -> None:
    path = state_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def recover(state_dir: Path) -> int:
    """起動した時に「送信中」のまま残った送信を「不明」にする (送り直さない)。"""
    with _LOCK:
        data = load(state_dir)
        sending = data.get("sending")
        if not isinstance(sending, dict):
            return 0
        sending = dict(sending)
        sending["state"] = UNKNOWN
        sending["note"] = "送る途中で止まりました。送れたかは一覧で確かめてください"
        data["gifts"] = ([sending] + list(data.get("gifts") or []))[:KEEP_GIFTS]
        room = data["rooms"].setdefault(str(sending.get("room_id")), {})
        room["gifted_live_id"] = sending.get("live_id")
        data["sending"] = None
        save(state_dir, data)
        return 1


def overview(state_dir: Path, cfg: Any) -> dict[str, Any]:
    data = load(state_dir)
    owned = set(data.get("owned") or [])
    seen = data.get("seen") or {}
    missing = [int(k) for k in seen if int(k) not in owned]
    images = 0
    folder = avatar_dir(state_dir)
    if folder.exists():
        images = sum(1 for p in folder.glob("*.png"))
    now = time.time()
    gifts_hour = sum(1 for g in data.get("gifts") or []
                     if g.get("state") in {SENT, UNKNOWN, SENDING} and now - float(g.get("at") or 0) < 3600)
    last = (data.get("gifts") or [None])[0]
    return {
        "enabled": bool(getattr(cfg, "avatar_bridge", False)),
        "send": bool(getattr(cfg, "gift_send", False)),
        "owned_total": int(data.get("owned_total") or len(owned)),
        "seen": len(seen),
        "on_list": sum(1 for k in seen if int(k) in owned),
        "not_on_list": len(missing),
        "images": images,
        "stars": int(data.get("stars") or 0),
        "gifts_hour": gifts_hour,
        "hourly_limit": int(getattr(cfg, "avatar_bridge_hourly", 12)),
        "keep_stars": int(getattr(cfg, "avatar_bridge_keep_stars", 20)),
        "doing": data.get("doing") or "",
        "last_error": data.get("last_error") or "",
        "updated_at": data.get("updated_at") or 0,
        "last_gift": last,
        "owned_at": data.get("owned_at") or 0,
    }


def list_page(state_dir: Path, page: int = 1, filt: str = "all", per: int = 48) -> dict[str, Any]:
    data = load(state_dir)
    owned = set(data.get("owned") or [])
    items = []
    for key, info in (data.get("seen") or {}).items():
        aid = int(key)
        on_list = aid in owned
        if filt == "missing" and on_list:
            continue
        if filt == "owned" and not on_list:
            continue
        path = image_path(state_dir, aid)
        items.append({
            "avatar_id": aid,
            "on_list": on_list,
            "has_image": path.is_file(),
            "seen_at": info.get("seen_at") or 0,
            "live": bool(info.get("live")),
        })
    items.sort(key=lambda x: (x["on_list"], -float(x["seen_at"] or 0), x["avatar_id"]))
    page = max(1, int(page or 1))
    per = min(96, max(1, int(per or 48)))
    start = (page - 1) * per
    chunk = items[start:start + per]
    return {"page": page, "per": per, "total": len(items), "avatars": chunk,
            "last_page": max(1, (len(items) + per - 1) // per)}


def fetch_image(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "showroom-keeper"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read(MAX_BYTES + 1)


class AvatarBridge:
    """配信中のルームへ無料ギフトを送り、一覧へ入れられない画像は手元の一覧へ残す。"""

    def __init__(
        self,
        cfg: Any,
        cookies: Callable[[], Awaitable[list[dict[str, Any]]]],
        state_dir: Path,
        session: Callable[..., Session] = Session,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.time,
        throttle: Any = THROTTLE,
        fetch: Fetch = fetch_image,
        client: Any = None,
    ):
        self.cfg = cfg
        self._cookies = cookies
        self.state_dir = Path(state_dir)
        self._session = session
        self._sleep = sleep
        self._clock = clock
        self._throttle = throttle
        self._fetch = fetch
        self._client = client

    async def run(self) -> None:
        if not getattr(self.cfg, "avatar_bridge", False):
            return
        fixed = await asyncio.to_thread(recover, self.state_dir)
        if fixed:
            log.warning("送る途中で止まったアバター用のギフトがあります。「不明」にしました (送り直しません)")
        log.info("アバターのブリッジを始めます (gift_send が %s)", "on" if self.cfg.gift_send else "off")
        while True:
            try:
                cookies = [] if self._client is not None else await self._cookies()
                await asyncio.to_thread(self.step, cookies)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - ブリッジの失敗で視聴を止めない
                log.warning("アバターのブリッジで問題: %s", e)
                await asyncio.to_thread(self._note_error, e)
            await self._sleep(POLL)

    def _note_error(self, err: BaseException) -> None:
        with _LOCK:
            data = load(self.state_dir)
            data["last_error"] = str(err).splitlines()[0] if str(err) else type(err).__name__
            data["updated_at"] = self._clock()
            save(self.state_dir, data)

    def _call(self, get: Get, path: str) -> Any:
        return self._throttle.call(get, path)

    def _save_image(self, avatar_id: int, url: str) -> bool:
        dest = image_path(self.state_dir, avatar_id)
        if dest.is_file():
            return True
        try:
            free = shutil.disk_usage(self.state_dir).free
        except OSError:
            free = DISK_MIN
        if free < DISK_MIN:
            return False
        body = self._throttle.call(lambda _p: self._fetch(url), url)
        if not isinstance(body, (bytes, bytearray)) or not body.startswith(PNG_MAGIC) or len(body) > MAX_BYTES:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".tmp")
        tmp.write_bytes(body)
        os.replace(tmp, dest)
        return True

    def _refresh_owned(self, get: Get, data: dict[str, Any], force: bool = False) -> None:
        now = self._clock()
        if not force and data.get("owned") and now - float(data.get("owned_at") or 0) < OWNED_REFRESH:
            return
        first = self._call(get, "/api/users/me/avatars")
        if not isinstance(first, dict):
            raise RuntimeError("アバター一覧を読めませんでした")
        owned: list[int] = []
        pages = int(first.get("last_page") or 1)
        for page in range(1, pages + 1):
            chunk = first if page == 1 else self._call(get, f"/api/users/me/avatars?page={page}")
            for item in (chunk or {}).get("avatars") or []:
                if item.get("avatar_id") is not None:
                    owned.append(int(item["avatar_id"]))
        data["owned"] = owned
        data["owned_total"] = int(first.get("total_entries") or len(owned))
        data["owned_at"] = now
        owned_set = set(owned)
        for key, info in data["seen"].items():
            info["on_list"] = int(key) in owned_set

    def _refresh_owned_head(self, get: Get, data: dict[str, Any]) -> int:
        first = self._call(get, "/api/users/me/avatars")
        before = set(data.get("owned") or [])
        added = []
        for item in (first or {}).get("avatars") or []:
            if item.get("avatar_id") is None:
                continue
            aid = int(item["avatar_id"])
            if aid not in before:
                added.append(aid)
        if added:
            data["owned"] = list(before) + added
        total = int((first or {}).get("total_entries") or data.get("owned_total") or 0)
        gained = max(0, total - int(data.get("owned_total") or 0))
        data["owned_total"] = total
        owned_set = set(data.get("owned") or [])
        for key, info in data["seen"].items():
            info["on_list"] = int(key) in owned_set
        return gained if gained else len(added)

    def _remember_profile(self, data: dict[str, Any], room_id: int, profile: dict[str, Any], live: bool) -> list[int]:
        ids = []
        owned = set(data.get("owned") or [])
        now = self._clock()
        for aid, url in avatar_urls(profile):
            ids.append(aid)
            info = data["seen"].setdefault(str(aid), {})
            info.update({"room_id": room_id, "seen_at": now, "live": live, "on_list": aid in owned, "url": url,
                         "has_image": image_path(self.state_dir, aid).is_file()})
        room = data["rooms"].setdefault(str(room_id), {})
        room.update({"checked_at": now, "avatars": ids, "live": live,
                     "unowned": sum(1 for aid in ids if aid not in owned)})
        return ids

    def _gifts_this_hour(self, data: dict[str, Any]) -> int:
        now = self._clock()
        return sum(1 for g in data.get("gifts") or []
                   if g.get("state") in {SENT, UNKNOWN, SENDING} and now - float(g.get("at") or 0) < 3600)

    def _next_live(self, data: dict[str, Any], rooms: list[dict[str, Any]]) -> dict[str, Any] | None:
        owned = set(data.get("owned") or [])
        pending_gift = []
        pending_check = []
        for room in rooms:
            rid = str(room.get("room_id"))
            info = data["rooms"].get(rid) or {}
            live_id = room.get("live_id")
            checked_same = info.get("live_id") == live_id and info.get("checked_at")
            unowned = [aid for aid in info.get("avatars") or [] if int(aid) not in owned]
            gifted = info.get("gifted_live_id") == live_id
            if checked_same and unowned and not gifted:
                pending_gift.append(room)
            elif not checked_same:
                pending_check.append(room)
        if pending_gift:
            pending_gift.sort(key=lambda r: -int((data["rooms"].get(str(r.get("room_id"))) or {}).get("unowned") or 0))
            return pending_gift[0]
        return pending_check[0] if pending_check else None

    def _next_offline_id(self, data: dict[str, Any]) -> int | None:
        db = self.state_dir / "research.db"
        if not db.exists():
            return None
        cursor = int(data.get("offline_cursor") or 0)
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        except sqlite3.Error:
            return None
        try:
            row = con.execute("SELECT room_id FROM rooms WHERE room_id > ? ORDER BY room_id LIMIT 1", (cursor,)).fetchone()
            if row is None:
                row = con.execute("SELECT room_id FROM rooms ORDER BY room_id LIMIT 1").fetchone()
            return int(row[0]) if row else None
        except sqlite3.Error:
            return None
        finally:
            con.close()

    def _finish_gift(self, record: dict[str, Any], mark_live: bool) -> dict[str, Any]:
        with _LOCK:
            data = load(self.state_dir)
            if mark_live:
                data["rooms"].setdefault(str(record.get("room_id")), {})["gifted_live_id"] = record.get("live_id")
            data["sending"] = None
            data["gifts"] = ([record] + list(data.get("gifts") or []))[:KEEP_GIFTS]
            save(self.state_dir, data)
        return record

    def _send_gift(self, client: Any, get: Get, room: dict[str, Any], live_id: int) -> dict[str, Any]:
        now = self._clock()
        record = {"at": now, "room_id": int(room["room_id"]), "live_id": int(live_id), "state": SENDING, "gained": 0, "note": ""}
        with _LOCK:
            data = load(self.state_dir)
            data["sending"] = record
            save(self.state_dir, data)
        star = pick_star(self._call(get, "/api/user/free_gifts"))
        if star is None:
            record.update(state=SKIPPED, note="無料ギフトがありません")
            return self._finish_gift(record, False)
        stars = int(star.get("num") or 0)
        keep = int(getattr(self.cfg, "avatar_bridge_keep_stars", 20))
        if stars <= keep:
            record.update(state=SKIPPED, note=f"星を {keep} 個残すので送りません")
            with _LOCK:
                data = load(self.state_dir)
                data["stars"] = stars
                save(self.state_dir, data)
            return self._finish_gift(record, False)
        token_data = self._call(get, "/api/csrf_token")
        token = token_data.get("csrf_token") if isinstance(token_data, dict) else None
        if not token:
            record.update(state=SKIPPED, note="CSRF トークンを取れませんでした")
            return self._finish_gift(record, False)
        form = {"gift_id": int(star["gift_id"]), "live_id": int(live_id), "num": 1, "is_delay": 0}
        if not self.cfg.gift_send:
            record.update(state=PRACTICE, note="練習 (gift_send が off なので送っていません)")
            return self._finish_gift(record, False)
        status, body = None, ""
        try:
            status, body = client.post(self.cfg.gift_free_path, form, token)
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                body = ""
        except Exception as e:  # noqa: BLE001
            body = repr(e)
        state, note = judge(status, body)
        record.update(state=state, note=note, status=status)
        if state == SENT:
            try:
                with _LOCK:
                    data = load(self.state_dir)
                gained = self._refresh_owned_head(get, data)
                record["gained"] = gained
                with _LOCK:
                    current = load(self.state_dir)
                    current["owned"] = data["owned"]
                    current["owned_total"] = data["owned_total"]
                    current["stars"] = max(0, stars - 1)
                    owned_set = set(current["owned"])
                    for key, info in current["seen"].items():
                        info["on_list"] = int(key) in owned_set
                    save(self.state_dir, current)
            except Exception as e:  # noqa: BLE001
                record["note"] = f"送りましたが、一覧を読み直せませんでした ({e})"
        return self._finish_gift(record, True)

    def step(self, cookies: list[dict[str, Any]] | None = None) -> None:
        if not getattr(self.cfg, "avatar_bridge", False):
            return
        session = self._client if self._client is not None else self._session(cookies if cookies is not None else self._load_cookies())

        def get(path: str) -> Any:
            raw = session.get(path)
            return json.loads(raw) if isinstance(raw, str) else raw

        with _LOCK:
            data = load(self.state_dir)
            data["doing"] = "持ち物の一覧"
            save(self.state_dir, data)
        try:
            user = self._call(get, "/api/current_user")
            logged_in = bool(isinstance(user, dict) and user.get("is_login"))
            owned_update = None
            stars = None
            if logged_in:
                with _LOCK:
                    snapshot = load(self.state_dir)
                self._refresh_owned(get, snapshot)
                gifts = self._call(get, "/api/user/free_gifts")
                star = pick_star(gifts) or {}
                owned_update = snapshot
                stars = int(star.get("num") or 0)
            with _LOCK:
                data = load(self.state_dir)
                if owned_update is not None:
                    data["owned"] = owned_update["owned"]
                    data["owned_total"] = owned_update["owned_total"]
                    data["owned_at"] = owned_update["owned_at"]
                    owned_set = set(data["owned"])
                    for key, info in data["seen"].items():
                        info["on_list"] = int(key) in owned_set
                    data["stars"] = stars or 0
                data["doing"] = "配信中のルーム"
                save(self.state_dir, data)

            onlives = self._call(get, "/api/live/onlives")
            lives = live_rooms(onlives if isinstance(onlives, dict) else {})
            checked = 0
            gifted = False
            while checked < LIVE_PER_STEP:
                with _LOCK:
                    data = load(self.state_dir)
                    room = self._next_live(data, lives)
                if room is None:
                    break
                rid = int(room["room_id"])
                profile = self._call(get, f"/api/room/profile?room_id={rid}")
                live = bool(isinstance(profile, dict) and profile.get("is_onlive"))
                live_id = room.get("live_id")
                key = room.get("room_url_key") or (profile.get("room_url_key") if isinstance(profile, dict) else None)
                if key:
                    status = self._call(get, "/api/room/status?" + urllib.parse.urlencode({"room_url_key": key}))
                    if isinstance(status, dict):
                        live = bool(status.get("is_live"))
                        live_id = status.get("live_id") if live else 0
                with _LOCK:
                    data = load(self.state_dir)
                    ids = self._remember_profile(data, rid, profile if isinstance(profile, dict) else {}, live)
                    info = data["rooms"].setdefault(str(rid), {})
                    info["live_id"] = live_id
                    owned = set(data.get("owned") or [])
                    unowned = [aid for aid in ids if aid not in owned]
                    hourly = int(getattr(self.cfg, "avatar_bridge_hourly", 12))
                    can_gift = (
                        logged_in and live and live_id not in (0, "0", None) and unowned
                        and info.get("gifted_live_id") != live_id
                        and self._gifts_this_hour(data) < hourly
                        and not gifted
                    )
                    save(self.state_dir, data)
                for aid, url in avatar_urls(profile if isinstance(profile, dict) else {}):
                    try:
                        saved = self._save_image(aid, url)
                    except Exception as e:  # noqa: BLE001 - 画像 1 枚の失敗で止めない
                        saved = image_path(self.state_dir, aid).is_file()
                        with _LOCK:
                            data = load(self.state_dir)
                            data["last_error"] = str(e).splitlines()[0] if str(e) else type(e).__name__
                            save(self.state_dir, data)
                    if saved:
                        with _LOCK:
                            data = load(self.state_dir)
                            if str(aid) in data["seen"]:
                                data["seen"][str(aid)]["has_image"] = True
                                save(self.state_dir, data)
                checked += 1
                if can_gift:
                    with _LOCK:
                        data = load(self.state_dir)
                        data["doing"] = "無料ギフト"
                        save(self.state_dir, data)
                    self._send_gift(session, get, room, int(live_id))
                    with _LOCK:
                        data = load(self.state_dir)
                        data["doing"] = ""
                        data["updated_at"] = self._clock()
                        data["last_error"] = ""
                        save(self.state_dir, data)
                    gifted = True

            if not gifted:
                with _LOCK:
                    data = load(self.state_dir)
                    offline_id = self._next_offline_id(data)
                if offline_id is not None:
                    profile = self._call(get, f"/api/room/profile?room_id={offline_id}")
                    live = bool(isinstance(profile, dict) and profile.get("is_onlive"))
                    with _LOCK:
                        data = load(self.state_dir)
                        self._remember_profile(data, offline_id, profile if isinstance(profile, dict) else {}, live)
                        data["offline_cursor"] = offline_id
                        save(self.state_dir, data)
                    for aid, url in avatar_urls(profile if isinstance(profile, dict) else {}):
                        try:
                            saved = self._save_image(aid, url)
                        except Exception:  # noqa: BLE001
                            saved = image_path(self.state_dir, aid).is_file()
                        if saved:
                            with _LOCK:
                                data = load(self.state_dir)
                                if str(aid) in data["seen"]:
                                    data["seen"][str(aid)]["has_image"] = True
                                    save(self.state_dir, data)

            with _LOCK:
                data = load(self.state_dir)
                data["doing"] = ""
                data["updated_at"] = self._clock()
                save(self.state_dir, data)
        except Exception:
            with _LOCK:
                data = load(self.state_dir)
                data["doing"] = ""
                save(self.state_dir, data)
            raise

    def _load_cookies(self) -> list[dict[str, Any]]:
        path = Path(self.cfg.state_file)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return list(raw.get("cookies") or [])
