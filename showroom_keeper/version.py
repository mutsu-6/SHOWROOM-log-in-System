"""動いている版と、テストの通った最新の版 (管理画面で「更新が残っていないか」を見るため)。

動いている版は、tools/update.sh が作り直す前に showroom_keeper/VERSION に書く (コミットの番号と日時)。
テストの通った最新の版は、tools/auto-update.sh が GitHub の ci-passed ブランチを取るたびに showroom_keeper/LATEST に書く
(VERSION と同じ 1 行)。リポジトリを非公開にしても読めるよう、ここからは GitHub に問い合わせない (2026-12-20)。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

VERSION_FILE = Path(__file__).with_name("VERSION")
LATEST_FILE = Path(__file__).with_name("LATEST")


def current(path: Path = VERSION_FILE) -> dict[str, Any] | None:
    """VERSION か LATEST の 1 行 {commit, date}。ファイルが無ければ (書かれていなければ) None。"""
    try:
        commit, _, date = path.read_text(encoding="utf-8").strip().partition(" ")
    except OSError:
        return None
    return {"commit": commit[:12], "date": date or None} if commit else None


def info(path: Path = VERSION_FILE, latest_path: Path = LATEST_FILE) -> dict[str, Any]:
    """{current, latest, outdated}。outdated は、どちらかが分からない時 None。"""
    cur, latest = current(path), current(latest_path)
    outdated = None if not cur or not latest else cur["commit"][:7] != latest["commit"][:7]
    return {"current": cur, "latest": latest, "outdated": outdated}
