import unittest
from collections.abc import Callable

from sqlalchemy import event
from sqlalchemy.orm import Session

from darkroom.domain import dedupe, pixel_folder, pixel_source, takeout_copies
from darkroom.domain.ingest import cleanup
from darkroom.storage import db
from darkroom.storage.models import Export, MediaItem, PixelCopy
from tests.shared import on_postgres, own_database


SCANS = r"\b(SCAN|Seq Scan on) (events|pixel_copies|dedupe_decisions)\b"


class LookupIndexTests(unittest.TestCase):
    def setUp(self):
        self.engine = own_database(self)

    def plans(self, read: Callable[[Session], object]) -> list[str]:
        statements: list[tuple[str, object]] = []
        listen = lambda connection, cursor, statement, parameters, context, many: statements.append((statement, parameters))
        event.listen(self.engine, "before_cursor_execute", listen)
        try:
            with db.session(self.engine) as opened:
                read(opened)
        finally:
            event.remove(self.engine, "before_cursor_execute", listen)
        found = []
        with self.engine.connect() as connection:
            if on_postgres():
                connection.exec_driver_sql("SET enable_seqscan = off")
            explain = "EXPLAIN" if on_postgres() else "EXPLAIN QUERY PLAN"
            for statement, parameters in statements:
                if statement.lstrip().upper().startswith("SELECT"):
                    found.append(" / ".join(str(row[-1]) for row in connection.exec_driver_sql(f"{explain} {statement}", parameters).all()))
        return found

    def assert_searched(self, read: Callable[[Session], object], index: str):
        plans = self.plans(read)
        self.assertTrue(any(index in plan for plan in plans), plans)
        for plan in plans:
            self.assertNotRegex(plan, SCANS)

    def test_an_event_about_one_subject_is_found_through_its_index(self):
        self.assert_searched(lambda opened: cleanup.holds_verified(opened, Export(id=7)), "ix_events_subject_type")
        self.assert_searched(lambda opened: pixel_folder.held_since(opened, PixelCopy(id=3, pixel_id=1)), "ix_events_subject_type")

    def test_the_copies_and_decisions_of_one_photo_are_found_through_their_indexes(self):
        self.assert_searched(lambda opened: pixel_source.still_sending(opened, 5), "ix_pixel_copies_item")
        self.assert_searched(lambda opened: takeout_copies.decisions_of(opened, MediaItem(id=5)), "ix_dedupe_decisions_takeout_item")
        self.assert_searched(lambda opened: dedupe.confirming(opened, 5, 1), "ix_dedupe_decisions_matched_item")


if __name__ == "__main__":
    unittest.main()
