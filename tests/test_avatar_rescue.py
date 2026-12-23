"""オリジナルアバターの画像を、配信していないルームからも保存する。"""

import json
import urllib.error
from io import BytesIO

from showroom_keeper import avatar_rescue, research, sweep
from showroom_keeper.config import Config
from showroom_keeper.research_store import Store
from showroom_keeper.web import StatusCache, start_admin

# 1x1 の PNG
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)
URL = "https://static.showroom-live.com/image/avatar/42.png?v=1"
NOW = 1_800_000_000.0


def _store(tmp_path):
    store = Store(tmp_path)
    store.upsert_rooms([{"room_id": 7, "key": "room7", "name": "部屋", "live_at": NOW - 40 * 86400}], "live", NOW)
    return store


def test_parse_keeps_only_showroom_avatar_png():
    assert avatar_rescue.parse_avatar_url(URL) == (42, "https://static.showroom-live.com/image/avatar/42.png")
    assert avatar_rescue.parse_avatar_url("https://example.com/image/avatar/42.png") is None
    assert avatar_rescue.parse_avatar_url("https://static.showroom-live.com/image/room/42.png") is None
    profile = {"avatar": {"description": "x", "list": [URL, URL, "https://evil.example/a.png"]}}
    assert avatar_rescue.avatar_urls(profile) == [(42, "https://static.showroom-live.com/image/avatar/42.png")]
    assert avatar_rescue.avatar_urls({"avatar": None}) == []


def test_offline_profile_is_saved_and_kept_after_list_disappears(tmp_path):
    store = _store(tmp_path)
    profile = {"is_onlive": False, "avatar": {"list": [URL]}}
    assert avatar_rescue.note_profile(store, 7, profile, NOW) == 1
    assert avatar_rescue.status(store, tmp_path)["waiting"] == 1
    assert avatar_rescue.save_image(store, tmp_path, 7, 42, PNG, NOW)
    assert avatar_rescue.status(store, tmp_path)["waiting"] == 0
    path = avatar_rescue.image_path(tmp_path, 42)
    assert path.read_bytes() == PNG
    # あとで一覧から消えても、保存した画像は残す
    avatar_rescue.note_profile(store, 7, {"avatar": None}, NOW + 10)
    assert path.exists()
    assert store.one("SELECT saved_at FROM room_avatars WHERE room_id=7 AND avatar_id=42")[0] == NOW
    listed = avatar_rescue.listing(store, room_id=7)
    assert listed["avatars"][0]["src"] == "/avatars/42.png"
    store.close()


def test_step_reads_offline_room_then_downloads_one_image(tmp_path):
    store = _store(tmp_path)
    calls = []

    def get(path):
        calls.append(path)
        assert path == "/api/room/profile?room_id=7"
        return {"is_onlive": False, "avatar": {"list": [URL]}}

    def fetch(url):
        calls.append(url)
        assert url == "https://static.showroom-live.com/image/avatar/42.png"
        return PNG

    assert avatar_rescue.step(store, tmp_path, get, NOW, fetch=fetch).startswith("オリジナルアバター")
    assert avatar_rescue.step(store, tmp_path, get, NOW, fetch=fetch).startswith("オリジナルアバターの画像")
    assert avatar_rescue.image_path(tmp_path, 42).read_bytes() == PNG
    assert avatar_rescue.step(store, tmp_path, get, NOW, fetch=fetch) is None
    store.close()


def test_missing_image_is_not_retried_forever(tmp_path):
    store = _store(tmp_path)
    avatar_rescue.note_profile(store, 7, {"avatar": {"list": [URL]}}, NOW)

    def fetch(url):
        raise urllib.error.HTTPError(url, 404, "gone", hdrs={}, fp=BytesIO())

    avatar_rescue.step(store, tmp_path, lambda p: {}, NOW, fetch=fetch)
    assert store.one("SELECT missing FROM room_avatars WHERE avatar_id=42")[0] == 1
    assert avatar_rescue.next_image(store, NOW) is None
    assert avatar_rescue.status(store, tmp_path)["waiting"] == 0
    store.close()


def test_disk_low_stops_new_images(tmp_path, monkeypatch):
    store = _store(tmp_path)
    avatar_rescue.note_profile(store, 7, {"avatar": {"list": [URL]}}, NOW)
    monkeypatch.setattr(avatar_rescue, "disk_ok", lambda state_dir: False)
    assert avatar_rescue.step(store, tmp_path, lambda p: {}, NOW, fetch=lambda url: PNG) is None
    assert store.meta("avatar_disk_low") is True
    assert not avatar_rescue.image_path(tmp_path, 42).exists()
    store.close()


def test_sweep_avatar_job_uses_profile(tmp_path):
    def get(path):
        if path.startswith("/api/room/profile?room_id=7"):
            return {"room_url_key": "room7", "avatar": {"list": [URL]}}
        return {}

    sw = sweep.Sweeper(tmp_path, collector=research.Collector(tmp_path, get=get, throttle=research.Throttle(0.0, sleep=lambda x: None)),
                       scan=False, fetch_image=lambda url: PNG)
    with Store(tmp_path) as s:
        s.upsert_rooms([{"room_id": 7, "key": "room7", "name": "部屋"}], "live", NOW)
    assert sw._next_avatar(NOW)
    assert sw._next_avatar(NOW)
    assert avatar_rescue.image_path(tmp_path, 42).exists()
    sw.c.close()


def test_fetch_image_goes_through_throttle(monkeypatch):
    seen = []

    def fake_call(get, path, *args, **kwargs):
        seen.append(path)
        return get(path)

    class Resp:
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def geturl(self):
            return "https://static.showroom-live.com/image/avatar/42.png"
        def read(self, n):
            return PNG

    monkeypatch.setattr(avatar_rescue.THROTTLE, "call", fake_call)
    monkeypatch.setattr(avatar_rescue.urllib.request, "urlopen", lambda req, timeout=15: Resp())
    assert avatar_rescue.fetch_image("https://static.showroom-live.com/image/avatar/42.png") == PNG
    assert seen == ["https://static.showroom-live.com/image/avatar/42.png"]


def test_read_saved_rejects_bad_names(tmp_path):
    avatar_rescue.image_path(tmp_path, 42).parent.mkdir(parents=True)
    avatar_rescue.image_path(tmp_path, 42).write_bytes(PNG)
    assert avatar_rescue.read_saved(tmp_path, "42.png") == PNG
    assert avatar_rescue.read_saved(tmp_path, "../42.png") is None
    assert avatar_rescue.read_saved(tmp_path, "42.jpg") is None


def test_admin_serves_saved_avatar(tmp_path):
    store = _store(tmp_path)
    avatar_rescue.note_profile(store, 7, {"avatar": {"list": [URL]}}, NOW)
    avatar_rescue.save_image(store, tmp_path, 7, 42, PNG, NOW)
    store.close()

    class Keeper:
        cfg = Config(rooms=["a"], state_file=tmp_path / "s.json", web_port=0)
        watchers = []
        recorder = None
        started_at = NOW
        browser_state = "停止"
        reloads = 0

        def request_reload(self):
            pass

    server = start_admin(Keeper(), StatusCache(fetcher=lambda key: {"key": key}))
    try:
        import urllib.request
        base = f"http://127.0.0.1:{server.port}"
        with urllib.request.urlopen(base + "/api/avatars?room_id=7", timeout=5) as resp:
            data = json.loads(resp.read().decode())
        assert data["avatars"][0]["avatar_id"] == 42
        with urllib.request.urlopen(base + "/avatars/42.png", timeout=5) as resp:
            assert resp.headers["Content-Type"] == "image/png" and resp.read() == PNG
        try:
            urllib.request.urlopen(base + "/avatars/not-a-png", timeout=5)
            raise AssertionError("変な名前を通してはいけない")
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        server.shutdown()
