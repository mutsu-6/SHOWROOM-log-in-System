import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from showroom_keeper import avatar_bridge as ab

PNG = ab.PNG_MAGIC + b"\x00" * 32
URL_A = "https://static.showroom-live.com/image/avatar/11.png"
URL_B = "https://static.showroom-live.com/image/avatar/22.png"


class Throttle:
    def call(self, get, path, **_kw):
        return get(path)


class Client:
    def __init__(self, *, live=True, owned=None, stars=50, send_ok=True):
        self.live = live
        self.owned = list(owned or [1])
        self.stars = stars
        self.send_ok = send_ok
        self.posts = []
        self.gets = []

    def get(self, path):
        self.gets.append(path)
        if path == "/api/current_user":
            return json.dumps({"is_login": True})
        if path.startswith("/api/users/me/avatars"):
            avatars = [{"avatar_id": i, "room_name": "r"} for i in self.owned]
            return json.dumps({"avatars": avatars, "last_page": 1, "total_entries": len(self.owned)})
        if path == "/api/user/free_gifts":
            return json.dumps({"free_gifts": [{"gift_id": 3000421, "name": "Twinkle star", "num": self.stars}]})
        if path == "/api/live/onlives":
            lives = [{"room_id": 7, "room_url_key": "room7", "live_id": 99}] if self.live else []
            return json.dumps({"onlives": [{"lives": lives}]})
        if path.startswith("/api/room/profile"):
            return json.dumps({
                "is_onlive": self.live,
                "room_url_key": "room7",
                "avatar": {"list": [URL_A, URL_B]},
            })
        if path.startswith("/api/room/status"):
            return json.dumps({"is_live": self.live, "live_id": 99 if self.live else 0, "room_id": 7})
        if path == "/api/csrf_token":
            return json.dumps({"csrf_token": "tok"})
        raise AssertionError(path)

    def post(self, path, form, token):
        self.posts.append((path, dict(form), token))
        if self.send_ok:
            for aid in (11, 22):
                if aid not in self.owned:
                    self.owned.append(aid)
            self.stars -= 1
            return 200, json.dumps({"ok": True})
        return 404, json.dumps({"error": "no"})


def cfg(**kw):
    base = dict(avatar_bridge=True, gift_send=True, gift_free_path="/api/live/gifting_free",
                avatar_bridge_hourly=12, avatar_bridge_keep_stars=20, state_file=Path("state.json"))
    base.update(kw)
    return SimpleNamespace(**base)


def make(tmp_path, client, **kw):
    return ab.AvatarBridge(cfg(**kw), cookies=lambda: [], state_dir=tmp_path, throttle=Throttle(),
                           fetch=lambda _url: PNG, client=client, clock=lambda: 1_800_000_000.0)


def test_parse_and_pick_star():
    assert ab.parse_avatar_url(URL_A)[0] == 11
    assert ab.parse_avatar_url("https://example.com/x.png") is None
    star = ab.pick_star({"free_gifts": [{"gift_id": 1, "name": "other", "num": 3},
                                        {"gift_id": 2, "name": "Twinkle star", "num": 4}]})
    assert star["gift_id"] == 2


def test_live_gift_adds_room_avatars(tmp_path):
    client = Client(owned=[1], stars=50)
    bridge = make(tmp_path, client)
    bridge.step([])
    data = ab.load(tmp_path)
    assert client.posts and client.posts[0][1]["num"] == 1
    assert client.posts[0][1]["gift_id"] == 3000421
    assert 11 in data["owned"] and 22 in data["owned"]
    assert data["gifts"][0]["state"] == "送った"
    assert data["gifts"][0]["gained"] == 2
    assert ab.image_path(tmp_path, 11).is_file()
    page = ab.list_page(tmp_path, filt="owned")
    assert {a["avatar_id"] for a in page["avatars"]} >= {11, 22}


def test_practice_does_not_send(tmp_path):
    client = Client(owned=[1], stars=50)
    bridge = make(tmp_path, client, gift_send=False)
    bridge.step([])
    data = ab.load(tmp_path)
    assert client.posts == []
    assert data["gifts"][0]["state"] == "練習"
    assert 11 not in data["owned"]
    missing = ab.list_page(tmp_path, filt="missing")
    assert {a["avatar_id"] for a in missing["avatars"]} == {11, 22}


def test_offline_saves_images_without_gift(tmp_path):
    client = Client(live=False, owned=[1], stars=50)
    con = sqlite3.connect(tmp_path / "research.db")
    con.execute("CREATE TABLE rooms (room_id INTEGER PRIMARY KEY)")
    con.execute("INSERT INTO rooms(room_id) VALUES (7)")
    con.commit()
    con.close()
    bridge = make(tmp_path, client)
    bridge.step([])
    data = ab.load(tmp_path)
    assert client.posts == []
    assert data["seen"]["11"]["on_list"] is False
    assert ab.image_path(tmp_path, 22).read_bytes().startswith(ab.PNG_MAGIC)
    assert ab.overview(tmp_path, cfg())["not_on_list"] == 2


def test_same_live_is_not_gifted_twice(tmp_path):
    client = Client(owned=[1], stars=50)
    bridge = make(tmp_path, client)
    bridge.step([])
    bridge.step([])
    assert len(client.posts) == 1


def test_keep_stars_skips_send(tmp_path):
    client = Client(owned=[1], stars=20)
    bridge = make(tmp_path, client)
    bridge.step([])
    data = ab.load(tmp_path)
    assert client.posts == []
    assert data["gifts"][0]["state"] == "見送り"


def test_unknown_send_is_not_retried(tmp_path):
    client = Client(owned=[1], stars=50)

    def boom(path, form, token):
        client.posts.append((path, dict(form), token))
        raise TimeoutError("lost")

    client.post = boom
    bridge = make(tmp_path, client)
    bridge.step([])
    bridge.step([])
    data = ab.load(tmp_path)
    assert len(client.posts) == 1
    assert data["gifts"][0]["state"] == "不明"


def test_recover_marks_sending_unknown(tmp_path):
    data = ab.empty_state()
    data["sending"] = {"at": 1, "room_id": 7, "live_id": 99, "state": ab.SENDING}
    ab.save(tmp_path, data)
    assert ab.recover(tmp_path) == 1
    loaded = ab.load(tmp_path)
    assert loaded["sending"] is None
    assert loaded["gifts"][0]["state"] == "不明"
    assert loaded["rooms"]["7"]["gifted_live_id"] == 99


def test_disabled_bridge_does_nothing(tmp_path):
    client = Client()
    bridge = make(tmp_path, client, avatar_bridge=False)
    bridge.step([])
    assert client.gets == []
    assert client.posts == []
