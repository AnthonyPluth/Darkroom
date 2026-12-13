import unittest
from collections import Counter

from sqlalchemy import delete, select, update

from darkroom.domain import backfill, backfill_decisions, exceptions
from darkroom.storage.models import (Alert, Export, ImmichAsset, ManagedBackfillItem, ManagedCompound, ManagedCompoundMember, ManagedImportIntent, MediaItem)
from tests.import_world import NOW
from tests.test_backfill import NO_PAUSE, OWNER, BackfillWorld, single_photo
from tests.test_backfill_actions import PHOTO, row_of
from tests.test_backfill_live_choices import drained

STILL, VIDEO, SINGLE = "IMG_4001.JPG", "MVI_4002.MOV", "IMG_5001.JPG"
TAKEN = 1_560_000_000


def timed_halves(builder):
    builder.photo(STILL, taken=TAKEN, part=0)
    builder.add(VIDEO, builder.video_bytes(), "Photos from 2019", 0, "json", None, None, "", taken=TAKEN)
    builder.photo(SINGLE, gps=(45.4, 12.3), part=0)


def left(world):
    world.opened.expire_all()
    return set(world.names(world.opened.scalars(select(MediaItem.id).where(*backfill.left_to_do(world.jo())))))


def listed(world, row_id):
    world.opened.expire_all()
    found = exceptions.backfill_items().subquery("found")
    state = world.opened.scalar(select(found.c.state).where(found.c.id == row_id))
    actions = exceptions.backfill_rows(world.opened, [row_id], NOW + 500)[row_id]["actions"] if state is not None else None
    return state, actions


def needs_you_alert(world):
    world.opened.expire_all()
    return [alert.message for alert in world.opened.scalars(select(Alert).where(Alert.key.startswith("managed:backfill:"), Alert.key.not_like("%:stuck:%")))]


def unlinked_phone_video(test):
    world = BackfillWorld(test)
    still, video = world.phone_live()
    still_item, video_item = (world.item(f"jo/originals/immich/2024/{name}") for name in (still.name, video.name))
    world.opened.execute(delete(ImmichAsset).where(ImmichAsset.asset_id == still.id))
    world.opened.execute(update(ImmichAsset).where(ImmichAsset.asset_id == video.id).values(linked_asset_id=None))
    world.opened.commit()
    return world, still_item, video_item


class TimeOnlyHalfTests(unittest.TestCase):
    def test_a_half_paired_only_by_time_needs_you_with_the_live_photo_choices_and_is_not_left_or_retried(self):
        world = BackfillWorld.ran(self, timed_halves, 1)[0]
        summary = world.backfill()
        self.assertEqual((summary.mapped, world.report()), (1, {"live_partial": [STILL, VIDEO]}))
        self.assertEqual(left(world), set())
        for name in (STILL, VIDEO):
            with self.subTest(name=name):
                self.assertEqual(listed(world, row_of(world, world.google_only_item(name).id).id), ("needs_you", ["half_alone", "check_again", "leave_out"]))
        self.assertEqual(len(needs_you_alert(world)), 1)
        self.assertIn("2 photos of jo need a look", needs_you_alert(world)[0])
        before = {name: row_of(world, world.google_only_item(name).id).checked_at for name in (STILL, VIDEO)}
        self.assertEqual(world.backfill(at=NOW + 200).handled, 0)
        self.assertEqual({name: row_of(world, world.google_only_item(name).id).checked_at for name in (STILL, VIDEO)}, before)
        self.assertEqual([asset.name for asset in world.fake.state.assets], [SINGLE])

    def test_the_owner_can_send_a_half_paired_only_by_time_alone(self):
        world = BackfillWorld.ran(self, timed_halves, 1)[0]
        world.backfill()
        backfill_decisions.half_alone(world.opened, row_of(world, world.google_only_item(VIDEO).id).id, None, NOW + 250)
        world.opened.commit()
        drained(world)
        self.assertEqual(world.report(), {"live_partial": [STILL]})
        self.assertEqual(sorted((asset.name, asset.live_video_id) for asset in world.fake.state.assets), [(SINGLE, None), (VIDEO, None)])

    def test_a_half_an_earlier_version_left_as_live_photo_moves_to_needs_you_on_the_next_batch(self):
        world = BackfillWorld.ran(self, timed_halves, 1)[0]
        for name in (STILL, VIDEO):
            item = world.google_only_item(name)
            world.opened.add(ManagedBackfillItem(person_id=item.person_id, item_id=item.id, outcome="exception", reason="live_photo", checked_at=NOW, since=NOW))
        world.opened.commit()
        self.assertEqual(left(world), {STILL, VIDEO, SINGLE})
        world.backfill()
        self.assertEqual((world.report(), left(world)), ({"live_partial": [STILL, VIDEO]}, set()))

    def test_the_drain_goes_on_past_halves_paired_only_by_time(self):
        world = BackfillWorld.ran(self, timed_halves, 1)[0]
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        world.opened.commit()
        drain = backfill.Drain(stop=lambda: False, proceed=lambda: True)
        backfill.run_all(world.opened, world.settings, world.photos, NOW + 100, tools=NO_PAUSE, drain=drain, limit=1)
        self.assertEqual(([asset.name for asset in world.fake.state.assets], world.report(), left(world)), ([SINGLE], {"live_partial": [STILL, VIDEO]}, set()))


class PhoneOriginalTests(unittest.TestCase):
    def test_a_phone_original_with_an_unlinked_live_video_row_needs_you_and_is_not_left(self):
        world, _still, video = unlinked_phone_video(self)
        world.backfill()
        self.assertEqual(world.report(), {"live_partial": ["IMG_7002.MOV"], "not_in_immich": ["IMG_7002.JPG"]})
        self.assertEqual(left(world), set())
        self.assertEqual(listed(world, row_of(world, video.id).id), ("needs_you", ["check_again", "leave_out"]))
        self.assertEqual((world.uploads(), world.backfill(at=NOW + 200).handled), ([], 0))

    def test_a_phone_half_an_earlier_version_left_as_live_photo_moves_to_needs_you_on_the_next_batch(self):
        world, _still, video = unlinked_phone_video(self)
        world.opened.add(ManagedBackfillItem(person_id=video.person_id, item_id=video.id, outcome="exception", reason="live_photo", checked_at=NOW, since=NOW))
        world.opened.commit()
        self.assertIn("IMG_7002.MOV", left(world))
        world.backfill()
        self.assertEqual((row_of(world, video.id).reason, left(world)), ("live_partial", set()))


class InFlightTests(unittest.TestCase):
    def test_a_photo_held_in_a_frozen_live_photo_is_still_retried_and_left(self):
        world, export = BackfillWorld.ran(self, single_photo, 1)
        item = world.google_only_item(PHOTO)
        intent = ManagedImportIntent(person_id=item.person_id, export_id=export.id, owner_id=OWNER, kind=backfill.KIND, resource_manifest=backfill.MANIFEST, created_at=NOW)
        world.opened.add(intent)
        world.opened.flush()
        compound = ManagedCompound(intent_id=intent.id, compound_key=f"backfill-live:{item.id}", kind="live_photo", frozen_at=NOW)
        world.opened.add(compound)
        world.opened.flush()
        world.opened.add(ManagedCompoundMember(compound_id=compound.id, intent_id=intent.id, resource_key=f"{backfill.SOURCE}{item.id}", role="live_still",
                                               source_sha1=item.sha1, expected_bytes=item.bytes))
        world.opened.commit()
        for at in (NOW + 100, NOW + 200):
            world.backfill(at=at)
            row = row_of(world, item.id)
            self.assertEqual((row.reason, row.checked_at, left(world), listed(world, row.id)), ("live_photo", at, {PHOTO}, ("on_it", [])))
        self.assertEqual((needs_you_alert(world), world.uploads()), ([], []))


class OneDefinitionTests(unittest.TestCase):
    def test_left_the_page_the_alert_and_leave_out_agree_on_every_reason_darkroom_retries(self):
        world, export = BackfillWorld.ran(self, single_photo, 1)
        world.backfill()
        item = world.google_only_item(PHOTO)
        row = row_of(world, item.id)
        receipt = row.receipt_id
        self.assertIsNotNone(receipt)
        cases = [(reason, None, "imported") for reason in backfill.REASONS]
        cases += [("export_unfinished", None, "expired"), ("export_unfinished", None, "failed"), ("compound_conflict", receipt, "imported"),
                  ("same_shot", receipt, "imported")]
        seen = Counter()
        for number, (reason, receipt_id, status) in enumerate(cases):
            with self.subTest(reason=reason, receipt=receipt_id, export=status):
                at = NOW + 1000 + number
                world.opened.execute(update(Export).where(Export.id == export.id).values(status=status))
                world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row.id)
                                     .values(outcome="exception", reason=reason, receipt_id=receipt_id, version_id=None, checked_at=at))
                world.opened.commit()
                state, actions = listed(world, row.id)
                retried = row.id in backfill.retried_of(world.opened, [row.id])
                self.assertEqual(state, "on_it" if retried else "needs_you")
                self.assertEqual(PHOTO in left(world), retried)
                self.assertEqual(reason in backfill.needing_you(world.opened, world.jo(), at), not retried)
                if retried:
                    self.assertEqual(actions, [])
                    with self.assertRaisesRegex(backfill_decisions.Conflict, "reason Darkroom does not retry"):
                        backfill_decisions.leave_out(world.opened, row.id, None, at)
                    world.opened.rollback()
                seen[retried] += 1
        self.assertEqual((seen[True] > 0, seen[False] > 0), (True, True))


if __name__ == "__main__":
    unittest.main()
