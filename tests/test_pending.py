"""Placeholders remembered across a restart."""

from src.storage.database import Database
from src.storage.pending import PendingReplies


def test_what_was_added_and_not_removed_is_left_over(tmp_path):
    pending = PendingReplies(Database.local(tmp_path / "p.db"))
    pending.add(-100, 1)
    pending.add(-100, 2)
    pending.add(5, 3)
    pending.remove(-100, 2)
    assert sorted(pending.take_all()) == [(-100, 1), (5, 3)]


def test_taking_them_forgets_them(tmp_path):
    pending = PendingReplies(Database.local(tmp_path / "p.db"))
    pending.add(-100, 1)
    pending.take_all()
    assert pending.take_all() == []


def test_they_survive_the_process(tmp_path):
    """The whole point: the next process must see what the last one left."""
    first = PendingReplies(Database.local(tmp_path / "p.db"))
    first.add(-100, 7)
    first.close()
    assert PendingReplies(Database.local(tmp_path / "p.db")).take_all() == [(-100, 7)]


def test_no_database_means_nothing_to_clean_up():
    pending = PendingReplies(None)
    pending.add(-100, 1)
    pending.remove(-100, 1)
    assert pending.take_all() == []
