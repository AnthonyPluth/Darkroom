import hashlib
import json
import unittest
import uuid
from pathlib import Path
from unittest import mock
from zipfile import ZipFile

from sqlalchemy import select, update

from darkroom.domain import backfill, backfill_live, hold_automatic, hold_resolutions, holds, managed_ingest, managed_metadata, managed_upload, review, xmp
from darkroom.domain.ingest import finish_export
from darkroom.storage import db
from darkroom.storage.models import (DedupeDecision, Event, ManagedBackfillItem, ManagedCompound, ManagedCompoundMember, ManagedHoldResolution, ManagedImportIntent,
                                     ManagedImportReceipt, ManagedSameShotHold, ReviewItem, TakeoutEntry)
from tests.fakes.immich import FakeAsset
from tests.fixtures import media as fixtures
from tests.standing_rules import asking
from tests.takeout_fixtures import GOOGLE_PHOTOS
from tests.import_world import DAY, NOW
from tests.privacy import no_leaks
from tests.test_backfill import MOMENT, BackfillWorld
from tests.test_managed_ingest import ALLOWED, GRANTS, KEY, OWNER, PHOTOS, SECRET, ManagedWorld, single


NAME = "IMG_6201.JPG"
MP_CLIP = "PXL_20190709_101500321.MP"
WALL = "2020-02-03T15:04:05"
OFFSET = -30


def without_time(builder):
    builder.photo(NAME, form=None)


class PreUploadResolutionTests(unittest.TestCase):
    def imports(self, build=without_time):
        if build is without_time:
            world, export = ManagedWorld.ran(self, build, 1)
        else:
            world = ManagedWorld(self)
            export = world.run_managed(build, parts=1)
        row = world.opened.scalars(select(ManagedImportReceipt)).one()
        return world, export, row.id

    def resolve(self, world, receipt_id, action="capture_time", offset=OFFSET, wall=WALL):
        row = hold_resolutions.resolve(world.opened, receipt_id, action, offset, wall, None, NOW + 60)
        world.opened.commit()
        return row.id

    def tick(self, world, now=NOW + 100):
        finish_export.finish_ready(world.opened, world.settings, now, world.tools)
        world.opened.expire_all()

    def test_the_import_tick_reads_the_zip_and_uploads_with_the_owners_capture_time(self):
        world, export, receipt_id = self.imports()
        before = world.files()
        resolution_id = self.resolve(world, receipt_id)
        self.assertEqual(world.fake.state.assets, [])
        with no_leaks(self, NAME, KEY, SECRET, world.fake.url):
            self.tick(world)
            self.tick(world)
        receipt = world.opened.get(ManagedImportReceipt, receipt_id)
        row = world.opened.get(ManagedHoldResolution, resolution_id)
        self.assertEqual((row.state, row.result, receipt.state, receipt.metadata_hold), ("applied", "cleared", "committed", None))
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((intended.taken_from, intended.offset, managed_metadata.taken_text(intended)), ("owner", OFFSET, WALL + "-00:30"))
        asset = world.fake.state.assets[0]
        self.assertEqual(asset.data, world.bytes_of(export, NAME))
        self.assertIn(b'photoshop:DateCreated="2020-02-03T15:04:05-00:30"', asset.sidecar)
        self.assertEqual(world.files(), before)
        requests = [f"{method} {path}" for method, path in world.fake.requests()]
        self.assertEqual(requests.count("POST /api/assets"), 1)
        self.assertTrue(all(ALLOWED.fullmatch(request) for request in requests))
        self.assertEqual(world.opened.scalars(select(Event.detail).where(Event.type == hold_resolutions.APPLIED_EVENT)).one(), "cleared")

    def test_a_missing_zip_keeps_the_resolution_recorded_until_the_source_returns(self):
        world, export, receipt_id = self.imports()
        resolution_id = self.resolve(world, receipt_id)
        archive = Path(export.inbox_dir) / world.part(export, 1).filename
        detached = archive.with_suffix(".away")
        archive.rename(detached)
        self.tick(world, NOW + 2 * DAY)
        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "recorded")
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).metadata_hold, "no_instant")
        self.assertEqual(world.fake.state.assets, [])
        self.assertIsNotNone(world.alert(f"managed:resolution-source:{resolution_id}"))
        with ZipFile(archive, "w") as replaced:
            replaced.writestr("Takeout/Google Photos/other.JPG", b"other photo")
        self.tick(world, NOW + 2 * DAY + 5)
        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "recorded")
        self.assertEqual(world.fake.state.assets, [])
        detached.rename(archive)
        self.tick(world, NOW + 2 * DAY + 10)
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).state, "committed")

    def test_a_stale_resolution_is_superseded_without_sending(self):
        world, _, receipt_id = self.imports()
        resolution_id = self.resolve(world, receipt_id)
        row = world.opened.get(ManagedImportReceipt, receipt_id)
        row.hold_facts = None
        world.opened.commit()
        self.tick(world)
        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "superseded")
        self.assertEqual(world.fake.state.assets, [])

    def test_a_resolution_recorded_by_the_previous_version_can_be_applied(self):
        world, _, receipt_id = self.imports()
        row = world.opened.get(ManagedHoldResolution, self.resolve(world, receipt_id))
        row.previous_metadata = None
        world.opened.commit()
        self.tick(world)
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).state, "committed")

    def test_extra_key_grants_keep_the_plan_applied_without_an_upload(self):
        world, _, receipt_id = self.imports()
        resolution_id = self.resolve(world, receipt_id)
        world.fake.state.permissions = (*GRANTS, "asset.update")
        self.tick(world, NOW + 2 * DAY)
        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "applied")
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).state, "prepared")
        self.assertEqual(world.fake.state.assets, [])
        self.assertIsNotNone(world.alert(f"managed:resolution-pending:{resolution_id}"))
        world.fake.state.permissions = GRANTS
        self.tick(world, NOW + 2 * DAY + 10)
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).state, "committed")

    def test_the_receipt_waits_for_the_same_person_and_a_supported_manifest(self):
        world, _, receipt_id = self.imports()
        resolution_id = self.resolve(world, receipt_id)
        person = world.jo()
        owner = person.immich_user_id
        person.immich_user_id = None
        world.opened.commit()
        self.tick(world)
        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "recorded")
        person.immich_user_id = owner
        intent = world.opened.scalars(select(ManagedImportIntent)).one()
        manifest = intent.resource_manifest
        intent.resource_manifest = '{"schema": 3}'
        world.opened.commit()
        self.tick(world)
        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "recorded")
        self.assertEqual(world.fake.state.assets, [])
        intent.resource_manifest = manifest
        world.opened.commit()
        self.tick(world)
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).state, "committed")

    def test_a_post_upload_hold_supersedes_the_applied_resolution(self):
        world, _, receipt_id = self.imports()
        resolution_id = self.resolve(world, receipt_id)
        with (mock.patch.object(managed_ingest.time, "sleep"), mock.patch("tests.fakes.immich.extract", return_value={"dateTimeOriginal": None}),
              mock.patch.object(hold_automatic, "on_finding", return_value=0)):
            self.tick(world)
            receipt = world.opened.get(ManagedImportReceipt, receipt_id)
            self.assertEqual((receipt.state, receipt.metadata_hold), ("bytes_verified", "mismatch"))
            self.tick(world, NOW + 2 * DAY)
        receipt = world.opened.get(ManagedImportReceipt, receipt_id)
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.send_attempts), ("bytes_verified", "not_settled", 1))
        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "superseded")
        self.resolve(world, receipt_id, "accept", None, None)

    def test_a_new_hold_retires_the_capture_time_resolution_and_the_next_action_preserves_it(self):
        def build(builder):
            item = builder.photo(NAME, gps=None, description="private\x01description")
            item.sidecar_data = item.sidecar_data.replace(b'"photoTakenTime"', b'"unusedPhotoTakenTime"')
        world, _, receipt_id = self.imports(build)
        time_id = self.resolve(world, receipt_id)
        self.tick(world)
        row = world.opened.get(ManagedHoldResolution, time_id)
        self.assertEqual((row.state, row.result), ("superseded", "rehold:unwritable"))
        self.assertEqual(world.fake.state.assets, [])
        self.resolve(world, receipt_id, "drop_description", None, None)
        self.tick(world)
        receipt = world.opened.get(ManagedImportReceipt, receipt_id)
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((receipt.state, managed_metadata.taken_text(intended), intended.description), ("committed", WALL + "-00:30", None))
        self.assertNotIn(b"private", world.fake.state.assets[0].sidecar)

    def test_undo_during_the_access_check_refuses_the_stale_upload_claim(self):
        world, _, receipt_id = self.imports()
        resolution_id = self.resolve(world, receipt_id)
        before = world.opened.get(ManagedImportReceipt, receipt_id).expected_metadata
        claim = managed_upload.claim

        def undo_before_claim(opened, row, now):
            with db.session(opened.get_bind()) as concurrent:
                hold_resolutions.undo(concurrent, receipt_id, None, now)
            return claim(opened, row, now)

        with mock.patch.object(managed_upload, "claim", side_effect=undo_before_claim):
            self.tick(world)
        receipt = world.opened.get(ManagedImportReceipt, receipt_id)
        self.assertEqual((receipt.metadata_hold, receipt.expected_metadata, receipt.send_attempts), ("no_instant", before, 0))
        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "undone")
        self.assertEqual(world.fake.state.assets, [])

    def test_a_changed_backfill_file_is_never_sent_and_the_matching_copy_can_be_retried(self):
        world = BackfillWorld.ran(self, without_time, 1)[0]
        world.backfill()
        item = world.google_only_item(NAME)
        path = world.root / item.path
        copy = path.read_bytes()
        receipt_id = world.opened.scalars(select(ManagedImportReceipt.id)).one()
        resolution_id = self.resolve(world, receipt_id)
        path.write_bytes(b"other bytes")
        self.tick(world, NOW + 2 * DAY)
        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "recorded")
        self.assertEqual(world.uploads(), [])
        path.write_bytes(copy)
        before = world.files()
        self.tick(world, NOW + 2 * DAY + 10)
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).state, "committed")
        self.assertEqual(world.fake.state.assets[0].data, copy)
        self.assertEqual(world.files(), before)

    def metadata_held_single(self, edited=False, phone=True, neighbour=False):
        world = BackfillWorld(self)

        def build(builder):
            photo = world.scratch_jpeg("shot-takeout.jpg", colour=(50, 60, 70), **MOMENT)
            builder.photo(NAME, data=photo, gps=None, taken=1567578615)

        world.run_managed(build, parts=1)
        item = world.google_only_item(NAME)
        item.sidecar_json = json.dumps(json.loads(item.sidecar_json) | {"description": "private\x01description"})
        if edited:
            world.opened.execute(update(TakeoutEntry).where(TakeoutEntry.item_id == item.id).values(is_edited=True, edited_of="IMG_6200.JPG"))
        world.opened.commit()
        with asking():
            world.backfill()
        receipt = world.opened.scalars(select(ManagedImportReceipt)).one()
        self.assertEqual(receipt.metadata_hold, "unwritable")
        resolution_id = self.resolve(world, receipt.id, "drop_description", None, None)
        if phone:
            world.original("jo", NAME, world.scratch_jpeg("shot-phone.jpg", colour=(52, 58, 73), **MOMENT))
            world.index_all()
        found = None
        if neighbour:
            found = world.fake.add_asset(FakeAsset(str(uuid.uuid4()), OWNER, b"neighbour bytes " + uuid.uuid4().bytes, name="IMG_0001.JPG",
                                                   file_created_at="2019-09-04T06:30:15.000Z"))
        return world, item, receipt.id, resolution_id, found

    def test_a_metadata_held_single_that_matches_a_local_phone_original_or_is_edited_is_sent_once_its_hold_is_resolved(self):
        for edited, phone in ((False, True), (True, False), (True, True)):
            with self.subTest(edited=edited, phone=phone):
                world, item, receipt_id, resolution_id, _ = self.metadata_held_single(edited, phone)
                self.assertFalse(backfill.takeout_held(world.opened, world.jo(), item))
                self.tick(world)
                self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "applied")
                self.assertEqual((world.opened.get(ManagedImportReceipt, receipt_id).state, len(world.uploads()), world.count(ManagedSameShotHold)), ("committed", 1, 0))

    def test_a_metadata_held_single_beside_a_different_byte_asset_in_immich_is_sent_and_never_held_as_a_same_shot(self):
        for edited, phone in ((False, True), (True, False)):
            with self.subTest(edited=edited, phone=phone):
                world, item, receipt_id, _, found = self.metadata_held_single(edited, phone, neighbour=True)
                self.tick(world)
                self.assertEqual((world.opened.get(ManagedImportReceipt, receipt_id).state, len(world.uploads()), world.count(ManagedSameShotHold)), ("committed", 1, 0))
                world.backfill(at=NOW + 400)
                self.assertEqual(world.opened.scalars(select(ManagedBackfillItem.outcome)).one(), "mapped")
                self.assertTrue(found in world.fake.state.assets and item is not None)

    def test_a_backfill_resolution_does_not_send_a_frozen_live_photo_member_on_its_own(self):
        world = BackfillWorld.ran(self, without_time, 1)[0]
        world.backfill()
        item = world.google_only_item(NAME)
        receipt = world.opened.scalars(select(ManagedImportReceipt)).one()
        resolution_id = self.resolve(world, receipt.id)
        compound = ManagedCompound(intent_id=receipt.intent_id, compound_key=f"{backfill_live.LIVE_KEY}{item.id}", kind="live_photo", frozen_at=NOW + 70)
        world.opened.add(compound)
        world.opened.flush()
        world.opened.add(ManagedCompoundMember(compound_id=compound.id, intent_id=receipt.intent_id, resource_key=f"{backfill.SOURCE}{item.id}", role="live_still",
                                               source_sha1=item.sha1, expected_bytes=item.bytes))
        world.opened.commit()

        self.tick(world)

        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "recorded")
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt.id).metadata_hold, "no_instant")
        self.assertEqual(world.uploads(), [])

    def test_a_kept_receipt_rechecks_its_copy_before_retrying_a_saved_metadata_plan(self):
        world = ManagedWorld.ran(self)[0]
        review_id = world.opened.scalars(select(ReviewItem.id)).one()
        review.resolve(world.opened, world.photos, review_id, "keep_both", NOW + 5, review.FileEffects())
        kept = world.opened.get(ReviewItem, review_id)
        receipt = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"review:{review_id}")).one()
        held = managed_metadata.intend({}, xmp.GoogleMetadata.of(None), "IMAGE")
        receipt.metadata_hold, receipt.expected_metadata, receipt.updated_at = held.hold, managed_metadata.snapshot(held), NOW + 5
        kept.sidecar_json = None
        world.opened.commit()
        receipt_id = receipt.id
        self.resolve(world, receipt_id)
        path = world.root / kept.hold_path
        copy = path.read_bytes()
        original_send = managed_upload.send
        with mock.patch.object(managed_upload, "send", return_value=managed_upload.Report("pending", "retry")):
            self.tick(world)
        path.write_bytes(b"not the held photo")
        with mock.patch.object(managed_upload, "send", wraps=original_send) as sending:
            self.tick(world, NOW + 200)
        self.assertEqual(sending.call_count, 0)
        path.write_bytes(copy)
        with mock.patch.object(managed_ingest.time, "sleep"):
            self.tick(world, NOW + 300)
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).send_attempts, 1)

    def test_a_held_clip_named_mp_is_sent_as_mp4_once_its_hold_is_resolved_and_its_copy_keeps_its_name(self):
        world = ManagedWorld(self)
        export = world.run_managed(single("IMG_5021.JPG"), parts=1)
        data, hold = fixtures.TINY_VIDEO.read_bytes(), world.root / f"_inbox/jo/review/export-1/{MP_CLIP}"
        hold.parent.mkdir(parents=True, exist_ok=True)
        hold.write_bytes(data)
        decision = DedupeDecision(export_id=export.id, account_id=world.account, source_path=f"{GOOGLE_PHOTOS}/{PHOTOS}{MP_CLIP}", person_id=world.ids["jo"], tier=4,
                                  reason="made-up near duplicate", decided_by="auto", decided_at=NOW)
        world.opened.add(decision)
        world.opened.flush()
        kept = ReviewItem(decision_id=decision.id, hold_path=str(hold.relative_to(world.root)), hold_sha1=hashlib.sha1(data, usedforsecurity=False).hexdigest())
        world.opened.add(kept)
        world.opened.commit()
        review.resolve(world.opened, world.photos, kept.id, "keep_both", NOW + 5, review.FileEffects())
        receipt = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"review:{kept.id}")).one()
        held = managed_metadata.intend({}, xmp.GoogleMetadata.of(None), "VIDEO")
        receipt.metadata_hold, receipt.expected_metadata, receipt.updated_at = held.hold, managed_metadata.snapshot(held), NOW + 5
        world.opened.commit()
        receipt_id = receipt.id
        resolution_id = self.resolve(world, receipt_id)
        with no_leaks(self, MP_CLIP, KEY, SECRET, world.fake.url), mock.patch.object(managed_ingest.time, "sleep"):
            self.tick(world)
        self.assertEqual((world.opened.get(ManagedHoldResolution, resolution_id).state, world.opened.get(ManagedImportReceipt, receipt_id).state), ("applied", "committed"))
        self.assertEqual([(asset.name, asset.kind, asset.data) for asset in world.fake.state.assets if asset.data == data], [(f"{MP_CLIP}.mp4", "VIDEO", data)])
        self.assertEqual(hold.read_bytes(), data)

    def test_a_quicktime_instant_keeps_its_utc_value_when_the_owner_supplies_an_offset(self):
        tags = {"QuickTime:CreateDate": "2021:11:01 19:18:17"}
        google = xmp.GoogleMetadata.of(None)
        own = managed_metadata.intend(tags, google, "VIDEO")
        self.assertEqual((own.hold, own.taken_from, own.offset), (None, "file_utc", 0))
        intended = managed_metadata.intend(tags, google, "VIDEO", owner=managed_metadata.OwnerValues(offset=-30))
        self.assertEqual(managed_metadata.taken_text(intended), "2021-11-01T18:48:17-00:30")


HANDSET_CLOCK = {"taken": "2016:07:09 03:04:05"}
HANDSET_GOOGLE_TAKEN = 1241593689
HANDSET_GOOGLE_TEXT = "2009-05-06T07:08:09+00:00"


def disagreeing_clock(world):
    def build(builder):
        builder.photo(NAME, data=world.scratch_jpeg("handset.jpg", colour=(70, 80, 90), **HANDSET_CLOCK), gps=None, taken=HANDSET_GOOGLE_TAKEN, part=0)
    return build


HELD_BEFORE_AUTOMATIC = mock.patch.object(managed_metadata, "automatic_google_instant", return_value=None)
HELD_BEFORE_GOOGLE_WON = mock.patch.object(managed_metadata, "google_time", return_value=None)


class UseGoogleTimeApplyTests(unittest.TestCase):
    def imports(self):
        world = ManagedWorld(self)
        with HELD_BEFORE_GOOGLE_WON:
            world.run_managed(disagreeing_clock(world), parts=1)
        row = world.opened.scalars(select(ManagedImportReceipt)).one()
        return world, row.id

    def use_google(self, world, receipt_id, action="use_google"):
        row = hold_resolutions.resolve(world.opened, receipt_id, action, None, None, None, NOW + 60)
        world.opened.commit()
        return row.id

    def tick(self, world, now=NOW + 100):
        finish_export.finish_ready(world.opened, world.settings, now, world.tools)
        world.opened.expire_all()

    def test_a_hand_set_clock_held_before_googles_time_won_still_has_a_card_that_offers_googles_time(self):
        world, receipt_id = self.imports()
        receipt = world.opened.get(ManagedImportReceipt, receipt_id)
        self.assertEqual(receipt.metadata_hold, "unknown_offset")
        self.assertEqual(json.loads(receipt.hold_facts)["wall_clock"], "2016-07-09T03:04:05")
        self.assertEqual(json.loads(receipt.hold_facts)["google_utc"], float(HANDSET_GOOGLE_TAKEN))
        self.assertEqual(holds.allowed("unknown_offset", holds.facts_of(receipt.hold_facts)), ["offset", "use_google", "skip"])

    def test_a_file_with_no_clock_is_offered_resolved_and_sent_with_googles_instant_as_utc_from_the_facts_ingest_really_writes(self):
        for name, tags in (("no date at all", {}), ("only a ModifyDate", {"ModifyDate": "2016:04:24 12:01:08"})):
            with self.subTest(name):
                def build(builder, tags=tags):
                    path = builder.root / "scratch-undated.jpg"
                    fixtures.make_jpeg(path, size=(32, 24), colour=(builder.random.randrange(256), 9, 9))
                    if tags:
                        fixtures.set_tags(path, tags)
                    data = path.read_bytes()
                    path.unlink()
                    builder.photo(NAME, data=data, gps=None, taken=HANDSET_GOOGLE_TAKEN, part=0)

                world = ManagedWorld(self)
                with HELD_BEFORE_AUTOMATIC:
                    world.run_managed(build, parts=1)
                receipt = world.opened.scalars(select(ManagedImportReceipt)).one()
                facts = json.loads(receipt.hold_facts)
                self.assertEqual((receipt.state, receipt.metadata_hold, facts["wall_clock"], facts["file_utc"], facts["google_utc"]),
                                 ("prepared", "unknown_offset", None, None, float(HANDSET_GOOGLE_TAKEN)))
                found, _ = holds.listing(world.opened, None, None, None, NOW)
                hold_resolutions.attach(world.opened, found, NOW)
                self.assertEqual(found[0]["actions"], ["offset", "use_google", "skip"])
                self.use_google(world, receipt.id)
                self.tick(world)
                self.tick(world)
                self.assertEqual(world.opened.get(ManagedImportReceipt, receipt.id).state, "committed")
                self.assertIn(b'photoshop:DateCreated="2009-05-06T07:08:09+00:00"', world.fake.state.assets[0].sidecar)
                intended = managed_metadata.intended_of(world.opened.get(ManagedImportReceipt, receipt.id).expected_metadata)
                self.assertEqual(intended.taken_from, "owner")
                self.assertEqual(world.opened.scalars(select(Event).where(Event.type == managed_ingest.AUTO_GOOGLE_EVENT)).all(), [])

    def test_the_import_tick_uploads_googles_instant_as_utc_ignoring_the_clock_and_never_touches_the_media(self):
        world, receipt_id = self.imports()
        before = world.files()
        resolution_id = self.use_google(world, receipt_id)
        self.assertEqual(world.fake.state.assets, [])
        with no_leaks(self, NAME, KEY, SECRET, world.fake.url):
            self.tick(world)
            self.tick(world)
            self.tick(world, NOW + 200)
        receipt = world.opened.get(ManagedImportReceipt, receipt_id)
        row = world.opened.get(ManagedHoldResolution, resolution_id)
        self.assertEqual((row.action, row.state, row.result, receipt.state, receipt.metadata_hold), ("use_google", "applied", "cleared", "committed", None))
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((intended.taken_from, intended.offset, managed_metadata.taken_text(intended)), ("owner", 0, HANDSET_GOOGLE_TEXT))
        self.assertEqual(dict(intended.sidecar)[xmp.CREATED], "2009:05:06 07:08:09+00:00")
        self.assertEqual(len(world.fake.state.assets), 1)
        asset = world.fake.state.assets[0]
        self.assertIn(b'photoshop:DateCreated="2009-05-06T07:08:09+00:00"', asset.sidecar)
        self.assertIn(b'exif:DateTimeOriginal="2009-05-06T07:08:09+00:00"', asset.sidecar)
        self.assertNotIn(b"2016", asset.sidecar)
        self.assertEqual(world.files(), before)
        requests = [f"{method} {path}" for method, path in world.fake.requests()]
        self.assertEqual(requests.count("POST /api/assets"), 1)
        self.assertTrue(all(ALLOWED.fullmatch(request) for request in requests))
        self.assertEqual(world.opened.scalars(select(Event.detail).where(Event.type == hold_resolutions.APPLIED_EVENT)).one(), "cleared")

    def test_retrying_the_tick_after_it_was_applied_sends_nothing_twice(self):
        world, receipt_id = self.imports()
        self.use_google(world, receipt_id)
        for step in range(4):
            self.tick(world, NOW + 100 + step)
        self.assertEqual(world.fake.requests().count(("POST", "/api/assets")), 1)
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).state, "committed")
        with self.assertRaises(hold_resolutions.Conflict):
            self.use_google(world, receipt_id)

    def test_a_resolution_that_was_undone_before_the_tick_is_not_applied_and_the_photo_is_released_with_googles_time_instead(self):
        world, receipt_id = self.imports()
        resolution_id = self.use_google(world, receipt_id)
        hold_resolutions.undo(world.opened, receipt_id, None, NOW + 70)
        world.opened.commit()
        with HELD_BEFORE_GOOGLE_WON:
            self.tick(world)
        self.assertEqual(world.fake.state.assets, [])
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).metadata_hold, "unknown_offset")
        self.tick(world, NOW + 120)
        receipt = world.opened.get(ManagedImportReceipt, receipt_id)
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((receipt.state, intended.taken_from, intended.offset, managed_metadata.taken_text(intended)), ("committed", "google", 0, HANDSET_GOOGLE_TEXT))
        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "undone")

    def test_a_receipt_of_another_owner_is_not_sent(self):
        world, receipt_id = self.imports()
        resolution_id = self.use_google(world, receipt_id)
        person = world.jo()
        owner = person.immich_user_id
        person.immich_user_id = "99999999-9999-4999-8999-999999999999"
        world.opened.commit()
        self.tick(world)
        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "recorded")
        self.assertEqual(world.fake.state.assets, [])
        person.immich_user_id = owner
        world.opened.commit()
        self.tick(world, NOW + 120)
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).state, "committed")

    def test_a_google_instant_that_is_gone_when_the_tick_reads_it_is_never_replaced_by_the_clock(self):
        world, receipt_id = self.imports()
        resolution_id = self.use_google(world, receipt_id)
        before = world.opened.get(ManagedImportReceipt, receipt_id).expected_metadata
        with mock.patch.object(xmp.GoogleMetadata, "of", return_value=xmp.GoogleMetadata(None, None, None, None)):
            self.tick(world)
            self.assertIsNone(world.alert(f"managed:resolution-google:{resolution_id}"))
            self.tick(world, NOW + 2 * DAY)
        self.assertIsNotNone(world.alert(f"managed:resolution-google:{resolution_id}"))
        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "recorded")
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).expected_metadata, before)
        self.assertEqual(world.fake.state.assets, [])

    def test_a_backfill_copy_is_sent_with_googles_instant_and_its_file_is_untouched(self):
        world = BackfillWorld(self)
        with HELD_BEFORE_GOOGLE_WON:
            world.run_managed(disagreeing_clock(world), parts=1)
            world.backfill()
        item = world.google_only_item(NAME)
        copy = (world.root / item.path).read_bytes()
        receipt = world.opened.scalars(select(ManagedImportReceipt)).one()
        self.assertEqual(receipt.metadata_hold, "unknown_offset")
        self.assertIn("use_google", holds.allowed("unknown_offset", holds.facts_of(receipt.hold_facts)))
        resolution_id = self.use_google(world, receipt.id)
        before = world.files()
        self.tick(world)
        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "applied")
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt.id).state, "committed")
        asset = world.fake.state.assets[0]
        self.assertEqual(asset.data, copy)
        self.assertIn(b'photoshop:DateCreated="2009-05-06T07:08:09+00:00"', asset.sidecar)
        self.assertEqual(world.files(), before)

    def test_a_kept_pair_is_sent_with_googles_instant_and_its_hold_copy_is_untouched(self):
        world = ManagedWorld.ran(self)[0]
        review_id = world.opened.scalars(select(ReviewItem.id)).one()
        review.resolve(world.opened, world.photos, review_id, "keep_both", NOW + 5, review.FileEffects())
        kept = world.opened.get(ReviewItem, review_id)
        receipt = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"review:{review_id}")).one()
        path = world.root / kept.hold_path
        handset = world.scratch_jpeg("kept-handset.jpg", colour=(70, 80, 90), **HANDSET_CLOCK)
        path.write_bytes(handset)
        sidecar = json.loads(kept.sidecar_json or "{}")
        stamp = {"timestamp": str(HANDSET_GOOGLE_TAKEN), "formatted": "taken"}
        kept.sidecar_json = json.dumps(sidecar | {"photoTakenTime": stamp}, sort_keys=True)
        google = xmp.GoogleMetadata.of(kept.sidecar_json)
        tags = world.tools.read([path])[path]
        with HELD_BEFORE_GOOGLE_WON:
            held = managed_metadata.intend(tags, google, "IMAGE")
        self.assertEqual(held.hold, "unknown_offset")
        digest = hashlib.sha1(path.read_bytes()).hexdigest()
        receipt.source_sha1, receipt.expected_bytes, kept.hold_sha1 = digest, path.stat().st_size, digest
        receipt.metadata_hold, receipt.expected_metadata, receipt.updated_at = held.hold, managed_metadata.snapshot(held), NOW + 5
        receipt.hold_facts = managed_metadata.held_facts(tags, google, held)
        world.opened.commit()
        receipt_id = receipt.id
        self.assertIn("use_google", holds.allowed("unknown_offset", holds.facts_of(receipt.hold_facts)))
        resolution_id = self.use_google(world, receipt_id)
        before = path.read_bytes()
        self.tick(world, NOW + 200)
        self.assertEqual(world.opened.get(ManagedHoldResolution, resolution_id).state, "applied")
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id).state, "committed")
        self.assertEqual(path.read_bytes(), before)
        self.assertIn(b'photoshop:DateCreated="2009-05-06T07:08:09+00:00"', world.fake.state.assets[-1].sidecar)
