import unittest

from sqlalchemy import event

from darkroom.domain import transfer_engine
from tests.test_transfer_engine import NO_PAUSE, NOW, UNHURRIED, TransferWorld

MOST_FOR_A_PHOTO = (26, 14)
MOST_FOR_A_LIVE_PHOTO = (42, 19)


class Commits:
    def __init__(self, engine):
        self.engine, self.count, self.writing, self.wrote = engine, 0, 0, False

    def __enter__(self):
        event.listen(self.engine, "commit", self.seen)
        event.listen(self.engine, "before_cursor_execute", self.statement)
        return self

    def __exit__(self, *exc):
        event.remove(self.engine, "commit", self.seen)
        event.remove(self.engine, "before_cursor_execute", self.statement)

    def statement(self, connection, cursor, text, *args):
        if text.lstrip().split(None, 1)[0].upper() in ("INSERT", "UPDATE", "DELETE"):
            self.wrote = True

    def seen(self, connection):
        self.count += 1
        self.writing += self.wrote
        self.wrote = False


class CostTests(TransferWorld):
    def moved(self, source):
        self.plan(source)
        with Commits(self.engine) as counted:
            transfer_engine.run_all(self.opened, self.settings, NOW, self.client, NO_PAUSE, budget=UNHURRIED)
        self.assertEqual(self.states(), ["trashed"])
        return counted.count, counted.writing

    def within(self, found, most):
        self.assertLessEqual(found[0], most[0])
        self.assertLessEqual(found[1], most[1])

    def test_moving_a_photo_costs_no_more_commits_and_writing_commits_than_recorded(self):
        self.within(self.moved(self.photo()), MOST_FOR_A_PHOTO)

    def test_moving_a_live_photo_costs_no_more_commits_and_writing_commits_than_recorded(self):
        self.within(self.moved(self.live()[0]), MOST_FOR_A_LIVE_PHOTO)


if __name__ == "__main__":
    unittest.main()
