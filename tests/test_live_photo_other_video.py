import contextlib
import json
import unittest
import uuid
from unittest import mock

from sqlalchemy import func, select, update

from darkroom.domain import (events, exception_breakdowns, hold_automatic, hold_resolutions, managed_ingest, managed_metadata, managed_parity, managed_upload,
                             retention_gate, third_copies)
from darkroom.domain.ingest import finish_export, hold_readback
from darkroom.providers import immich
from darkroom.storage.models import (DedupeDecision, Event, ManagedAssetVersion, ManagedBackfillDecision, ManagedBackfillItem, ManagedCompound, ManagedHoldResolution, ManagedImportIntent,
                                     ManagedImportReceipt, MediaItem, PixelCopy)
from tests.fakes.immich import FakeAsset
from tests.import_world import NOW
from tests.test_backfill import BackfillWorld, live_only
from tests.test_hold_recheck import UNAVAILABLE, BackfillPairs, needing_you, transferred_away
from tests.test_managed_ingest import KEY, OWNER
from tests.test_managed_live_photo import LiveWorld, live

DAY = managed_ingest.SETTLE_SECONDS
STRANGER = str(uuid.uuid4())


def phone_video(world, **changes):
    fields = {"owner_id": OWNER, "kind": "VIDEO", "visibility": "hidden", "name": "IMG_9001.MOV"} | changes
    asset = FakeAsset(str(uuid.uuid4()), data=b"the phone's own video, made up", **fields)
    world.fake.add_asset(asset)
    return asset


@contextlib.contextmanager
def immich_links_to(world, video_id):
    real = managed_upload.upload_receipt

    def uploaded(*args, **kwargs):
        report = real(*args, **kwargs)
        for asset in world.fake.state.assets:
            if asset.kind == "IMAGE" and asset.live_video_id is not None:
                asset.live_video_id = video_id
        return report

    with mock.patch.object(managed_upload, "upload_receipt", uploaded):
        yield


class OtherVideos(BackfillPairs):
    def halves(self, world):
        still, = (asset for asset in world.fake.state.assets if asset.kind == "IMAGE")
        sent, = (asset for asset in world.fake.state.assets if asset.name == "IMG_3001.MOV")
        return still, sent

    def held_by_an_earlier_version(self, link=None):
        world = self.pair("live_still")
        still, _sent = self.halves(world)
        other = phone_video(world)
        still.live_video_id = other.id if link is None else link
        receipt, = self.held_receipts(world)
        world.opened.add(ManagedHoldResolution(receipt_id=receipt.id, hold="not_settled", action="recheck", state="superseded", result="still_unusable",
                                               decided_at=NOW + 150, applied_at=NOW + 150))
        events.record(world.opened, NOW + 150, hold_automatic.RECHECKED_EVENT, f"receipt {receipt.id}", "not_settled recheck")
        world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt.id).values(metadata_hold="unusable", hold_facts=UNAVAILABLE))
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == world.google_only_item("IMG_3001.HEIC").id).values(reason="unusable"))
        world.opened.commit()
        self.assertEqual(needing_you(world), [("backfill", "backfill_not_settled"), ("hold", "unusable")])
        return world, other

    def further_checks(self, world):
        return world.opened.scalar(select(func.count()).select_from(Event).where(Event.type == hold_automatic.OTHER_VIDEO_EVENT))

    def facts(self, world):
        return [json.loads(receipt.hold_facts) for receipt in self.held_receipts(world)]

    def assert_held_once(self, world, cause, checks=1):
        rows, sent = self.rows(world), len(world.fake.requests())
        self.assertEqual((self.facts(world), self.further_checks(world)), ([{"kind": "unavailable", "link": cause}], checks))
        self.assertEqual([row["custody"] for row in exception_breakdowns.unusable_holds(world.opened)], [cause])
        for number in range(4):
            self.tick(world, NOW + 300 + number * 7200)
            world.backfill(at=NOW + 400 + number * 7200)
        self.assertEqual((self.rows(world), len(world.fake.requests()), self.further_checks(world)), (rows, sent, checks))
        self.assertEqual(world.report(), {"unusable": ["IMG_3001.HEIC"], "not_settled": ["IMG_3001.MOV"]})
        self.assertEqual({row.state for row in world.opened.scalars(select(ManagedImportReceipt))} & {"committed"}, set())

    def assert_accepted(self, world, other):
        still, sent = self.halves(world)
        self.assert_mapped(world, 2)
        self.assertEqual((still.live_video_id, other.visibility, sent.visibility, other.trashed, sent.trashed), (other.id, "hidden", "hidden", False, False))
        rows = {version.asset_id: version for version in world.opened.scalars(select(ManagedAssetVersion))}
        self.assertEqual({asset_id: version.linked_video_asset_id for asset_id, version in rows.items()}, {still.id: None, sent.id: None})
        self.assertEqual(json.loads(rows[still.id].metadata_snapshot)["live_video_id"], other.id)


class AcceptedAsImmichHasItTests(OtherVideos):
    def test_one_already_held_is_released_by_one_further_check_and_both_photos_leave_the_list(self):
        world, other = self.held_by_an_earlier_version()
        before = world.library()
        self.tick(world, NOW + 200)
        self.assertEqual(self.rows(world)[1:], [("unusable", "recheck", "applied", "rechecked")])
        self.assertEqual(needing_you(world), [])
        world.backfill(at=NOW + 300)
        self.assert_accepted(world, other)
        self.assertEqual((self.further_checks(world), world.library(), world.count(PixelCopy)), (1, before, 0))
        for number in range(3):
            self.tick(world, NOW + 400 + number * 7200)
        self.assertEqual((len(self.rows(world)), self.further_checks(world)), (2, 1))

    def test_a_new_one_is_accepted_by_the_check_after_a_day_without_a_second_one(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        other = phone_video(world)
        with immich_links_to(world, other.id):
            world.backfill()
        self.assertEqual([receipt.metadata_hold for receipt in self.held_receipts(world)], ["not_linked"])
        self.tick(world, NOW + 150)
        self.assertEqual((self.rows(world), world.report()), ([], {"pending": ["IMG_3001.HEIC", "IMG_3001.MOV"]}))
        world.backfill(at=NOW + 200 + DAY)
        self.assertEqual(world.report(), {"not_settled": ["IMG_3001.HEIC", "IMG_3001.MOV"]})
        self.tick(world, NOW + 300 + DAY)
        world.backfill(at=NOW + 400 + DAY)
        self.assert_accepted(world, other)
        self.assertEqual(self.further_checks(world), 0)

    def test_a_link_immich_changes_only_after_the_metadata_was_verified_is_accepted_when_the_photo_is_committed(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        other = phone_video(world)
        real = managed_metadata.commit_compound

        def linked_first(*args, **kwargs):
            still, _sent = self.halves(world)
            still.live_video_id = other.id
            return real(*args, **kwargs)

        with mock.patch.object(managed_metadata, "commit_compound", linked_first):
            world.backfill()
        self.assertEqual((world.report(), self.rows(world)), ({}, []))
        evidence = {json.loads(row.metadata_evidence)["live_video_id"] for row in world.opened.scalars(select(ManagedImportReceipt))}
        self.assertEqual((evidence, {row.outcome for row in world.opened.scalars(select(ManagedBackfillItem))}), ({other.id, None}, {"mapped"}))

    def test_an_import_that_ends_this_way_is_accepted_too_and_its_files_are_still_held(self):
        world = LiveWorld(self)
        other = phone_video(world)
        with immich_links_to(world, other.id):
            export = world.run_live(live)
        self.assertEqual(world.receipts()["IMG_3001.HEIC"][2], "not_linked")
        world.opened.execute(update(ManagedImportReceipt).values(bytes_verified_at=NOW - DAY))
        world.opened.commit()
        before, zips = world.files(), world.zips(export)
        with mock.patch.object(hold_readback.time, "sleep"), mock.patch.object(managed_ingest.time, "sleep"):
            for number in range(3):
                finish_export.finish_ready(world.opened, world.settings, NOW + 120 + number * 120, world.tools)
        self.assertEqual({name: (row[0], row[2]) for name, row in world.receipts().items()}, {"IMG_3001.HEIC": ("committed", None), "IMG_3001.MOV": ("committed", None)})
        still = world.asset_named("IMG_3001.HEIC")
        self.assertEqual((still.live_video_id, world.uploads(), world.zips(export), world.files()), (other.id, 2, zips, before))
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])
        intent = world.opened.scalars(select(ManagedImportIntent)).one()
        for receipt in world.opened.scalars(select(ManagedImportReceipt)):
            self.assertEqual(retention_gate.receipt_need(world.opened, intent, receipt.resource_key, receipt.source_sha1),
                             retention_gate.Dependency(reason=retention_gate.KEEPER_NOT_MANAGED))

    def test_a_check_that_finds_other_metadata_too_still_ends_accepted(self):
        world, other = self.held_by_an_earlier_version()
        still, _sent = self.halves(world)
        still.exif = still.exif | {"description": "written in Immich since"}
        for at in (NOW + 200, NOW + 300):
            self.tick(world, at)
        world.backfill(at=NOW + 400)
        self.assert_accepted(world, other)
        self.assertEqual(self.further_checks(world), 1)

    def test_parity_finds_nothing_wrong_until_immich_no_longer_shows_the_accepted_video(self):
        world, other = self.held_by_an_earlier_version()
        self.tick(world, NOW + 200)
        world.backfill(at=NOW + 300)

        def mismatches():
            reader = immich.ManagedReader(immich.Client.at(world.settings), KEY, OWNER, access="read_or_import")
            return dict(managed_parity.run(world.opened, world.jo(), reader).mismatches)

        self.assertEqual(mismatches(), {})
        other.trashed = True
        self.assertEqual(mismatches(), {"link_broken": 1})


class StaysHeldTests(OtherVideos):
    def test_a_video_that_is_not_the_persons_own_hidden_video_is_refused_and_named(self):
        for name, change in (("another person's", {"owner_id": STRANGER}), ("in the trash", {"trashed": True}), ("offline", {"offline": True}),
                             ("in an external library", {"library_id": str(uuid.uuid4())}), ("a photo", {"kind": "IMAGE"}), ("shown on its own", {"visibility": "timeline"}),
                             ("archived", {"visibility": "archive"})):
            with self.subTest(name):
                world, other = self.held_by_an_earlier_version()
                still, _sent = self.halves(world)
                for field, value in change.items():
                    setattr(other, field, value)
                if "kind" in change:
                    other.name = "IMG_9001.JPG"
                self.tick(world, NOW + 200)
                self.assert_held_once(world, "linked_video_unusable")
                self.assertEqual(still.live_video_id, other.id)

    def halves(self, world):
        still, = (asset for asset in world.fake.state.assets if asset.name == "IMG_3001.HEIC")
        sent, = (asset for asset in world.fake.state.assets if asset.name == "IMG_3001.MOV")
        return still, sent

    def test_a_video_immich_no_longer_has_and_a_link_to_the_still_itself_are_refused(self):
        for itself in (False, True):
            with self.subTest(itself=itself):
                world, _other = self.held_by_an_earlier_version(link=str(uuid.uuid4()))
                still, _sent = self.halves(world)
                if itself:
                    still.live_video_id = still.id
                self.tick(world, NOW + 200)
                self.assert_held_once(world, "linked_video_unusable")

    def test_a_still_with_no_link_is_refused_and_named(self):
        world, _other = self.held_by_an_earlier_version()
        still, _sent = self.halves(world)
        still.live_video_id = None
        self.tick(world, NOW + 200)
        self.assert_held_once(world, "still_not_linked")

    def test_a_still_whose_sent_video_has_no_receipt_in_immich_is_refused_and_named(self):
        world, _other = self.held_by_an_earlier_version()
        world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.metadata_hold.is_(None))
                             .values(state="prepared", asset_id=None, upload_outcome=None, metadata_evidence=None, metadata_verified_at=None, verified_sha1=None, verified_bytes=None,
                                     bytes_verified_at=None))
        world.opened.commit()
        self.tick(world, NOW + 200)
        self.assertEqual((self.facts(world), self.further_checks(world)), ([{"kind": "unavailable", "link": "sent_video_missing"}], 1))

    def test_a_sent_video_that_fails_its_own_check_is_held_itself_and_nothing_is_committed(self):
        for name, change, kind in (("offline", {"offline": True}, "offline"), ("other bytes", {"data": b"changed in Immich"}, "other_bytes"),
                                   ("another size", {"reported_size": 7}, "other_bytes"), ("in an external library", {"library_id": str(uuid.uuid4())}, "external")):
            with self.subTest(name):
                world, _other = self.held_by_an_earlier_version()
                _still, sent = self.halves(world)
                for field, value in change.items():
                    setattr(sent, field, value)
                self.tick(world, NOW + 200)
                held = self.held_receipts(world)
                self.assertEqual([(receipt.asset_id, receipt.metadata_hold, json.loads(receipt.hold_facts)) for receipt in held], [(sent.id, "unusable", {"kind": kind})])
                rows, asked = self.rows(world), len(world.fake.requests())
                for number in range(3):
                    self.tick(world, NOW + 300 + number * 7200)
                    world.backfill(at=NOW + 400 + number * 7200)
                self.assertEqual((self.rows(world), len(world.fake.requests()), self.further_checks(world)), (rows, asked, 1))
                self.assertEqual({row.outcome for row in world.opened.scalars(select(ManagedBackfillItem))}, {"exception"})
                self.assertIsNone(world.opened.scalars(select(ManagedCompound)).one().committed_at)

    def test_a_sent_video_whose_size_immich_does_not_report_yet_waits_and_is_then_accepted(self):
        world, _other = self.held_by_an_earlier_version()
        _still, sent = self.halves(world)
        real = immich.stored_size
        with mock.patch.object(immich, "stored_size", lambda info: None if real(info) == len(sent.data) else real(info)):
            self.tick(world, NOW + 200)
        self.assertEqual({row.state for row in world.opened.scalars(select(ManagedImportReceipt))}, {"metadata_verified"})
        self.tick(world, NOW + 200 + 7200)
        world.backfill(at=NOW + 300 + 7200)
        self.assertEqual(world.report(), {})

    def test_a_live_photo_moved_to_another_person_is_not_committed_with_another_video(self):
        world, _other = self.held_by_an_earlier_version()
        world.opened.execute(update(ManagedImportReceipt).values(state="metadata_verified", metadata_hold=None, hold_facts=None, metadata_evidence="{}", metadata_verified_at=NOW))
        world.opened.execute(update(ManagedImportIntent).values(kind="transfer"))
        world.opened.commit()
        compound = world.opened.scalars(select(ManagedCompound)).one()
        reader = immich.ManagedReader(immich.Client.at(world.settings), KEY, OWNER, access="import")
        report = managed_metadata.commit_compound(world.opened, reader, compound.intent_id, compound.compound_key, NOW + 200)
        self.assertEqual((report.outcome, report.reason), ("pending", managed_metadata.REASONS["not_linked"]))

    def test_the_further_check_is_only_for_what_an_earlier_version_held_without_naming_the_link(self):
        for name, values in (("a named cause", {"hold_facts": json.dumps({"kind": "unavailable", "link": "still_not_linked"})}),
                             ("another refusal", {"hold_facts": json.dumps({"kind": "offline"})}), ("no facts", {"hold_facts": None}), ("declined", {"metadata_hold": "declined"})):
            with self.subTest(name):
                world, _other = self.held_by_an_earlier_version()
                receipt, = self.held_receipts(world)
                self.assertEqual(hold_automatic.other_videos_due(world.opened), [receipt.id])
                world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt.id).values(**values))
                world.opened.commit()
                self.assertEqual((hold_automatic.other_videos_due(world.opened), hold_automatic.recheck_other_video(world.opened, receipt.id, NOW + 200)), ([], 0))

    def test_a_photo_moved_to_another_person_gets_no_further_check(self):
        world, _other = self.held_by_an_earlier_version()
        transferred_away(world, self.held_receipts(world)[0])
        self.assertEqual(hold_automatic.other_videos_due(world.opened), [])


class PersonWinsTests(OtherVideos):
    def test_a_persons_open_decision_on_the_hold_or_standing_choice_on_either_half_keeps_the_further_check_away(self):
        for name in ("skip", "IMG_3001.HEIC", "IMG_3001.MOV"):
            with self.subTest(name):
                world, _other = self.held_by_an_earlier_version()
                receipt, = self.held_receipts(world)
                if name == "skip":
                    hold_resolutions.resolve(world.opened, receipt.id, "skip", None, None, 1, NOW + 180)
                else:
                    row = world.opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == world.google_only_item(name).id)).one()
                    world.opened.add(ManagedBackfillDecision(backfill_item_id=row.id, action="leave_out", prior_reason="unusable", prior_since=NOW, decided_by_person_id=1,
                                                             decided_at=NOW + 180))
                world.opened.commit()
                self.assertEqual((hold_automatic.other_videos_due(world.opened), hold_automatic.recheck_other_video(world.opened, receipt.id, NOW + 200)), ([], 0))
                if name != "skip":
                    world.opened.execute(update(ManagedBackfillDecision).values(undone_at=NOW + 190, undone_by_person_id=1))
                    world.opened.commit()
                    self.assertEqual(hold_automatic.other_videos_due(world.opened), [receipt.id])

    def test_a_person_who_asks_to_check_again_gets_the_same_answer(self):
        world, other = self.held_by_an_earlier_version()
        receipt, = self.held_receipts(world)
        hold_resolutions.resolve(world.opened, receipt.id, "recheck", None, None, 1, NOW + 180)
        world.opened.commit()
        self.tick(world, NOW + 200)
        world.backfill(at=NOW + 300)
        self.assertEqual((world.report(), self.further_checks(world), self.halves(world)[0].live_video_id), ({}, 0, other.id))


class NothingNewlyDeletableTests(OtherVideos):
    def test_neither_file_becomes_a_third_copy_to_remove_or_proof_for_a_later_zip(self):
        world, _other = self.held_by_an_earlier_version()
        self.tick(world, NOW + 200)
        world.backfill(at=NOW + 300)
        person = world.jo()
        for row in world.opened.scalars(select(ManagedBackfillItem)).all():
            item, version = world.opened.get(MediaItem, row.item_id), world.opened.get(ManagedAssetVersion, row.version_id)
            self.assertEqual((row.outcome, third_copies.dependency(world.opened, person, item, version)), ("mapped", "pair_link_differs"))
            decision = DedupeDecision(matched_item_id=item.id)
            intent = world.opened.get(ManagedImportIntent, world.opened.scalars(select(ManagedImportReceipt.intent_id)).first())
            self.assertEqual(retention_gate.keeper_need(world.opened, intent, decision, None), retention_gate.Dependency(reason=retention_gate.KEEPER_NOT_MANAGED))

    def test_a_live_photo_linked_as_it_was_sent_is_refused_neither_way(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        world.backfill()
        for item in world.opened.scalars(select(MediaItem)).all():
            self.assertFalse(managed_metadata.linked_elsewhere(world.opened, f"media-item:{item.id}"))


if __name__ == "__main__":
    unittest.main()
