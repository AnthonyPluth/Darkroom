import dataclasses
import json
import unittest
from collections import Counter
from unittest import mock

from sqlalchemy import delete, select, update

from darkroom.domain import backfill, backfill_decisions, exceptions, managed_ingest, managed_metadata, managed_upload
from darkroom.storage.models import (Alert, Event, Export, ImmichAsset, ManagedBackfillDecision, ManagedBackfillItem, ManagedCompound, ManagedCompoundMember,
                                     ManagedImportIntent, ManagedImportReceipt, MediaItem)
from tests.import_world import NOW
from tests.test_backfill import NO_PAUSE, OWNER, BackfillWorld, live_only, single_photo
from tests.test_backfill_actions import PHOTO, row_of
from tests.test_backfill_live_choices import drained, one_half_each, statements
from tests.test_managed_hold_apply import HANDSET_CLOCK, HANDSET_GOOGLE_TAKEN, HELD_BEFORE_GOOGLE_WON

STILL, VIDEO, SINGLE = "IMG_4001.JPG", "MVI_4002.MOV", "IMG_5001.JPG"
PHONE_PARTNERED = "IMG_3002.MOV"
LIVE_STILL, LIVE_VIDEO = "IMG_3001.HEIC", "IMG_3001.MOV"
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


def decisions(world, name):
    world.opened.expire_all()
    row = row_of(world, world.google_only_item(name).id)
    return [(decision.action, decision.decided_by_person_id, decision.prior_reason, decision.undone_at)
            for decision in world.opened.scalars(select(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row.id))]


def events_of(world, name):
    world.opened.expire_all()
    row = row_of(world, world.google_only_item(name).id)
    return [(event.type, event.detail) for event in world.opened.scalars(select(Event).where(Event.subject == f"backfill {row.id}").order_by(Event.id))]


def singles(world):
    return sorted((asset.name, asset.live_video_id, asset.visibility) for asset in world.fake.state.assets)


def changes_to_immich(world):
    return [request for request in world.fake.requests() if request[0] in ("DELETE", "PUT", "PATCH")]


def left_before(world, names, reason):
    for name in names:
        item = world.google_only_item(name)
        world.opened.add(ManagedBackfillItem(person_id=item.person_id, item_id=item.id, outcome="exception", reason=reason, checked_at=NOW, since=NOW))
    world.opened.commit()


SENT_ALONE = [(STILL, None, "timeline"), (SINGLE, None, "timeline"), (VIDEO, None, "timeline")]
DECIDED_ALONE = [("half_alone", None, "live_partial", None)]


class TimeOnlyHalfTests(unittest.TestCase):
    def test_a_half_paired_only_by_time_goes_to_immich_alone_as_if_its_owner_had_chosen_send_the_half_alone(self):
        world = BackfillWorld.ran(self, timed_halves, 1)[0]
        before = world.library()
        summary = world.backfill()
        self.assertEqual((summary.mapped, world.report(), left(world)), (3, {}, set()))
        self.assertEqual(singles(world), SENT_ALONE)
        for name in (STILL, VIDEO):
            with self.subTest(name=name):
                self.assertEqual(decisions(world, name), DECIDED_ALONE)
                self.assertEqual(events_of(world, name), [backfill_decisions.LIVE_EVENTS[backfill_decisions.HALF_ALONE]])
                self.assertEqual(listed(world, row_of(world, world.google_only_item(name).id).id), (None, None))
        self.assertEqual((world.library(), changes_to_immich(world), needs_you_alert(world)), (before, [], []))

    def test_a_second_batch_sends_nothing_more_and_decides_nothing_more(self):
        world = BackfillWorld.ran(self, timed_halves, 1)[0]
        world.backfill()
        uploads = len(world.uploads())
        self.assertEqual(world.backfill(at=NOW + 200).handled, 0)
        self.assertEqual((len(world.uploads()), singles(world)), (uploads, SENT_ALONE))
        for name in (STILL, VIDEO):
            self.assertEqual(decisions(world, name), DECIDED_ALONE)

    def test_a_half_whose_automatic_send_fails_is_retried_by_the_next_batch_under_the_same_decision(self):
        world = BackfillWorld.ran(self, timed_halves, 1)[0]
        world.fake.state.intercept = lambda method, path, slug: 503 if (method, path) == ("POST", "/api/assets") else None
        world.backfill()
        self.assertEqual((world.report(), left(world)), ({"pending": [STILL, SINGLE, VIDEO]}, {STILL, SINGLE, VIDEO}))
        world.fake.state.intercept = None
        world.backfill(at=NOW + 2 * managed_upload.LEASE_SECONDS)
        self.assertEqual((world.report(), singles(world)), ({}, SENT_ALONE))
        for name in (STILL, VIDEO):
            self.assertEqual(decisions(world, name), DECIDED_ALONE)

    def test_halves_an_earlier_version_left_needing_you_go_alone_on_the_next_batch(self):
        world = BackfillWorld.ran(self, timed_halves, 1)[0]
        left_before(world, (STILL, VIDEO), "live_partial")
        self.assertEqual(left(world), {SINGLE})
        before = world.library()
        world.backfill()
        self.assertEqual((world.report(), left(world), singles(world)), ({}, set(), SENT_ALONE))
        for name in (STILL, VIDEO):
            self.assertEqual(decisions(world, name), DECIDED_ALONE)
        self.assertEqual((world.library(), changes_to_immich(world)), (before, []))

    def test_a_half_an_earlier_version_left_as_live_photo_goes_alone_on_the_next_batch(self):
        world = BackfillWorld.ran(self, timed_halves, 1)[0]
        left_before(world, (STILL, VIDEO), "live_photo")
        self.assertEqual(left(world), {STILL, VIDEO, SINGLE})
        world.backfill()
        self.assertEqual((world.report(), left(world), singles(world)), ({}, set(), SENT_ALONE))

    def test_the_drain_goes_on_past_halves_paired_only_by_time(self):
        world = BackfillWorld.ran(self, timed_halves, 1)[0]
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        world.opened.commit()
        drain = backfill.Drain(stop=lambda: False, proceed=lambda: True)
        backfill.run_all(world.opened, world.settings, world.photos, NOW + 100, tools=NO_PAUSE, drain=drain, limit=1)
        self.assertEqual((singles(world), world.report(), left(world)), (SENT_ALONE, {}, set()))

    def test_halves_of_an_expired_export_are_not_sent_alone_without_their_owner(self):
        for earlier in (None, "live_partial"):
            with self.subTest(earlier=earlier):
                world, export = BackfillWorld.ran(self, timed_halves, 1)
                if earlier is not None:
                    left_before(world, (STILL, VIDEO), earlier)
                world.opened.execute(update(Export).where(Export.id == export.id).values(status="expired"))
                world.opened.commit()
                world.backfill()
                expected = ({"export_unfinished": [STILL, SINGLE, VIDEO]} if earlier is None
                            else {"export_unfinished": [SINGLE], "live_partial": [STILL, VIDEO]})
                self.assertEqual((world.report(), world.uploads()), (expected, []))
                for name in (STILL, VIDEO):
                    self.assertEqual(decisions(world, name), [])


def phone_partnered(test):
    world = BackfillWorld(test)
    world.run_managed(one_half_each(world), parts=1)
    return world


def phone_partnered_halves(test, count):
    world = BackfillWorld(test)

    def build(builder):
        for number in range(count):
            still = builder.image_bytes(".HEIC")
            world.original("jo", f"IMG_40{number:02d}.HEIC", still)
            builder.photo(f"IMG_40{number:02d}.HEIC", data=still, part=0)
            builder.add(f"IMG_40{number:02d}.MOV", builder.video_bytes(), "Photos from 2019", 0, "json", None, None, "")
            builder.manifest.live_pairs[f"IMG_40{number:02d}.MOV"] = f"IMG_40{number:02d}.HEIC"
    world.run_managed(build, parts=1)
    world.backfill()
    test.assertEqual(world.report(), {"live_partial": [f"IMG_40{number:02d}.MOV" for number in range(count)]})
    return world


def backlog_statements(world):
    real = backfill.Backfill.lone_backlog
    counts = []

    def counted(self, only):
        counts.append(statements(world, lambda: real(self, only))[1])
    with mock.patch.object(backfill.Backfill, "lone_backlog", counted):
        world.backfill(at=NOW + 300)
    return counts


class PhonePartnerTests(unittest.TestCase):
    def test_a_takeout_half_whose_companion_is_a_phone_original_still_needs_you_and_is_never_sent_alone(self):
        world = phone_partnered(self)
        before = world.library()
        for at in (NOW + 100, NOW + 200):
            world.backfill(at=at)
            self.assertEqual((world.report(), world.uploads(), decisions(world, PHONE_PARTNERED)), ({"live_partial": [PHONE_PARTNERED]}, [], []))
            self.assertEqual(listed(world, row_of(world, world.google_only_item(PHONE_PARTNERED).id).id),
                             ("needs_you", ["half_alone", "check_again", "leave_out"]))
        self.assertEqual(world.library(), before)

    def test_the_owner_can_still_send_alone_a_half_whose_companion_is_a_phone_original(self):
        world = phone_partnered(self)
        world.backfill()
        backfill_decisions.half_alone(world.opened, row_of(world, world.google_only_item(PHONE_PARTNERED).id).id, world.ids["jo"], NOW + 250)
        world.opened.commit()
        drained(world)
        self.assertEqual((world.report(), singles(world)), ({}, [(PHONE_PARTNERED, None, "timeline")]))
        self.assertEqual(decisions(world, PHONE_PARTNERED), [("half_alone", world.ids["jo"], "live_partial", None)])

    def test_the_backlog_of_halves_left_waiting_is_read_in_the_same_number_of_queries_however_long_it_is(self):
        few, many = phone_partnered_halves(self, 1), phone_partnered_halves(self, 4)
        self.assertEqual(backlog_statements(few), backlog_statements(many))
        self.assertEqual((many.uploads(), decisions(many, "IMG_4003.MOV")), ([], []))


def video_held_for_its_offset(*args, **kwargs):
    found = REAL_INTEND(*args, **kwargs)
    role = kwargs.get("role", args[3] if len(args) > 3 else "single")
    return dataclasses.replace(found, taken_utc=None, offset=None, taken_from=None, hold="unknown_offset") if role == "live_video" else found


REAL_INTEND = managed_metadata.intend


def held_live_photo(test):
    world = BackfillWorld.ran(test, live_only, 1)[0]
    with mock.patch.object(managed_metadata, "intend", video_held_for_its_offset):
        world.backfill()
    test.assertEqual((world.report(), world.uploads()), ({"unknown_offset": [LIVE_STILL, LIVE_VIDEO]}, []))
    test.assertEqual((world.opened.scalars(select(ManagedCompound.hold)).one(), left(world)), ("unknown_offset", set()))
    return world


def held_receipts(world):
    world.opened.expire_all()
    return sorted((json.loads(receipt.expected_metadata)["role"], receipt.state, json.loads(receipt.expected_metadata)["hold"])
                  for receipt in world.opened.scalars(select(ManagedImportReceipt)))


def handset_live_photo(test):
    world = BackfillWorld(test)

    def build(builder):
        builder.photo("IMG_3101.JPG", data=world.scratch_jpeg("handset-live.jpg", colour=(70, 80, 90), **HANDSET_CLOCK), gps=None,
                      taken=HANDSET_GOOGLE_TAKEN, part=0)
        builder.add("IMG_3101.MOV", builder.video_bytes(), "Photos from 2019", 0, None, None, None, "")
        builder.manifest.live_pairs["IMG_3101.MOV"] = "IMG_3101.JPG"
    world.run_managed(build, parts=1)
    with HELD_BEFORE_GOOGLE_WON:
        world.backfill()
    test.assertEqual((world.report(), world.uploads()), ({"unknown_offset": ["IMG_3101.JPG", "IMG_3101.MOV"]}, []))
    return world


class HeldLivePhotoTests(unittest.TestCase):
    def test_a_live_photo_whose_still_was_held_for_its_time_zone_takes_googles_time_and_is_sent_linked(self):
        world = handset_live_photo(self)
        before = world.library()
        world.backfill(at=NOW + 200)
        self.assertEqual((world.report(), left(world), world.opened.scalars(select(ManagedCompound.hold)).one()), ({}, set(), None))
        still = next(asset for asset in world.fake.state.assets if asset.name == "IMG_3101.JPG")
        self.assertIsNotNone(still.live_video_id)
        self.assertIn(b'photoshop:DateCreated="2009-05-06T07:08:09+00:00"', still.sidecar)
        released = world.opened.scalars(select(Event.detail).where(Event.type == managed_ingest.AUTO_GOOGLE_EVENT)).all()
        self.assertEqual(released, [managed_ingest.RELEASED_GOOGLE_TEXT] * 2)
        self.assertEqual((world.library(), [request for request in world.fake.requests() if request[0] == "DELETE"]), (before, []))

    def test_a_live_photo_held_for_its_time_zone_before_halves_took_googles_time_is_timed_again_and_sent_linked(self):
        world = held_live_photo(self)
        before = world.library()
        world.backfill(at=NOW + 200)
        self.assertEqual((world.report(), left(world)), ({}, set()))
        self.assertEqual(world.opened.scalars(select(ManagedCompound.hold)).one(), None)
        self.assertEqual(held_receipts(world), [("live_still", "committed", None), ("live_video", "committed", None)])
        video, still = world.fake.state.assets
        self.assertEqual((still.name, still.live_video_id, video.name, video.visibility), (LIVE_STILL, video.id, LIVE_VIDEO, "hidden"))
        world.opened.expire_all()
        self.assertTrue(all(json.loads(receipt.expected_metadata)["taken_utc"] is not None for receipt in world.opened.scalars(select(ManagedImportReceipt))))
        self.assertEqual(world.library(), before)
        self.assertEqual([request for request in world.fake.requests() if request[0] == "DELETE"], [])
        uploads = len(world.uploads())
        self.assertEqual((world.backfill(at=NOW + 300).handled, len(world.uploads())), (0, uploads))

    def test_a_held_live_photo_that_still_cannot_be_timed_stays_held_and_is_read_once(self):
        world = held_live_photo(self)
        with mock.patch.object(managed_metadata, "intend", side_effect=video_held_for_its_offset) as intend:
            world.backfill(at=NOW + 200)
            self.assertEqual((world.report(), world.uploads(), intend.call_count), ({"unknown_offset": [LIVE_STILL, LIVE_VIDEO]}, [], 2))
            world.backfill(at=NOW + 300)
            self.assertEqual(intend.call_count, 2)
        self.assertEqual((world.opened.scalars(select(ManagedCompound.hold)).one(), left(world)), ("unknown_offset", set()))
        self.assertEqual(held_receipts(world), [("live_still", "prepared", None), ("live_video", "prepared", "unknown_offset")])

    def test_check_again_reads_a_held_live_photo_again(self):
        world = held_live_photo(self)
        with mock.patch.object(managed_metadata, "intend", side_effect=video_held_for_its_offset):
            world.backfill(at=NOW + 200)
        row = row_of(world, world.google_only_item(LIVE_STILL).id)
        self.assertEqual(listed(world, row.id)[1], ["check_again"])
        backfill.run_item(world.opened, world.settings, world.photos, row.id, NOW + 300, tools=NO_PAUSE)
        self.assertEqual((world.report(), world.opened.scalars(select(ManagedCompound.hold)).one()), ({}, None))
        self.assertIsNotNone(next(asset for asset in world.fake.state.assets if asset.name == LIVE_STILL).live_video_id)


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
