import gzip
import shutil
import sqlite3
import threading
import time

from showroom_keeper import backup
from showroom_keeper.research_store import Store, db_path


def _fill(state_dir, n):
    with Store(state_dir) as s:
        s.conn.execute("CREATE TABLE IF NOT EXISTS t (i INTEGER PRIMARY KEY, v TEXT)")
        s.conn.executemany("INSERT INTO t(v) VALUES (?)", [("x" * 200,)] * n)


def test_backup_makes_a_consistent_copy_while_writing(tmp_path):
    _fill(tmp_path, 2000)
    stop = threading.Event()

    def writer():  # 集めている途中の書き込みの代わり
        with Store(tmp_path) as s:
            while not stop.is_set():
                s.conn.execute("INSERT INTO t(v) VALUES ('y')")
                time.sleep(0.001)

    t = threading.Thread(target=writer)
    t.start()
    try:
        r = backup.backup_research_db(tmp_path, now=1792000000)
    finally:
        stop.set()
        t.join()
    assert r["ok"] and r["file"].startswith("research-") and r["file"].endswith(".db.gz") and r["raw_mb"] > 0
    assert 0 < (backup.backup_dir(tmp_path) / r["file"]).stat().st_size < r["raw_mb"] * 1e6
    plain = tmp_path / "restored.db"
    with gzip.open(backup.backup_dir(tmp_path) / r["file"], "rb") as f, plain.open("wb") as out:
        shutil.copyfileobj(f, out)
    copy = sqlite3.connect(str(plain))
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert copy.execute("SELECT COUNT(*) FROM t").fetchone()[0] >= 2000
    copy.close()
    assert backup.last_backup(tmp_path)["file"] == r["file"]


def test_backup_keeps_only_newest_copies(tmp_path):
    _fill(tmp_path, 10)
    for day in range(4):
        backup.backup_research_db(tmp_path, keep=2, now=1792000000 + day * 86400)
    names = sorted(p.name for p in backup.copies(tmp_path))
    from datetime import datetime

    from showroom_keeper.status import JST

    assert len(names) == 2 and names[-1].startswith(datetime.fromtimestamp(1792000000 + 3 * 86400, JST).strftime("research-%Y%m%d"))


def test_backup_skips_without_db_or_disk_space(tmp_path, monkeypatch):
    assert backup.backup_research_db(tmp_path) is None  # research.db がまだ無い
    _fill(tmp_path, 10)

    class Full:
        free = 100

    monkeypatch.setattr(backup.shutil, "disk_usage", lambda path: Full)
    r = backup.backup_research_db(tmp_path)
    assert r["ok"] is False and "空き" in r["reason"] and not backup.copies(tmp_path)
    assert not list(backup.backup_dir(tmp_path).glob("*.tmp"))
    assert db_path(tmp_path).exists()


def test_backup_finishes_while_writes_never_stop(tmp_path):
    # 前の作り (Connection.backup) は、写す途中に書き込みがあると最初から写し直し、書き込みが続くと終わらなかった
    _fill(tmp_path, 60000)  # 十数 MB
    stop = threading.Event()

    def writer():
        with Store(tmp_path) as s:
            while not stop.is_set():
                s.conn.execute("INSERT INTO t(v) VALUES ('y')")
                time.sleep(0.002)

    t = threading.Thread(target=writer)
    t.start()
    started = time.time()
    try:
        r = backup.backup_research_db(tmp_path, now=1792000000)
    finally:
        stop.set()
        t.join()
    assert r["ok"] and time.time() - started < 20


def test_backup_keeps_previous_copy_until_new_one_is_ready(tmp_path, monkeypatch):
    _fill(tmp_path, 10)
    first = backup.backup_research_db(tmp_path, keep=1, now=1792000000)
    seen = []
    real = backup.shutil.disk_usage

    def usage(path):  # 空きを調べる時には、前の写しがまだ残っている
        seen.append(sorted(p.name for p in backup.copies(tmp_path)))
        return real(path)

    monkeypatch.setattr(backup.shutil, "disk_usage", usage)
    r = backup.backup_research_db(tmp_path, keep=1, now=1792000000 + 86400)
    assert r["ok"] and first["file"] in seen[0]
    assert [p.name for p in backup.copies(tmp_path)] == [r["file"]]


def test_backup_keeps_previous_copy_when_disk_is_short(tmp_path, monkeypatch):
    _fill(tmp_path, 10)
    folder = backup.backup_dir(tmp_path)
    folder.mkdir(parents=True)
    old = folder / "research-20261020-0400.db"  # 縮める前の版で作った写し
    old.write_bytes(b"old")

    class Usage:
        free = 0

    monkeypatch.setattr(backup.shutil, "disk_usage", lambda path: Usage)
    r = backup.backup_research_db(tmp_path, keep=1, now=1792000000)
    assert r["ok"] is False and "作れなかった" in r["reason"] and "残しています" in r["reason"]
    assert backup.copies(tmp_path) == [old]
    assert "作れなかった" in backup.last_backup(tmp_path)["reason"]


def test_backup_drops_previous_copy_first_when_that_makes_room(tmp_path, monkeypatch):
    # 前の写しが場所を取って、毎日「空きが足りない」で作れなかった (2026-11-02〜05)
    _fill(tmp_path, 10)
    folder = backup.backup_dir(tmp_path)
    folder.mkdir(parents=True)
    old = folder / "research-20261102-0400.db.gz"
    old.write_bytes(b"o" * 4000)
    need = backup._need(backup._db_size(db_path(tmp_path)))

    class Usage:
        free = need - 1000  # 前の写しを消せば足りる

    monkeypatch.setattr(backup.shutil, "disk_usage", lambda path: Usage)
    r = backup.backup_research_db(tmp_path, keep=1, now=1792000000)
    assert r["ok"] and r["dropped_first"] == [old.name]
    assert [p.name for p in backup.copies(tmp_path)] == [r["file"]]


def test_backup_failure_after_dropping_previous_copy_says_so(tmp_path, monkeypatch):
    _fill(tmp_path, 10)
    folder = backup.backup_dir(tmp_path)
    folder.mkdir(parents=True)
    (folder / "research-20261102-0400.db.gz").write_bytes(b"o" * 4000)
    need = backup._need(backup._db_size(db_path(tmp_path)))

    class Usage:
        free = need - 1000

    monkeypatch.setattr(backup.shutil, "disk_usage", lambda path: Usage)

    def broken(src, dest):
        raise OSError("書けません")

    monkeypatch.setattr(backup, "_compress", broken)
    r = backup.backup_research_db(tmp_path, keep=1, now=1792000000)
    assert r["ok"] is False and "先に消した" in r["reason"] and not backup.copies(tmp_path)
    assert not list(folder.glob("*.tmp"))


def test_backup_replaces_old_uncompressed_copies(tmp_path):
    _fill(tmp_path, 10)
    folder = backup.backup_dir(tmp_path)
    folder.mkdir(parents=True)
    (folder / "research-20261020-0400.db").write_bytes(b"old")
    (folder / "research-20261021-0400.db").write_bytes(b"old")
    r = backup.backup_research_db(tmp_path, keep=1, now=1792000000 + 30 * 86400)
    assert [p.name for p in backup.copies(tmp_path)] == [r["file"]]


def test_upload_gcs_sends_in_chunks(tmp_path, monkeypatch):
    import io
    import json as _json
    import urllib.request

    from showroom_keeper import backup as b

    folder = b.backup_dir(tmp_path)
    folder.mkdir(parents=True)
    (folder / "research-20261018-0400.db").write_bytes(b"x" * 2500)
    monkeypatch.setattr(b, "GCS_CHUNK", 1000)
    calls = []

    class Resp(io.BytesIO):
        headers = {"Location": "https://upload/session"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout=0):
        if isinstance(req, str) or req.full_url == b.TOKEN_URL:
            return Resp(_json.dumps({"access_token": "t", "expires_in": 3600}).encode())
        calls.append((req.get_method(), req.full_url, req.headers.get("Content-range"), len(req.data or b"")))
        if req.get_method() == "PUT" and not calls[-1][2].endswith("2499/2500"):
            raise urllib.error.HTTPError(req.full_url, 308, "Resume Incomplete", {}, None)
        return Resp(b"{}")

    import urllib.error
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    now = 1792292400.0  # 2026-10-18 (日) 12:00 日本時間
    r = b.upload_gcs(tmp_path, "my-bucket", now)
    assert r["ok"] and r["name"] == "research-sun.db"
    assert calls[0][0] == "POST" and "my-bucket" in calls[0][1] and "name=research-sun.db" in calls[0][1]
    assert [c[2] for c in calls[1:]] == ["bytes 0-999/2500", "bytes 1000-1999/2500", "bytes 2000-2499/2500"]
    assert b.last_upload(tmp_path)["ok"]

    def denied(req, timeout=0):
        if req.full_url == b.TOKEN_URL:
            return Resp(_json.dumps({"access_token": "t", "expires_in": 3600}).encode())
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", denied)
    r = b.upload_gcs(tmp_path, "my-bucket", now)
    assert not r["ok"] and "権限" in r["reason"]
    assert b.upload_gcs(tmp_path, "", now) is None

    (folder / "research-20261019-0400.db.gz").write_bytes(b"z" * 10)  # 縮めた写しは、名前も .db.gz で送る
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert b.upload_gcs(tmp_path, "my-bucket", now)["name"] == "research-sun.db.gz"


def test_record_disk_keeps_sizes_and_growth(tmp_path, monkeypatch):
    from showroom_keeper import backup as b

    (tmp_path / "gifts" / "room").mkdir(parents=True)
    (tmp_path / "live_events").mkdir()
    (tmp_path / "comment_counts").mkdir()
    (tmp_path / "gifts" / "room" / "a.jsonl").write_bytes(b"x" * 1000)
    (tmp_path / "live_events" / "r.jsonl").write_bytes(b"y" * 100)
    (tmp_path / "comment_counts" / "r.json").write_bytes(b"c" * 20)
    (tmp_path / "research.db").write_bytes(b"z" * 50)
    (tmp_path / "research.db-wal").write_bytes(b"z" * 5)
    now = 1792292400.0
    b.record_disk(tmp_path, now)
    hist = b._disk_history(tmp_path / b.DISK_FILE)
    assert hist[0][2] == {"gifts": 1000, "live_events": 100, "comment_counts": 20, "research.db": 55}
    assert b.growth(tmp_path, now) == []  # 1 日分たまるまでは出さない
    (tmp_path / "gifts" / "room" / "b.jsonl").write_bytes(b"x" * 2000)
    b.record_disk(tmp_path, now + 3600)  # 1 日に 1 回だけ残す
    assert len(b._disk_history(tmp_path / b.DISK_FILE)) == 1
    b.record_disk(tmp_path, now + 2 * 86400)
    assert b.growth(tmp_path, now + 2 * 86400)[0] == ("gifts", 1000.0)
    # 増え方は最近 7 日で見る (取り始めの急な増え方をまぜない)
    (tmp_path / "gifts" / "room" / "c.jsonl").write_bytes(b"x" * 9000)
    b.record_disk(tmp_path, now + 20 * 86400)
    (tmp_path / "gifts" / "room" / "d.jsonl").write_bytes(b"x" * 700)
    b.record_disk(tmp_path, now + 27 * 86400)
    assert b.growth(tmp_path, now + 27 * 86400)[0] == ("gifts", 100.0)


def test_backup_measures_table_sizes_and_disk_history_keeps_them(tmp_path):
    import sqlite3

    from showroom_keeper import backup as b
    from showroom_keeper.research_store import db_path

    con = sqlite3.connect(db_path(tmp_path))
    con.execute("CREATE TABLE room_lives (room_id INTEGER, started_at REAL)")
    con.execute("CREATE INDEX room_lives_start ON room_lives(started_at)")
    con.executemany("INSERT INTO room_lives VALUES (?, ?)", [(i, i * 1.5) for i in range(5000)])
    con.commit()
    con.close()
    r = b.backup_research_db(tmp_path, now=1792292400.0)
    tables = r["tables"]
    if not tables:  # dbstat の無い SQLite
        return
    assert "room_lives" in tables and "room_lives_start" not in tables  # 索引は表の分に入れる
    b.record_disk(tmp_path, 1792292400.0)
    assert b._disk_history(tmp_path / b.DISK_FILE)[0][2]["research.db の room_lives"] == tables["room_lives"]


def test_table_sizes_puts_fts_parts_under_the_index_name(tmp_path):
    import sqlite3

    from showroom_keeper import backup as b

    path = tmp_path / "t.db"
    con = sqlite3.connect(path)
    try:
        con.execute("CREATE VIRTUAL TABLE search_rooms USING fts5(name, key)")
    except sqlite3.OperationalError:  # FTS5 の無い SQLite
        con.close()
        return
    con.executemany("INSERT INTO search_rooms(name, key) VALUES (?, ?)", [(f"room {i}", f"k{i}") for i in range(2000)])
    con.commit()
    con.close()
    tables = b.table_sizes(path)
    if not tables:  # dbstat の無い SQLite
        return
    assert tables.get("search_rooms", 0) > 0
    assert not [t for t in tables if t.startswith("search_rooms_")]


def test_backlog_estimates_space_until_all_rankings_are_taken(tmp_path):
    import json

    from showroom_keeper.research_store import Store

    with Store(tmp_path) as s:
        s.set_meta("coverage_cache", {"at": 0, "result": {"months": [{"month": "2026-09", "done": 900, "pending": 100},
                                                                        {"month": "2026-10", "done": 100, "pending": 400}]}})
        s.conn.commit()
    assert backup.backlog(tmp_path, now=1.0) is None  # 毎朝の写しで表の大きさを測るまでは出さない
    backup._save_last(tmp_path, {"ok": True, "at": 0, "mb": 50.0, "raw_mb": 100.0,
                                 "tables": {"contributions": 4_000_000, "user_room": 1_000_000, "events": 9_000_000}})
    assert backup.backlog(tmp_path, now=2.0) is None  # 覚えておく間は、測り直さない
    left = backup.backlog(tmp_path, now=2.0 + backup.BACKLOG_TTL)
    assert left["pending"] == 500 and left["per_ranking"] == 5000
    assert left["bytes"] == 500 * 5000 * 1.5  # 縮めた写しが半分の大きさで増える分を足す
    assert json.dumps(left)


# ============ 小さな写しのテスト ============


def _fill_mini_tables(state_dir, rows_per_table=100):
    """小さな写しの対象表にテストデータを入れる。"""
    from showroom_keeper.research_store import Store

    with Store(state_dir) as s:
        s.conn.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('test', 'value')")
        for i in range(rows_per_table):
            s.conn.execute("INSERT OR IGNORE INTO room_lives(room_id, started_at, live_id, last_seen, view_max) VALUES (?, ?, ?, ?, ?)",
                          (i, i * 1000, i, time.time(), 100 + i))
            s.conn.execute("INSERT OR IGNORE INTO room_daily(room_id, day, lives, view_max) VALUES (?, ?, ?, ?)",
                          (i, f"2026-12-{i % 28 + 1:02d}", 1, 100 + i))
            s.conn.execute("INSERT OR IGNORE INTO user_looks(user_id, avatar_id, class_level, at) VALUES (?, ?, ?, ?)", (i, i % 100, i % 5, time.time()))
        s.conn.commit()


def test_mini_backup_creates_small_copy(tmp_path):
    _fill_mini_tables(tmp_path, rows_per_table=50)
    r = backup.mini_backup_research_db(tmp_path, keep=7, now=1792000000)
    assert r["ok"]
    assert r["file"].startswith("mini-") and r["file"].endswith(".db.gz")
    assert r["mb"] >= 0 and r["raw_mb"] >= 0  # テストデータが小さいと 0.0 になることがある
    assert r["rows"] > 0
    assert "meta" in r["tables"] and r["tables"]["meta"] > 0
    found = backup.mini_copies(tmp_path)
    assert len(found) == 1 and found[0].name == r["file"]
    assert backup.last_mini_backup(tmp_path)["ok"]
    assert (backup.backup_dir(tmp_path) / r["file"]).stat().st_size > 0  # ファイルは実際にある


def test_mini_backup_keeps_only_newest_copies(tmp_path):
    _fill_mini_tables(tmp_path, rows_per_table=10)
    for day in range(10):
        backup.mini_backup_research_db(tmp_path, keep=7, now=1792000000 + day * 86400)
    names = sorted(p.name for p in backup.mini_copies(tmp_path))
    assert len(names) == 7


def test_mini_backup_copies_data_correctly(tmp_path):
    _fill_mini_tables(tmp_path, rows_per_table=200)
    r = backup.mini_backup_research_db(tmp_path, keep=7, now=1792000000)
    assert r["ok"]
    plain = tmp_path / "restored_mini.db"
    with gzip.open(backup.backup_dir(tmp_path) / r["file"], "rb") as f, plain.open("wb") as out:
        shutil.copyfileobj(f, out)
    copy = sqlite3.connect(str(plain))
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    rows = copy.execute("SELECT COUNT(*) FROM room_lives").fetchone()[0]
    assert rows == 200
    rows_meta = copy.execute("SELECT COUNT(*) FROM meta").fetchone()[0]
    assert rows_meta >= 1
    copy.close()


def test_mini_backup_skips_without_db(tmp_path):
    assert backup.mini_backup_research_db(tmp_path) is None


def test_mini_backup_fails_when_disk_full(tmp_path, monkeypatch):
    _fill_mini_tables(tmp_path, rows_per_table=10)

    class Full:
        free = 100

    monkeypatch.setattr(backup.shutil, "disk_usage", lambda path: Full)
    r = backup.mini_backup_research_db(tmp_path, now=1792000000)
    assert r["ok"] is False and "空き" in r["reason"]
    assert backup.last_mini_backup(tmp_path)["ok"] is False
