"""research.db (集めた情報) のバックアップ。

全ルームの収集は全部そろうまで約 2 か月かかるので、壊れたり消えたりした時に集め直さずに済むよう、
毎日 1 回、state_dir/backup/ に写しを作る。書き込み中のファイルをそのままコピーすると壊れた写しになることが
あるため (research.db は WAL を使う)、SQLite の VACUUM INTO で写す。

sqlite3.Connection.backup は、写している途中にほかの接続が書き込むと最初から写し直すので、収集が 1 秒ごとに
書き込んでいると、DB が大きいほどいつまでも終わらない。VACUUM INTO は、始めた時の中身を 1 回読むだけで写せて、
そのあいだも収集の書き込みは止めない。

写しは gzip で縮めて (research-YYYYMMDD-HHMM.db.gz、半分ほどになる) 1 つだけ残す。古い日に戻す時は、
Google Cloud が毎日作るディスクの写し (14 日分) を使う。新しい写しができてから前の写しを消す。
前の写しを残したままでは空きが足りず、前の写しを消せば足りる日は、前の写しを先に消してから作る
(前の写しが場所を取って、11/2 から 4 日続けて作れなかった。古い日はディスクの写しで戻せる。2026-11-06)。
それでも足りない日は作らず、作れなかったことを管理画面に出す。
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import shutil
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from .research_store import db_path
from .status import JST

log = logging.getLogger("backup")

BACKUP_DIR = "backup"
KEEP = 1  # 残す写しの数 (古いものから消す。古い日は Google Cloud のディスクの写しで戻す)
MIN_FREE = 2 << 30  # 写しを作っている間も残しておくディスクの空き (全ルームの収集が止まる空き sweep.DISK_MIN と同じ 2GB)
COMPRESS_LEVEL = 1  # gzip の強さ。サーバーで 300MB が 55 秒で 146MB。6 にしても 133MB で、時間は 2 倍以上
COMPRESS_RATIO = 0.6  # 縮めた写しの大きさの見込み (元の何倍か。空きを確かめる時に、少し多めに見る)
COMPRESS_CHUNK = 16 << 20  # 縮める時に 1 回に読む大きさ (メモリ 2GB でも小さく)
LAST_FILE = "last.json"
GCS_CHUNK = 16 << 20  # サーバーの外 (Google Cloud Storage) に送る時の 1 回の大きさ (256KB の倍数。メモリ 2GB でも小さく)
GCS_FILE = "gcs.json"
TOKEN_URL = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
MINI_LAST_FILE = "last_mini.json"
MINI_KEEP = 7  # 小さな写しを残す数 (7 日分)

# 取り直せない表 (SHOWROOM から取り直せない・後から作れない)
MINI_TABLES = (
    "event_progress",   # 開催中の 1 時間ごとの推移
    "event_final",      # 終わる直前の細かい推移
    "room_lives",       # 配信の記録
    "room_daily",       # 配信の日ごとのまとめ
    "forecast_log",     # 勝敗予想の材料
    "user_looks",       # ギフターの見た目 (アバター・Class)
    "cumulative_history",  # 累計ランキングの月ごとの値
    "active_fans",      # 活発なファンの記録
    "meta",             # 各種の設定と状態
)
MINI_BATCH = 50000  # 大きな表を写す時に、1 回に写す行数 (視聴を先にするため)
MINI_SLEEP = 0.1  # 1 回ごとに待つ秒数 (視聴の処理を先にする)


def backup_dir(state_dir: Path) -> Path:
    return Path(state_dir) / BACKUP_DIR


def _db_size(path: Path) -> int:
    return sum(p.stat().st_size for p in (path, path.with_name(path.name + "-wal")) if p.exists())


def last_backup(state_dir: Path) -> dict[str, Any] | None:
    """前回のバックアップの結果 (管理画面用)。"""
    try:
        return json.loads((backup_dir(state_dir) / LAST_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save_last(state_dir: Path, result: dict[str, Any]) -> None:
    folder = backup_dir(state_dir)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{LAST_FILE}.tmp"
    tmp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, folder / LAST_FILE)


def copies(state_dir: Path) -> list[Path]:
    """残っている写し (新しい順)。縮めた写し (.db.gz) と、縮める前の版で作った写し (.db) の両方。"""
    folder = backup_dir(state_dir)
    return sorted([*folder.glob("research-*.db"), *folder.glob("research-*.db.gz")], key=lambda p: p.name, reverse=True)


_FALLOC_PUNCH = 0x01 | 0x02  # FALLOC_FL_KEEP_SIZE | FALLOC_FL_PUNCH_HOLE (Linux)


def _punch(fd: int, offset: int, length: int) -> bool:
    """ファイルの offset から length バイトのディスクを返す (中身は 0 に見える。Linux の ext4 など)。できなければ False。"""
    if not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        libc.fallocate.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_long, ctypes.c_long]
        return libc.fallocate(fd, _FALLOC_PUNCH, offset, length) == 0
    except (OSError, AttributeError):
        return False


def _compress(src: Path, dest: Path) -> None:
    """src を gzip で縮めて dest に書く (少しずつ読むので、メモリは COMPRESS_CHUNK ほど)。
    縮め終えた所から src のディスクを返していくので、一時的に要る空きは src の大きさほどで済む (できる所では)。"""
    with src.open("r+b") as f, dest.open("wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=COMPRESS_LEVEL, mtime=0) as out:
        done, punch = 0, True
        while True:
            chunk = f.read(COMPRESS_CHUNK)
            if not chunk:
                break
            if shutil.disk_usage(dest.parent).free < MIN_FREE // 2:  # 見込みより空きが減った時に、収集の書き込みを止めない
                raise OSError("ディスクの空きが少なくなったので、写しを縮めるのをやめました")
            out.write(chunk)
            if punch:
                out.flush()
                raw.flush()
                os.fsync(raw.fileno())  # 縮めた分がディスクに書けてから、元の分を返す
                punch = _punch(f.fileno(), done, len(chunk))
            done += len(chunk)


def _need(size: int) -> float:
    """写しを作るのに要る空きの見込み (縮める前の一時の写し + 縮めた写し + 残しておく空き)。
    VACUUM INTO の写しは、すき間を詰めるので元より小さい (2026-11-02 の写しは 5.65GB → 5.0GB)。"""
    packed = 0.0 if sys.platform.startswith("linux") else COMPRESS_RATIO  # 返していける所では、縮めた写しは返した所に入る
    return size * (1.0 + packed) + MIN_FREE


def backup_research_db(state_dir: Path, keep: int = KEEP, now: float | None = None) -> dict[str, Any] | None:
    """research.db の縮めた写しを作る。research.db が無ければ None。戻り値は {ok, at, file, mb, raw_mb, seconds, reason}。"""
    state_dir = Path(state_dir)
    src = db_path(state_dir)
    if not src.exists():
        return None
    now = time.time() if now is None else now
    folder = backup_dir(state_dir)
    folder.mkdir(parents=True, exist_ok=True)
    size = _db_size(src)
    need = _need(size)
    # 前の写しは、ふだんは新しい写しができてから消す (作る前に消すと、作れなかった日に写しが 0 になる)。
    # 空きが足りず、前の写しを消せば足りる時だけ、先に消す (古い日は Google Cloud のディスクの写しで戻せる)。
    free = shutil.disk_usage(folder).free
    dropped = []
    if free < need:
        kept = copies(state_dir)
        held = sum(p.stat().st_size for p in kept)
        if not kept or free + held < need:
            note = "前の写しは残しています" if kept else "前の写しはありません"
            result = {"ok": False, "at": now, "kept": len(kept),
                      "reason": f"作れなかった。ディスクの空きが足りません (空き {free / 1e9:.1f}GB、写しに約 {need / 1e9:.1f}GB 要る)。{note}"}
            log.warning("research.db のバックアップをやめました: %s", result["reason"])
            _save_last(state_dir, result)
            return result
        for old in kept:
            old.unlink(missing_ok=True)
            dropped.append(old.name)
        log.warning("空きが足りないので、前の写し (%s、%.1fGB) を先に消してから作ります", ", ".join(dropped), held / 1e9)

    name = datetime.fromtimestamp(now, JST).strftime("research-%Y%m%d-%H%M.db.gz")  # 日本時間
    tmp = folder / f"{name[:-3]}.tmp"
    packed = folder / f"{name}.tmp"
    started = time.time()
    try:
        tmp.unlink(missing_ok=True)  # VACUUM INTO は、同じ名前のファイルがあると失敗する
        source = sqlite3.connect(str(src), timeout=60)
        try:
            source.execute("VACUUM INTO ?", (str(tmp),))
        finally:
            source.close()
        dest = sqlite3.connect(str(tmp))
        try:
            check = dest.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            dest.close()
        if check != "ok":
            raise sqlite3.DatabaseError(f"写しの確認で問題が見つかりました ({check})")
        tables = table_sizes(tmp)
        raw = tmp.stat().st_size
        _compress(tmp, packed)
        os.replace(packed, folder / name)
    except Exception as e:  # noqa: BLE001 - 失敗しても収集は続ける。前の写しは消していない
        packed.unlink(missing_ok=True)
        reason = str(e).splitlines()[0] if str(e) else type(e).__name__
        kept = copies(state_dir)
        if kept:
            reason = f"{reason}。前の写しは残しています"
        elif dropped:
            reason = f"{reason}。空きが足りず前の写しを先に消したので、写しはありません (Google Cloud のディスクの写しで戻せます)"
        result = {"ok": False, "at": now, "kept": len(kept), "reason": reason}
        log.warning("research.db のバックアップに失敗しました: %s", result["reason"])
        _save_last(state_dir, result)
        return result
    finally:
        tmp.unlink(missing_ok=True)

    # 古い写しを消す (新しい方から keep 個を残す)
    left = copies(state_dir)
    for old in left[max(keep, 1):]:
        old.unlink(missing_ok=True)
    mb = round((folder / name).stat().st_size / 1e6, 1)
    result = {"ok": True, "at": now, "file": name, "mb": mb, "raw_mb": round(raw / 1e6, 1), "seconds": round(time.time() - started, 1),
              "copies": min(len(left), max(keep, 1)), "tables": tables}
    if dropped:
        result["dropped_first"] = dropped
    log.info("research.db のバックアップを作りました: %s (%.1f MB、縮める前 %.1f MB、%.0f 秒)", name, mb, result["raw_mb"], result["seconds"])
    _save_last(state_dir, result)
    return result


def last_upload(state_dir: Path) -> dict[str, Any] | None:
    """前回サーバーの外 (Google Cloud Storage) に送った結果 (管理画面用)。"""
    try:
        return json.loads((backup_dir(state_dir) / GCS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _token(cache: dict[str, Any]) -> str:
    """VM のサービスアカウントのトークン (期限の 5 分前に取り直す)。"""
    if cache.get("token") and time.time() < cache.get("until", 0):
        return cache["token"]
    req = urllib.request.Request(TOKEN_URL, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.load(resp)
    cache.update(token=data["access_token"], until=time.time() + float(data.get("expires_in", 300)) - 300)
    return cache["token"]


def upload_gcs(state_dir: Path, bucket: str, now: float | None = None) -> dict[str, Any] | None:
    """いちばん新しい写しを gs://<bucket>/ に曜日ごとの名前 (research-mon.db など) で送る。7 日分が順に上書きされて残る。

    サーバーが壊れたり消えたりしても集めた情報が残るように。VM のサービスアカウントに Cloud Storage へ書き込む権限が要る。
    大きなファイルを一度に読まないよう、分けて送る (resumable upload)。戻り値は {ok, at, name, mb, seconds, reason}。
    """
    state_dir = Path(state_dir)
    found = copies(state_dir)
    if not bucket or not found:
        return None
    src, now = found[0], time.time() if now is None else now
    suffix = ".db.gz" if src.name.endswith(".gz") else ".db"
    name = f"research-{('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')[datetime.fromtimestamp(now, JST).weekday()]}{suffix}"
    size, started, cache = src.stat().st_size, time.time(), {}
    try:
        query = urllib.parse.urlencode({"uploadType": "resumable", "name": name})
        req = urllib.request.Request(f"https://storage.googleapis.com/upload/storage/v1/b/{urllib.parse.quote(bucket)}/o?{query}",
                                     data=b"", method="POST", headers={"Authorization": f"Bearer {_token(cache)}",
                                                                       "X-Upload-Content-Length": str(size)})
        with urllib.request.urlopen(req, timeout=60) as resp:
            session = resp.headers["Location"]
        with src.open("rb") as f:
            sent = 0
            while sent < size:
                chunk = f.read(GCS_CHUNK)
                req = urllib.request.Request(session, data=chunk, method="PUT", headers={
                    "Authorization": f"Bearer {_token(cache)}", "Content-Range": f"bytes {sent}-{sent + len(chunk) - 1}/{size}"})
                try:
                    with urllib.request.urlopen(req, timeout=300):
                        pass
                except urllib.error.HTTPError as e:
                    if e.code != 308:  # 308 はまだ続きがあるという返事
                        raise
                sent += len(chunk)
    except Exception as e:  # noqa: BLE001 - 送れなくても収集は続ける (次の日にまた送る)
        reason = str(e).splitlines()[0] if str(e) else type(e).__name__
        if isinstance(e, urllib.error.HTTPError) and e.code == 403:
            reason += " (VM に Cloud Storage へ書き込む権限がありません)"
        result = {"ok": False, "at": now, "bucket": bucket, "reason": reason}
        log.warning("バックアップをサーバーの外に送れませんでした: %s", reason)
    else:
        result = {"ok": True, "at": now, "bucket": bucket, "name": name, "mb": round(size / 1e6, 1),
                  "seconds": round(time.time() - started, 1)}
        log.info("バックアップを gs://%s/%s に送りました (%.1f MB、%.0f 秒)", bucket, name, result["mb"], result["seconds"])
    folder = backup_dir(state_dir)
    tmp = folder / f"{GCS_FILE}.tmp"
    tmp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, folder / GCS_FILE)
    return result


DISK_FILE = "disk_history.json"  # ディスクの空きを 1 日 1 回残したもの (増え方から、いっぱいになる日を見積もる)


# 大きさを見張る記録 (state_dir の中)。増え方の大きいものを、ディスクの知らせに出す
WATCHED = ("research.db", "gifts", "live_events", "live_ranks", "comment_counts", "backup")


def _size(path: Path) -> int:
    if path.is_file():
        return sum(p.stat().st_size for p in (path, path.with_name(path.name + "-wal")) if p.exists())
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.stat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


FTS_PARTS = ("data", "idx", "content", "docsize", "config")


def table_sizes(path: Path) -> dict[str, int]:
    """research.db の表ごとの大きさ (索引も含む、バイト)。全体を読むので、動いている DB ではなく、作ったばかりの写しで行う。
    dbstat が使えない SQLite では空。"""
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            owner = dict(con.execute("SELECT name, tbl_name FROM sqlite_master WHERE type IN ('table', 'index')").fetchall())
            # 全文検索の索引 (FTS5) は、中身が <名前>_data・_idx などの表に分かれるので、索引の名前にまとめる
            virtual = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE sql LIKE 'CREATE VIRTUAL TABLE%'")]
            for v in virtual:
                for part in FTS_PARTS:
                    owner[f"{v}_{part}"] = v
            out: dict[str, int] = {}
            for name, size in con.execute("SELECT name, pgsize FROM dbstat WHERE aggregate = 1"):
                table = owner.get(name, name)
                table = owner.get(table, table)
                out[table] = out.get(table, 0) + int(size or 0)
            return out
        finally:
            con.close()
    except sqlite3.Error as e:
        log.debug("表ごとの大きさを測れませんでした: %s", e)
        return {}


def record_disk(state_dir: Path, now: float | None = None) -> None:
    """ディスクの空きと、見張る記録 (WATCHED) の大きさを 1 日 1 回残す (毎日のバックアップの時と、管理画面を開いた時。400 日分)。"""
    now = time.time() if now is None else now
    path = Path(state_dir) / DISK_FILE
    hist = _disk_history(path)
    if hist and now - hist[-1][0] < 86400:
        return
    try:
        sizes = {name: _size(Path(state_dir) / name) for name in WATCHED if (Path(state_dir) / name).exists()}
        # research.db の表ごと (毎日のバックアップの時に、写しで測ったもの)
        sizes.update({f"research.db の {t}": b for t, b in ((last_backup(state_dir) or {}).get("tables") or {}).items()})
        hist = (hist + [[now, shutil.disk_usage(state_dir).free, sizes]])[-400:]
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(hist), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _disk_history(path: Path) -> list[list[float]]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def disk_days_left(state_dir: Path, free: int, now: float) -> float | None:
    """最近 30 日の空きの減り方で、あと何日でいっぱいになるかを見積もる (7 日分たまるまでは None)。"""
    record_disk(state_dir, now)
    old = [h for h in _disk_history(Path(state_dir) / DISK_FILE) if now - h[0] <= 31 * 86400]
    if not old or now - old[0][0] < 7 * 86400:
        return None
    per_day = (old[0][1] - free) / ((now - old[0][0]) / 86400)
    return free / per_day if per_day > 0 else None


RANKING_TABLES = ("contributions", "user_room", "user_month", "room_events")  # 貢献ランキングを 1 つ取るたびに増える表
BACKLOG_TTL = 600  # 取り終わるまでの見込みを覚えておく秒数 (管理画面は 15 秒ごとに読み直す)
_backlog: dict[str, tuple[float, dict[str, Any] | None]] = {}


def backlog(state_dir: Path, now: float | None = None) -> dict[str, Any] | None:
    """取り終わっていない貢献ランキングの件数と、取り終えるまでにディスクをあと何バイト使うかの見込み。

    件数は、収集が数えて research.db に覚えている集まり具合 (coverage_cache) を読むだけ (ここでは数え直さない)。
    1 件の大きさは、毎朝の写しで測った RANKING_TABLES の大きさ ÷ 取った件数。写しも縮めた分だけ大きくなるので足す。"""
    now = time.time() if now is None else now
    key = str(state_dir)
    hit = _backlog.get(key)
    if hit and now - hit[0] < BACKLOG_TTL:
        return hit[1]
    out = None
    try:
        con = sqlite3.connect(f"file:{db_path(Path(state_dir))}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute("SELECT v FROM meta WHERE k='coverage_cache'").fetchone()
        finally:
            con.close()
        months = ((json.loads(row[0]) if row else {}).get("result") or {}).get("months") or []
        done, pending = sum(m.get("done") or 0 for m in months), sum(m.get("pending") or 0 for m in months)
        last = last_backup(state_dir) or {}
        size = sum((last.get("tables") or {}).get(t, 0) for t in RANKING_TABLES)
        if done and size and pending:
            packed = (last["mb"] / last["raw_mb"]) if last.get("mb") and last.get("raw_mb") else COMPRESS_RATIO
            per = size / done
            out = {"pending": pending, "per_ranking": per, "bytes": pending * per * (1 + packed)}
    except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError):
        out = None
    _backlog[key] = (now, out)
    return out


GROWTH_DAYS = 7  # 増え方を見る日数 (30 日で見ると、取り始めの急な増え方がまざって、今の増え方の 2 倍に見えていた。2026-11-06)


def growth(state_dir: Path, now: float) -> list[tuple[str, float]]:
    """見張る記録の、最近 GROWTH_DAYS 日の 1 日あたりの増え方 (バイト)。多い順。1 日分たまるまでは空。"""
    hist = [h for h in _disk_history(Path(state_dir) / DISK_FILE) if len(h) > 2 and now - h[0] <= (GROWTH_DAYS + 1) * 86400]
    if len(hist) < 2 or hist[-1][0] - hist[0][0] < 86400:
        return []
    days = (hist[-1][0] - hist[0][0]) / 86400
    first, last = hist[0][2], hist[-1][2]
    out = [(name, (last[name] - first.get(name, 0)) / days) for name in last]
    return sorted(out, key=lambda x: -x[1])


# ============ 小さな写し (取り直せない表だけ) ============


def last_mini_backup(state_dir: Path) -> dict[str, Any] | None:
    """前回の小さな写しの結果 (管理画面用)。"""
    try:
        return json.loads((backup_dir(state_dir) / MINI_LAST_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save_last_mini(state_dir: Path, result: dict[str, Any]) -> None:
    folder = backup_dir(state_dir)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{MINI_LAST_FILE}.tmp"
    tmp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, folder / MINI_LAST_FILE)


def mini_copies(state_dir: Path) -> list[Path]:
    """残っている小さな写し (新しい順)。"""
    folder = backup_dir(state_dir)
    return sorted(folder.glob("mini-*.db.gz"), key=lambda p: p.name, reverse=True)


def _copy_table_batched(source: sqlite3.Connection, dest: sqlite3.Connection, table: str) -> int:
    """表を少しずつ写す (視聴を先にするため)。写した行数を返す。表が無ければ 0。"""
    try:
        cols = source.execute(f"PRAGMA table_info({table})").fetchall()  # noqa: S608
        if not cols:
            return 0
        col_names = ", ".join(c[1] for c in cols)
        pk_cols = [c[1] for c in cols if c[5] > 0]
        if not pk_cols:
            pk_cols = [cols[0][1]]
        order_by = ", ".join(pk_cols)
    except sqlite3.Error:
        return 0

    total = 0
    offset = 0
    while True:
        rows = source.execute(f"SELECT {col_names} FROM {table} ORDER BY {order_by} LIMIT {MINI_BATCH} OFFSET {offset}").fetchall()  # noqa: S608
        if not rows:
            break
        placeholders = ", ".join("?" * len(cols))
        dest.executemany(f"INSERT INTO {table}({col_names}) VALUES ({placeholders})", rows)  # noqa: S608
        dest.commit()
        total += len(rows)
        offset += len(rows)
        if len(rows) < MINI_BATCH:
            break
        time.sleep(MINI_SLEEP)
    return total


def _get_table_schema(con: sqlite3.Connection, table: str) -> str | None:
    """表の作成 SQL を取得。"""
    row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return row[0] if row else None


def _get_index_schemas(con: sqlite3.Connection, table: str) -> list[str]:
    """表の索引の作成 SQL を取得 (自動の索引は除く)。"""
    rows = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (table,)
    ).fetchall()
    return [r[0] for r in rows if r[0]]


def mini_backup_research_db(state_dir: Path, keep: int = MINI_KEEP, now: float | None = None) -> dict[str, Any] | None:
    """取り直せない表だけの小さな写しを作る。research.db が無ければ None。

    全部の写しが作れない日も、小さな写しは作れる (必要な空きが少ない)。
    収集を止めず、大きな表は少しずつ写す (MINI_BATCH 行ごとに MINI_SLEEP 秒待ち、視聴を先にする)。
    戻り値は {ok, at, file, mb, raw_mb, seconds, rows, tables, reason}。
    """
    state_dir = Path(state_dir)
    src = db_path(state_dir)
    if not src.exists():
        return None
    now = time.time() if now is None else now
    folder = backup_dir(state_dir)
    folder.mkdir(parents=True, exist_ok=True)

    free = shutil.disk_usage(folder).free
    if free < MIN_FREE:
        result = {"ok": False, "at": now, "reason": f"作れなかった。ディスクの空きが足りません (空き {free / 1e9:.1f}GB)"}
        log.warning("小さな写しをやめました: %s", result["reason"])
        _save_last_mini(state_dir, result)
        return result

    name = datetime.fromtimestamp(now, JST).strftime("mini-%Y%m%d-%H%M.db.gz")
    tmp_db = folder / f"mini-{datetime.fromtimestamp(now, JST).strftime('%Y%m%d-%H%M')}.db.tmp"
    tmp_gz = folder / f"{name}.tmp"
    started = time.time()
    rows_total = 0
    table_rows: dict[str, int] = {}

    try:
        tmp_db.unlink(missing_ok=True)
        source = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=60)
        dest = sqlite3.connect(str(tmp_db), timeout=60)
        try:
            dest.execute("PRAGMA journal_mode=WAL")
            for table in MINI_TABLES:
                schema = _get_table_schema(source, table)
                if not schema:
                    continue
                dest.execute(schema)
                for idx_sql in _get_index_schemas(source, table):
                    dest.execute(idx_sql)
                dest.commit()
                rows = _copy_table_batched(source, dest, table)
                table_rows[table] = rows
                rows_total += rows
            dest.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            source.close()
            dest.close()

        dest = sqlite3.connect(str(tmp_db))
        try:
            check = dest.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            dest.close()
        if check != "ok":
            raise sqlite3.DatabaseError(f"小さな写しの確認で問題が見つかりました ({check})")

        raw = tmp_db.stat().st_size
        _compress(tmp_db, tmp_gz)
        os.replace(tmp_gz, folder / name)
    except Exception as e:  # noqa: BLE001
        tmp_gz.unlink(missing_ok=True)
        reason = str(e).splitlines()[0] if str(e) else type(e).__name__
        result = {"ok": False, "at": now, "reason": reason}
        log.warning("小さな写しに失敗しました: %s", result["reason"])
        _save_last_mini(state_dir, result)
        return result
    finally:
        tmp_db.unlink(missing_ok=True)
        (tmp_db.with_name(tmp_db.name.replace(".tmp", ".tmp-wal"))).unlink(missing_ok=True)
        (tmp_db.with_name(tmp_db.name.replace(".tmp", ".tmp-shm"))).unlink(missing_ok=True)

    left = mini_copies(state_dir)
    for old in left[max(keep, 1):]:
        old.unlink(missing_ok=True)

    mb = round((folder / name).stat().st_size / 1e6, 1)
    result = {
        "ok": True, "at": now, "file": name, "mb": mb, "raw_mb": round(raw / 1e6, 1),
        "seconds": round(time.time() - started, 1), "rows": rows_total, "tables": table_rows,
        "copies": min(len(left), max(keep, 1)),
    }
    log.info("小さな写しを作りました: %s (%.1f MB、縮める前 %.1f MB、%.0f 秒、%d 行)", name, mb, result["raw_mb"], result["seconds"], rows_total)
    _save_last_mini(state_dir, result)
    return result
