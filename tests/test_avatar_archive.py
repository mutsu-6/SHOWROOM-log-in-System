import hashlib
import json
import urllib.error

from showroom_keeper import avatar_archive

NOW = 1_800_000_000.0
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)

PROFILE = """<html><body>
<img src="/image/avatar/11.png"><img src="https://static.showroom-live.com/image/avatar/12.png">
<img src="/image/avatar/11.png">
</body></html>"""


class FakeNet:
    def __init__(self, pages):
        self.pages = pages
        self.asked = []

    def text(self, url):
        self.asked.append(url)
        return self._get(url, binary=False)

    def raw(self, url):
        self.asked.append(url)
        return self._get(url, binary=True)

    def _get(self, url, binary):
        hits = [(key, value) for key, value in self.pages.items() if key in url]
        if "showNumPages=true" in url:
            numbered = [item for item in hits if "showNumPages" in item[0]]
            if numbered:
                hits = numbered
        if hits:
            key, value = max(hits, key=lambda item: len(item[0]))
            if isinstance(value, Exception):
                raise value
            if binary:
                return value if isinstance(value, (bytes, bytearray)) else str(value).encode("latin1")
            return value if isinstance(value, str) else value.decode("latin1")
        raise urllib.error.HTTPError(url, 404, "missing", {}, None)


def collector(tmp_path, pages, disk=10 << 30):
    pages = dict(pages)
    pages.setdefault("page=1", "")
    fake = FakeNet(pages)
    c = avatar_archive.AvatarArchive(
        tmp_path, fetch_text=fake.text, fetch_bytes=fake.raw, archive_get=fake.text,
        cdn_get=fake.raw, clock=lambda: NOW, disk_free=lambda: disk)
    return c, fake


def run(c, n=40):
    for _ in range(n):
        if not c.step():
            return


def test_parse_urls_and_page():
    assert avatar_archive.parse_profile_url(
        "https://www.showroom-live.com/room/profile?room_id=42&dialog=1") == 42
    assert avatar_archive.parse_profile_url("https://www.showroom-live.com/event/moko") is None
    assert avatar_archive.parse_image_url("https://static.showroom-live.com/image/avatar/11.png") == 11
    assert avatar_archive.parse_image_url("https://example.com/image/avatar/11.png") is None
    assert avatar_archive.avatar_ids(PROFILE) == [11, 12]


def test_recovers_profile_avatars_from_cdn(tmp_path):
    c, fake = collector(tmp_path, {
        "url=showroom-live.com/room/profile*&fl=timestamp,original&filter=statuscode:200&page=0":
            "20200102000000 https://www.showroom-live.com/room/profile?room_id=42\n",
        "url=static.showroom-live.com/image/avatar/*&fl=timestamp,original&filter=statuscode:200&page=0": "",
        "20200102000000id_/https://www.showroom-live.com/room/profile?room_id=42": PROFILE,
        "https://static.showroom-live.com/image/avatar/11.png": PNG,
        "https://static.showroom-live.com/image/avatar/12.png": PNG,
    })
    run(c)
    st = c.status()
    c.close()
    assert st["pages"] == 1 and st["pages_done"] == 1
    assert st["saved"] == 2 and st["waiting"] == 0
    for avatar_id in (11, 12):
        path = avatar_archive.image_path(tmp_path, avatar_id)
        assert path.read_bytes() == PNG
    db = avatar_archive.AvatarArchive(tmp_path)
    rows = {r["avatar_id"]: dict(r) for r in db.db.execute("SELECT * FROM avatars")}
    db.close()
    assert rows[11]["room_id"] == 42 and rows[11]["source"] == "cdn"
    assert rows[11]["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert not any("www.showroom-live.com/api/" in u for u in fake.asked)


def test_falls_back_to_archive_image(tmp_path):
    c, fake = collector(tmp_path, {
        "url=showroom-live.com/room/profile*&fl=timestamp,original&filter=statuscode:200&page=0":
            "20200102000000 https://www.showroom-live.com/room/profile?room_id=7\n",
        "url=static.showroom-live.com/image/avatar/*&fl=timestamp,original&filter=statuscode:200&page=0": "",
        "room/profile?room_id=7": '<img src="/image/avatar/99.png">',
        "web/20200102000000id_/https://static.showroom-live.com/image/avatar/99.png": PNG,
        "https://static.showroom-live.com/image/avatar/99.png": urllib.error.HTTPError(
            "https://static.showroom-live.com/image/avatar/99.png", 404, "missing", {}, None),
    })
    run(c)
    row = dict(c.db.execute("SELECT * FROM avatars WHERE avatar_id=99").fetchone())
    c.close()
    assert row["saved_at"] == NOW and row["source"] == "archive"
    assert avatar_archive.image_path(tmp_path, 99).read_bytes() == PNG


def test_saved_image_is_kept(tmp_path):
    path = avatar_archive.image_path(tmp_path, 11)
    path.parent.mkdir(parents=True)
    path.write_bytes(PNG)
    c, fake = collector(tmp_path, {
        "url=showroom-live.com/room/profile*&fl=timestamp,original&filter=statuscode:200&page=0":
            "20200102000000 https://www.showroom-live.com/room/profile?room_id=42\n",
        "url=static.showroom-live.com/image/avatar/*&fl=timestamp,original&filter=statuscode:200&page=0": "",
        "room/profile?room_id=42": PROFILE,
        "https://static.showroom-live.com/image/avatar/12.png": PNG,
    })
    run(c)
    asked_11 = [u for u in fake.asked if u.endswith("/image/avatar/11.png")]
    c.close()
    assert path.read_bytes() == PNG
    assert asked_11 == []


def test_low_disk_does_not_add_images(tmp_path):
    c, _ = collector(tmp_path, {
        "url=showroom-live.com/room/profile*&fl=timestamp,original&filter=statuscode:200&page=0":
            "20200102000000 https://www.showroom-live.com/room/profile?room_id=42\n",
        "url=static.showroom-live.com/image/avatar/*&fl=timestamp,original&filter=statuscode:200&page=0": "",
        "room/profile?room_id=42": PROFILE,
        "https://static.showroom-live.com/image/avatar/11.png": PNG,
        "https://static.showroom-live.com/image/avatar/12.png": PNG,
    }, disk=1 << 30)
    run(c)
    st = c.status()
    c.close()
    assert st["pages_done"] == 1
    assert st["saved"] == 0 and st["waiting"] == 2
    assert not avatar_archive.image_path(tmp_path, 11).exists()


def test_saves_found_images_before_reading_every_page(tmp_path):
    c, _ = collector(tmp_path, {
        "url=showroom-live.com/room/profile*&fl=timestamp,original&filter=statuscode:200&page=0":
            "20200102000000 https://www.showroom-live.com/room/profile?room_id=42\n"
            "20200102000000 https://www.showroom-live.com/room/profile?room_id=43\n",
        "url=static.showroom-live.com/image/avatar/*&fl=timestamp,original&filter=statuscode:200&page=0": "",
        "room/profile?room_id=42": PROFILE,
        "room/profile?room_id=43": '<img src="/image/avatar/13.png">',
        "https://static.showroom-live.com/image/avatar/11.png": PNG,
        "https://static.showroom-live.com/image/avatar/12.png": PNG,
        "https://static.showroom-live.com/image/avatar/13.png": PNG,
    })
    # 一覧 1 ページと、最初のプロフィール 1 枚まで進める
    for _ in range(3):
        assert c.step()
    assert c.status()["pages_done"] == 1
    assert c.step()  # 見つけた画像を、残りのページより先に保存する
    st = c.status()
    c.close()
    assert st["saved"] >= 1
    assert st["pages_done"] == 1


def test_image_index_recovers_avatar_without_profile(tmp_path):
    c, _ = collector(tmp_path, {
        "url=showroom-live.com/room/profile*&fl=timestamp,original&filter=statuscode:200&page=0": "",
        "url=static.showroom-live.com/image/avatar/*&fl=timestamp,original&filter=statuscode:200&page=0":
            "20200103000000 https://static.showroom-live.com/image/avatar/55.png\n",
        "https://static.showroom-live.com/image/avatar/55.png": PNG,
    })
    run(c)
    row = dict(c.db.execute("SELECT * FROM avatars WHERE avatar_id=55").fetchone())
    c.close()
    assert row["room_id"] is None and row["source"] == "cdn" and row["saved_at"] == NOW
