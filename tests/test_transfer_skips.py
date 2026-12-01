import hashlib
import unittest

from sqlalchemy import insert, select

from darkroom.domain import immich_reconcile as reconcile
from darkroom.storage.models import ImmichAsset, MediaItem, Transfer, TransferItem
from tests.test_immich_reconcile import ReconcileCase
from tests.test_managed_ingest import ManagedWorld

NOW = 1_800_000_000.0
MOMENT = {"taken": "2019:09:04 08:30:15", "offset": "+02:00", "make": "Apple", "model": "iPhone 11"}


def sha1(data):
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def record(opened, source_id, target_id, data, state="trashed"):
    opened.execute(insert(Transfer).values(id=1, source_person_id=source_id, target_person_id=target_id, created_at=NOW, updated_at=NOW))
    opened.execute(insert(TransferItem).values(transfer_id=1, source_person_id=source_id, source_asset_id="a1", source_sha1=sha1(data), state=state,
                                               trash_requested_at=NOW, trashed_at=NOW if state == "trashed" else None, created_at=NOW, updated_at=NOW))
    opened.commit()


class ReconcileSkipTests(ReconcileCase):
    def test_a_moved_photo_is_never_stored_again_even_when_it_is_restored_in_the_source_library(self):
        moved, other = self.photo(), self.photo()
        record(self.world.opened, self.world.ids["jo"], self.world.ids["sam"], moved.data)
        report = self.run_it()
        self.assertEqual((report.stored, report.ignored), (1, 1))
        self.assertEqual(self.rows()[moved.id].status, "ignored")
        self.assertEqual(self.rows()[other.id].status, "stored")
        self.assertEqual(self.world.opened.execute(select(MediaItem.id).where(MediaItem.sha1 == sha1(moved.data))).all(), [])
        moved.trashed = False
        moved.updated_at = "2026-02-01T00:00:00.000Z"
        again = self.run_it(at=NOW + 7200)
        self.assertEqual(again.stored, 0)
        self.assertEqual(self.world.opened.execute(select(MediaItem.id).where(MediaItem.sha1 == sha1(moved.data))).all(), [])

    def test_a_waiting_or_failed_row_is_retried_only_for_a_photo_that_was_not_moved(self):
        moved = self.photo()
        self.world.opened.add(ImmichAsset(person_id=self.world.ids["jo"], asset_id=moved.id, kind="photo", status="waiting", sha1=sha1(moved.data), seen_at=NOW))
        self.world.opened.commit()
        record(self.world.opened, self.world.ids["jo"], self.world.ids["sam"], moved.data, state="trash_requested")
        self.run_it()
        self.assertEqual(self.rows()[moved.id].status, "ignored")
        self.assertEqual(reconcile.transfer_ledger.transferred(self.world.opened, self.world.ids["jo"], sha1(moved.data)), True)


class IngestSkipTests(unittest.TestCase):
    def test_a_takeout_copy_of_a_moved_photo_is_not_uploaded_to_the_owners_library_again(self):
        world = ManagedWorld(self)
        moved = world.scratch_jpeg("moved.jpg", colour=(5, 6, 7), **MOMENT)
        other = world.scratch_jpeg("other.jpg", colour=(7, 6, 5), **MOMENT | {"taken": "2019:09:05 08:30:15"})
        record(world.opened, world.ids["jo"], world.ids["sam"], moved)

        def build(builder):
            builder.photo("IMG_9001.JPG", data=moved, part=0)
            builder.photo("IMG_9002.JPG", data=other, part=0)
        export = world.run_managed(build, parts=1)
        self.assertEqual(world.status(export), ("imported", "done"))
        self.assertEqual([name for name, _ in world.assets()], ["IMG_9002.JPG"])
        self.assertEqual(sorted(world.receipts()), ["IMG_9002.JPG"])
        uploads = [request for request in world.fake.requests() if request == ("POST", "/api/assets")]
        self.assertEqual(len(uploads), 1)


if __name__ == "__main__":
    unittest.main()
