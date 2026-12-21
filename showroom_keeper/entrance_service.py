"""全ルームの入室だけを、ほかの部分 (ブラウザ・視聴・分析・収集・管理画面) と切り離して、長く動かし続ける。

`python -m showroom_keeper.entrance_service` で起動する。Python の標準のライブラリだけで動く (Playwright も yaml も要らない)。
読み込むのは `__init__.py`・`api.py`・`entrance.py` とこのファイルだけなので、メモリの小さい無料のサーバーにも置ける
(`entrance/Dockerfile` もこの 4 ファイルだけを入れる。ほかのファイルを直しても、入室の入れ物は作り直されない)。

- 入室のしかたは本体と同じ (`entrance.AllRoomsEntrance`)。配信中の一覧を 60 秒ごとに取り、新しい配信に 1 回だけ入室する
- ログインは自分で守る。ログインの Cookie を自分のファイル (`entrance_login.json`) に残し、2 時間ごとに確かめ、
  切れていたら ID とパスワードでログインし直す。失敗したら 30 分・1 時間・2 時間…と間を空け (最大 24 時間)、
  何度も続けて送らない (画像認証やアカウントの制限を招かないように)
- 最初に起動した時だけ、本体のログイン状態 (`storage_state.json`)・入室済みの記録・訪問者の印 (uuid) を写して使える
  (SHOWROOM_ENTRANCE_SEED_DIR)。写すと、新しくログインせずに今のセッションのまま始められ、訪問の回数も続きから数えられる
- 動いている印 (`entrance_status.json`) を 60 秒ごとに書く。`--check` で、印が新しいか (動いているか) を確かめられる
- 困ったこと (ログインし直せない・配信中の一覧が取れない・1 時間入室できない) が起きたら記録 (ログ) に出し、
  SHOWROOM_ENTRANCE_ALERT_URL があれば、そこへ知らせを送る。直った時も 1 回送る
- 入室の処理が 15 分進まなければ、自分で止まる (Docker が起動し直す)
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import json
import logging
import os
import re
import shutil
import signal
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .api import BASE_URL, RoomStatus, parse_login_state, parse_onlives
from .entrance import ENTERED_FILE, REQUEST_TIMEOUT, UUID_FILE, USER_AGENT, AllRoomsEntrance

log = logging.getLogger("entrance_service")

LOGIN_FILE = "entrance_login.json"  # この入室だけのログインの Cookie (パスワードは書かない)
STATUS_FILE = "entrance_status.json"  # 動いている印
SEED_STATE = "storage_state.json"  # 本体のログイン状態 (最初の 1 回だけ写す)
MAIN_SETTINGS = "settings.json"  # 本体の管理画面で保存したルームの設定 (視聴するルーム・行かないルーム)
ROOMS_FILE = "rooms.json"  # 行かないルームの一覧 (リポジトリの entrance/rooms.json。GitHub のサイトで直せる)
ROOMS_CACHE = "rooms_cache.json"  # 最後に読めた一覧 (GitHub に届かない時に使う)
ROOMS_EVERY = 600.0  # 一覧を読み直す間隔 (秒)
ROOM_URL_RE = re.compile(r"showroom-live\.com/(?:r/)?([A-Za-z0-9_\-]+)/?(?:\?.*)?$")  # config.py と同じ
MAIN_ALIVE = 3600.0  # 本体のログイン状態がこの秒数のうちに保存されていれば、本体が動いているとみなす (本体は 10 分ごとに保存する)
ONLIVES_TIMEOUT = 30.0
LOGIN_RETRY_FIRST = 1800.0  # ログインし直せなかった時、次に試すまでの秒数 (失敗が続くたびに倍)
LOGIN_RETRY_MAX = 86400.0
LOGIN_UNKNOWN_RETRY = 300.0  # ログインを確かめられなかった時 (配信中のルームが無いなど)、確かめ直すまでの秒数
FAIL_RECHECK = 5  # 入室の失敗がこの件数続いたら (ログインが切れたかもしれないので)、間を待たずに確かめる
FAIL_RECHECK_GAP = 600.0  # その確かめ直しの、最小の間隔 (秒)
STATUS_EVERY = 60.0
STATUS_STALE = 300.0  # --check で、印がこの秒数より古ければ止まっているとみなす
WATCHDOG_LIMIT = 900.0  # 入室の処理がこの秒数進まなければ、自分で止まる
LIVES_ALERT = 1800.0  # 配信中の一覧がこの秒数取れなければ知らせる
ALERT_REPEAT = 6 * 3600.0  # 同じ困りごとが続く時に、知らせ直す間隔
SHOWROOM_DOMAIN = "showroom-live.com"


def _rooms(value: str | None) -> list[str]:
    return [r.strip() for r in (value or "").split(",") if r.strip()]


@dataclass
class Settings:
    state_dir: Path
    account_id: str | None = None
    password: str | None = None
    interval: float = 60.0
    login_check: float = 7200.0
    skip: list[str] = field(default_factory=list)
    seed_dir: Path | None = None
    alert_url: str | None = None
    rooms_file: Path | None = None  # 行かないルームの一覧のファイル (同じサーバーのリポジトリ)
    rooms_url: str | None = None  # 行かないルームの一覧の URL (GitHub の API。別のサーバーに移した時)
    github_token: str | None = None  # rooms_url を読む鍵 (非公開のリポジトリの時。読むだけの権限)

    @property
    def can_login(self) -> bool:
        return bool(self.account_id and self.password)

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        """設定は本体と同じく .env の SHOWROOM_ で始まる値で決める (パスワードは本体と同じ名前)。"""
        def num(name: str, default: float, low: float) -> float:
            try:
                return max(low, float(env.get(name) or default))
            except ValueError:
                return default

        seed = env.get("SHOWROOM_ENTRANCE_SEED_DIR")
        return cls(
            state_dir=Path(env.get("SHOWROOM_ENTRANCE_DIR") or "/data"),
            account_id=env.get("SHOWROOM_ACCOUNT_ID") or None,
            password=env.get("SHOWROOM_PASSWORD") or None,
            interval=num("SHOWROOM_STATUS_POLL_INTERVAL", 60.0, 30.0),
            login_check=num("SHOWROOM_LOGIN_CHECK_INTERVAL", 7200.0, 600.0),
            # 入室しないルーム: 本体がブラウザで視聴しているルーム (SHOWROOM_ENTRANCE_SKIP に書く) と、行かないルーム
            skip=[*_rooms(env.get("SHOWROOM_ENTRANCE_SKIP")), *_rooms(env.get("SHOWROOM_NO_VISIT_ROOMS"))],
            seed_dir=Path(seed) if seed else None,
            alert_url=env.get("SHOWROOM_ENTRANCE_ALERT_URL") or None,
            rooms_file=Path(env["SHOWROOM_ENTRANCE_ROOMS_FILE"]) if env.get("SHOWROOM_ENTRANCE_ROOMS_FILE") else None,
            rooms_url=env.get("SHOWROOM_ENTRANCE_ROOMS_URL") or None,
            github_token=env.get("SHOWROOM_ENTRANCE_GITHUB_TOKEN") or None,
        )


class Account:
    """この入室だけが使う、ログインの Cookie。ファイルに残し、起動し直しても同じセッションを使い続ける。"""

    def __init__(self, path: Path, opener: Any = None):
        self._path = path
        self.jar = http.cookiejar.CookieJar()
        self._opener = opener or urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        if opener is None:
            self._opener.addheaders = [("User-Agent", USER_AGENT), ("Accept-Language", "ja")]
        self._lock = threading.Lock()

    # ------------------------------------------------------------ Cookie の読み書き
    def set(self, name: str, value: str, domain: str, path: str = "/", secure: bool = False,
            expires: float | None = None) -> None:
        exp = int(expires) if expires and expires > 0 else None
        self.jar.set_cookie(http.cookiejar.Cookie(0, name, value, None, False, domain, True, domain.startswith("."),
                                                  path or "/", True, secure, exp, exp is None, None, None, {}))

    def _put(self, cookies: Any) -> int:
        n = 0
        for c in cookies if isinstance(cookies, list) else []:
            if not isinstance(c, dict) or not c.get("name") or SHOWROOM_DOMAIN not in str(c.get("domain") or ""):
                continue
            exp = c.get("expires")
            if isinstance(exp, (int, float)) and 0 < exp < time.time():
                continue  # 期限切れは使わない
            self.set(str(c["name"]), str(c.get("value") or ""), str(c["domain"]), str(c.get("path") or "/"),
                     bool(c.get("secure")), exp if isinstance(exp, (int, float)) else None)
            n += 1
        return n

    def load(self) -> bool:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return self._put(data.get("cookies") if isinstance(data, dict) else None) > 0

    def import_state(self, path: Path) -> bool:
        """本体 (ブラウザ) のログイン状態から、SHOWROOM の Cookie だけを写す。"""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if self._put(data.get("cookies") if isinstance(data, dict) else None) == 0:
            return False
        self.save()
        return True

    def cookies(self) -> list[dict[str, Any]]:
        """entrance.Session に渡す形 (Playwright の Cookie と同じ形)。"""
        return [{"name": c.name, "value": c.value or "", "domain": c.domain, "path": c.path, "secure": bool(c.secure),
                 "expires": c.expires if c.expires is not None else -1}
                for c in self.jar if SHOWROOM_DOMAIN in c.domain]

    def save(self) -> None:
        """途中で切れても前のファイルが残るように、別の名前に書いてから置き換える。"""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"cookies": self.cookies(), "saved_at": time.time()}, f)
            os.replace(tmp, self._path)
        except OSError as e:
            log.warning("ログインの Cookie を保存できませんでした (前のまま使います): %s", e)

    # ------------------------------------------------------------ 問い合わせ (スレッドの中で呼ぶ)
    def _open(self, path: str, data: dict[str, Any] | None = None) -> str:
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(BASE_URL + path, data=body, method="POST" if body is not None else "GET")
        if body is not None:
            req.add_header("Content-Type", "application/x-www-form-urlencoded; charset=utf-8")
        with self._opener.open(req, timeout=REQUEST_TIMEOUT) as resp:
            return resp.read().decode("utf-8", "replace")

    def logged_in(self, room_id: int) -> bool | None:
        """ログイン中なら True、切れていれば False、分からなければ None。SHOWROOM が Cookie を新しくしたら残す。"""
        with self._lock:
            try:
                state = parse_login_state(json.loads(self._open(f"/api/live/current_user?room_id={room_id}")))
            except Exception as e:  # noqa: BLE001 - 判定できない扱い (ログインし直さない)
                if getattr(e, "code", None) == 401:
                    state = False
                else:
                    log.info("ログインを確かめられませんでした: %s", str(e).splitlines()[0] if str(e) else type(e).__name__)
                    return None
            self.save()
            return state

    def login(self, account_id: str, password: str) -> tuple[bool, str]:
        """ID とパスワードでログインする (本体の api.login と同じ送り方)。(できたか, できなかった理由)。"""
        with self._lock:
            try:
                token = json.loads(self._open("/api/csrf_token")).get("csrf_token")
                if not token:
                    return False, "CSRF トークンを取得できませんでした"
                answer = self._open("/user/login", {"account_id": account_id, "password": password, "csrf_token": token})
            except Exception as e:  # noqa: BLE001
                return False, f"ログインの問い合わせに失敗しました: {str(e).splitlines()[0] if str(e) else type(e).__name__}"
            try:
                data = json.loads(answer)
            except ValueError:
                data = {}
            if isinstance(data, dict) and data.get("ok"):
                self.save()
                return True, ""
            if isinstance(data, dict) and data.get("captcha_url"):
                return False, "画像認証 (CAPTCHA) を求められました"
            return False, f"ログインに失敗しました: {data.get('error') if isinstance(data, dict) else ''}"


def fetch_onlives() -> list[RoomStatus]:
    """配信中の全ルームの一覧 (ログインは要らない)。"""
    req = urllib.request.Request(BASE_URL + "/api/live/onlives",
                                 headers={"User-Agent": USER_AGENT, "Accept-Language": "ja"})
    with urllib.request.urlopen(req, timeout=ONLIVES_TIMEOUT) as resp:
        return parse_onlives(json.load(resp))


def post_alert(url: str, text: str) -> None:
    """知らせを JSON で送る (Slack の text と Discord の content の両方に入れる)。"""
    body = json.dumps({"text": text, "content": text}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT):
        pass


def seed(settings: Settings, account: Account) -> list[str]:
    """最初の 1 回だけ、本体の記録を写す。自分の記録がもうあるものは写さない。写したものの名前を返す。"""
    done: list[str] = []
    src = settings.seed_dir
    if src is None or not src.is_dir():
        return done
    if not (settings.state_dir / LOGIN_FILE).exists() and account.import_state(src / SEED_STATE):
        done.append("ログイン状態")
    for name in (ENTERED_FILE, UUID_FILE):
        dst = settings.state_dir / name
        if not dst.exists() and (src / name).is_file():
            try:
                settings.state_dir.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src / name, dst)
                done.append(name)
            except OSError as e:
                log.warning("%s を写せませんでした: %s", name, e)
    return done


def main_rooms(seed_dir: Path | None, now: float | None = None) -> tuple[set[str], set[str]]:
    """本体の管理画面の設定から (行かないルーム, 本体がブラウザで視聴しているルーム) を読む。
    同じサーバーにいる時だけ。読めなければ空。視聴しているルームは、本体が動いている間だけ返す。"""
    if seed_dir is None:
        return set(), set()
    try:
        data = json.loads((seed_dir / MAIN_SETTINGS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set(), set()
    if not isinstance(data, dict):
        return set(), set()

    def keys(name: str) -> set[str]:
        v = data.get(name)
        return {str(k).strip() for k in v if str(k).strip()} if isinstance(v, list) else set()

    try:
        alive = (time.time() if now is None else now) - (seed_dir / SEED_STATE).stat().st_mtime <= MAIN_ALIVE
    except OSError:
        alive = False
    return keys("no_visit_rooms"), (keys("rooms") if alive else set())


def room_key(value: Any) -> str | None:
    """ルームの URL でも room_url_key でも受け付ける。形が違うものは None。"""
    text = str(value or "").strip()
    m = ROOM_URL_RE.search(text)
    if m:
        text = m.group(1)
    return text if re.fullmatch(r"[A-Za-z0-9_\-]+", text) else None


def parse_rooms(raw: str) -> set[str]:
    """行かないルームの一覧 ({"no_visit_rooms": [...]}) を読む。形が違えば ValueError。"""
    data = json.loads(raw)
    rooms = data.get("no_visit_rooms") if isinstance(data, dict) else None
    if not isinstance(rooms, list):
        raise ValueError("no_visit_rooms の一覧がありません")
    return {k for k in (room_key(v) for v in rooms) if k}


def read_rooms_url(url: str, token: str | None) -> str:
    headers = {"User-Agent": "showroom-entrance", "Accept": "application/vnd.github.raw+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=REQUEST_TIMEOUT) as resp:
        return resp.read().decode("utf-8")


class RoomList:
    """行かないルームの一覧。ROOMS_EVERY ごとに読み直し、読めない時は最後に読めた一覧を使う (止まらないように)。"""

    def __init__(self, settings: Settings, read_url: Callable[[str, str | None], str] = read_rooms_url,
                 clock: Callable[[], float] = time.time):
        self.s = settings
        self._read_url = read_url
        self._clock = clock
        self._cache = settings.state_dir / ROOMS_CACHE
        self.rooms: set[str] = self._load_cache()
        self.read_at: float | None = None
        self.error: str | None = None
        self._next = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.s.rooms_url or self.s.rooms_file)

    def _load_cache(self) -> set[str]:
        try:
            return parse_rooms(self._cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()

    def refresh(self) -> set[str]:
        now = self._clock()
        if not self.configured or now < self._next:
            return self.rooms
        self._next = now + ROOMS_EVERY
        try:
            if self.s.rooms_url:
                raw = self._read_url(self.s.rooms_url, self.s.github_token)
            else:
                raw = self.s.rooms_file.read_text(encoding="utf-8")  # type: ignore[union-attr]
            rooms = parse_rooms(raw)
        except Exception as e:  # noqa: BLE001 - 読めなくても、前の一覧で入室を続ける
            msg = str(e).splitlines()[0] if str(e) else type(e).__name__
            if msg != self.error:
                log.warning("行かないルームの一覧を読めません (前の %d 件のまま使います): %s", len(self.rooms), msg)
            self.error = msg
            return self.rooms
        self.error, self.read_at = None, now
        if rooms != self.rooms:
            log.info("行かないルームの一覧: %d 件", len(rooms))
            self.rooms = rooms
            try:
                self._cache.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._cache.with_name(self._cache.name + ".tmp")
                tmp.write_text(json.dumps({"no_visit_rooms": sorted(rooms)}), encoding="utf-8")
                os.replace(tmp, self._cache)
            except OSError as e:
                log.warning("行かないルームの一覧を残せませんでした: %s", e)
        return self.rooms


class _Entrance(AllRoomsEntrance):
    """入室を 1 件済ませるたび・一覧を 1 回見るたびに、進んだ印 (beat) を付ける (見張り用)。

    本体がブラウザで視聴しているルーム (seat_only) は、観客席に並ぶ current_user だけを呼ぶ。本体のブラウザは、
    メモリが足りない時や重い時にページを開くのが十数分遅れることがある (2026-12-22 00:32 の配信で約 16 分)。
    訪問のお知らせ (live_info・greeting) は、二重にならないよう本体のブラウザに任せる。"""

    def __init__(self, *args: Any, **kw: Any):
        super().__init__(*args, **kw)
        self.beat = time.monotonic()
        self.lives: list[RoomStatus] = []
        self.seat_only: set[str] = set()

    async def _enter(self, status: RoomStatus) -> bool:
        if status.room_url_key not in self.seat_only:
            return await super()._enter(status)
        if status.room_id is None:
            return False
        try:
            s = self._session(await self._cookies(), self._uuid)
            raw = await asyncio.to_thread(s.get, f"/api/live/current_user?room_id={status.room_id}",
                                          f"{BASE_URL}/r/{status.room_url_key}")
            state = parse_login_state(json.loads(raw))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - 次の一覧でもう一度試す
            log.debug("%s の観客席に並べませんでした: %s", status.room_name, e)
            return False
        if state is not True:
            log.debug("%s の観客席に並べませんでした (ログインしていない)", status.room_name)
        return state is True

    async def _attempt(self, status: RoomStatus) -> None:
        await super()._attempt(status)
        self.beat = time.monotonic()

    async def step(self) -> None:
        await super().step()
        self.beat = time.monotonic()


class EntranceService:
    def __init__(self, settings: Settings, account: Account | None = None,
                 fetch: Callable[[], list[RoomStatus]] = fetch_onlives,
                 alert: Callable[[str, str], None] = post_alert, clock: Callable[[], float] = time.time):
        self.s = settings
        self.account = account or Account(settings.state_dir / LOGIN_FILE)
        self._fetch = fetch
        self._alert = alert
        self._clock = clock
        self.started_at = clock()
        self.login_state: bool | None = None
        self.login_checked_at: float | None = None
        self.login_at: float | None = None
        self.login_error: str | None = None
        self.login_retry_at: float | None = None
        self._login_backoff = LOGIN_RETRY_FIRST
        self._next_check = 0.0
        self._recheck_at = 0.0
        self._fail_mark = (0, 0)
        self._problems: dict[str, float] = {}  # 知らせた困りごと → 最後に知らせた時刻
        self.room_list = RoomList(settings, clock=clock)
        self.entrance = _Entrance(settings.interval, self._lives, self._cookies, skip=settings.skip,
                                  state_dir=settings.state_dir)

    def refresh_skip(self) -> None:
        """入室しないルームと、席だけ取るルームを決め直す。

        入室しない: .env の指定・行かないルームの一覧 (entrance/rooms.json)・本体の管理画面の「行かない」。
        席だけ取る: 本体がブラウザで視聴しているルーム (本体が動いている間。.env の指定にあっても席は取る)。"""
        no_visit, viewed = main_rooms(self.s.seed_dir, self._clock())
        skip = (set(self.s.skip) - viewed) | self.room_list.refresh() | no_visit
        seat = viewed - skip
        if skip != self.entrance.skip or seat != self.entrance.seat_only:
            log.info("入室しないルーム: %d 件、席だけ取るルーム (本体が視聴): %d 件", len(skip), len(seat))
            self.entrance.skip, self.entrance.seat_only = skip, seat

    async def _lives(self) -> list[RoomStatus]:
        lives = await asyncio.to_thread(self._fetch)
        self.entrance.lives = lives
        return lives

    async def _cookies(self) -> list[dict[str, Any]]:
        return self.account.cookies()

    # ------------------------------------------------------------ ログインを守る
    def _check_room(self) -> int | None:
        """ログインを確かめるルーム。入室済みの配信中のルームを選ぶ (確かめると観客席に並ぶので、ほかのルームに行かない)。"""
        lives = [s for s in self.entrance.lives if s.room_id is not None and s.room_url_key not in self.entrance.skip]
        for s in lives:
            if self.entrance.entered.get(s.room_url_key) == s.live_id:
                return s.room_id
        return lives[0].room_id if lives else None

    def _failing(self) -> bool:
        """前に確かめた時から、入室に成功せず失敗だけが FAIL_RECHECK 件以上増えたか。"""
        entered, failed = self.entrance.counts["entered"], self.entrance.counts["failed"]
        e0, f0 = self._fail_mark
        if entered < e0 or failed < f0:  # 1 時間ごとに数え直した
            e0 = f0 = 0
        return entered == e0 and failed - f0 >= FAIL_RECHECK

    async def login_step(self) -> None:
        now = self._clock()
        due = now >= self._next_check or (self._failing() and now >= self._recheck_at)
        if not due:
            return
        room_id = self._check_room()
        if room_id is None:
            self._next_check = now + LOGIN_UNKNOWN_RETRY
            return
        self._recheck_at = now + FAIL_RECHECK_GAP
        self._fail_mark = (self.entrance.counts["entered"], self.entrance.counts["failed"])
        state = await asyncio.to_thread(self.account.logged_in, room_id)
        self.login_checked_at = now
        if state is not None:
            self.login_state = state
        if state is False:
            await self._relogin(room_id)
        self._next_check = now + (self.s.login_check if state is not None else LOGIN_UNKNOWN_RETRY)

    async def _relogin(self, room_id: int) -> None:
        now = self._clock()
        if not self.s.can_login:
            self.login_error = "ログインが切れています。SHOWROOM_ACCOUNT_ID と SHOWROOM_PASSWORD が無いので、ログインし直せません"
            return
        if self.login_retry_at is not None and now < self.login_retry_at:
            return
        log.warning("ログインが切れています。ログインし直します")
        ok, why = await asyncio.to_thread(self.account.login, self.s.account_id, self.s.password)
        if ok:
            state = await asyncio.to_thread(self.account.logged_in, room_id)
            ok = state is not False
            why = "" if ok else "ログインしたのに、ログインしていない扱いのままです"
        if ok:
            log.info("ログインし直しました")
            self.login_state, self.login_at, self.login_error, self.login_retry_at = True, now, None, None
            self._login_backoff = LOGIN_RETRY_FIRST
            return
        self.login_error = why
        self.login_retry_at = now + self._login_backoff
        log.error("ログインし直せませんでした: %s / %.0f 分後にもう一度試します", why, self._login_backoff / 60)
        self._login_backoff = min(LOGIN_RETRY_MAX, self._login_backoff * 2)

    # ------------------------------------------------------------ 動いている印と知らせ
    def status(self) -> dict[str, Any]:
        e = self.entrance
        return {"at": self._clock(), "started_at": self.started_at, "pid": os.getpid(),
                "logged_in": self.login_state, "login_checked_at": self.login_checked_at, "login_at": self.login_at,
                "login_error": self.login_error, "login_retry_at": self.login_retry_at,
                "lives_at": e.lives_at, "lives": len(e.lives), "entered_live": len(e.entered),
                "this_hour": dict(e.counts), "last_hour": e.last_hour, "problems": sorted(self._problems),
                "skip": len(e.skip), "rooms_read_at": self.room_list.read_at, "rooms_error": self.room_list.error}

    def write_status(self) -> None:
        path = self.s.state_dir / STATUS_FILE
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(self.status(), ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            log.warning("動いている印を書けませんでした: %s", e)

    def problems(self) -> dict[str, str]:
        """今の困りごと。{種類: 知らせる文}。種類が同じなら、分の数などが変わっても同じ困りごととみなす。"""
        now, e, out = self._clock(), self.entrance, {}
        if self.login_state is False and self.login_error:
            out["ログイン"] = f"全ルームの入室: ログインが切れていて、ログインし直せません ({self.login_error})"
        since = e.lives_at if e.lives_at is not None else self.started_at
        if now - since >= LIVES_ALERT:
            out["配信中の一覧"] = f"全ルームの入室: 配信中の一覧を {int((now - since) // 60)} 分取れていません"
        rl = self.room_list
        if rl.configured and rl.error and now - (rl.read_at or self.started_at) >= LIVES_ALERT:
            out["行かないルームの一覧"] = f"全ルームの入室: 行かないルームの一覧を読めていません (前の一覧のまま。{rl.error})"
        last = e.last_hour or {}
        if last.get("failed") and not last.get("entered"):
            out["入室"] = f"全ルームの入室: 前の 1 時間、入室が 1 件もできませんでした (失敗 {last['failed']} 件)"
        return out

    async def alert_step(self) -> None:
        now, found = self._clock(), self.problems()
        send: list[str] = []
        for kind, text in found.items():
            last = self._problems.get(kind)
            if last is None or now - last >= ALERT_REPEAT:
                self._problems[kind] = now
                send.append(text)
        for kind in [k for k in self._problems if k not in found]:
            del self._problems[kind]
            send.append(f"全ルームの入室: 直りました ({kind})")
        for text in send:
            log.warning("%s", text)
            if self.s.alert_url:
                try:
                    await asyncio.to_thread(self._alert, self.s.alert_url, text)
                except Exception as e:  # noqa: BLE001 - 知らせが送れなくても入室は続ける
                    log.warning("知らせを送れませんでした: %s", e)

    # ------------------------------------------------------------ 動かす
    async def _keep(self) -> None:
        while True:
            for job in (self.login_step, self.alert_step):
                try:
                    await job()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 - 見張りの失敗で入室を止めない
                    log.warning("%s に失敗しました: %s", job.__name__, e)
            self.write_status()
            await asyncio.sleep(STATUS_EVERY / 2)

    def _watchdog(self, stop: threading.Event) -> None:
        while not stop.wait(30):
            idle = time.monotonic() - self.entrance.beat
            if idle > WATCHDOG_LIMIT:
                log.error("入室の処理が %.0f 分進んでいません。止まって起動し直します", idle / 60)
                logging.shutdown()
                os._exit(3)

    async def run(self) -> None:
        copied = seed(self.s, self.account)
        if copied:
            log.info("本体の記録を写しました: %s", "・".join(copied))
        if not self.account.load() and not self.s.can_login:
            log.warning("ログインの Cookie も ID・パスワードも無いので、ログインしないまま入室します (観客席には並びません)")
        if self.account.cookies() == [] and self.s.can_login:
            # 一度もログインしていなければ、最初に 1 回だけログインする (失敗しても入室の処理は始める)
            ok, why = await asyncio.to_thread(self.account.login, self.s.account_id, self.s.password)
            if ok:
                log.info("ログインしました")
                self.login_state, self.login_at = True, self._clock()
            else:
                log.error("ログインできませんでした: %s", why)
        log.info("全ルームの入室だけを動かします (入室しないルーム %d 件、ログインの確認 %.0f 分ごと)",
                 len(self.s.skip), self.s.login_check / 60)
        stop = threading.Event()
        threading.Thread(target=self._watchdog, args=(stop,), name="watchdog", daemon=True).start()
        keep = asyncio.create_task(self._keep(), name="keep")
        try:
            while True:
                self.refresh_skip()
                await self.entrance.step()
                await asyncio.sleep(self.s.interval)
        finally:
            stop.set()
            keep.cancel()
            self.write_status()
            self.account.save()


def check(state_dir: Path, now: float | None = None) -> tuple[bool, str]:
    """動いている印が STATUS_STALE 秒より新しいか。(動いているか, 説明)。"""
    try:
        data = json.loads((state_dir / STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "動いている印がありません"
    age = (time.time() if now is None else now) - float(data.get("at") or 0)
    if age > STATUS_STALE:
        return False, f"動いている印が {age / 60:.0f} 分前で止まっています"
    last = data.get("last_hour") or {}
    return True, (f"動いています (ログイン: {data.get('logged_in')}, 配信中 {data.get('lives')} 件, "
                  f"前の 1 時間の入室 {last.get('entered', '-')} 件・失敗 {last.get('failed', '-')} 件)")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    settings = Settings.from_env()
    if "--check" in argv:
        ok, text = check(settings.state_dir)
        print(text)
        return 0 if ok else 1
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    async def _main() -> None:
        task = asyncio.ensure_future(EntranceService(settings).run())
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, task.cancel)
            except (NotImplementedError, RuntimeError):
                pass
        try:
            await task
        except asyncio.CancelledError:
            log.info("止めました")

    asyncio.run(_main())
    return 0


if __name__ == "__main__":
    sys.exit(main())
