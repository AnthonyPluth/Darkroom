import contextlib
import hashlib
import unittest

from sqlalchemy import insert, select

from darkroom.domain import immich_reconcile as reconcile
from darkroom.domain import backfill, backfill_decisions, pixel_folder
from darkroom.domain.ingest import hold_apply
from darkroom.storage.models import ImmichAsset, ManagedImportIntent, ManagedImportReceipt, MediaItem, Person, Pixel, PixelCopy, Transfer, TransferItem
from tests.test_backfill_actions import row_of
from tests.test_backfill_last_safety import held
from tests.test_backfill_last_actions import unrecorded_phone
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


class PixelPathTests(ReconcileCase):
    def stored_and_pruned(self):
        asset = self.photo()
        self.run_it(queue=reconcile.PixelFolderQueue())
        item = self.world.opened.execute(select(MediaItem).where(MediaItem.sha1 == sha1(asset.data))).scalar_one()
        (copy,) = [row for row in self.copies() if row.item_id == item.id]
        copy.state, copy.pruned_at, copy.placed_at = "pruned", NOW, NOW - 10
        self.world.opened.commit()
        return asset, item, copy

    def moved(self, asset):
        record(self.world.opened, self.world.ids["jo"], self.world.ids["sam"], asset.data)

    def revived(self, copy):
        self.world.opened.expire_all()
        return self.world.opened.get(PixelCopy, copy.id).state

    def pixel(self):
        return self.world.opened.execute(select(Pixel)).scalars().first()

    def test_the_account_change_requeue_revives_a_pruned_copy_only_when_the_photo_was_not_moved(self):
        asset, _, copy = self.stored_and_pruned()
        self.assertEqual(pixel_folder.requeue_unconfirmed(self.world.opened, self.pixel(), None, NOW + 5), 1)
        self.assertEqual(self.revived(copy), "queued")
        copy.state = "pruned"
        self.world.opened.commit()
        self.moved(asset)
        self.assertEqual(pixel_folder.requeue_unconfirmed(self.world.opened, self.pixel(), None, NOW + 6), 0)
        self.assertEqual(self.revived(copy), "pruned")

    def test_requeue_and_new_contents_leave_a_moved_photos_copy_pruned(self):
        asset, item, copy = self.stored_and_pruned()
        self.moved(asset)
        self.assertEqual((pixel_folder.requeue(self.world.opened, item.id, NOW + 5), pixel_folder.requeue_new_contents(self.world.opened, item, NOW + 6)), (0, 0))
        self.assertEqual(self.revived(copy), "pruned")

    def test_requeue_revives_a_copy_that_was_not_moved(self):
        _, item, copy = self.stored_and_pruned()
        self.assertEqual(pixel_folder.requeue(self.world.opened, item.id, NOW + 5), 1)
        self.assertEqual(self.revived(copy), "queued")

    def test_queue_and_queue_managed_queue_nothing_for_a_moved_photo(self):
        asset, item, copy = self.stored_and_pruned()
        self.assertEqual(pixel_folder.queue(self.world.opened, item, NOW + 9000, always_send=True), 1)
        copy.state = "pruned"
        self.world.opened.commit()
        self.moved(asset)
        self.assertEqual(pixel_folder.queue(self.world.opened, item, NOW + 9000, always_send=True), 0)
        self.assertEqual(pixel_folder.queue_managed(self.world.opened, item, 999, NOW + 9000), 0)
        self.assertEqual(self.revived(copy), "pruned")


class HeldBackfillSkipTests(unittest.TestCase):
    def test_a_held_backfill_receipt_of_a_phone_original_that_was_moved_is_not_read_to_be_uploaded(self):
        world, phone = unrecorded_phone(self, in_immich=False)
        backfill_decisions.send_to_immich(world.opened, row_of(world, phone.id).id, None, NOW + 200)
        world.opened.commit()
        held(world)
        world.opened.expire_all()
        receipt = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{phone.id}")).one()
        intent, person = world.opened.get(ManagedImportIntent, receipt.intent_id), world.opened.get(Person, phone.person_id)
        with contextlib.ExitStack() as stack:
            self.assertEqual(hold_apply.backfill_source(world.opened, world.photos, stack, receipt, intent, person).handle.read(), world.data(phone))
        record(world.opened, world.ids["jo"], world.ids["sam"], world.data(phone))
        with contextlib.ExitStack() as stack, self.assertRaises(hold_apply.UnreadableSource):
            hold_apply.backfill_source(world.opened, world.photos, stack, receipt, intent, person)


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
