import ast
import json
import subprocess
import sys
import urllib.error
from pathlib import Path

from showroom_keeper import entrance_service as es
from showroom_keeper.api import RoomStatus

ROOT = Path(__file__).resolve().parents[1]


class Resp:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body.encode()


class FakeOpener:
    """Account の問い合わせを記録する。answers は path の始まり → 応答 (文字列か例外か、それを返す関数)。"""

    def __init__(self, answers):
        self.answers = answers
        self.asked = []

    def open(self, req, timeout=None):
        path = req.full_url.replace("https://www.showroom-live.com", "")
        self.asked.append((req.get_method(), path, req.data))
        for prefix, answer in self.answers.items():
            if path.startswith(prefix):
                answer = answer() if callable(answer) else answer
                if isinstance(answer, Exception):
                    raise answer
                return Resp(answer)
        return Resp("{}")


def live(key, live_id, room_id):
    return RoomStatus(key, room_id, key, is_live=True, live_id=live_id)


def settings(tmp_path, **kw):
    base = dict(state_dir=tmp_path / "own", account_id="id", password="pw")
    base.update(kw)
    return es.Settings(**base)


def service(tmp_path, answers, lives=(), **kw):
    s = settings(tmp_path, **kw)
    opener = FakeOpener(answers)
    sent = []
    now = [1000.0]
    svc = es.EntranceService(s, account=es.Account(s.state_dir / es.LOGIN_FILE, opener=opener),
                             fetch=lambda: list(lives), alert=lambda url, text: sent.append((url, text)),
                             clock=lambda: now[0])
    svc.entrance._clock = lambda: now[0]
    return svc, opener, sent, now


def test_runs_without_browser_or_yaml():
    # 無料の小さなサーバーに置けるよう、Playwright も yaml も読み込まない
    code = ("import sys, showroom_keeper.entrance_service; "
            "bad = [m for m in ('playwright', 'yaml') if m in sys.modules]; "
            "print(sorted(m for m in sys.modules if m.startswith('showroom_keeper'))); sys.exit(1 if bad else 0)")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr


def test_dockerfile_copies_every_module_it_imports():
    # 入れ物に入れるファイル (entrance/Dockerfile の COPY) が、読み込むファイルをすべて含むか
    copied = set()
    for line in (ROOT / "entrance" / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ").splitlines():
        if line.startswith("COPY"):
            copied |= {Path(p).name for p in line.split()[1:-1]}
    need, todo = {"__init__.py"}, ["entrance_service"]
    while todo:
        name = todo.pop()
        need.add(f"{name}.py")
        tree = ast.parse((ROOT / "showroom_keeper" / f"{name}.py").read_text(encoding="utf-8"))
        for node in tree.body:  # 関数の中で読み込むもの (本体だけで使う所) は入れ物では動かさない
            if isinstance(node, ast.ImportFrom) and node.level == 1 and f"{node.module}.py" not in need:
                todo.append(node.module)
    assert need <= copied, need - copied


def test_settings_from_env(tmp_path):
    s = es.Settings.from_env({"SHOWROOM_ENTRANCE_DIR": str(tmp_path), "SHOWROOM_ACCOUNT_ID": "a", "SHOWROOM_PASSWORD": "p",
                              "SHOWROOM_ENTRANCE_SKIP": "r1, r2", "SHOWROOM_NO_VISIT_ROOMS": "r3",
                              "SHOWROOM_LOGIN_CHECK_INTERVAL": "10"})
    assert s.state_dir == tmp_path and s.can_login and s.skip == ["r1", "r2", "r3"]
    assert s.login_check == 600.0 and s.interval == 60.0 and s.seed_dir is None and s.alert_url is None
    assert not es.Settings.from_env({}).can_login


def test_cookies_survive_restart_and_file_is_private(tmp_path):
    path = tmp_path / es.LOGIN_FILE
    a = es.Account(path)
    a.set("sr_id", "abc", ".showroom-live.com", secure=True)
    a.set("other", "x", "example.com")
    a.save()
    assert path.stat().st_mode & 0o777 == 0o600
    b = es.Account(path)
    assert b.load()
    # SHOWROOM の Cookie だけを、entrance.Session に渡す形で持つ
    assert [(c["name"], c["value"], c["domain"]) for c in b.cookies()] == [("sr_id", "abc", ".showroom-live.com")]


def test_seed_copies_main_login_and_records_only_once(tmp_path):
    seed_dir = tmp_path / "main"
    seed_dir.mkdir()
    (seed_dir / "storage_state.json").write_text(json.dumps({"cookies": [
        {"name": "sr_id", "value": "abc", "domain": ".showroom-live.com", "path": "/", "expires": -1},
        {"name": "old", "value": "x", "domain": ".showroom-live.com", "path": "/", "expires": 1},  # 期限切れ
        {"name": "g", "value": "y", "domain": ".google.com", "path": "/"}]}))
    (seed_dir / "entered.json").write_text('{"room": 5}')
    (seed_dir / "entrance_uuid.json").write_text('{"uuid": "u1"}')
    s = settings(tmp_path, seed_dir=seed_dir)
    a = es.Account(s.state_dir / es.LOGIN_FILE)
    assert es.seed(s, a) == ["ログイン状態", "entered.json", "entrance_uuid.json"]
    assert [c["name"] for c in a.cookies()] == ["sr_id"]
    assert json.loads((s.state_dir / "entrance_uuid.json").read_text()) == {"uuid": "u1"}
    # 2 回目からは自分の記録を使う (本体のログイン状態で上書きしない)
    (seed_dir / "entered.json").write_text('{"room": 6}')
    assert es.seed(s, es.Account(s.state_dir / es.LOGIN_FILE)) == []
    assert json.loads((s.state_dir / "entered.json").read_text()) == {"room": 5}


def test_seed_without_main_server_does_nothing(tmp_path):
    s = settings(tmp_path, seed_dir=tmp_path / "missing")
    assert es.seed(s, es.Account(s.state_dir / es.LOGIN_FILE)) == []


async def test_checks_login_in_a_room_already_entered(tmp_path):
    svc, opener, _, now = service(tmp_path, {"/api/live/current_user": '{"is_login": true}'})
    svc.entrance.lives = [live("a", 1, 11), live("b", 2, 22)]
    svc.entrance.entered = {"b": 2}
    await svc.login_step()
    # 確かめると観客席に並ぶので、もう入室したルームで確かめる
    assert opener.asked == [("GET", "/api/live/current_user?room_id=22", None)]
    assert svc.login_state is True
    # 次は 2 時間後
    now[0] += 3600
    await svc.login_step()
    assert len(opener.asked) == 1
    now[0] += 3600
    await svc.login_step()
    assert len(opener.asked) == 2


async def test_relogins_when_session_expired(tmp_path):
    state = {"login": False}
    svc, opener, _, _ = service(tmp_path, {
        "/api/live/current_user": lambda: json.dumps({"is_login": state["login"]}),
        "/api/csrf_token": '{"csrf_token": "t"}',
        "/user/login": lambda: (state.update(login=True), '{"ok": 1}')[1]})
    svc.entrance.lives = [live("a", 1, 11)]
    await svc.login_step()
    assert [p for _, p, _ in opener.asked] == ["/api/live/current_user?room_id=11", "/api/csrf_token", "/user/login",
                                               "/api/live/current_user?room_id=11"]
    assert b"account_id=id" in opener.asked[2][2] and b"csrf_token=t" in opener.asked[2][2]
    assert svc.login_state is True and svc.login_error is None and svc.login_at is not None


async def test_401_counts_as_logged_out(tmp_path):
    svc, _, _, _ = service(tmp_path, {
        "/api/live/current_user": urllib.error.HTTPError("u", 401, "Unauthorized", {}, None),
        "/api/csrf_token": '{"csrf_token": "t"}', "/user/login": '{"captcha_url": "x"}'}, account_id=None)
    svc.entrance.lives = [live("a", 1, 11)]
    await svc.login_step()
    assert svc.login_state is False and "SHOWROOM_ACCOUNT_ID" in svc.login_error


async def test_failed_login_backs_off_and_alerts_once(tmp_path):
    svc, opener, sent, now = service(tmp_path, {
        "/api/live/current_user": '{"is_login": false}', "/api/csrf_token": '{"csrf_token": "t"}',
        "/user/login": '{"captcha_url": "x"}'}, alert_url="https://hook")
    svc.entrance.lives = [live("a", 1, 11)]
    await svc.login_step()
    assert "画像認証" in svc.login_error and svc.login_retry_at == now[0] + es.LOGIN_RETRY_FIRST
    await svc.alert_step()
    await svc.alert_step()
    assert len(sent) == 1 and sent[0][0] == "https://hook" and "ログインし直せません" in sent[0][1]
    # 30 分たつまでは、ログインを送り直さない (確かめるのは 5 件失敗が続いた時と 2 時間ごと)
    logins = sum(p == "/user/login" for _, p, _ in opener.asked)
    now[0] += 600
    svc._next_check = 0
    await svc.login_step()
    assert sum(p == "/user/login" for _, p, _ in opener.asked) == logins
    now[0] += es.LOGIN_RETRY_FIRST
    svc._next_check = 0
    await svc.login_step()
    assert sum(p == "/user/login" for _, p, _ in opener.asked) == logins + 1
    assert svc.login_retry_at == now[0] + es.LOGIN_RETRY_FIRST * 2  # 失敗が続くたびに間を倍にする


async def test_rechecks_login_early_when_entries_keep_failing(tmp_path):
    svc, opener, _, now = service(tmp_path, {"/api/live/current_user": '{"is_login": true}'})
    svc.entrance.lives = [live("a", 1, 11)]
    await svc.login_step()
    svc.entrance.counts["failed"] += es.FAIL_RECHECK
    now[0] += 60
    await svc.login_step()
    assert len(opener.asked) == 1  # 確かめ直しは 10 分あける
    now[0] += es.FAIL_RECHECK_GAP
    await svc.login_step()
    assert len(opener.asked) == 2


async def test_alerts_when_lives_stop_and_when_fixed(tmp_path):
    svc, _, sent, now = service(tmp_path, {}, alert_url="https://hook")
    now[0] += es.LIVES_ALERT + 60
    await svc.alert_step()
    now[0] += 60
    await svc.alert_step()  # 分の数が変わっても、同じ困りごとは知らせ直さない
    assert len(sent) == 1 and "配信中の一覧" in sent[0][1]
    svc.entrance.lives_at = now[0]
    await svc.alert_step()
    assert len(sent) == 2 and "直りました" in sent[1][1]


async def test_status_file_and_check(tmp_path):
    svc, _, _, now = service(tmp_path, {}, lives=[live("a", 1, 11)])
    svc.entrance._sleep = _nosleep
    svc.entrance.entered = {"a": 1}  # 入室済み (問い合わせに行かない)
    await svc.entrance.step()
    svc.write_status()
    data = json.loads((svc.s.state_dir / es.STATUS_FILE).read_text(encoding="utf-8"))
    assert data["lives"] == 1 and data["lives_at"] == now[0] and "this_hour" in data
    ok, text = es.check(svc.s.state_dir, now=data["at"] + 60)
    assert ok and "動いています" in text
    ok, text = es.check(svc.s.state_dir, now=data["at"] + es.STATUS_STALE + 1)
    assert not ok and "止まっています" in text
    assert es.check(tmp_path / "none")[0] is False


async def _nosleep(_):
    return None


def test_skip_follows_main_admin_settings(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    (main / "settings.json").write_text(json.dumps({"rooms": ["view1"], "no_visit_rooms": ["never"]}))
    (main / "storage_state.json").write_text("{}")
    svc, _, _, now = service(tmp_path, {}, seed_dir=main, skip=["fromenv", "view1"])
    t = (main / "storage_state.json").stat().st_mtime
    now[0] = t + 60
    svc.refresh_skip()
    # 行かないルームには入らない。本体が視聴するルームは、.env にあっても席だけ取る
    assert svc.entrance.skip == {"fromenv", "never"} and svc.entrance.seat_only == {"view1"}
    (main / "settings.json").write_text(json.dumps({"rooms": ["view2"], "no_visit_rooms": ["never"]}))
    svc.refresh_skip()
    assert svc.entrance.skip == {"fromenv", "view1", "never"} and svc.entrance.seat_only == {"view2"}
    # 本体が止まったら (ログイン状態が 1 時間保存されていない)、視聴していたルームにもふつうに入室する
    now[0] = t + es.MAIN_ALIVE + 60
    svc.refresh_skip()
    assert svc.entrance.skip == {"fromenv", "view1", "never"} and svc.entrance.seat_only == set()
    assert es.main_rooms(tmp_path / "none") == (set(), set())


async def test_viewed_room_gets_only_a_seat(tmp_path):
    asked = []

    class S:
        uuid = "u1"

        def __init__(self, cookies, uuid=None):
            pass

        def get(self, path, referer=None):
            asked.append(path)
            return '{"is_login": true, "user_id": 5}' if "current_user" in path else '{"ok": 1}'

    svc, _, _, _ = service(tmp_path, {}, lives=[live("view1", 7, 11), live("other", 8, 22)])
    svc.entrance._session = S
    svc.entrance._sleep = _nosleep
    svc.entrance.seat_only = {"view1"}
    await svc.entrance.step()
    # 視聴しているルームは、観客席に並ぶ current_user だけ (訪問のお知らせは本体のブラウザに任せる)。ほかはふつうに入室する
    assert asked[0] == "/api/live/current_user?room_id=11"
    assert asked[1:] == ["/r/other", "/api/live/live_info?room_id=22", "/api/live/current_user?room_id=22",
                         "/api/room/greeting?room_id=22"]
    assert svc.entrance.entered == {"view1": 7, "other": 8}


async def test_room_list_from_repo_file_keeps_last_good_list(tmp_path):
    f = tmp_path / "rooms.json"
    f.write_text(json.dumps({"no_visit_rooms": ["https://www.showroom-live.com/r/never", "plain_key", "bad key!"]}))
    svc, _, sent, now = service(tmp_path, {}, rooms_file=f, skip=["fromenv"], alert_url="https://hook")
    svc.refresh_skip()
    # URL でも、/r/ の後ろだけでもよい。形の違うものは使わない
    assert svc.entrance.skip == {"fromenv", "never", "plain_key"}
    # 壊れた時・読めない時は、前の一覧のまま入室を続ける
    f.write_text("{oops")
    now[0] += es.ROOMS_EVERY
    svc.refresh_skip()
    assert svc.entrance.skip == {"fromenv", "never", "plain_key"} and svc.room_list.error
    # 起動し直しても、最後に読めた一覧を使う
    assert es.RoomList(svc.s).rooms == {"never", "plain_key"}
    # 長く読めない時は知らせる
    now[0] += es.LIVES_ALERT
    svc.entrance.lives_at = now[0]
    await svc.alert_step()
    assert any("行かないルームの一覧" in t for _, t in sent)
    # 直したら次に読む時 (10 分ごと) に効く
    f.write_text(json.dumps({"no_visit_rooms": []}))
    now[0] += es.ROOMS_EVERY
    svc.refresh_skip()
    assert svc.entrance.skip == {"fromenv"} and svc.room_list.error is None


def test_room_list_from_github_uses_token(tmp_path):
    asked = []

    def read(url, token):
        asked.append((url, token))
        return json.dumps({"no_visit_rooms": ["never"]})

    s = settings(tmp_path, rooms_url="https://api.github.com/x", github_token="t")
    rl = es.RoomList(s, read_url=read, clock=lambda: 0.0)
    assert rl.refresh() == {"never"} and asked == [("https://api.github.com/x", "t")]
    rl.refresh()
    assert len(asked) == 1  # 10 分ごと


def test_repo_rooms_file_is_valid():
    # GitHub のサイトで直した時に形を崩したら、ここで分かる (崩れたままの版はサーバーに入らない)
    raw = (ROOT / "entrance" / "rooms.json").read_text(encoding="utf-8")
    rooms = json.loads(raw)["no_visit_rooms"]
    assert len(es.parse_rooms(raw)) == len(set(rooms)), "ルームの書き方が違うものがあります"
