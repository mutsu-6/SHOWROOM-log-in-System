"""Internet Archive と、まだ残っている公開画像から、オリジナルアバターを手元へ戻す。

論文と保存の実務が示す復活は、運営の持ち物一覧へ未所持の品を書き戻すことではなく、
残っている写し (画像・番号・出ていたページ) を、消える前に取り込むことだった。
SHOWROOM の公式の説明でも、ルームのオリジナルアバターは、そのルームへのギフティングでだけ付く。
着替えの画面は、持っているアバターの一覧・着替え・お気に入りだけを扱う。

この処理がすること:
- Internet Archive に残っているルームプロフィールから、アバターの番号と画像の場所を読む
- 画像は、今も配信されている公開の PNG を先に取り、無ければ同じ保存時点の Internet Archive から取る
- プロフィールに出ていなくても、Internet Archive に残っているアバター画像そのものも取る
- 一度保存した画像は消さない。ハッシュを残して、あとから欠けを確かめられるようにする

しないこと:
- ギフトは送らない
- アカウントのアバター一覧は読まない・書き換えない
- SHOWROOM のルームページは読まない (Internet Archive と、公開の画像だけ)

Internet Archive への問い合わせは、消えたルームの取り戻しと同じ間隔。
公開の画像への問い合わせは、収集と同じ research.THROTTLE を通す。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .research import THROTTLE, Throttle, is_missing

log = logging.getLogger("avatar_archive")

ARCHIVE = "https://web.archive.org"
IMAGE_HOST = "static.showroom-live.com"
AVATAR_DIR = "avatars"
DB_NAME = "avatar_archive.db"
PROFILE_INDEX = "showroom-live.com/room/profile*"
IMAGE_INDEX = "static.showroom-live.com/image/avatar/*"
PAGE_TRIES = 3
RETRY = 3600
DISK_MIN = 3 << 30
MAX_BYTES = 200_000
MIN_BYTES = 32
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
IMAGE_PATH = re.compile(r"/image/avatar/(\d+)\.png")

FetchText = Callable[[str], str]
FetchBytes = Callable[[str], bytes]


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS pages (
  page TEXT PRIMARY KEY,
  room_id INTEGER,
  url TEXT NOT NULL,
  stamps TEXT NOT NULL,
  fetched_at REAL,
  tries INTEGER NOT NULL DEFAULT 0,
  found INTEGER
);
CREATE TABLE IF NOT EXISTS avatars (
  avatar_id INTEGER PRIMARY KEY,
  room_id INTEGER,
  url TEXT NOT NULL,
  sha256 TEXT,
  bytes INTEGER,
  source TEXT,
  stamp TEXT,
  saved_at REAL,
  tried_at REAL
);
CREATE TABLE IF NOT EXISTS page_avatars (
  page TEXT NOT NULL,
  avatar_id INTEGER NOT NULL,
  PRIMARY KEY (page, avatar_id)
);
"""


def avatar_dir(state_dir: Path) -> Path:
    return Path(state_dir) / AVATAR_DIR


def image_path(state_dir: Path, avatar_id: int) -> Path:
    return avatar_dir(state_dir) / f"{int(avatar_id)}.png"


def db_path(state_dir: Path) -> Path:
    return Path(state_dir) / DB_NAME


def cdn_url(avatar_id: int) -> str:
    return f"https://{IMAGE_HOST}/image/avatar/{int(avatar_id)}.png"


def parse_profile_url(original: str) -> int | None:
    """保存されているプロフィールの URL からルーム番号を取る。対象外なら None。"""
    if not isinstance(original, str) or not original:
        return None
    parts = urllib.parse.urlsplit(original)
    host = (parts.netloc or "").lower()
    if host not in {"showroom-live.com", "www.showroom-live.com"}:
        return None
    if parts.path.rstrip("/") != "/room/profile":
        return None
    room = urllib.parse.parse_qs(parts.query).get("room_id", [""])[0]
    return int(room) if room.isdigit() else None


def parse_image_url(original: str) -> int | None:
    """保存されているアバター画像の URL から番号を取る。対象外なら None。"""
    if not isinstance(original, str) or not original:
        return None
    parts = urllib.parse.urlsplit(original)
    host = (parts.netloc or "").lower()
    if host != IMAGE_HOST:
        return None
    m = IMAGE_PATH.fullmatch(parts.path)
    return int(m.group(1)) if m else None


def avatar_ids(page: str) -> list[int]:
    """ページの中のオリジナルアバター画像の番号を、出た順・重複なしで返す。"""
    out: list[int] = []
    seen: set[int] = set()
    for raw in IMAGE_PATH.findall(page or ""):
        avatar_id = int(raw)
        if avatar_id not in seen:
            seen.add(avatar_id)
            out.append(avatar_id)
    return out


def valid_png(data: bytes) -> bool:
    return isinstance(data, (bytes, bytearray)) and data.startswith(PNG_MAGIC) and MIN_BYTES <= len(data) <= MAX_BYTES


def _fetch_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "showroom-keeper (research; contact via repository)"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8", "replace")


def _fetch_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "showroom-keeper (research; contact via repository)",
                                               "Accept": "image/png,*/*"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read(MAX_BYTES + 1)


def _not_page_fault(e: BaseException) -> bool:
    import socket

    if isinstance(e, urllib.error.HTTPError):
        return e.code == 429 or e.code >= 500
    return isinstance(e, (urllib.error.URLError, ConnectionError, socket.timeout, TimeoutError, OSError))


class AvatarArchive:
    """Internet Archive の一覧とページを読み、アバター画像を 1 枚ずつ保存する。"""

    def __init__(self, state_dir: Path, fetch_text: FetchText | None = None, fetch_bytes: FetchBytes | None = None,
                 archive_get: FetchText | None = None, clock: Callable[[], float] = time.time,
                 disk_free: Callable[[], int] | None = None, cdn_get: FetchBytes | None = None,
                 throttle: Throttle | None = None):
        self.state_dir = Path(state_dir)
        self._fetch_text = fetch_text or _fetch_text
        self._fetch_bytes = fetch_bytes or _fetch_bytes
        self._archive_get = archive_get  # 既に間隔を空けた文字の取得。無ければ throttle か fetch_text
        self._cdn_get = cdn_get
        self.throttle = throttle
        self._clock = clock
        self._disk_free = disk_free or (lambda: shutil.disk_usage(self.state_dir).free)
        self._db: sqlite3.Connection | None = None
        self.doing = ""
        self.last_error: str | None = None
        self.saved = 0

    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            avatar_dir(self.state_dir).mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            conn.executescript(SCHEMA)
            self._db = conn
        return self._db

    @property
    def db_path(self) -> Path:
        return db_path(self.state_dir)

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    def meta(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row[0])
        except (TypeError, ValueError):
            return row[0]

    def set_meta(self, key: str, value: Any) -> None:
        self.db.execute("INSERT INTO meta(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                        (key, json.dumps(value)))
        self.db.commit()

    def archive_text(self, url: str) -> str:
        if self._archive_get is not None:
            return self._archive_get(url)
        if self.throttle is not None:
            return self.throttle.call(self._fetch_text, url)
        return self._fetch_text(url)

    def cdn_bytes(self, url: str) -> bytes:
        if self._cdn_get is not None:
            return self._cdn_get(url)

        def _get(path: str) -> bytes:
            data = self._fetch_bytes(path)
            return data

        return THROTTLE.call(_get, url)

    def archive_bytes(self, url: str) -> bytes:
        if self.throttle is not None:
            return self.throttle.call(self._fetch_bytes, url)
        return self._fetch_bytes(url)

    def step(self) -> bool:
        """1 つ進める。することが無ければ False。

        一覧を全部読むまで待たず、見つかったページと画像を先に戻す。
        """
        if self._image_step() or self._page_step():
            return True
        if self._index_step("profile", PROFILE_INDEX, self._keep_profile):
            return True
        if self._image_step() or self._page_step():
            return True
        if self._index_step("image", IMAGE_INDEX, self._keep_image):
            return True
        return self._image_step()

    def status(self) -> dict[str, Any]:
        pages = self.db.execute("SELECT COUNT(*) AS n, COUNT(fetched_at) AS done FROM pages").fetchone()
        saved = self.db.execute("SELECT COUNT(*) FROM avatars WHERE saved_at IS NOT NULL").fetchone()[0]
        waiting = self.db.execute("SELECT COUNT(*) FROM avatars WHERE saved_at IS NULL").fetchone()[0]
        return {"pages": pages["n"], "pages_done": pages["done"], "saved": saved, "waiting": waiting,
                "profile_index_done": bool(self.meta("profile_index_done_at")),
                "image_index_done": bool(self.meta("image_index_done_at")),
                "doing": self.doing, "last_error": self.last_error}

    # ---------------------------------------------------------------- 一覧
    def _index_step(self, kind: str, index_url: str, keep: Callable[[str, str], None]) -> bool:
        done_key = f"{kind}_index_done_at"
        if self.meta(done_key):
            return False
        n = int(self.meta(f"{kind}_index_next", 0))
        label = "プロフィール" if kind == "profile" else "アバター画像"
        self.doing = f"Internet Archive の{label}の一覧 ({n + 1})"
        # showNumPages は Internet Archive が 503 を返すことがあったので使わない。
        # 最後の次のページは HTTP 400 か空になる。
        try:
            text = self.archive_text(
                f"{ARCHIVE}/cdx/search/cdx?url={index_url}&fl=timestamp,original&filter=statuscode:200&page={n}")
        except urllib.error.HTTPError as e:
            if e.code in (400, 404) and n > 0:
                self.set_meta(done_key, self._clock())
                log.info("Internet Archive の%sの一覧を読み終えました", label)
                return True
            raise
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            self.set_meta(done_key, self._clock())
            log.info("Internet Archive の%sの一覧を読み終えました", label)
            return True
        for line in lines:
            stamp, _, original = line.partition(" ")
            if stamp.isdigit() and original:
                keep(stamp, original)
        self.db.commit()
        self.set_meta(f"{kind}_index_next", n + 1)
        return True

    def _keep_profile(self, stamp: str, original: str) -> None:
        room_id = parse_profile_url(original)
        if room_id is None:
            return
        page = f"profile:{room_id}"
        url = f"https://www.showroom-live.com/room/profile?room_id={room_id}"
        row = self.db.execute("SELECT stamps, url FROM pages WHERE page=?", (page,)).fetchone()
        stamps = sorted(set(json.loads(row["stamps"]) if row else []) | {stamp})
        self.db.execute("""INSERT INTO pages(page, room_id, url, stamps) VALUES (?, ?, ?, ?)
                           ON CONFLICT(page) DO UPDATE SET stamps=excluded.stamps, url=excluded.url""",
                        (page, room_id, url, json.dumps(stamps)))

    def _keep_image(self, stamp: str, original: str) -> None:
        avatar_id = parse_image_url(original)
        if avatar_id is None:
            return
        self._note_avatar(avatar_id, None, stamp)

    def _note_avatar(self, avatar_id: int, room_id: int | None, stamp: str | None) -> None:
        row = self.db.execute("SELECT room_id, stamp FROM avatars WHERE avatar_id=?", (avatar_id,)).fetchone()
        if row is None:
            self.db.execute("""INSERT INTO avatars(avatar_id, room_id, url, stamp) VALUES (?, ?, ?, ?)""",
                            (avatar_id, room_id, cdn_url(avatar_id), stamp))
            return
        if row["room_id"] is None and room_id is not None:
            self.db.execute("UPDATE avatars SET room_id=? WHERE avatar_id=?", (room_id, avatar_id))
        if stamp and (row["stamp"] is None or stamp > row["stamp"]):
            self.db.execute("UPDATE avatars SET stamp=? WHERE avatar_id=?", (stamp, avatar_id))

    # ---------------------------------------------------------------- ページ
    def _page_step(self) -> bool:
        page = self.db.execute("SELECT * FROM pages WHERE fetched_at IS NULL ORDER BY room_id LIMIT 1").fetchone()
        if page is None:
            return False
        stamps = json.loads(page["stamps"] or "[]")
        tries = int(page["tries"] or 0)
        if not stamps or tries >= min(PAGE_TRIES, len(stamps)):
            self.db.execute("UPDATE pages SET fetched_at=?, found=0 WHERE page=?", (self._clock(), page["page"]))
            self.db.commit()
            return True
        stamp = stamps[-1 - tries]
        self.doing = "Internet Archive のルームプロフィール"
        try:
            text = self.archive_text(f"{ARCHIVE}/web/{stamp}id_/{page['url']}")
        except Exception as e:  # noqa: BLE001
            if is_missing(e):
                text = ""
            elif _not_page_fault(e):
                raise
            else:
                self.db.execute("UPDATE pages SET tries=tries+1 WHERE page=?", (page["page"],))
                self.db.commit()
                raise
        ids = avatar_ids(text)
        if not ids:
            self.db.execute("UPDATE pages SET tries=tries+1 WHERE page=?", (page["page"],))
            self.db.commit()
            return True
        for avatar_id in ids:
            self._note_avatar(avatar_id, int(page["room_id"]), stamp)
            self.db.execute("INSERT OR IGNORE INTO page_avatars(page, avatar_id) VALUES (?, ?)",
                            (page["page"], avatar_id))
        self.db.execute("UPDATE pages SET fetched_at=?, found=? WHERE page=?",
                        (self._clock(), len(ids), page["page"]))
        self.db.commit()
        return True

    # ---------------------------------------------------------------- 画像
    def _image_step(self) -> bool:
        if self._disk_free() < DISK_MIN:
            self.doing = "ディスクの空きが少ないので、アバター画像は増やさない"
            return False
        now = self._clock()
        row = self.db.execute("""SELECT * FROM avatars WHERE saved_at IS NULL
                                 AND (tried_at IS NULL OR tried_at <= ?)
                                 ORDER BY room_id IS NULL, avatar_id LIMIT 1""",
                              (now - RETRY,)).fetchone()
        if row is None:
            return False
        avatar_id = int(row["avatar_id"])
        path = image_path(self.state_dir, avatar_id)
        if path.is_file() and valid_png(path.read_bytes()):
            data = path.read_bytes()
            self._mark_saved(avatar_id, data, row["source"] or "disk", row["stamp"])
            return True
        self.doing = "オリジナルアバターの画像"
        data, source = self._download(avatar_id, row["stamp"])
        self.db.execute("UPDATE avatars SET tried_at=? WHERE avatar_id=?", (now, avatar_id))
        if data is None:
            self.db.commit()
            return True
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".png.tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
        self._mark_saved(avatar_id, data, source, row["stamp"])
        self.saved += 1
        return True

    def _download(self, avatar_id: int, stamp: str | None) -> tuple[bytes | None, str | None]:
        url = cdn_url(avatar_id)
        try:
            data = self.cdn_bytes(url)
            if valid_png(data):
                return data, "cdn"
        except Exception as e:  # noqa: BLE001
            if not is_missing(e) and _not_page_fault(e):
                self.last_error = f"画像: {str(e).splitlines()[0] if str(e) else type(e).__name__}"
        if stamp:
            wayback = f"{ARCHIVE}/web/{stamp}id_/{url}"
        else:
            wayback = f"{ARCHIVE}/web/{url}"
        try:
            data = self.archive_bytes(wayback)
            if valid_png(data):
                return data, "archive"
        except Exception as e:  # noqa: BLE001
            if _not_page_fault(e) and not is_missing(e):
                self.last_error = f"Internet Archive の画像: {str(e).splitlines()[0] if str(e) else type(e).__name__}"
                raise
        return None, None

    def _mark_saved(self, avatar_id: int, data: bytes, source: str | None, stamp: str | None) -> None:
        self.db.execute("""UPDATE avatars SET sha256=?, bytes=?, source=?, stamp=COALESCE(?, stamp), saved_at=?
                           WHERE avatar_id=?""",
                        (hashlib.sha256(data).hexdigest(), len(data), source, stamp, self._clock(), avatar_id))
        self.db.commit()


def status(state_dir: Path) -> dict[str, Any]:
    path = db_path(state_dir)
    if not path.exists():
        return {"pages": 0, "pages_done": 0, "saved": 0, "waiting": 0}
    c = AvatarArchive(state_dir)
    try:
        return c.status()
    finally:
        c.close()
