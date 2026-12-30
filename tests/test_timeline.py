import gzip
import json
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from showroom_keeper import onlives, research, timeline
from showroom_keeper.config import Config
from showroom_keeper.web import POLLED, StatusCache, start_admin

NOW = 1_800_000_000


def live(rid, key, **kw):
    return {"room_id": rid, "room_url_key": key, "main_name": f"部屋{rid} ", "live_id": rid * 10, "bcsvr_key": f"abc:{rid * 10}",
            "started_at": NOW - 600, "image_square": f"{timeline.IMG}image/room/{rid}.jpeg", "genre_name": "音楽",
            "streaming_url_list": [{"url": "x"}], **kw}


ONLIVES = {"onlives": [
    {"genre_id": 0, "genre_name": "人気", "lives": [live(1, "one"), live(2, "1"), live(3, "paid", premium_room_type=1)]},
    {"genre_id": 112, "genre_name": "音楽", "lives": [live(1, "one")]},
]}


class Fake:
    def __init__(self):
        self.calls = []
        self.fail = set()
        self.data = {
            "/api/live/onlives": ONLIVES,
            "/api/room/status?room_url_key=one": {"room_id": 1, "room_url_key": "one", "room_name": "部屋1", "is_live": True,
                                                  "live_id": 10, "started_at": NOW - 600, "broadcast_key": "abc:10"},
            "/api/room/status?room_url_key=off": {"room_id": 5, "room_url_key": "off", "room_name": "休み", "is_live": False,
                                                  "live_id": 0, "broadcast_key": "abc:0"},
            "/api/room/status?room_url_key=777": {"room_id": 6, "room_url_key": "777", "room_name": "数字", "is_live": False},
            "/api/room/profile?room_id=5": {"room_url_key": "off"},
            "/api/live/gift_list?room_id=1": {
                "normal": [{"gift_id": 4, "gift_name": "花", "point": 100, "free": False, "image": f"{timeline.GIFT_IMG}4_s.png?v=2"},
                           {"gift_id": 9, "gift_name": "塔", "point": 1000, "free": False, "image": f"{timeline.GIFT_IMG}9_m.png?v=2"}],
                "enquete": [{"gift_id": 10001, "gift_name": "1", "point": 0, "free": True}]},
            "/api/room/event_and_support?room_id=1": {"event": {"event_id": 50, "event_name": "大会", "started_at": NOW - 100,
                                                                "ended_at": NOW + 100, "ranking": {"point": 1234, "rank": 3},
                                                                "event_url": "javascript:alert(1)"}},
            "/api/live/comment_log?room_id=1": {"comment_log": [{"user_id": 7, "name": "A", "comment": "やあ", "created_at": NOW - 5,
                                                                 "avatar_id": 3, "class_level": 2}]},
            "/api/live/gift_log?room_id=1": {"gift_log": [{"user_id": 8, "name": "B", "gift_id": 4, "num": 10, "created_at": NOW - 9}]},
        }

    def __call__(self, path):
        self.calls.append(path)
        if any(x in path for x in self.fail):
            raise OSError("down")
        if path not in self.data:
            raise urllib.error.HTTPError(path, 404, "nf", None, None)
        return self.data[path]


@pytest.fixture(autouse=True)
def clean():
    timeline.forget()
    yield
    timeline.forget()


def test_rooms_are_compact_and_shared():
    f = Fake()
    d = timeline.rooms({"rooms": ["off", "one"], "support_rooms": ["one"]}, get=f, now=NOW)
    assert [r["id"] for r in d["rooms"]] == [1, 2]  # プレミアムは出さない
    assert d["rooms"][0]["g"] == [112] and d["rooms"][0]["name"] == "部屋1" and "ws" not in d["rooms"][0]
    assert d["genres"] == [{"id": 112, "name": "音楽", "n": 1}]
    assert [(m["key"], m["live"]) for m in d["mine"]] == [("one", True), ("off", False)]
    timeline.rooms({}, get=f, now=NOW + 10)
    timeline.forget()
    timeline.rooms({}, get=f, now=NOW + 10)  # 入室などと共有している一覧を使う
    assert f.calls == ["/api/live/onlives"]


def test_rooms_failure_still_lists_mine():
    f = Fake()
    f.fail.add("onlives")
    d = timeline.rooms({"rooms": ["one"]}, get=f, now=NOW)
    assert d["rooms"] == [] and d["why"] and d["mine"][0]["key"] == "one"


def test_room_from_shared_list_needs_no_request():
    onlives.remember(ONLIVES)
    f = Fake()
    for q in ({"key": "one"}, {"id": "1"}, {"room": "https://www.showroom-live.com/r/one?t=1"},
              {"room": "https://www.showroom-live.com/room/profile?room_id=1"}):
        r = timeline.room(q, get=f, now=NOW)
        assert r["id"] == 1 and r["live"] and r["ws"] == "abc:10"
    assert timeline.room({"room": "1"}, get=f, now=NOW)["id"] == 2  # 数字だけの key が配信中なら、そちら
    assert f.calls == []
    timeline.room({"key": "one", "check": "1"}, get=f, now=NOW)  # 確かめ直しは一覧を使わない
    timeline.room({"key": "one", "check": "1"}, get=f, now=NOW + 5)
    assert f.calls == ["/api/room/status?room_url_key=one"]


def test_room_lookup():
    f = Fake()
    r = timeline.room({"id": "5"}, get=f, now=NOW)
    assert not r["live"] and r["ws"] == "" and r["key"] == "off"
    timeline.room({"id": "5"}, get=f, now=NOW + 100)
    assert f.calls.count("/api/room/profile?room_id=5") == 1
    assert timeline.room({"room": "777"}, get=f, now=NOW)["id"] == 6
    with pytest.raises(LookupError):
        timeline.room({"id": "777"}, get=f, now=NOW)
    with pytest.raises(LookupError):
        timeline.room({"key": "nothing"}, get=f, now=NOW)
    for q in ({}, {"id": "x"}, {"key": "a&b"}, {"room": "<script>"}):
        with pytest.raises(ValueError):
            timeline.room(q, get=f, now=NOW)


def test_setup_and_history():
    f = Fake()
    d = timeline.setup("1", get=f, now=NOW)
    assert d["gifts"] == {"4": ["花", 100, 0], "9": ["塔", 1000, 0, "9_m.png"], "10001": ["投票 1", 0, 1]}
    assert d["event"]["point"] == 1234 and d["event"]["rank"] == 3 and d["event"]["url"] == ""
    assert timeline.setup("1", get=f, now=NOW + 200)["event"] is None  # 終わったイベント
    assert sum("gift_list" in c for c in f.calls) == 1
    h = timeline.history("1", get=f, now=NOW)
    assert [(r["k"], r["u"]) for r in h["rows"]] == [("g", 8), ("c", 7)]
    timeline.history("1", get=f, now=NOW + 5)
    assert sum("comment_log" in c for c in f.calls) == 1


def test_partial_failures():
    f = Fake()
    f.fail |= {"gift_list", "gift_log"}
    d = timeline.setup("1", get=f, now=NOW)
    assert d["failed"] == ["gifts"] and d["event"]
    assert timeline.history("1", get=f, now=NOW)["failed"] == ["gift_log"]
    f.fail.add("comment_log")
    with pytest.raises(timeline.Unavailable):
        timeline.history("1", get=f, now=NOW + 100)


def test_limits(monkeypatch):
    f = Fake()
    for i in range(timeline.KEEP + 3):
        timeline.setup(str(i + 1), get=f, now=NOW + i)
    assert all(len(box) <= timeline.KEEP for box in timeline._cache.values())
    monkeypatch.setattr(timeline, "BUDGET", 0)
    with pytest.raises(timeline.Unavailable):
        timeline.room({"key": "one"}, get=f, now=NOW + 20)
    monkeypatch.setattr(research.THROTTLE, "state", lambda: {"paused": 100})
    with pytest.raises(timeline.Unavailable):
        timeline.room({"key": "one"})


def test_http(tmp_path, monkeypatch):
    f = Fake()
    monkeypatch.setattr(timeline, "_default_get", f)
    monkeypatch.setattr(timeline, "_paused", lambda: False)
    cfg = Config(rooms=["one"], state_file=tmp_path / "s.json", web_port=0)
    server = start_admin(SimpleNamespace(cfg=cfg, watchers=[], recorder=None), StatusCache(fetcher=lambda k: {"key": k}))
    base = f"http://127.0.0.1:{server.port}"
    try:
        with urllib.request.urlopen(urllib.request.Request(base + "/timeline", headers={"Accept-Encoding": "gzip"})) as r:
            assert "connect-src 'self' wss://online.showroom-live.com" in r.headers["Content-Security-Policy"]
            assert gzip.decompress(r.read()) == timeline.PAGE.read_bytes()
        with urllib.request.urlopen(base + "/") as r:
            assert r.headers["Content-Security-Policy"].endswith("connect-src 'self'")
            assert 'href="/timeline"' in r.read().decode()
        with urllib.request.urlopen(base + "/api/timeline/rooms") as r:
            assert json.load(r)["mine"][0]["live"]
        with urllib.request.urlopen(base + "/api/timeline/room?key=one") as r:
            assert json.load(r)["ws"] == "abc:10"
        for path in ("/api/timeline/setup?id=1", "/api/timeline/history?id=1"):
            with urllib.request.urlopen(base + path) as r:
                assert r.status == 200
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/api/timeline/room?id=x")
        assert e.value.code == 400
        assert list(tmp_path.iterdir()) == []  # 何も保存しない
    finally:
        server.shutdown()
    assert "/api/timeline/room" in POLLED


JS = r'''
const assert = require("assert");
const TL = require(process.argv[2]);
assert.strictEqual(TL.parseFrame('MSG\tk\t{"t":1}', "k").t, 1);
assert.strictEqual(TL.parseFrame('MSG\tother\t{"t":1}', "k"), null);
assert.strictEqual(TL.parseFrame("ACK\tshowroom", "k"), null);
assert.strictEqual(TL.parseFrame("MSG\tk\t{", "k"), null);
assert.strictEqual(TL.fromFrame({ t: 17, n: 3 }, 0), null);
assert.strictEqual(TL.fromFrame({ t: 101 }, 0).k, "end");
assert.strictEqual(TL.fromFrame({ t: 5, p: 99 }, 0).p, 99);
assert.strictEqual(TL.estimate(100, 1, true), 250);
assert.strictEqual(TL.estimate(100, 10, true), 3000);
assert.strictEqual(TL.estimate(200, 1, true), 600);
assert.strictEqual(TL.estimate(500, 1, false), 600);
assert.strictEqual(TL.estimate(50, 3, false), 159);
assert.strictEqual(TL.estimate(1, 100, false), 120);
assert.strictEqual(TL.estimate(1, 25, false), 29);

const s = new TL.Session({ start: 1000 });
s.catalog = { 4: ["花", 100, 0], 1601: ["レインボー", 100, 1], 3000421: ["星", 1, 1] };
s.event = { start: 900, end: 5000 };
s.load([{ k: "c", at: 500, u: 1, name: "A", text: "前の配信" }, { k: "c", at: 1100, u: 1, name: "A", text: "やあ" },
        { k: "c", at: 1100, u: 0, name: "運営", text: "お知らせ" }]);
assert.strictEqual(s.c.comments, 1);
const c = (at, text, u = 1) => TL.fromFrame({ t: 1, u, ac: "A", cm: text, created_at: at }, 0);
const g = (at, id, n, u = 1) => TL.fromFrame({ t: 2, u, ac: "A", g: id, n, created_at: at }, 0);
assert.strictEqual(s.live(c(1101, "やあ")), null);  // 履歴と重なる
assert.ok(s.live(c(1101, "やあ")));  // 2 回目は別のコメント
assert.strictEqual(s.live(c(1200, "〇よまないで")).cat, "mention");
s.live(g(1201, 4, 10)); s.live(g(1202, 1601, 1, 2));
const a = s.live(g(1203, 3000421, 50));
assert.strictEqual(s.live(g(1204, 3000421, 50)), a);
assert.strictEqual(a.n, 100); assert.strictEqual(s.c.full, 1);
assert.deepStrictEqual([s.c.base, s.c.est, s.c.sg], [1200, 3370, 1000]);
assert.strictEqual(s.ranking("est")[0].u, 1);
const n = (m, u = 3) => s.live(TL.fromFrame({ t: 18, u, m, created_at: 1300 }, 0));
assert.strictEqual(n("Bさんが初訪問✨").cat, "visit");
n("Cさんが2度目の訪問✨", 4); n("Bのファンレベルが5にあがりました！"); n("Bさんがフォローしました");
assert.deepStrictEqual([s.c.first, s.c.second, s.c.follow, s.users.get(3).lv, s.users.get(3).name], [1, 1, 1, 5, "B"]);
assert.strictEqual(s.refill([{ k: "g", at: 1202, u: 1, g: 4, n: 10 }, { k: "c", at: 1250, u: 2, name: "Z", text: "抜け" }]), 1);
assert.strictEqual(s.items[s.items.length - 5].text, "抜け");
assert.ok(!TL.visible(a, { free: false }) && TL.visible(a, { user: 1, q: "星" }) && !TL.visible(a, { user: 2 }));
assert.strictEqual(TL.csvCell("=1+1"), "'=1+1"); assert.strictEqual(TL.csvCell('a,"b"'), '"a,""b"""');
for (let i = 0; i < TL.MAX_ROWS + 10; i++) s.add(c(2000 + i, "x"));
assert.strictEqual(s.items.length, TL.MAX_ROWS);
'''


@pytest.mark.skipif(shutil.which("node") is None, reason="node がありません")
def test_page_script(tmp_path):
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", timeline.PAGE.read_text(encoding="utf-8"), re.S)
    assert len(scripts) == 2
    core, ui, test = tmp_path / "core.js", tmp_path / "ui.js", tmp_path / "t.js"
    core.write_text(scripts[0], encoding="utf-8")
    ui.write_text(scripts[1], encoding="utf-8")
    test.write_text(JS, encoding="utf-8")
    for cmd in (["node", "--check", str(ui)], ["node", str(test), str(core)]):
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
        assert r.returncode == 0, r.stderr
