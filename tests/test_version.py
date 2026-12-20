from showroom_keeper import version


def test_version_info(tmp_path):
    path, latest = tmp_path / "VERSION", tmp_path / "LATEST"
    # どちらのファイルも無ければ、分からない
    assert version.info(path, latest) == {"current": None, "latest": None, "outdated": None}
    path.write_text("1234567 2026-10-16 12:00:00 +0900\n", encoding="utf-8")
    # LATEST が無ければ (自動の更新がまだ書いていなければ)、更新が残っているかは決めない
    assert version.info(path, latest)["outdated"] is None
    latest.write_text("abcdef1 2026-10-17 03:00:00 +0000\n", encoding="utf-8")
    r = version.info(path, latest)
    assert r["outdated"] is True and r["latest"] == {"commit": "abcdef1", "date": "2026-10-17 03:00:00 +0000"}
    path.write_text("abcdef1 2026-10-17 03:00:00 +0000\n", encoding="utf-8")
    assert version.info(path, latest)["outdated"] is False
    assert version.current(path) == {"commit": "abcdef1", "date": "2026-10-17 03:00:00 +0000"}


def test_version_does_not_ask_github(tmp_path, monkeypatch):
    # リポジトリを非公開にしても動くよう、外には問い合わせない
    import urllib.request

    def boom(*a, **k):
        raise AssertionError("GitHub に問い合わせた")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    (tmp_path / "VERSION").write_text("aaaaaaa 2026-12-20\n", encoding="utf-8")
    (tmp_path / "LATEST").write_text("aaaaaaa 2026-12-20\n", encoding="utf-8")
    assert version.info(tmp_path / "VERSION", tmp_path / "LATEST")["outdated"] is False
