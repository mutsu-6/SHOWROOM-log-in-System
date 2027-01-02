"""管理画面 (ブラウザで開く操作画面)。

`run` の実行中に標準ライブラリの HTTP サーバーを別スレッドで動かし、次をまとめて扱えるようにする。
- 配信状況・ログイン状態・視聴とギフト記録の様子 (ダッシュボード)
- コメントの投稿 (comment コマンドと同じ受け渡しを使い、投稿間隔の下限もそのまま効く)
- ギフト履歴・イベント集計の表示
- ルーム設定の変更 (保存すると keeper がブラウザとギフト記録をやり直して反映する)
- 最近のログ

既定では自分の PC (localhost) からだけ開ける。パスワードを設定した時だけ、他の端末からの接続を受け付ける。
"""

from __future__ import annotations

import base64
import gzip
import hmac
import json
import logging
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import memory, room_parts, selfcheck
from .config import SETTINGS_KEYS, fold_support, normalize_room_key, save_settings
from .status import LOGIN_KEY, fetch, read_live_stats

log = logging.getLogger("web")

PAGE = Path(__file__).with_name("admin.html")
_page_cache: dict[str, Any] = {"key": None, "raw": b"", "gz": b""}
_page_lock = threading.Lock()


def page_bytes() -> tuple[bytes, bytes]:
    """管理画面のファイルと、それを gzip で縮めたもの (487KB → 約 140KB。2026-12-17)。
    開くたびに縮めると CPU を使うので、ファイルが変わった時だけ縮め直す (ふだんは覚えておいたものを返すだけ)。"""
    st = PAGE.stat()
    key = (st.st_mtime_ns, st.st_size)
    with _page_lock:
        if _page_cache["key"] != key:
            raw = PAGE.read_bytes()
            _page_cache.update(key=key, raw=raw, gz=gzip.compress(raw, 6, mtime=0))
        return _page_cache["raw"], _page_cache["gz"]


def accepts_gzip(header: str | None) -> bool:
    """Accept-Encoding に gzip があり、q=0 で断っていないか。"""
    for part in (header or "").lower().split(","):
        name, _, params = part.strip().partition(";")
        if name.strip() in ("gzip", "*"):
            q = params.strip()
            return not (q.startswith("q=") and q[2:].strip() in ("0", "0.0", "0.00", "0.000"))
    return False
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
# 変えると視聴とギフト記録をやり直す設定 (応援ルーム・調べるルームは情報収集だけに使うので含めない)
WATCH_KEYS = ("rooms", "record_rooms", "events", "enter_rooms", "no_visit_rooms")
STATUS_TTL = 15  # 配信状況 (SHOWROOM への問い合わせ) を使い回す秒数
STORE_STATUS_TTL = 600  # 全ルームの収集の件数を使い回す秒数 (大きな表を数えるので、画面を開いているだけで何度も数えない)
_store_status: dict[str, Any] = {"at": 0.0, "data": None}
COMMENT_TIMEOUT = 80.0  # 投稿処理 (入力・送信・反映の確認) の上限に余裕を持たせる
CSRF_HEADER = "X-Showroom-Keeper"  # 変更を伴う要求に必須。他のサイトから送らせることはできない


class LogBuffer(logging.Handler):
    """最近のログを管理画面に出すために溜めておく。"""

    def __init__(self, size: int = 500):
        super().__init__(level=logging.INFO)
        self.records: deque[dict[str, Any]] = deque(maxlen=size)
        self.seq = 0
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            msg = str(record.msg)
        with self._lock:
            self.seq += 1
            self.records.append({"seq": self.seq, "at": record.created, "level": record.levelname,
                                 "name": record.name, "message": msg})

    def since(self, seq: int) -> list[dict[str, Any]]:
        with self._lock:
            return [r for r in self.records if r["seq"] > seq]


class StatusCache:
    """SHOWROOM の配信状況を短時間だけ使い回す (画面の自動更新で問い合わせが増えすぎないように)。

    SHOWROOM の返事は WAIT 秒までしか待たない。間に合わなかったルームは、前に取れた値 (無ければ「確かめています」) で返し、
    問い合わせは裏で続けて、次の読み直しで使う。前は 1 ルームに最大 3 回 (各 15 秒まで) の問い合わせを全部待ってから返していて、
    SHOWROOM が遅い・断っている時に、ホーム画面の読み込みが終わらなかった (2026-10-31)。
    失敗した時も ttl 秒は問い合わせ直さない (15 秒ごとの読み直しのたびに、遅い問い合わせを重ねないため)。
    """

    WAIT = 3.0

    def __init__(self, ttl: float = STATUS_TTL, fetcher: Any = fetch, wait: float | None = None):
        self.ttl = ttl
        self.wait = self.WAIT if wait is None else wait
        self._fetch = fetcher
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}  # 取れた値
        self._tried: dict[str, float] = {}  # 最後に問い合わせ始めた時刻 (失敗も含む)
        self._errors: dict[str, dict[str, Any]] = {}  # 最後の失敗 (取れた値が無い時に出す)
        self._running: dict[str, Future] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(8)

    def _one(self, key: str) -> None:
        try:
            value = self._fetch(key)
        except Exception as e:  # noqa: BLE001
            value = {"key": key, "error": str(e).splitlines()[0] if str(e) else type(e).__name__}
        with self._lock:
            if "error" in value:
                self._errors[key] = value
            else:
                self._cache[key] = (time.time(), value)
                self._errors.pop(key, None)
            self._running.pop(key, None)

    def get_many(self, keys: list[str]) -> dict[str, dict[str, Any]]:
        now = time.time()
        waiting = []
        with self._lock:
            for key in keys:
                at = self._cache.get(key, (0.0, None))[0]
                if key in self._running:
                    waiting.append(self._running[key])
                elif now - at >= self.ttl and now - self._tried.get(key, 0.0) >= self.ttl:
                    self._tried[key] = now
                    self._running[key] = fut = self._pool.submit(self._one, key)
                    waiting.append(fut)
        if waiting:
            wait_futures(waiting, timeout=self.wait)
        with self._lock:
            out = {}
            for key in keys:
                if key in self._cache:
                    out[key] = self._cache[key][1]
                elif key in self._errors:
                    out[key] = self._errors[key]
                else:
                    out[key] = {"key": key, "error": "SHOWROOM の配信状況を確かめています"}
            return out


def watcher_view(w: Any) -> dict[str, Any]:
    status = w.status
    alive = w._page_alive()
    if w.blocked:
        state = "blocked"
    elif status is None:
        state = "starting"
    elif status.is_live and alive:
        state = "watching"
    elif status.is_live and getattr(w, "waiting_memory", False):
        state = "memory"
    elif status.is_live:
        state = "opening"
    else:
        state = "waiting"
    return {
        "room": w.key, "name": status.room_name if status else w.key, "room_id": status.room_id if status else None,
        "is_live": bool(status and status.is_live), "page_open": alive, "state": state,
        "watched_minutes": round(w.watched_seconds / 60, 1), "reloads": w.reload_count,
        "stall": w.stall_count, "can_comment": w.can_comment,
    }


def build_overview(keeper: Any, cache: StatusCache) -> dict[str, Any]:
    cfg = keeper.cfg
    state_dir = Path(cfg.state_file).parent
    stats = read_live_stats(state_dir)
    watchers = {w.key: watcher_view(w) for w in list(keeper.watchers)}
    infos = cache.get_many(list(cfg.rooms))
    rooms = []
    for key in cfg.rooms:
        info = dict(infos.get(key) or {"key": key})
        info["live_stat"] = stats.get(key) or {}
        info["watcher"] = watchers.get(key)
        rooms.append(info)
    recorder = keeper.recorder
    return {
        "now": time.time(),
        "started_at": keeper.started_at,
        "browser": keeper.browser_state,
        "login": stats.get(LOGIN_KEY) or {},
        "rooms": rooms,
        "recording": recorder.active() if recorder is not None else [],
        "settings": {key: list(getattr(cfg, key)) for key in SETTINGS_KEYS},
        "password": bool(cfg.web_password),
        "research_pause": _pause_view(),
        "version": _version(),
        **build_alerts(state_dir, stats.get(LOGIN_KEY) or {}, time.time()),
        "health": selfcheck.summary(),
    }


DISK_WARN_DAYS = 180  # ディスクがこの日数のうちにいっぱいになりそうなら知らせる
BACKLOG_WARN_SHARE = 0.7  # 取り終わるまでに使う見込みが、収集を止めるまでの空きのこの割合を超えたら知らせる


def build_alerts(state_dir: Path, login: dict[str, Any], now: float) -> dict[str, list[str]]:
    """すぐ直す必要のあること (画面のいちばん上に出す)。ログイン切れ・ディスクの空き・バックアップの失敗・
    収集が止まった・SHOWROOM に問い合わせを何度も止められた (仕組みが変わったか、断られている)。

    戻り値: {"alerts": [...], "warnings": [...]}
    - alerts: 赤い帯で出すもの (すぐ直す必要がある)
    - warnings: 黄色の注意で出すもの (全部の写しは作れないが、小さな写しは作れている など)
    """
    import shutil

    from . import backup, research, sweep

    alerts: list[str] = []
    warnings: list[str] = []
    if login.get("logged_in") is False:
        alerts.append("SHOWROOM のログインが切れています。Mac で login し直して、ログイン状態をサーバーに送ってください")
    elif login.get("checked_at") and now - login["checked_at"] > 3 * float(login.get("check_interval") or 7200):
        alerts.append("ログインの確認が途絶えています (視聴プログラムが止まっているかもしれません)")
    try:
        free = shutil.disk_usage(state_dir).free
    except OSError:
        free = None
    if free is not None and free < sweep.DISK_MIN * 2:
        alerts.append(f"ディスクの空きが {free / 2**30:.1f}GB しかありません"
                   f" ({sweep.DISK_MIN / 2**30:.0f}GB を切ると全ルームの収集が止まります)")
    elif free is not None:
        days = backup.disk_days_left(state_dir, free, now)
        if days is not None and days < DISK_WARN_DAYS:
            top = backup.growth(state_dir, now)[:1]
            most = f"。いちばん増えているのは {top[0][0]} (1 日 約 {top[0][1] / 1e6:.0f}MB)" if top and top[0][1] > 0 else ""
            alerts.append(f"このままだと、ディスクがあと {days:.0f} 日ほどでいっぱいになります (空き {free / 2**30:.1f}GB{most})")
        left = backup.backlog(state_dir, now)
        if left and left["bytes"] > (free - sweep.DISK_MIN) * BACKLOG_WARN_SHARE:
            alerts.append(f"貢献ランキングを取り終わるまでに、ディスクをあと約 {left['bytes'] / 2**30:.1f}GB 使う見込みです"
                       f" (残り {left['pending']:,} 件・空き {free / 2**30:.1f}GB)。足りなくなりそうです")
    st = sweep.state()
    if st.get("enabled") and st.get("last_step_at") and not st.get("disk_low") and now - st["last_step_at"] > 3600:
        alerts.append(f"全ルームの収集が {(now - st['last_step_at']) / 3600:.0f} 時間進んでいません (「{st.get('doing') or ''}」で止まっています)")
    pauses = [p for p in research.THROTTLE.state()["pause_log"] if p["at"] > now - 86400]
    if len(pauses) >= 3:
        alerts.append(f"SHOWROOM への問い合わせが、24 時間に {len(pauses)} 回止められました。"
                   "SHOWROOM の仕組みが変わったか、問い合わせを断られているかもしれません")

    # 全部の写しと小さな写しの両方を確認
    last = backup.last_backup(state_dir)
    last_mini = backup.last_mini_backup(state_dir)
    full_ok = last and last.get("ok")
    full_recent = last and now - float(last.get("at") or 0) <= 2 * 86400
    mini_ok = last_mini and last_mini.get("ok")
    mini_recent = last_mini and now - float(last_mini.get("at") or 0) <= 2 * 86400

    if last and not full_ok:
        if mini_recent and mini_ok:
            warnings.append(f"research.db の全部の写しに失敗しました: {last.get('reason') or '理由不明'} (小さな写しは作れています)")
        else:
            alerts.append(f"research.db のバックアップに失敗しました: {last.get('reason') or '理由不明'}")
    elif last and not full_recent:
        if mini_recent and mini_ok:
            warnings.append("research.db の全部の写しが 2 日以上作られていません (小さな写しは作れています)")
        else:
            alerts.append("research.db のバックアップが 2 日以上作られていません")

    if last_mini and not mini_ok:
        alerts.append(f"小さな写しに失敗しました: {last_mini.get('reason') or '理由不明'}")
    elif last_mini and not mini_recent:
        alerts.append("小さな写しが 2 日以上作られていません")

    sent = backup.last_upload(state_dir)
    if sent and not sent.get("ok"):
        alerts.append(f"バックアップをサーバーの外 (gs://{sent.get('bucket')}) に送れませんでした: {sent.get('reason') or '理由不明'}")
    return {"alerts": alerts, "warnings": warnings}


def _version() -> dict[str, Any]:
    from . import version

    return version.info()


def _pause_view() -> dict[str, Any]:
    """SHOWROOM への問い合わせ (全ルームの収集など) を止めているか、24 時間以内に止めたか (ダッシュボードに知らせる)。"""
    from . import research

    st = research.THROTTLE.state()
    recent = [p for p in st["pause_log"] if p["at"] > time.time() - 86400]
    return {"paused": st["paused"], "pauses": st["pauses"], "recent": len(recent), "last": recent[0] if recent else None}


def live_rooms(keeper: Any) -> dict[str, str]:
    """配信中と分かっているルーム {room_url_key: 名前} (視聴中・ギフト記録中のもの)。"""
    live = {w.key: w.status.room_name for w in list(keeper.watchers) if w.status and w.status.is_live}
    if keeper.recorder is not None:
        live.update({r["room"]: r["name"] for r in keeper.recorder.active()})
    return live


def _days(value: str | None) -> float | None:
    """一覧の期間 (日数)。空・0 は期間で絞り込まない。"""
    if not value:
        return None
    days = float(value)
    return days if days > 0 else None


def post_comment(keeper: Any, text: str, room: str | None, timeout: float = COMMENT_TIMEOUT) -> dict[str, Any]:
    """comment コマンドと同じキューに依頼を置き、keeper の投稿結果を待つ。"""
    from .comments import enqueue, queue_dir, validate

    try:
        text = validate(text)
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    qdir = queue_dir(keeper.cfg)
    req_id = enqueue(qdir, text, normalize_room_key(room) if room else None)
    result = qdir / f"{req_id}.result.json"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result.exists():
            try:
                data = json.loads(result.read_text(encoding="utf-8"))
            except ValueError:  # 書き込み途中
                time.sleep(0.2)
                continue
            result.unlink(missing_ok=True)
            return {"ok": bool(data.get("ok")), "message": data.get("message", "")}
        time.sleep(0.3)
    (qdir / f"{req_id}.req.json").unlink(missing_ok=True)
    return {"ok": False, "message": "応答がありません。視聴 (ブラウザ) が動いているか確認してください"}


def host_is_loopback(host_header: str | None) -> bool:
    if not host_header:
        return False
    host = host_header.strip()
    if host.startswith("["):  # [::1]:8080
        host = host[1:].split("]", 1)[0]
    elif host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host.lower() in LOOPBACK_HOSTS


# 管理画面を開いたままにすると、決まった間隔で読み直す要求 (15 秒・3 秒・60 秒ごと)。人が使っている印 (room_parts.seen) には数えない。
# 前は数えていたので、誰かが画面を開いている間は、ルームの部品や地力を裏でいつまでも作れなかった (2026-10-21 に Cursor が見つけた)
POLLED = {"/api/overview", "/api/logs", "/api/feed", "/api/research/status", "/api/research/collect", "/api/gift_plan",
          "/api/timeline/room", "/api/timeline/history"}  # タイムラインの配信待ち・つなぎ直し


class AdminHandler(BaseHTTPRequestHandler):
    server_version = "showroom-keeper"
    keeper: Any = None
    cache: StatusCache
    logs: LogBuffer

    # ------------------------------------------------------------ 共通
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 標準の名前
        log.debug("%s %s", self.address_string(), format % args)

    def _send(self, code: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data: Any, code: int = 200) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, code: int, message: str) -> None:
        self._json({"ok": False, "message": message}, code)

    def _allowed(self) -> bool:
        password = self.keeper.cfg.web_password
        if password:
            auth = self.headers.get("Authorization", "")
            ok = False
            if auth.startswith("Basic "):
                try:
                    _, _, given = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
                    ok = hmac.compare_digest(given.encode("utf-8"), password.encode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    ok = False
            if not ok:
                self._send(401, "パスワードが必要です".encode("utf-8"), "text/plain; charset=utf-8",
                           {"WWW-Authenticate": 'Basic realm="showroom-keeper", charset="UTF-8"'})
            return ok
        # パスワードが無い時は localhost 宛ての接続だけ受け付ける (DNS リバインディング対策を兼ねる)
        if not host_is_loopback(self.headers.get("Host")):
            self._error(403, "この管理画面は localhost からだけ開けます (他の端末から使うにはパスワードを設定してください)")
            return False
        return True

    def _state_dir(self) -> Path:
        return Path(self.keeper.cfg.state_file).parent

    def _settings(self) -> dict[str, list[str]]:
        cfg = self.keeper.cfg
        return {key: list(getattr(cfg, key, []) or [])
                for key in SETTINGS_KEYS}

    def _body(self) -> dict[str, Any] | None:
        if self.headers.get(CSRF_HEADER) != "1" or "application/json" not in (self.headers.get("Content-Type") or ""):
            self._error(403, "不正な要求です")
            return None
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(min(length, 65536)) or b"{}")
        except (ValueError, OSError):
            self._error(400, "要求の形式が不正です")
            return None
        if not isinstance(data, dict):
            self._error(400, "要求の形式が不正です")
            return None
        return data

    # ------------------------------------------------------------ GET
    def do_GET(self) -> None:  # noqa: N802 - 標準の名前
        started = time.monotonic()
        before = memory.py_mb()
        try:
            self._get()
        finally:
            selfcheck.note_page(urlparse(self.path).path, time.monotonic() - started)  # 開くのが遅い画面を、自己点検で見つける
            memory.note_grow(f"画面 {urlparse(self.path).path}", before, memory.py_mb())  # Python を大きくした画面を、自己点検で見つける
            if urlparse(self.path).path not in POLLED:
                room_parts.seen()  # 管理画面が使われている間は、ルームの部品を裏で作らない (開いたままの画面の読み直しは数えない)

    def _get(self) -> None:
        if not self._allowed():
            return
        url = urlparse(self.path)
        q = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            if url.path in ("/", "/index.html"):
                raw, gz = page_bytes()
                headers = {"Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                           "script-src 'self' 'unsafe-inline'; img-src 'self' data: https://static.showroom-live.com; connect-src 'self'",
                           "Vary": "Accept-Encoding"}
                if accepts_gzip(self.headers.get("Accept-Encoding")):  # スマホで外から開く時に、送る量を約 3.5 分の 1 にする
                    self._send(200, gz, "text/html; charset=utf-8", {**headers, "Content-Encoding": "gzip"})
                else:
                    self._send(200, raw, "text/html; charset=utf-8", headers)
            elif url.path == "/api/overview":
                self._json(build_overview(self.keeper, self.cache))
            elif url.path == "/api/health":
                self._json(selfcheck.view() or {"at": None})
            elif url.path == "/api/logs":
                self._json({"logs": self.logs.since(int(q.get("after") or 0))})
            elif url.path == "/api/gifts/room":
                from .gifts import room_report

                state_dir = Path(self.keeper.cfg.state_file).parent
                hours = float(q["hours"]) if q.get("hours") else None
                self._json(room_report(state_dir, normalize_room_key(q.get("room", "")), hours, q.get("user") or None))
            elif url.path == "/api/gifts/event":
                from .config import normalize_event_key
                from .gifts import event_report

                state_dir = Path(self.keeper.cfg.state_file).parent
                self._json(event_report(state_dir, normalize_event_key(q.get("event", "")), q.get("user") or None,
                                        official=q.get("official", "1") != "0"))
            elif url.path == "/api/lists/rooms":
                from .listing import list_rooms

                self._json({"rooms": list_rooms(self._state_dir(), self._settings(), live_rooms(self.keeper), lookup=True,
                                                q=q.get("q", "")[:100], showroom=q.get("showroom") == "1")})
            elif url.path == "/api/lists/events":
                from .listing import list_events

                self._json({"events": list_events(self._state_dir(), list(self.keeper.cfg.events))})
            elif url.path == "/api/listeners":
                from .listing import listeners_json

                room = normalize_room_key(q["room"]) if q.get("room") else None
                self._send(200, listeners_json(self._state_dir(), _days(q.get("days")), room), "application/json; charset=utf-8")
            elif url.path == "/api/research":
                from . import research

                cfg = self.keeper.cfg
                max_age = 0 if q.get("refresh") == "1" else research.ANALYSIS_TTL
                self._json({**research.analyze(self._state_dir(), self._support(q), max_age=max_age),
                            **self._research_progress(),
                            "support_rooms": list(cfg.support_rooms), "research_rooms": list(cfg.research_rooms)})
            elif url.path == "/api/research/status":
                from . import research

                out = self._research_progress()
                if q.get("coverage") == "1":  # 月ごとの集まり具合 (数えるのに数秒かかるので、10 分使い回す)
                    out["coverage"] = research.coverage(self._state_dir())
                self._json(out)
            elif url.path == "/api/research/watch":
                from . import research

                self._json({"watch": research.watch_list(self._state_dir(), self._support(q))})
            elif url.path == "/api/research/weekly":  # 週の数字 (毎週の報告の前提。読むだけ)
                from . import research

                self._json(research.weekly_numbers(self._state_dir()))
            elif url.path == "/api/research/period":  # ギフターの順位を、年または月で出す
                from . import research

                self._json(research.period_ranking(self._state_dir(), q.get("year") or None, q.get("month") or None,
                                                   min(500, int(q.get("limit") or research.PERIOD_LIMIT))))
            elif url.path == "/api/research/room_period":  # ルームの順位を、年または月で出す
                from . import research

                self._json(research.room_period_ranking(self._state_dir(), q.get("year") or None, q.get("month") or None,
                                                        min(500, int(q.get("limit") or research.PERIOD_LIMIT))))
            elif url.path == "/api/research/power":
                from . import gifter_status
                from .research_store import Store

                with Store(self._state_dir()) as s:
                    if q.get("users"):  # 一覧に出す人の総合力・ランク (作ってある人だけ)
                        ids = [int(x) for x in q["users"].split(",")[:2000] if x.strip().isdigit()]
                        self._json({"users": {str(k): v for k, v in gifter_status.lookup(s, ids).items()}})
                    else:  # SHOWROOM 全体の戦力ランキング
                        g = q.get("grade") if q.get("grade") in ("S", "A", "B", "C", "D") else None
                        self._json(gifter_status.ranking(s, min(2000, int(q.get("limit") or 500)), g))
            elif url.path == "/api/backtest":  # 予測の当たり方 (サーバーの外で数えて置いたファイルを読むだけ)
                from . import backtest

                self._json(backtest.read(self._state_dir()))
            elif url.path == "/api/research/gifter":
                from . import research

                self._json(research.gifter_detail(self._state_dir(), q.get("user"), self._support(q),
                                                  "more" if q.get("part") == "more" else "main"))
            elif url.path in ("/api/search", "/api/room", "/api/events", "/api/event", "/api/room_profiles", "/api/room_metrics",
                              "/api/series"):
                from . import explore

                state_dir = self._state_dir()
                if url.path == "/api/search" and q.get("part") == "showroom":
                    self._json(explore.search_showroom(state_dir, q.get("q", ""), [k for k in q.get("known", "").split(",") if k]))
                elif url.path == "/api/search":
                    self._json(explore.search(state_dir, q.get("q", ""), showroom=q.get("showroom", "1") != "0"))
                elif url.path == "/api/room_profiles":
                    self._json(explore.room_profiles(state_dir, q.get("type"), q.get("style"), q.get("order", "momentum"),
                                                    q.get("depth")))
                elif url.path == "/api/room_metrics":
                    self._json(explore.room_daily_metrics(state_dir, normalize_room_key(q.get("room", "")) or q.get("room", "")))
                elif url.path == "/api/room":
                    self._json(explore.room_detail(state_dir, normalize_room_key(q.get("room", "")) or q.get("room", "")))
                elif url.path == "/api/series" and q.get("id"):
                    self._json(explore.series_detail(state_dir, q.get("id")))
                elif url.path == "/api/series":
                    self._json(explore.series_list(state_dir))
                elif url.path == "/api/events" and q.get("state") == "forecast":
                    self._json(explore.event_forecast(state_dir, q.get("event")))
                elif url.path == "/api/events" and q.get("state") == "choice":
                    self._json(explore.event_choice(state_dir, self._support(q)))
                elif url.path == "/api/events":
                    self._json(explore.event_list(state_dir, q.get("state", "ongoing")))
                else:
                    self._json(explore.event_detail(state_dir, q.get("event", ""), self._support(q)))
            elif url.path == "/api/event_chart":  # イベントのページのチャート (ルームを選んだ時だけ読む)
                from . import event_chart

                self._json(event_chart.event_chart(self._state_dir(), q.get("event", ""), q.get("room") or None,
                                                   [x for x in q.get("compare", "").split(",") if x], self._support(q)))
            elif url.path == "/api/event_live":
                from . import live_contrib

                self._json(live_contrib.event_live(self._state_dir(), q.get("event", "")))
            elif url.path == "/timeline" or url.path.startswith("/api/timeline/"):  # 配信中のコメントとギフト (受け取るのはブラウザ)
                from . import timeline

                gz_ok = accepts_gzip(self.headers.get("Accept-Encoding"))
                if url.path == "/timeline":
                    raw, gz = timeline.page_bytes()
                    ctype, headers = "text/html; charset=utf-8", {"Content-Security-Policy": timeline.CSP, "Vary": "Accept-Encoding"}
                else:
                    raw = json.dumps(timeline.handle(url.path, q, self._settings(), self._state_dir()),
                                     ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    gz_ok = gz_ok and len(raw) > 4096
                    gz = gzip.compress(raw, 5, mtime=0) if gz_ok else b""
                    ctype, headers = "application/json; charset=utf-8", {"Vary": "Accept-Encoding"}
                if gz_ok:
                    self._send(200, gz, ctype, {**headers, "Content-Encoding": "gzip"})
                else:
                    self._send(200, raw, ctype, headers)
            elif url.path == "/api/feed":
                from . import feed

                self._json(feed.build(self._state_dir(), self._support(q),
                                      float(q.get("hours") or 24), int(q.get("min_point") or feed.DEFAULT_MIN_POINT)))
            elif url.path == "/api/heat":
                from . import heat

                if q.get("kind") == "gifters":
                    self._json(heat.gifters(self._state_dir(), q.get("month") or None))
                elif q.get("kind") == "room_power":
                    self._json(heat.room_power(self._state_dir(), q.get("room", "")))
                else:
                    slot = q.get("slot")
                    self._json(heat.rooms(self._state_dir(), int(slot) if slot and slot.lstrip("-").isdigit() else None,
                                          q.get("span", "12h"), q.get("compare", "week"), q.get("group", "genre"),
                                          q.get("size", "point")))
            elif url.path == "/api/news":
                from . import news

                self._json(news.build(self._state_dir(), float(q.get("days") or 7)))
            elif url.path == "/api/looks":  # 画面に出ているギフターの見た目 (アバターの番号・Class)。記録したギフトから分かった人だけ
                from .research_store import Store

                ids = [int(x) for x in str(q.get("users") or "").split(",")[:2000] if x.strip().isdigit()]
                with Store(self._state_dir()) as s:
                    self._json({"users": {str(k): v for k, v in s.looks(ids).items()}})
            elif url.path == "/api/lookup/user":
                from .listing import lookup_user

                if not str(q.get("id", "")).strip().isdigit():
                    raise ValueError("ユーザー ID は数字で指定してください")
                self._json({"user": lookup_user(q["id"])})
            elif url.path == "/api/gift_plan":
                from . import gift_plan

                self._json(gift_plan.overview(self._state_dir(), self.keeper.cfg))
            elif url.path == "/api/gift_plan/gifts":
                from . import gift_plan

                room = gift_plan.room_info(normalize_room_key(q.get("room", "")))
                self._json({**room, "gifts": gift_plan.gift_catalog(room["room_id"])})
            elif url.path == "/api/listener":
                from .listing import listener_detail

                self._json(listener_detail(self._state_dir(), q.get("user"), _days(q.get("days"))))
            else:
                self._error(404, "見つかりません")
        except (ValueError, LookupError) as e:
            self._error(400, str(e))
        except (BrokenPipeError, ConnectionResetError):
            return  # 画面を閉じるなどで、返事を送る前に接続が切れた
        except Exception as e:  # noqa: BLE001
            log.warning("管理画面の処理に失敗: %s %s", url.path, e)
            self._error(502, f"取得できませんでした ({str(e).splitlines()[0] if str(e) else type(e).__name__})")

    do_HEAD = do_GET

    def _research_progress(self) -> dict[str, Any]:
        """情報収集の進み具合 (分析は数え直さないので軽い。集めている間の画面の更新に使う)。"""
        from . import archive, backup, research, sweep

        cfg = self.keeper.cfg
        out = {"job": research.JOB.state(), "status": research.status(self._state_dir(), research.research_keys(cfg)),
               "throttle": research.THROTTLE.state(), "sweep": sweep.state(), "backup": backup.last_backup(self._state_dir()),
               "upload": backup.last_upload(self._state_dir()),
               "archive": archive.state(), "health": selfcheck.view()}
        if cfg.research_all:
            now = time.time()
            if now - _store_status["at"] > STORE_STATUS_TTL:  # 全体の件数は数えるのに時間がかかるので使い回す
                data = research.store_status(self._state_dir())
                with research.Store(self._state_dir()) as s:
                    data["archive"] = archive.status(s)
                _store_status.update(at=now, data=data)
            out["store"] = _store_status["data"]
        return out

    # ------------------------------------------------------------ POST
    def _start_research(self, only_new: bool, force: bool = False) -> bool:
        """応援ルーム・調べるルームの情報を集め始める。only_new ならまだ集めていないルームだけ。"""
        from . import research

        keys = research.research_keys(self.keeper.cfg)
        if only_new:
            keys = [r["key"] for r in research.status(self._state_dir(), keys) if not r["at"]]
        return bool(keys) and research.JOB.start(self._state_dir(), keys, "管理画面から", force=force)

    def _support(self, q: dict[str, str]) -> list[str]:
        """分析で見るルーム。画面で選んだもの (support=、空なら選ばない) を使う。
        指定が無い時 (お知らせなど) は、調べるルーム (前の応援しているルームも入っている)。"""
        if "support" in parse_qs(urlparse(self.path).query, keep_blank_values=True):
            return [normalize_room_key(k) for k in q.get("support", "").split(",") if k.strip()]
        return list(self.keeper.cfg.research_rooms)

    def do_POST(self) -> None:  # noqa: N802 - 標準の名前
        if not self._allowed():
            return
        data = self._body()
        if data is None:
            return
        path = urlparse(self.path).path
        try:
            if path == "/api/comment":
                self._json(post_comment(self.keeper, str(data.get("text", "")), data.get("room") or None))
            elif path == "/api/settings":
                cfg = self.keeper.cfg
                before = {k: list(getattr(cfg, k, []) or []) for k in WATCH_KEYS}
                values = save_settings(cfg, data)
                log.info("管理画面からルーム設定が変更されました")
                # 応援ルーム・調べるルームは視聴に関係しないので、すぐ反映して新しいルームを集め始める
                cfg.support_rooms, cfg.research_rooms = values["support_rooms"], values["research_rooms"]
                fold_support(cfg)
                if any(values.get(k, before[k]) != before[k] for k in WATCH_KEYS):
                    self.keeper.request_reload()
                self._start_research(only_new=True)
                self._json({"ok": True, "settings": values})
            elif path == "/api/research/watch":
                from . import research

                research.set_watch(self._state_dir(), data.get("user_id"), bool(data.get("watched", True)), data.get("memo"))
                self._json({"ok": True})
            elif path == "/api/series/link":
                from . import explore

                if not data.get("detach") and not str(data.get("to_event_id") or "").strip():
                    raise ValueError("つなぐ先のイベント番号を指定してください")
                self._json({"ok": True, **explore.series_link(self._state_dir(), data.get("event_id"),
                                                              None if data.get("detach") else data.get("to_event_id"))})
            elif path == "/api/gift_plan":
                from . import gift_plan

                self._json({"ok": True, "plan": gift_plan.create(self._state_dir(), self.keeper.cfg, data)})
            elif path == "/api/gift_plan/cancel":
                from . import gift_plan

                self._json({"ok": True, "plan": gift_plan.cancel(self._state_dir(), str(data.get("id") or ""))})
            elif path == "/api/research/collect":
                started = self._start_research(only_new=False, force=bool(data.get("force")))
                self._json({"ok": True, "started": started})
            else:
                self._error(404, "見つかりません")
        except ValueError as e:
            self._error(400, str(e))
        except (BrokenPipeError, ConnectionResetError):
            return  # 画面を閉じるなどで、返事を送る前に接続が切れた
        except Exception as e:  # noqa: BLE001
            log.warning("管理画面の処理に失敗: %s %s", path, e)
            self._error(500, "処理できませんでした")


class AdminServer:
    def __init__(self, httpd: ThreadingHTTPServer, thread: threading.Thread, logs: LogBuffer):
        self.httpd, self.thread, self.logs = httpd, thread, logs

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    def shutdown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        logging.getLogger().removeHandler(self.logs)


def start_admin(keeper: Any, cache: StatusCache | None = None) -> AdminServer | None:
    """管理画面を別スレッドで起動する。ポートが使えなければ警告だけ出して視聴は続ける。"""
    cfg = keeper.cfg
    logs = LogBuffer()
    logging.getLogger().addHandler(logs)
    handler = type("Handler", (AdminHandler,), {"keeper": keeper, "cache": cache or StatusCache(), "logs": logs})
    try:
        httpd = ThreadingHTTPServer((cfg.web_host, cfg.web_port), handler)
    except OSError as e:
        logging.getLogger().removeHandler(logs)
        log.warning("管理画面を起動できませんでした (%s:%s): %s", cfg.web_host, cfg.web_port, e)
        return None
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, name="admin", daemon=True)
    thread.start()
    server = AdminServer(httpd, thread, logs)
    shown = "localhost" if cfg.web_host in ("127.0.0.1", "0.0.0.0", "::", "") else cfg.web_host
    log.info("管理画面: http://%s:%d/", shown, server.port)
    if cfg.web_host not in ("127.0.0.1", "localhost", "::1") and not cfg.web_password:
        log.warning("管理画面のパスワードが未設定のため、localhost 宛て以外の接続は拒否します (SHOWROOM_WEB_PASSWORD で設定)")
    return server
