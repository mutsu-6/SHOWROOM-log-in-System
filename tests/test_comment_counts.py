from showroom_keeper import comment_counts


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_done_forgets_saved_counts_and_reads_them_again(tmp_path):
    clock = Clock()
    c = comment_counts.CommentCounter(tmp_path, clock=clock)
    c.start("room1", 1)
    c.feed("room1", 1, {"t": 1, "u": 5, "cm": "hi"})
    c.flush("room1")
    assert "room1" in c._saved
    c.done("room1")
    assert "room1" not in c._saved
    # 同じ配信にまたつながったら、ファイルから読み直して続きを数える (一部だけの印)
    c.start("room2", 9)
    c.feed("room1", 1, {"t": 1, "u": 6, "cm": "yo"})
    c.flush("room1")
    lives = comment_counts.load(tmp_path, "room1")
    assert [x["comments"] for x in lives] == [2]


def test_done_keeps_counts_not_written_yet(tmp_path):
    clock = Clock()
    c = comment_counts.CommentCounter(tmp_path, clock=clock)
    c.start("room1", 1)
    c.flush("room1")
    c.feed("room1", 1, {"t": 1, "u": 5, "cm": "hi"})  # 60 秒たっていないので、まだ書いていない
    c.done("room1")
    assert "room1" in c._saved


def test_old_lives_of_other_rooms_are_forgotten(tmp_path):
    clock = Clock()
    c = comment_counts.CommentCounter(tmp_path, clock=clock)
    c.start("old", 1)
    c.feed("old", 1, {"t": 1, "u": 5, "cm": "hi"})
    c.flush("old")
    clock.t += comment_counts.FORGET_AFTER + 60
    c.start("new", 2)
    c.feed("new", 2, {"t": 1, "u": 6, "cm": "hi"})
    c.flush("new")
    assert ("old", 1) not in c._lives and ("old", 1) not in c._users
    assert ("new", 2) in c._lives
