"""ルームのオリジナルアバターの画像を、配信していないあいだも保存する。

アカウントの持ち物として取る道は、配信中にギフトを送ることだけ (公式の説明)。
配信が終わるとギフトは送れない。一方、ルームのプロフィール (`/api/room/profile`) の
`avatar.list` には、配信していなくても画像の URL が残る。ルームが消えたり配布をやめたりすると、
その URL も取れなくなるので、残っているうちに画像を `state_dir/avatars/` へ写す。

守ること:
- ギフトは送らない。読むのは公開のプロフィールと、公開の画像だけ
- プロフィールの問い合わせは research.THROTTLE を通す (収集と同じ間隔)
- 画像は static.showroom-live.com の PNG だけ。1 回の仕事で 1 枚
- 一度保存した画像は、あとで一覧から消えても消さない
- ディスクの空きが DISK_MIN より少ない時は、画像を増やさない
"""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .research import THROTTLE, is_missing
from .research_store import Store

log = logging.getLogger("avatar")

AVATAR_DIR = "avatars"
IMAGE_HOST = "static.showroom-live.com"
IMAGE_PATH = re.compile(r"^/image/avatar/(\d+)\.png$")
RECHECK = 7 * 86400  # 一度見たルームを、また見るまでの時間 (秒)。新しいアバターが増えることがある
RETRY = 3600  # 読めなかったルーム・画像を、次に試すまでの時間 (秒)
DISK_MIN = 3 << 30  # 画像を増やすのをやめる空き (バイト)。収集を止める 2GB より手前で止める
MAX_BYTES = 200_000  # 120x120 の PNG としては十分大きい上限
PAGE = 24  # 一覧の 1 ページのルーム数
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

Get = Callable[[str], Any]
Fetch = Callable[[str], bytes]


def avatar_dir(state_dir: Path) -> Path:
    return Path(state_dir) / AVATAR_DIR


def image_path(state_dir: Path, avatar_id: int) -> Path:
    return avatar_dir(state_dir) / f"{int(avatar_id)}.png"


def parse_avatar_url(url: str) -> tuple[int, str] | None:
    """画像の URL から (アバターの番号, 問い合わせなしの URL) を取る。対象外なら None。"""
    if not isinstance(url, str) or not url:
        return None
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.netloc != IMAGE_HOST:
        return None
    m = IMAGE_PATH.match(parts.path)
    if not m:
        return None
    avatar_id = int(m.group(1))
    clean = urllib.parse.urlunsplit(("https", IMAGE_HOST, parts.path, "", ""))
    return avatar_id, clean


def avatar_urls(profile: dict[str, Any] | None) -> list[tuple[int, str]]:
    """プロフィールから、オリジナルアバターの画像を重複なく取り出す。"""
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


def fetch_image(url: str) -> bytes:
    """公開の画像を 1 枚取る。問い合わせの間隔は収集と同じ。"""
    def _get(path: str) -> bytes:
        req = urllib.request.Request(path, headers={"User-Agent": "showroom-keeper", "Accept": "image/png"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            host = urllib.parse.urlsplit(resp.geturl()).netloc
            if host != IMAGE_HOST:
                raise ValueError(f"画像の置き場所が違います: {host}")
            data = resp.read(MAX_BYTES + 1)
        return data

    return THROTTLE.call(_get, url)


def _valid_png(data: bytes) -> bool:
    return isinstance(data, (bytes, bytearray)) and data.startswith(PNG_MAGIC) and 32 <= len(data) <= MAX_BYTES


def note_profile(store: Store, room_id: int, profile: dict[str, Any] | None, now: float) -> int:
    """プロフィールに出ているオリジナルアバターを残す。戻り値は新しく見つけた枚数。画像はまだ取らない。"""
    rid = int(room_id)
    found = avatar_urls(profile)
    new = 0
    with store.tx() as c:
        for avatar_id, url in found:
            row = c.execute("SELECT saved_at FROM room_avatars WHERE room_id=? AND avatar_id=?", (rid, avatar_id)).fetchone()
            if row is None:
                new += 1
                c.execute("""INSERT INTO room_avatars(room_id, avatar_id, url, seen_at) VALUES (?, ?, ?, ?)""",
                          (rid, avatar_id, url, now))
                _bump(store, "avatar_waiting", 1)
            else:
                c.execute("UPDATE room_avatars SET url=?, seen_at=? WHERE room_id=? AND avatar_id=?",
                          (url, now, rid, avatar_id))
        prev = c.execute("SELECT avatar_at FROM rooms WHERE room_id=?", (rid,)).fetchone()
        c.execute("UPDATE rooms SET avatar_at=? WHERE room_id=?", (now, rid))
    if prev is not None and prev[0] is None:
        _bump(store, "avatar_rooms", 1)
    if new:
        _bump(store, "avatar_found", new)
    return new


def mark_checked(store: Store, room_id: int, now: float) -> None:
    rid = int(room_id)
    prev = store.one("SELECT avatar_at FROM rooms WHERE room_id=?", (rid,))
    store.conn.execute("UPDATE rooms SET avatar_at=? WHERE room_id=?", (now, rid))
    if prev is not None and prev[0] is None:
        _bump(store, "avatar_rooms", 1)


def defer_room(store: Store, room_id: int, now: float) -> None:
    """読めなかったルームは、しばらくしてからまた見る。"""
    mark_checked(store, room_id, now - RECHECK + RETRY)


def disk_ok(state_dir: Path) -> bool:
    try:
        return shutil.disk_usage(state_dir).free >= DISK_MIN
    except OSError:
        return False


def save_image(store: Store, state_dir: Path, room_id: int, avatar_id: int, data: bytes, now: float) -> bool:
    """取った PNG を保存する。すでに同じ番号のファイルがあれば、それを使う。"""
    if not _valid_png(data):
        return False
    path = image_path(state_dir, avatar_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
        _bump(store, "avatar_bytes", path.stat().st_size)
        _bump(store, "avatar_saved", 1)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    waiting = store.scalar("""SELECT COUNT(*) FROM room_avatars
                              WHERE avatar_id=? AND saved_at IS NULL AND missing IS NULL""", (int(avatar_id),))
    store.conn.execute("""UPDATE room_avatars SET saved_at=?, bytes=?, sha256=?, missing=NULL, retry_at=NULL
                          WHERE room_id=? AND avatar_id=?""",
                       (now, path.stat().st_size, digest, int(room_id), int(avatar_id)))
    # 同じ画像を別のルームも配っている時は、ファイルを使い回して保存済みにする
    store.conn.execute("""UPDATE room_avatars SET saved_at=COALESCE(saved_at, ?), bytes=?, sha256=?, missing=NULL, retry_at=NULL
                          WHERE avatar_id=? AND saved_at IS NULL""",
                       (now, path.stat().st_size, digest, int(avatar_id)))
    if waiting:
        _bump(store, "avatar_waiting", -int(waiting))
    return True


def mark_missing(store: Store, room_id: int, avatar_id: int) -> None:
    row = store.one("SELECT saved_at, missing FROM room_avatars WHERE room_id=? AND avatar_id=?",
                    (int(room_id), int(avatar_id)))
    store.conn.execute("UPDATE room_avatars SET missing=1, retry_at=NULL WHERE room_id=? AND avatar_id=?",
                       (int(room_id), int(avatar_id)))
    if row is not None and row["saved_at"] is None and row["missing"] is None:
        _bump(store, "avatar_waiting", -1)


def defer_image(store: Store, room_id: int, avatar_id: int, now: float) -> None:
    store.conn.execute("UPDATE room_avatars SET retry_at=? WHERE room_id=? AND avatar_id=?",
                       (now + RETRY, int(room_id), int(avatar_id)))


NEXT_IMAGE_SQL = """SELECT room_id, avatar_id, url FROM room_avatars
    WHERE saved_at IS NULL AND missing IS NULL AND retry_at IS NULL
    ORDER BY room_id, avatar_id LIMIT 1"""
RETRY_IMAGE_SQL = """SELECT room_id, avatar_id, url FROM room_avatars
    WHERE saved_at IS NULL AND missing IS NULL AND retry_at < ?
    ORDER BY retry_at, room_id, avatar_id LIMIT 1"""


def next_image(store: Store, now: float) -> Any:
    return store.one(NEXT_IMAGE_SQL) or store.one(RETRY_IMAGE_SQL, (now,))


NEXT_ROOM_SQL = "SELECT room_id, name, key FROM rooms WHERE avatar_at IS NULL ORDER BY room_id LIMIT 1"
RECHECK_ROOM_SQL = """SELECT room_id, name, key FROM rooms
    WHERE avatar_at < ? ORDER BY avatar_at, room_id LIMIT 1"""


def next_room(store: Store, now: float) -> Any:
    """まだ見ていないルームを先に。全部見終わったら、古い確認から見直す。"""
    return store.one(NEXT_ROOM_SQL) or store.one(RECHECK_ROOM_SQL, (now - RECHECK,))


def step(store: Store, state_dir: Path, get: Get, now: float, fetch: Fetch | None = None) -> str | None:
    """仕事を 1 つ行う。したことの短い説明。することが無ければ None。"""
    pending = next_image(store, now)
    if pending is not None:
        if not disk_ok(state_dir):
            store.set_meta("avatar_disk_low", True)
            return None
        store.set_meta("avatar_disk_low", False)
        return _download(store, state_dir, pending, now, fetch or fetch_image)
    room = next_room(store, now)
    if room is None:
        return None
    return _read_room(store, room, get, now)


def _download(store: Store, state_dir: Path, row: Any, now: float, fetch: Fetch) -> str:
    rid, aid, url = int(row["room_id"]), int(row["avatar_id"]), row["url"]
    path = image_path(state_dir, aid)
    if path.exists() and _valid_png(path.read_bytes()):
        save_image(store, state_dir, rid, aid, path.read_bytes(), now)
        return f"オリジナルアバターの画像 ({aid})"
    try:
        data = fetch(url)
    except Exception as err:  # noqa: BLE001
        if is_missing(err) or (isinstance(err, urllib.error.HTTPError) and err.code in (403, 404, 410)):
            mark_missing(store, rid, aid)
            log.info("オリジナルアバターの画像が取れませんでした (%s)", aid)
        else:
            defer_image(store, rid, aid, now)
            log.warning("オリジナルアバターの画像を読めなかったので後回しにします (%s)", str(err).splitlines()[0] if str(err) else type(err).__name__)
        return f"オリジナルアバターの画像 ({aid})"
    if not save_image(store, state_dir, rid, aid, data, now):
        mark_missing(store, rid, aid)
        log.warning("オリジナルアバターの画像が PNG ではないので残しません (%s)", aid)
    return f"オリジナルアバターの画像 ({aid})"


def _read_room(store: Store, room: Any, get: Get, now: float) -> str:
    rid = int(room["room_id"])
    label = room["name"] or room["key"] or rid
    try:
        profile = get(f"/api/room/profile?room_id={rid}") or {}
    except Exception as err:  # noqa: BLE001
        if is_missing(err):
            mark_checked(store, rid, now)
        else:
            defer_room(store, rid, now)
            log.warning("オリジナルアバターの一覧を読めなかったので後回しにします (%s)",
                        str(err).splitlines()[0] if str(err) else type(err).__name__)
        return f"オリジナルアバター ({label})"
    note_profile(store, rid, profile if isinstance(profile, dict) else {}, now)
    return f"オリジナルアバター ({label})"


def status(store: Store, state_dir: Path) -> dict[str, Any]:
    """収集の画面に出す進み具合。件数は meta に足した値を使い、毎回は数えない。"""
    saved = int(store.meta("avatar_saved", 0) or 0)
    found = int(store.meta("avatar_found", 0) or 0)
    return {
        "saved": saved,
        "found": found,
        "bytes": int(store.meta("avatar_bytes", 0) or 0),
        "rooms": int(store.meta("avatar_rooms", 0) or 0),
        "rooms_total": None,
        "waiting": max(int(store.meta("avatar_waiting", 0) or 0), 0),
        "disk_low": bool(store.meta("avatar_disk_low")),
        "dir": str(avatar_dir(state_dir)),
    }


def listing(store: Store, page: int = 1, q: str = "", room_id: int | None = None) -> dict[str, Any]:
    """保存したオリジナルアバターの一覧。room_id があれば、そのルームだけ。"""
    page = max(int(page or 1), 1)
    if room_id is not None:
        rows = store.all("""SELECT a.avatar_id, a.saved_at, a.bytes, r.room_id, r.key, r.name
                            FROM room_avatars a JOIN rooms r ON r.room_id=a.room_id
                            WHERE a.room_id=? AND a.saved_at IS NOT NULL
                            ORDER BY a.avatar_id""", (int(room_id),))
        return {"room_id": int(room_id), "avatars": [_item(r) for r in rows]}
    where = "a.saved_at IS NOT NULL"
    args: list[Any] = []
    q = (q or "").strip()
    if q:
        where += " AND (r.name LIKE ? OR r.key LIKE ?)"
        like = f"%{q}%"
        args.extend([like, like])
    total = store.scalar(f"""SELECT COUNT(*) FROM (
                               SELECT a.room_id FROM room_avatars a JOIN rooms r ON r.room_id=a.room_id
                               WHERE {where} GROUP BY a.room_id)""", args)
    rooms = store.all(f"""SELECT r.room_id, r.key, r.name, r.live_at, COUNT(*) AS n, MAX(a.saved_at) AS saved_at
                          FROM room_avatars a JOIN rooms r ON r.room_id=a.room_id
                          WHERE {where}
                          GROUP BY r.room_id
                          ORDER BY MAX(a.saved_at) DESC, r.room_id
                          LIMIT ? OFFSET ?""", [*args, PAGE, (page - 1) * PAGE])
    out = []
    for room in rooms:
        images = store.all("""SELECT avatar_id, saved_at, bytes FROM room_avatars
                              WHERE room_id=? AND saved_at IS NOT NULL ORDER BY avatar_id""", (room["room_id"],))
        out.append({"room_id": room["room_id"], "key": room["key"], "name": room["name"], "live_at": room["live_at"],
                    "saved_at": room["saved_at"], "avatars": [_item(x) for x in images]})
    return {"page": page, "pages": max((total + PAGE - 1) // PAGE, 1), "total": total, "rooms": out}


def _item(row: Any) -> dict[str, Any]:
    aid = int(row["avatar_id"])
    return {"avatar_id": aid, "saved_at": row["saved_at"], "bytes": row["bytes"], "src": f"/avatars/{aid}.png"}


def read_saved(state_dir: Path, name: str) -> bytes | None:
    """保存した画像を返す。名前は `<番号>.png` だけ。"""
    if not re.fullmatch(r"\d+\.png", name or ""):
        return None
    path = avatar_dir(state_dir) / name
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return data if _valid_png(data) else None


def _bump(store: Store, key: str, n: int) -> None:
    store.set_meta(key, int(store.meta(key, 0) or 0) + int(n))
