import pytest

from showroom_keeper import keeper

REAL_GIFT_UPDATES = keeper.Keeper._gift_updates
REAL_RESEARCH_UPDATES = keeper.Keeper._research_updates


@pytest.fixture(autouse=True)
def no_gift_updates(monkeypatch):
    """keeper を動かすテストで、起動時のギフトの一覧の取得と情報収集 (SHOWROOM への問い合わせ) をしない。"""
    async def idle(self):
        return None

    monkeypatch.setattr(keeper.Keeper, "_gift_updates", idle)
    monkeypatch.setattr(keeper.Keeper, "_research_updates", idle)
    monkeypatch.setattr(keeper.Keeper, "_backup_updates", idle)
    from showroom_keeper import onlives

    onlives.clear()  # 配信中の一覧の使い回しを、前のテストから持ち込まない
    from showroom_keeper import research

    # 分析の土台は、テストではこのプロセスの中で数える (別のプロセスでは、テストで差し替えたものが見えないため)。
    # 別のプロセスで数えるテストは test_research.py にある
    monkeypatch.setattr(research, "BASE_IN_CHILD", False)
    from showroom_keeper import memtrace

    monkeypatch.setattr(memtrace, "ENABLED", False)  # メモリの測定 (10 分) をテストの中で始めない
    from showroom_keeper import memory

    # テストを動かす機械のメモリの空きで、重い集計の後回しが変わらないようにする (後回しは、それを確かめるテストで決める)
    monkeypatch.setattr(memory, "free_mb", lambda: None)
    from showroom_keeper import catchup

    # ページを開く時の書き足しは裏の仕事に頼むが、テストではその場で足し終えてから確かめる (裏の仕事は test_catchup で確かめる)
    monkeypatch.setattr(catchup, "WAIT", True)
    from showroom_keeper import room_parts

    # ルームのページの部品を保存しない (保存すると、あとから足したデータがページに出なくなる。保存はそれを確かめるテストで)
    monkeypatch.setattr(room_parts, "SAVE", False)
    from showroom_keeper import packed

    # 記録のファイルの古い月を .gz にしまう裏の仕事を、ほかのテストの途中で動かさない (しまうのは test_packed で確かめる)
    monkeypatch.setattr(packed, "soon", lambda *a, **k: False)
    monkeypatch.setattr(packed, "start", lambda *a, **k: None)
