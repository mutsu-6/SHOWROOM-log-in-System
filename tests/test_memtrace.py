import threading
import time
from datetime import datetime

from showroom_keeper import memory, memtrace
from showroom_keeper.status import JST

_kept = []


def _at(hour):
    return datetime.now(JST).replace(hour=hour, minute=0, second=0, microsecond=0).timestamp()


def test_trace_names_the_line_that_keeps_things(tmp_path):
    """測っている間に作られ、終わりにまだ残っているものを、作った行ごとに数えてファイルに残す。"""
    stop = threading.Event()

    def leak():
        while not stop.is_set():
            _kept.extend({"n": i} for i in range(200))  # ため込む行
            time.sleep(0.02)

    th = threading.Thread(target=leak, daemon=True)
    th.start()
    try:
        out = memtrace.run(tmp_path, window=1.0, poll=0.2)
    finally:
        stop.set()
        th.join()
        _kept.clear()
    assert "error" not in out and out["kept_mb"] > 0 and out["stopped"] is None
    assert out["top"][0]["where"].startswith("test_memtrace.py:")
    grow = out["growing"]
    assert grow and grow[0]["where"].startswith("test_memtrace.py:") and len(grow[0]["steps"]) == 2  # どの間でも増えた
    assert memtrace.last(tmp_path)["top"][0]["where"] == out["top"][0]["where"]
    import tracemalloc

    assert not tracemalloc.is_tracing()  # 終われば止める


def test_trace_stops_early_when_memory_gets_tight(tmp_path, monkeypatch):
    monkeypatch.setattr(memory, "free_mb", lambda: 200.0)
    out = memtrace.run(tmp_path, window=5.0, poll=0.1)
    assert out["stopped"].startswith("メモリの空き") and out["seconds"] < 3


def test_trace_starts_only_when_it_is_safe(tmp_path, monkeypatch):
    monkeypatch.setattr(memory, "free_mb", lambda: 1000.0)
    assert memtrace.due(tmp_path, _at(14)) is None
    assert memtrace.due(tmp_path, _at(21)) == "時間の外"
    monkeypatch.setattr(memory, "free_mb", lambda: 300.0)
    assert memtrace.due(tmp_path, _at(14)) == "メモリの空きが少ない"
    monkeypatch.setattr(memory, "free_mb", lambda: 1000.0)
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / memtrace.FILE).write_text('{"at": %f}' % _at(13))
    assert memtrace.due(tmp_path, _at(14)) == "前の測定から間がない"
    assert not memtrace.maybe_start(tmp_path, _at(14))


def test_growing_keeps_only_lines_that_grew_in_every_step():
    diffs = [{"a.py:1": (10, 1000), "b.py:2": (5, 500), "c.py:3": (-3, -300)},
             {"a.py:1": (12, 1200), "b.py:2": (-5, -500), "c.py:3": (3, 300)}]
    assert [r["where"] for r in memtrace._growing(diffs)] == ["a.py:1"]
    assert memtrace._growing(diffs[:1]) == []
