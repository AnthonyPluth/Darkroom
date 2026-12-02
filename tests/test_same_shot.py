import json
import unittest
import uuid
from datetime import UTC, datetime
from unittest import mock

from sqlalchemy import select

from darkroom.domain import alerts, managed_ingest, review, same_shot, same_shot_resolution
from darkroom.domain.ingest import finish_export
from darkroom.domain.managed_upload import Report
from darkroom.storage.models import DedupeDecision, Event, ManagedImportReceipt, ManagedSameShotHold, MediaItem, TakeoutEntry
from tests.fakes.immich import FakeAsset
from tests.import_world import NOW
from tests.test_managed_ingest import OWNER, ManagedWorld, single

INSTANT = 1500000000.0
NAME = "CANARY_NEIGHBOUR_NAME.JPG"


def stamp(seconds=0.0):
    return datetime.fromtimestamp(INSTANT + seconds, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def with_neighbour(world, seconds=0.0, **changes):
    fields = {"name": NAME, "file_created_at": stamp(seconds)}
    fields.update(changes)
    return world.fake.add_asset(FakeAsset(str(uuid.uuid4()), OWNER, b"neighbour bytes " + uuid.uuid4().bytes, **fields))


def holds(world):
    world.opened.expire_all()
    return world.opened.execute(select(ManagedSameShotHold).order_by(ManagedSameShotHold.id)).scalars().all()


class World:
    def photo(self, world, name="IMG_5001.JPG"):
        export = world.create(single(name), parts=1)
        world.ingest_all(export, (1,))
        return export

    def posted(self, world):
        return [call for call in world.fake.requests() if call == ("POST", "/api/assets")]

    def held(self, world, export):
        with mock.patch.object(managed_ingest.managed_metadata, "complete_receipt", return_value=Report("pending", "waiting")):
            world.finish(export)
        receipt = world.opened.execute(select(ManagedImportReceipt)).scalar_one()
        receipt.metadata_hold = same_shot.HOLD
        world.opened.add(ManagedSameShotHold(person_id=world.ids["jo"], owner_id=OWNER, receipt_id=receipt.id, found_at=NOW,
                                             candidates=json.dumps({"schema": 1, "edited": False, "crowded": False, "candidates": [{"asset_id": "a" * 8, "sha1": "b" * 40}]})))
        world.opened.commit()
        return receipt


class NoHoldTests(unittest.TestCase, World):
    def test_a_photo_with_a_different_byte_asset_at_the_same_instant_uploads_like_any_other(self):
        world = ManagedWorld(self)
        neighbour = with_neighbour(world, 0.4)
        export = self.photo(world)
        world.finish(export)
        self.assertEqual(world.receipts(), {"IMG_5001.JPG": ("committed", "created", None)})
        self.assertEqual((holds(world), len(self.posted(world))), ([], 1))
        self.assertEqual(len(world.fake.state.assets), 2)
        self.assertIn(neighbour.id, [asset.id for asset in world.fake.state.assets])
        self.assertNotIn(("POST", "/api/search/metadata"), world.fake.requests())

    def test_a_trashed_or_crowded_neighbourhood_holds_nothing_either(self):
        world = ManagedWorld(self)
        with_neighbour(world, 0.0, trashed=True)
        for second in range(60):
            with_neighbour(world, 0.0 + second / 100)
        world.finish(self.photo(world))
        self.assertEqual((world.receipts(), holds(world)), ({"IMG_5001.JPG": ("committed", "created", None)}, []))


class ReleaseTests(unittest.TestCase, World):
    def test_a_photo_already_held_is_released_and_uploaded_on_the_normal_path_keeping_the_record(self):
        world = ManagedWorld(self)
        export = self.photo(world)
        self.held(world, export)
        world.finish(export)
        finish_export.finish_ready(world.opened, world.settings, NOW + 5, world.tools)
        (hold,) = holds(world)
        self.assertEqual((hold.status, hold.resolved_by, hold.resolved_at is not None), ("upload", None, True))
        self.assertEqual(json.loads(hold.candidates)["candidates"][0]["asset_id"], "a" * 8)
        self.assertEqual(world.receipts(), {"IMG_5001.JPG": ("committed", "created", None)})
        self.assertEqual(len(self.posted(world)), 1)
        events = world.opened.execute(select(Event).where(Event.type == same_shot_resolution.RELEASED_EVENT)).scalars().all()
        self.assertEqual([each.detail for each in events], [f"hold {hold.id} {same_shot_resolution.RELEASED_NOTE}"])

    def test_the_release_is_made_once_and_a_second_pass_changes_nothing(self):
        world = ManagedWorld(self)
        export = self.photo(world)
        self.held(world, export)
        self.assertEqual(same_shot_resolution.release_pending(world.opened, NOW + 1), 1)
        self.assertEqual(same_shot_resolution.release_pending(world.opened, NOW + 2), 0)
        self.assertEqual([(hold.status, hold.resolved_at) for hold in holds(world)], [("upload", NOW + 1)])

    def test_a_hold_whose_receipt_is_no_longer_held_and_unsent_is_left_as_it_is(self):
        world = ManagedWorld(self)
        export = self.photo(world)
        receipt = self.held(world, export)
        receipt.metadata_hold = None
        world.opened.commit()
        self.assertEqual(same_shot_resolution.release_pending(world.opened, NOW + 1), 0)
        self.assertEqual([hold.status for hold in holds(world)], ["pending"])

    def test_an_open_alert_for_held_photos_is_closed_when_the_export_finishes(self):
        world = ManagedWorld(self)
        export = self.photo(world)
        key = f"managed:same_shot:{export.id}:jo"
        alerts.open_alert(world.opened, world.settings, key, "same_shot", f"export {export.id}", alerts.Wording(alerts.TITLES["same_shot"], "1 photo waits for you."),
                          None, NOW, notifier=None, about=alerts.person(world.ids["jo"]))
        world.opened.commit()
        self.assertIsNone(world.alert(key).closed)
        world.finish(export)
        self.assertIsNotNone(world.alert(key).closed)


class ReversalTests(unittest.TestCase, World):
    def waiting(self):
        world = ManagedWorld(self)
        export = self.photo(world)
        self.held(world, export)
        decision = world.opened.execute(select(DedupeDecision)).scalars().first()
        return world, decision

    def test_reversing_the_decision_of_a_held_photo_answers_409_with_a_fixed_reason_until_it_is_resolved(self):
        world, decision = self.waiting()
        with self.assertRaises(review.WrongState) as raised:
            review.reverse(world.opened, decision.id, NOW + 5)
        self.assertEqual(str(raised.exception), same_shot.WAITS_FOR_REVERSAL)
        self.assertIsNone(world.opened.get(DedupeDecision, decision.id).reversed_at)
        hold = holds(world)[0]
        hold.status, hold.resolved_at = "upload", NOW + 6
        world.opened.commit()
        self.assertEqual(review.reverse(world.opened, decision.id, NOW + 7).reversed_at, NOW + 7)

    def test_reassigning_a_photo_whose_import_waits_in_a_hold_answers_409_with_a_fixed_reason(self):
        world, decision = self.waiting()
        entry = world.opened.execute(select(TakeoutEntry).where(TakeoutEntry.decision_id == decision.id)).scalars().first()
        item = MediaItem(person_id=world.ids["jo"], path="jo/google-only/IMG_5001.JPG", sha1="b" * 40, bytes=10, source="takeout", export_id=entry.export_id, indexed_at=NOW)
        world.opened.add(item)
        world.opened.flush()
        self.assertFalse(same_shot.pending_for_item(world.opened, item.id))
        entry.item_id = item.id
        world.opened.commit()
        self.assertTrue(same_shot.pending_for_item(world.opened, item.id))
        with self.assertRaises(review.WrongState) as raised:
            review.reassign(world.opened, world.photos, item.id, world.ids["sam"], NOW + 5, review.FileEffects())
        self.assertEqual(str(raised.exception), same_shot.WAITS_FOR_REASSIGNMENT)
        self.assertNotIn("IMG_", same_shot.WAITS_FOR_REVERSAL + same_shot.WAITS_FOR_REASSIGNMENT)


if __name__ == "__main__":
    unittest.main()
