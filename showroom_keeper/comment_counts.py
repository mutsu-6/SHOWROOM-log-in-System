"""記録しているルームのコメントの「数」だけを、配信ごとに残す (コメントとギフトの釣り合いを見るため)。

リアルタイム通信のコメント (t=1) を数え、<state_dir>/comment_counts/<ルーム>.json に配信ごとの
コメント数・数字だけのコメント (カウント) の数・コメントした人数と、人ごとのコメントの数 (by_user。2026-10-19 から) を書く。
視聴の処理を止めないよう、書くのは .json だけにする。あとから裏で .json.xz にし、読む時は xz があればそれを読む。
コメントの本文はファイルに残さない。人ごとの数は、ギフターの「関わり方」(課金だけ型・声の土台型など) を見るため。
"""

from __future__ import annotations

import json
import lzma
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

FLUSH_EVERY = 60  # ファイルに書く間隔 (秒)
KEEP_DAYS = 180  # これより古い配信の数は消す
KEEP_LIVES = 300  # 1 ルームで残す配信の数
FORGET_AFTER = 6 * 3600  # これだけコメントが無い配信の、人数を数えるための ID を忘れる (秒)
NUMERIC = re.compile(r"^[0-9０-９]+$")
FILE_LOCK = threading.Lock()  # 書くのと、前の .json を xz にするのを同時にしない


def count_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "comment_counts"


def _path(state_dir: Path, room: str) -> Path:
    return count_dir(state_dir) / f"{room}.json"


def _xz_path(state_dir: Path, room: str) -> Path:
    return count_dir(state_dir) / f"{room}.json.xz"


def load(state_dir: Path, room: str) -> list[dict[str, Any]]:
    """ルームの配信ごとのコメントの数 (古い順)。xz があればそれを読み、無ければ前の .json を読む。"""
    try:
        packed = _xz_path(state_dir, room)
        if packed.exists():
            raw = lzma.decompress(packed.read_bytes())
        else:
            raw = _path(state_dir, room).read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, lzma.LZMAError):
        return []
    lives = data.get("lives") if isinstance(data, dict) else None
    return [x for x in lives or [] if isinstance(x, dict)]


class CommentCounter:
    def __init__(self, state_dir: Path, clock: Any = time.time):
        self.state_dir = Path(state_dir)
        self._clock = clock
        self._lock = threading.Lock()
        self._lives: dict[tuple[str, Any], dict[str, Any]] = {}
        self._users: dict[tuple[str, Any], set[Any]] = {}
        self._flushed: dict[str, float] = {}
        self._dirty: set[str] = set()
        self._saved: dict[str, list[dict[str, Any]]] = {}  # 一度読んだ数。毎回 xz をほどかない

    def start(self, room: str, live_id: Any) -> None:
        """配信につながった時に呼ぶ。同じ配信に 2 回目につながった (途中が切れていた) 時は「一部だけ」の印を付ける。"""
        if live_id is None:
            return
        with self._lock:
            if (room, live_id) in self._lives:
                self._lives[(room, live_id)]["partial"] = True
            else:
                self._open(room, live_id)

    def _open(self, room: str, live_id: Any) -> dict[str, Any]:
        saved = next((x for x in self._saved_lives(room) if x.get("live_id") == live_id), None)
        # 前に数えた続き (keeper を起動し直した時など): 人数は数え直せないので「一部だけ」にする
        live = dict(saved, partial=True) if saved else {
            "live_id": live_id, "first": None, "last": None, "comments": 0, "numeric": 0, "users": 0, "partial": False}
        self._lives[(room, live_id)] = live
        self._users[(room, live_id)] = set()
        return live

    def feed(self, room: str, live_id: Any, data: dict[str, Any]) -> None:
        """リアルタイム通信のコメント (t=1) を 1 件数える。"""
        if live_id is None or data.get("t") != 1:
            return
        now = self._clock()
        with self._lock:
            key = (room, live_id)
            live = self._lives.get(key) or self._open(room, live_id)
            live["comments"] += 1
            if NUMERIC.match(str(data.get("cm") or "").strip()):
                live["numeric"] += 1
            users = self._users.setdefault(key, set())
            if data.get("u") is not None:
                users.add(data.get("u"))
                by_user = live.setdefault("by_user", {})
                uid = str(data.get("u"))
                by_user[uid] = by_user.get(uid, 0) + 1
            live["users"] = max(live["users"], len(users))
            live["first"] = live["first"] or int(now)
            live["last"] = int(now)
            # 1 分ごとのコメントの数 (数だけ。誘い投げのあとにコメントが増えたかを見るため)
            minutes = live.setdefault("minutes", {})
            m = str(int(now // 60 * 60))
            minutes[m] = minutes.get(m, 0) + 1
            self._dirty.add(room)
        if now - self._flushed.get(room, 0) >= FLUSH_EVERY:
            self.flush(room)

    def _saved_lives(self, room: str) -> list[dict[str, Any]]:
        """このルームの、前に書いた数。同じ起動のあいだは、ファイルを読み直さない。"""
        if room not in self._saved:
            self._saved[room] = load(self.state_dir, room)
        return self._saved[room]

    def done(self, room: str) -> None:
        """配信の記録が終わった時に呼ぶ (flush のあと)。覚えていた前の数 (_saved) を手放す。

        前は一度読んだルームの数を起動中ずっと覚えていて、1 日に配信した数百ルーム分 (json で 100MB 超) が
        Python の中にたまり、夜にはメモリが 1GB を超えていた (2027-01-02 に memtrace と selfcheck で見た)。
        同じルームがまた配信したら、ファイルから読み直す (書いたばかりの .json なので速い)。
        """
        with self._lock:
            if room not in self._dirty:
                self._saved.pop(room, None)

    def flush_due(self, room: str) -> None:
        """まだ書いていない数があり、前に書いてから FLUSH_EVERY 秒たっていれば書く (配信の最後の 1 分も残すため)。"""
        if room in self._dirty and self._clock() - self._flushed.get(room, 0) >= FLUSH_EVERY:
            self.flush(room)

    def flush(self, room: str) -> None:
        """ルームの数をファイルに書く (配信の終わりにも呼ぶ)。"""
        now = self._clock()
        with self._lock:
            self._flushed[room] = now
            self._dirty.discard(room)
            current = {k[1]: dict(v) for k, v in self._lives.items() if k[0] == room}
            # ほかのルームの、終わって時間のたった配信も忘れる (そのルームがもう配信しないと、いつまでも残るため。2027-01-02)
            for k in [k for k, v in self._lives.items() if now - (v["last"] or now) > FORGET_AFTER]:
                self._lives.pop(k, None)
                self._users.pop(k, None)
            saved = {x.get("live_id"): x for x in self._saved_lives(room)}
            saved.update(current)
            lives = sorted((x for x in saved.values() if (x.get("last") or now) >= now - KEEP_DAYS * 86400),
                           key=lambda x: x.get("first") or 0)[-KEEP_LIVES:]
            self._saved[room] = lives
            raw = json.dumps({"lives": lives}, ensure_ascii=False).encode("utf-8")
            # 視聴の処理の中で xz にすると、大きいルームで数十秒止まる (2026-12-19)。書くのは速い .json だけにして、
            # xz にするのは裏の pack_saved に任せる。前の .xz は消す (残すと load が古い方を読む)
            path = _path(self.state_dir, room)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            with FILE_LOCK:
                tmp.write_bytes(raw)
                os.replace(tmp, path)
                _xz_path(self.state_dir, room).unlink(missing_ok=True)


PACK_RATE = 2e6  # pack_saved が 1 秒に読むバイト数の上限 (視聴と CPU を取り合わないように)
PACK_AFTER = 2 * 86400  # これより新しい .json は、視聴がまた書くので xz にしない (秒)


def pack_saved(state_dir: Path, holding: Any = None) -> int:
    """前の .json を xz にして、元の .json を消す。書いた数。視聴を先にする時は、そこでやめる。"""
    folder = count_dir(state_dir)
    if not folder.is_dir():
        return 0
    done = 0
    started, read = time.monotonic(), 0
    for path in sorted(folder.glob("*.json")):
        if holding and holding():
            break
        room = path.name[:-5]
        dest = _xz_path(state_dir, room)
        with FILE_LOCK:
            if not path.exists():
                continue
            if time.time() - path.stat().st_mtime < PACK_AFTER:
                continue  # 視聴が書いている途中のファイル
            if dest.exists():
                # 書く側は .json を書いたあと .xz を消す。両方ある時は .json の方が新しい
                dest.unlink(missing_ok=True)
            raw = path.read_bytes()
            stamp = path.stat().st_mtime_ns
        packed = lzma.compress(raw, format=lzma.FORMAT_XZ, preset=6)
        read += len(raw)
        wait = read / PACK_RATE - (time.monotonic() - started)
        if wait > 0:
            time.sleep(wait)
        if len(packed) >= len(raw):
            continue  # 小さいファイルは、xz の見出しの方が大きくなる
        with FILE_LOCK:
            if not path.exists() or path.stat().st_mtime_ns != stamp:
                continue  # しまっているあいだに、新しい数が書かれた
            tmp = dest.with_name(dest.name + ".tmp")
            tmp.write_bytes(packed)
            os.replace(tmp, dest)
            path.unlink(missing_ok=True)
            done += 1
    return done


_counters: dict[str, CommentCounter] = {}
_counters_lock = threading.Lock()


def counter(state_dir: Path) -> CommentCounter:
    """state_dir ごとに 1 つ (記録とウォッチャーで同じものを使う)。"""
    with _counters_lock:
        key = str(Path(state_dir))
        if key not in _counters:
            _counters[key] = CommentCounter(Path(state_dir))
        return _counters[key]
