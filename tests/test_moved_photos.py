import unittest
import uuid
from unittest import mock

from sqlalchemy import select, update

from darkroom.domain import (backfill, backfill_decisions, diagnostics, exceptions, hold_automatic, holds, managed_backfill_command, managed_parity, managed_parity_view, third_copies, transfer_ledger)
from darkroom.storage.models import (ImmichAsset, ManagedBackfillDecision, ManagedBackfillItem, ManagedCompound, ManagedCompoundMember, ManagedImportReceipt, MediaItem, PixelCopy, RunRequest, Transfer,
                                     TransferItem)
from tests.import_world import NOW
from tests.test_backfill import BackfillWorld, live_only

STILL, VIDEO, SINGLE = "IMG_3001.HEIC", "IMG_3001.MOV", "IMG_5001.JPG"
OTHER_BYTES = "b" * 40
LATER = NOW + 4 * 3600


def one_photo(builder):
    builder.photo(SINGLE, gps=(45.4, 12.3), part=0)


def move(world, still_sha1, video_sha1=None, state="trashed", source="jo"):
    target = "sam" if source == "jo" else "jo"
    made = Transfer(source_person_id=world.ids[source], target_person_id=world.ids[target], state="finished", created_at=NOW, updated_at=NOW)
    world.opened.add(made)
    world.opened.flush()
    world.opened.add(TransferItem(transfer_id=made.id, source_person_id=world.ids[source], source_asset_id=f"moved-{made.id}", source_sha1=still_sha1,
                                  video_asset_id=None if video_sha1 is None else f"video-{made.id}", video_sha1=video_sha1, state=state,
                                  reason="refused before it was moved" if state == "refused" else None,
                                  trash_requested_at=NOW if state in ("trash_requested", "trashed") else None, trashed_at=NOW if state == "trashed" else None,
                                  created_at=NOW, updated_at=NOW))
    world.opened.commit()


def leave_the_ledger(world):
    world.opened.execute(update(TransferItem).values(state="verified", trashed_at=None))
    world.opened.commit()


def row_of(world, name):
    item = world.google_only_item(name)
    return world.opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item.id)).one()


class Moved(unittest.TestCase):
    def waiting(self, seeded, refused=("POST", "/api/assets")):
        world = BackfillWorld.ran(self, seeded, 1)[0]
        world.fake.state.intercept = lambda method, path, slug: 503 if (method, path) == refused else None
        world.backfill()
        world.fake.state.intercept = None
        return world

    def held(self, world, name, reason):
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_of(world, name).id).values(reason=reason))
        world.opened.commit()

    def mapped(self, world, name, reason):
        item = world.google_only_item(name)
        version = backfill.version_of(world.opened, world.jo(), str(uuid.uuid4()), item.sha1, item.bytes, "IMAGE", None, "{}", NOW)
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item.id).values(outcome="mapped", reason=reason, version_id=version.id))
        world.opened.commit()

    def shown(self, world):
        items = exceptions.everything()
        return sorted((str(kind), str(found), str(state)) for kind, found, state in world.opened.execute(select(items.c.kind, items.c.type, items.c.state)))

    def nothing_is_sent(self, world):
        sent, files = len(world.uploads()), world.library()
        rows = [(row.id, row.outcome, row.reason, row.since, row.checked_at) for row in world.opened.scalars(select(ManagedBackfillItem).order_by(ManagedBackfillItem.id))]
        for number in range(2):
            world.backfill(at=LATER + number * 7200)
            for row_id, *_ in rows:
                backfill.run_item(world.opened, world.settings, world.photos, row_id, LATER + 900 + number * 7200, tools=backfill.Tools(pause=lambda seconds: None))
        world.opened.expire_all()
        self.assertEqual((len(world.uploads()), world.library()), (sent, files))
        self.assertEqual([(row.id, row.outcome, row.reason, row.since, row.checked_at)
                          for row in world.opened.scalars(select(ManagedBackfillItem).order_by(ManagedBackfillItem.id))], rows)
        self.assertEqual(world.count(ManagedBackfillDecision), 0)
        for item in world.opened.scalars(select(MediaItem).where(MediaItem.source == "takeout")).all():
            with self.assertRaises(third_copies.Refused):
                third_copies.database_refusal(world.opened, world.jo(), [item])

    def everything_is_closed(self, world, moved):
        jo = world.jo()
        self.assertEqual((self.shown(world), world.report(), backfill.needing_you(world.opened, jo, 0.0), backfill.outside_batch(world.opened, jo)), ([], {}, {}, {}))
        progress = managed_backfill_command.progress(world.opened, jo)
        self.assertEqual((progress.exceptions, progress.left, progress.moved), ((), 0, moved))
        found = diagnostics.exception_counts(world.opened, world.settings, NOW)
        self.assertEqual((found["total"], found["groups"]), (0, []))
        self.assertEqual(found["moved_photos"], [{"kind": "backfill", "type": f"backfill_{reason}", "count": count} for reason, count in moved])
        person, = (one for one in diagnostics.immich_people(world.opened) if one["person_id"] == jo.id)
        self.assertEqual((person["backfill"]["exceptions"], person["backfill"]["moved"]), ([], [{"reason": reason, "count": count} for reason, count in moved]))
        lines = managed_parity.listed(world.opened, jo)
        self.assertEqual(([line for line in lines if line.group in ("backfill", "compounds")], managed_parity.waiting_photos(world.opened, jo, lines)), ([], 0))
        self.assertEqual(set(managed_parity_view.tabs_of(world.opened, jo.id).spots.values()), {()})

    def refused_everywhere(self, world, row_id):
        for asked in (lambda: exceptions.ask(world.opened, "backfill", row_id, None, LATER), lambda: exceptions.leave_out(world.opened, row_id, None, LATER),
                      lambda: exceptions.split(world.opened, row_id, None, LATER), lambda: exceptions.half_alone(world.opened, row_id, None, LATER),
                      lambda: exceptions.send_to_immich(world.opened, row_id, None, LATER), lambda: exceptions.send_new(world.opened, row_id, None, LATER)):
            with self.assertRaises(exceptions.NoSuchException):
                asked()
            world.opened.rollback()
        self.assertEqual(exceptions.ask_all(world.opened, None, LATER), ([], set(), set()))
        self.assertEqual(exceptions.backfill_detail(world.opened, row_id, LATER)["actions"], [])
        world.opened.commit()
        self.assertEqual((world.count(RunRequest), world.count(ManagedBackfillDecision)), (0, 0))


class MovedPhotoTests(Moved):
    def test_a_photo_moved_to_another_person_is_no_open_exception_and_is_never_sent(self):
        world = self.waiting(one_photo)
        self.assertEqual(self.shown(world), [("backfill", "backfill_pending", "on_it")])
        move(world, world.google_only_item(SINGLE).sha1)
        self.everything_is_closed(world, (("pending", 1),))
        self.refused_everywhere(world, row_of(world, SINGLE).id)
        self.nothing_is_sent(world)

    def test_a_photo_whose_move_no_longer_stands_is_listed_again_and_sent(self):
        world = self.waiting(one_photo)
        move(world, world.google_only_item(SINGLE).sha1)
        world.backfill(at=LATER)
        leave_the_ledger(world)
        self.assertEqual(self.shown(world), [("backfill", "backfill_pending", "on_it")])
        world.backfill(at=LATER + 7200)
        self.assertEqual((world.report(), len(world.fake.state.assets), row_of(world, SINGLE).outcome), ({}, 1, "mapped"))

    def test_only_a_finished_move_of_the_same_bytes_from_the_same_person_counts(self):
        for name, sha1, changes in (("a move still planned", None, {"state": "planned"}), ("a refused move", None, {"state": "refused"}), ("a copied photo", None, {"state": "verified"}),
                                    ("another person's move", None, {"source": "sam"}), ("other bytes", OTHER_BYTES, {})):
            with self.subTest(name):
                world = self.waiting(one_photo)
                move(world, sha1 or world.google_only_item(SINGLE).sha1, **changes)
                self.assertEqual((self.shown(world), world.report()), ([("backfill", "backfill_pending", "on_it")], {"pending": [SINGLE]}))
                self.assertEqual(diagnostics.exception_counts(world.opened, world.settings, NOW)["moved_photos"], [])
                world.backfill(at=LATER)
                self.assertEqual(row_of(world, SINGLE).outcome, "mapped")

    def test_a_moved_photo_raises_no_stuck_or_needs_you_alert(self):
        world = self.waiting(one_photo)
        move(world, world.google_only_item(SINGLE).sha1)
        with mock.patch.object(backfill.managed_ingest, "once") as once:
            backfill.alert(world.opened, world.settings, world.jo(), NOW + 30 * 86400, None)
            self.held(world, SINGLE, "live_partial")
            backfill.alert(world.opened, world.settings, world.jo(), 0.0, None)
        self.assertEqual(once.call_count, 0)

    def test_a_pixel_refusal_of_a_moved_photo_is_not_listed_and_comes_back_with_the_photo(self):
        world = BackfillWorld.ran(self, one_photo, 1)[0]
        world.backfill()
        item = world.google_only_item(SINGLE)
        world.opened.query(PixelCopy).delete()
        world.opened.add(ImmichAsset(person_id=world.ids["jo"], asset_id="listed-asset", kind="photo", status="stored", sha1=item.sha1, original_item_id=item.id, seen_at=NOW,
                                     pixel_refusal="transferred", pixel_checked_at=NOW))
        world.opened.commit()
        self.assertEqual(self.shown(world), [("pixel", "pixel_transferred", "on_it")])
        move(world, item.sha1)
        self.assertEqual(self.shown(world), [])
        self.assertEqual(diagnostics.exception_counts(world.opened, world.settings, NOW)["moved_photos"], [{"kind": "pixel", "type": "pixel_transferred", "count": 1}])
        leave_the_ledger(world)
        self.assertEqual(self.shown(world), [("pixel", "pixel_transferred", "on_it")])

    def test_the_steps_that_settle_a_held_photo_by_themselves_leave_a_moved_one_alone(self):
        for step, chosen, reason, recorded in (("description_backlog", "without_description", "unwritable", self.held),
                                               ("account_backlog", "account_chosen", "no_source_account", self.mapped)):
            with self.subTest(step):
                world = self.waiting(one_photo)
                world.opened.execute(update(ManagedImportReceipt).values(metadata_hold="unwritable", state="prepared", send_attempts=0, send_lease_until=None))
                recorded(world, SINGLE, reason)
                move(world, world.google_only_item(SINGLE).sha1)
                batch = backfill.Backfill(world.opened, world.settings, world.photos, world.jo(), None, LATER, backfill.Tools())
                with mock.patch.object(backfill.Backfill, chosen) as tried, mock.patch.object(backfill.Backfill, "only_account", return_value=1):
                    getattr(batch, step)(None, 10)
                    self.assertEqual(tried.call_count, 0)
                    leave_the_ledger(world)
                    getattr(batch, step)(None, 10)
                    self.assertEqual(tried.call_count, 1)

    def test_a_request_already_queued_for_a_photo_that_is_then_moved_ends_without_waiting_for_a_batch(self):
        world = self.waiting(one_photo)
        row = row_of(world, SINGLE)
        exceptions.ask(world.opened, "backfill", row.id, None, LATER)
        move(world, world.google_only_item(SINGLE).sha1)
        self.assertEqual((backfill.retried_of(world.opened, [row.id]), backfill.asked_left(world.opened, world.jo(), LATER)), (set(), 0))
        report, after = backfill.run_item(world.opened, world.settings, world.photos, row.id, LATER)
        self.assertEqual((report.handled, after.reason, world.fake.state.assets), (0, "pending", []))


class MovedOtherHalfTests(Moved):
    def frozen(self):
        world = self.waiting(live_only)
        self.assertEqual((world.count(ManagedCompound), world.report(), world.fake.state.assets), (1, {"pending": [STILL, VIDEO]}, []))
        return world

    def test_the_other_half_of_a_frozen_live_photo_whose_half_was_moved_counts_as_moved_too(self):
        for moved in (VIDEO, STILL):
            with self.subTest(moved=moved):
                world = self.frozen()
                sha1 = world.google_only_item(moved).sha1
                move(world, *((OTHER_BYTES, sha1) if moved == VIDEO else (sha1,)))
                self.everything_is_closed(world, (("pending", 2),))
                for name in (STILL, VIDEO):
                    self.refused_everywhere(world, row_of(world, name).id)
                self.nothing_is_sent(world)

    def test_one_an_earlier_version_ended_as_half_missing_leaves_the_list_and_stays_unsent(self):
        world = self.frozen()
        self.held(world, STILL, "live_partial")
        self.assertIn(("backfill", "backfill_live_partial", "needs_you"), self.shown(world))
        move(world, OTHER_BYTES, world.google_only_item(VIDEO).sha1)
        self.everything_is_closed(world, (("live_partial", 1), ("pending", 1)))
        self.nothing_is_sent(world)
        batch = backfill.Backfill(world.opened, world.settings, world.photos, world.jo(), None, LATER, backfill.Tools())
        self.assertEqual(batch.held_halves(), {"items": 1, "live_partial__takeout__still__transferred": 1})

    def test_it_comes_back_and_is_sent_as_the_same_live_photo_when_the_move_no_longer_stands(self):
        world = self.frozen()
        move(world, OTHER_BYTES, world.google_only_item(VIDEO).sha1)
        world.backfill(at=LATER)
        leave_the_ledger(world)
        self.assertEqual(world.report(), {"pending": [STILL, VIDEO]})
        world.backfill(at=LATER + 7200)
        self.assertEqual((world.report(), len(world.fake.state.assets), world.count(ManagedCompound)), ({}, 2, 1))

    def test_a_photo_named_alike_that_no_compound_records_does_not_count(self):
        world = self.frozen()
        world.opened.query(ManagedCompoundMember).delete()
        world.opened.commit()
        move(world, OTHER_BYTES, world.google_only_item(VIDEO).sha1)
        self.assertEqual((world.report(), managed_backfill_command.progress(world.opened, world.jo()).moved), ({"pending": [STILL]}, (("pending", 1),)))

    def test_a_half_whose_file_changed_since_it_was_frozen_a_committed_pair_and_another_persons_move_do_not_count(self):
        changes = {
            "changed": lambda world: world.opened.execute(update(ManagedCompoundMember).where(ManagedCompoundMember.role == "live_still").values(source_sha1=OTHER_BYTES)),
            "committed": lambda world: world.opened.execute(update(ManagedCompound).values(committed_at=NOW)),
        }
        for name, change in changes.items():
            with self.subTest(name):
                world = self.frozen()
                change(world)
                move(world, "c" * 40, world.google_only_item(VIDEO).sha1)
                self.assertEqual(world.report(), {"pending": [STILL]})
        world = self.frozen()
        theirs = MediaItem(person_id=world.ids["sam"], source="takeout", path="sam/google-only/IMG_9001.JPG", sha1="d" * 40, bytes=5, indexed_at=NOW)
        world.opened.add(theirs)
        world.opened.flush()
        world.opened.add(ManagedBackfillItem(person_id=world.ids["sam"], item_id=theirs.id, outcome="exception", reason="pending", checked_at=NOW, since=NOW))
        world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.resource_key.startswith("media-item:")).values(metadata_hold="unknown_offset"))
        world.opened.commit()
        before = self.shown(world)
        self.assertEqual(len(before), 3)
        move(world, "c" * 40, world.google_only_item(VIDEO).sha1, source="sam")
        self.assertEqual((world.report(), self.shown(world)), ({"pending": [STILL, VIDEO]}, before))

    def test_a_half_that_reached_immich_by_itself_does_not_count(self):
        world = self.frozen()
        self.mapped(world, STILL, "no_source_account")
        move(world, OTHER_BYTES, world.google_only_item(VIDEO).sha1)
        self.assertEqual(world.report(), {"no_source_account": [STILL]})

    def test_a_held_pair_with_a_moved_half_is_not_released(self):
        world = self.frozen()
        world.opened.execute(update(ManagedCompound).values(hold="unknown_offset"))
        world.opened.commit()
        move(world, OTHER_BYTES, world.google_only_item(VIDEO).sha1)
        batch = backfill.Backfill(world.opened, world.settings, world.photos, world.jo(), None, LATER, backfill.Tools())
        with mock.patch.object(backfill.Backfill, "release_pair") as released:
            batch.held_pairs(None)
            self.assertEqual(released.call_count, 0)
            leave_the_ledger(world)
            batch.held_pairs(None)
            self.assertEqual(released.call_count, 1)

    def test_another_photo_whose_paths_pair_it_with_a_moved_half_is_held_and_not_sent_with_it(self):
        world = self.frozen()
        still, video = world.google_only_item(STILL), world.google_only_item(VIDEO)
        move(world, OTHER_BYTES, video.sha1)
        found = backfill.whole_items(world.opened, {still.id, video.id}, ~transfer_ledger.moved(still.person_id))
        self.assertEqual((sorted(backfill.whole_items(world.opened, {still.id, video.id})), found), (sorted((still.id, video.id)), {}))

    def test_the_steps_that_send_a_half_alone_leave_a_moved_one_alone(self):
        for name, motion in ((STILL, None), (VIDEO, "differs")):
            with self.subTest(name):
                world = self.frozen()
                other = VIDEO if name == STILL else STILL
                sha1 = world.google_only_item(other).sha1
                world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_of(world, name).id).values(reason="live_partial", motion=motion))
                move(world, *((OTHER_BYTES, sha1) if other == VIDEO else (sha1,)))
                self.nothing_is_sent(world)
                self.assertFalse(backfill.owned(world.opened, world.jo(), world.google_only_item(name)))

    def test_a_hold_on_a_moved_photo_is_not_listed_and_a_decision_on_it_can_send_nothing(self):
        world = self.frozen()
        world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"media-item:{world.google_only_item(STILL).id}")
                             .values(metadata_hold="unknown_offset"))
        world.opened.commit()
        self.assertIn(("hold", "unknown_offset", "needs_you"), self.shown(world))
        self.assertEqual(holds.listing(world.opened, None, None, None, NOW)[1], 1)
        move(world, OTHER_BYTES, world.google_only_item(VIDEO).sha1)
        self.assertEqual((self.shown(world), holds.listing(world.opened, None, None, None, NOW), holds.counts(world.opened, None, None, None)),
                         ([], ([], 0), {"hold": {}, "person": {}, "source": {}}))
        self.assertIn({"kind": "hold", "type": "unknown_offset", "count": 1}, diagnostics.exception_counts(world.opened, world.settings, NOW)["moved_photos"])
        receipt = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.metadata_hold.is_not(None))).one()
        self.assertEqual(exceptions.hold_detail(world.opened, receipt.id, NOW)["actions"], [])
        still = world.google_only_item(STILL)
        self.assertEqual(backfill.gate(world.opened, world.jo(), still.id, still.sha1, still.bytes, receipt.id), backfill.NOT_OWNED)
        self.assertTrue(hold_automatic.moved_away(world.opened, receipt.id))

    def test_a_moved_photo_is_not_offered_as_another_photos_companion(self):
        world = self.frozen()
        world.opened.execute(update(ManagedBackfillItem).values(reason="live_ambiguous"))
        world.opened.commit()
        still, video = row_of(world, STILL), row_of(world, VIDEO)
        with mock.patch.object(backfill, "copied_of", return_value=set()):
            self.assertEqual([row.id for row, _ in backfill_decisions.candidates(world.opened, still, world.google_only_item(STILL))], [video.id])
            move(world, OTHER_BYTES, world.google_only_item(VIDEO).sha1)
            self.assertEqual(backfill_decisions.candidates(world.opened, still, world.google_only_item(STILL)), [])
