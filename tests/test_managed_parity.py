import ast
import base64
import contextlib
import hashlib
import io
import json
import unittest
import uuid
from pathlib import Path
from unittest import mock

from sqlalchemy import MetaData, delete, func, insert, select, update

import run
from darkroom.domain import backfill, managed_ingest, managed_parity, managed_parity_command, review
from darkroom.domain.ingest import finish_export
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import (Event, ManagedAssetOrigin, ManagedAssetVersion, ManagedCompoundMember, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt,
                                     ManagedSameShotHold, MediaItem, Person, ReviewItem, TakeoutEntry, Export, Transfer, TransferItem)
from tests.import_world import NOW, tree
from tests.privacy import no_leaks
from tests.test_backfill import BackfillWorld, live_only
from tests.test_managed_backfill_command import KEY as CLI_KEY
from tests.test_managed_backfill_command import CommandCase
from tests.test_managed_ingest import KEY, OWNER, SECRET, ManagedWorld


def two(builder):
    builder.photo("IMG_5001.JPG", gps=(45.4, 12.3), description="A made-up quay", part=0)
    builder.photo("IMG_5002.JPG", gps=(46.1, 11.2), part=0)


def three(builder):
    two(builder)
    builder.photo("IMG_5003.JPG", gps=(44.2, 10.1), part=0)


def with_live_photo(builder):
    two(builder)
    live_only(builder)


class ParityWorld(BackfillWorld):
    carried = ()

    def mapped(self, build, parts, phone_live):
        export = self.run_managed(build, parts=parts)
        if phone_live:
            self.phone_live()
        self.backfill()
        return export

    def asset_of(self, name):
        sha = self.google_only_item(name).sha1
        return next(asset for asset in self.fake.state.assets if hashlib.sha1(asset.data, usedforsecurity=False).hexdigest() == sha)

    def phone_asset(self, name):
        return next(asset for asset in self.fake.state.assets if asset.name == name)

    def parity(self, **options):
        self.opened.expire_all()
        return managed_parity_command.compare(self.opened, self.settings, self.jo(), **options)

    def mismatches(self):
        done = self.parity()
        found = {}
        for line in done.lines:
            if line.startswith("  ") and ": " in line and "(" in line and line.strip().split(":")[0] in managed_parity.MISMATCHES:
                found[line.strip().split(":")[0]] = int(line.split(": ")[1].split(" ")[0])
        return done.code, found


def dump(engine):
    meta = MetaData()
    with engine.connect() as connection:
        meta.reflect(connection)
        return {table.name: sorted(tuple(map(repr, row)) for row in connection.execute(select(table)).all()) for table in meta.sorted_tables}


def clean_world(test, live=True):
    return ParityWorld.prepared(test, "mapped", two, 1, live)[0]


class CleanTests(unittest.TestCase):
    def test_a_person_whose_every_item_is_mapped_and_read_back_is_at_parity_and_exits_zero(self):
        world = clean_world(self)
        done = world.parity()
        self.assertEqual(done.code, managed_parity_command.COMPLETE)
        self.assertEqual(done.lines[-1], "Parity: complete")
        self.assertIn("  Committed receipts (sent or mapped by an import or the backfill): 2 at parity of 2 checked", done.lines)
        self.assertIn("  Other mapped versions (phone originals and owner decisions): 2 at parity of 2 checked", done.lines)
        self.assertIn("  Originals read back and matched: 4", done.lines)
        self.assertIn("Mismatches (Darkroom believes the asset is in Immich, Immich disagrees): 0", done.lines)
        self.assertIn("Exceptions (not mapped, or held for a decision): 0", done.lines)

    def test_the_audit_still_downloads_every_original_that_an_upload_path_no_longer_downloads(self):
        world = clean_world(self)
        uploaded = {world.asset_of(name).id for name in ("IMG_5001.JPG", "IMG_5002.JPG")}
        sizes = {asset.id: len(asset.data) for asset in world.fake.state.assets}
        before = {path.split("/")[3] for _, path in world.fake.downloads()}
        served = world.fake.bytes_served()
        self.assertEqual(before & uploaded, set())
        world.parity()
        after = [path.split("/")[3] for _, path in world.fake.downloads()]
        self.assertTrue(uploaded <= set(after))
        self.assertEqual(world.fake.bytes_served() - served, sum(sizes[asset_id] for asset_id in after[len(before):]))
        self.assertEqual(len(after) - len(before), 4)

    def test_a_takeout_live_photo_compound_is_at_parity(self):
        world = ParityWorld.prepared(self, "mapped", with_live_photo, 1, False)[0]
        done = world.parity()
        self.assertEqual((done.code, done.lines[-1]), (managed_parity_command.COMPLETE, "Parity: complete"))
        self.assertIn("  Live Photo compounds: 1 at parity of 1 checked", done.lines)

    def test_batches_of_one_give_the_same_report_as_one_batch(self):
        world = ParityWorld.prepared(self, "mapped", with_live_photo, 1, True)[0]
        whole = world.parity().lines
        with mock.patch.object(managed_parity, "BATCH", 1):
            self.assertEqual(world.parity().lines, whole)

    def test_a_run_after_a_position_covers_part_and_is_never_parity(self):
        world = clean_world(self)
        done = world.parity(after="v0")
        self.assertEqual(done.code, managed_parity_command.PARTIAL)
        self.assertIn("Parity: not known (partial run)", done.lines)
        self.assertIn("  Committed receipts (sent or mapped by an import or the backfill): 0 at parity of 0 checked", done.lines)
        later = world.parity(after="c999999")
        self.assertEqual(later.code, managed_parity_command.PARTIAL)
        self.assertIn("  Other mapped versions (phone originals and owner decisions): 0 at parity of 0 checked", later.lines)
        first = world.opened.scalar(select(ManagedAssetVersion.id).order_by(ManagedAssetVersion.id.desc()).limit(1))
        self.assertIn("  Other mapped versions (phone originals and owner decisions): 0 at parity of 0 checked", world.parity(after=f"v{first}").lines)

    def test_an_after_that_is_not_a_position_is_refused(self):
        world = clean_world(self)
        done = world.parity(after="x1")
        self.assertEqual((done.code, done.refused), (managed_parity_command.NOT_RUN, True))
        self.assertIn(managed_parity_command.BAD_AFTER, done.lines[0])


class TransferredTests(unittest.TestCase):
    def moved(self, world, asset, video=None, state="trashed", trash=True):
        data = hashlib.sha1(asset.data, usedforsecurity=False).hexdigest()
        world.opened.execute(insert(Transfer).values(id=1, source_person_id=world.ids["jo"], target_person_id=world.ids["sam"], created_at=NOW, updated_at=NOW))
        world.opened.execute(insert(TransferItem).values(
            transfer_id=1, source_person_id=world.ids["jo"], source_asset_id=asset.id, source_sha1=data, state=state, trash_requested_at=NOW,
            trashed_at=NOW if state == "trashed" else None, reason="refused" if state == "refused" else None, video_asset_id=None if video is None else video.id,
            video_sha1=None if video is None else hashlib.sha1(video.data, usedforsecurity=False).hexdigest(), created_at=NOW, updated_at=NOW))
        world.opened.commit()
        if trash:
            asset.trashed = True
            if video is not None:
                video.trashed = True

    def test_a_moved_receipt_backed_source_and_a_moved_phone_original_stay_at_parity(self):
        world = clean_world(self)
        self.moved(world, world.asset_of("IMG_5001.JPG"))
        self.assertEqual(world.parity().code, managed_parity_command.COMPLETE)
        world = clean_world(self)
        self.moved(world, world.phone_asset("IMG_7002.JPG"), world.phone_asset("IMG_7002.MOV"))
        self.assertEqual(world.parity().code, managed_parity_command.COMPLETE)
        other = clean_world(self)
        other.phone_asset("IMG_7002.JPG").trashed = True
        self.assertEqual(other.parity().code, managed_parity_command.NOT_COMPLETE)

    def test_a_moved_receipt_backed_source_is_skipped_while_its_historical_receipt_stays(self):
        world = clean_world(self)
        asset = world.asset_of("IMG_5001.JPG")
        self.moved(world, asset)
        for state in ("trash_requested", "trashed"):
            world.opened.execute(update(TransferItem).values(state=state, trashed_at=NOW if state == "trashed" else None))
            world.opened.commit()
            done = world.parity()
            self.assertEqual(done.code, managed_parity_command.COMPLETE, state)
            self.assertIn("  Committed receipts (sent or mapped by an import or the backfill): 1 at parity of 1 checked", done.lines)
        self.assertEqual(world.opened.execute(select(func.count(ManagedImportReceipt.id)).where(ManagedImportReceipt.asset_id == asset.id)).scalar_one(), 1)

    def test_a_moved_takeout_live_photo_compound_is_skipped(self):
        world = ParityWorld.prepared(self, "mapped", with_live_photo, 1, False)[0]
        still = next(asset for asset in world.fake.state.assets if asset.live_video_id is not None)
        video = next(asset for asset in world.fake.state.assets if asset.id == still.live_video_id)
        self.moved(world, still, video)
        still.live_video_id = None
        done = world.parity()
        self.assertEqual((done.code, done.lines[-1]), (managed_parity_command.COMPLETE, "Parity: complete"))
        self.assertNotIn("  Live Photo compounds: 1 at parity of 1 checked", done.lines)

    def test_a_restored_source_stays_skipped(self):
        world = clean_world(self)
        asset = world.asset_of("IMG_5001.JPG")
        self.moved(world, asset)
        asset.trashed = False
        self.assertEqual(world.parity().code, managed_parity_command.COMPLETE)

    def test_a_planned_or_refused_transfer_does_not_excuse_a_trashed_asset(self):
        for state in ("planned", "verified", "refused"):
            with self.subTest(state=state):
                world = clean_world(self)
                self.moved(world, world.asset_of("IMG_5001.JPG"), state=state)
                self.assertEqual(world.mismatches(), (managed_parity_command.NOT_COMPLETE, {"trashed": 1}))

    def test_a_trashed_asset_that_was_not_transferred_still_reports_and_another_persons_ledger_does_not_excuse_it(self):
        world = clean_world(self)
        world.asset_of("IMG_5001.JPG").trashed = True
        self.assertEqual(world.mismatches(), (managed_parity_command.NOT_COMPLETE, {"trashed": 1}))
        other = clean_world(self)
        asset = other.asset_of("IMG_5001.JPG")
        self.moved(other, asset)
        other.opened.execute(update(TransferItem).values(source_person_id=other.ids["sam"]))
        other.opened.execute(update(Transfer).values(source_person_id=other.ids["sam"], target_person_id=other.ids["jo"]))
        other.opened.commit()
        self.assertEqual(other.mismatches(), (managed_parity_command.NOT_COMPLETE, {"trashed": 1}))


class MismatchTests(unittest.TestCase):
    def expect(self, world, code, count=1):
        status, found = world.mismatches()
        self.assertEqual((status, found), (managed_parity_command.NOT_COMPLETE, {code: count}))
        self.assertEqual(world.parity().lines[-1], "Parity: not complete")

    def test_an_asset_gone_from_immich(self):
        world = clean_world(self)
        world.fake.state.assets.remove(world.asset_of("IMG_5001.JPG"))
        self.expect(world, "gone")

    def test_a_trashed_asset(self):
        world = clean_world(self)
        world.asset_of("IMG_5001.JPG").trashed = True
        self.expect(world, "trashed")

    def test_an_offline_asset(self):
        world = clean_world(self)
        world.asset_of("IMG_5001.JPG").offline = True
        self.expect(world, "offline")

    def test_an_asset_in_an_external_library(self):
        world = clean_world(self)
        world.asset_of("IMG_5001.JPG").library_id = str(uuid.uuid4())
        self.expect(world, "external")

    def test_a_checksum_that_is_not_the_recorded_one(self):
        world = clean_world(self)
        world.asset_of("IMG_5001.JPG").checksum = base64.b64encode(hashlib.sha1(b"other", usedforsecurity=False).digest()).decode()
        self.expect(world, "checksum_differs")

    def test_read_back_bytes_that_are_not_the_recorded_bytes(self):
        world = clean_world(self)
        asset = world.asset_of("IMG_5001.JPG")
        asset.checksum = base64.b64encode(hashlib.sha1(asset.data, usedforsecurity=False).digest()).decode()
        asset.data = asset.data + b"changed"
        self.expect(world, "read_back_differs")

    def test_a_phone_original_whose_asset_is_gone_or_trashed(self):
        world = clean_world(self)
        world.fake.state.assets.remove(world.phone_asset("IMG_7002.MOV"))
        world.phone_asset("IMG_7002.JPG").trashed = True
        status, found = world.mismatches()
        self.assertEqual((status, found), (managed_parity_command.NOT_COMPLETE, {"gone": 1, "trashed": 1}))

    def test_a_version_that_was_never_verified_or_is_recorded_as_trashed(self):
        for state, code in (("observed", "not_verified"), ("trashed", "trashed"), ("missing", "gone"), ("offline", "offline")):
            with self.subTest(state):
                world = clean_world(self)
                phone = world.opened.execute(select(ManagedAssetVersion).join(ManagedAssetOrigin, ManagedAssetOrigin.version_id == ManagedAssetVersion.id)
                                             .where(ManagedAssetOrigin.kind == "phone", ManagedAssetVersion.kind == "IMAGE")).scalar_one()
                world.opened.execute(update(ManagedAssetVersion).where(ManagedAssetVersion.id == phone.id).values(state=state))
                world.opened.commit()
                self.expect(world, code)

    def test_a_mapped_version_with_no_origin(self):
        world = clean_world(self)
        world.opened.execute(delete(ManagedAssetOrigin).where(ManagedAssetOrigin.kind == "phone", ManagedAssetOrigin.asset_id == world.phone_asset("IMG_7002.JPG").id))
        world.opened.commit()
        self.expect(world, "no_origin")

    def test_a_version_and_receipt_that_disagree_on_the_bytes(self):
        world = clean_world(self)
        sha = world.google_only_item("IMG_5001.JPG").sha1
        world.opened.execute(update(ManagedAssetVersion).where(ManagedAssetVersion.sha1 == sha).values(bytes=ManagedAssetVersion.bytes + 1))
        world.opened.commit()
        self.expect(world, "receipt_differs")

    def test_a_version_of_another_type_than_immich_holds(self):
        world = clean_world(self)
        world.opened.execute(update(ManagedAssetVersion).where(ManagedAssetVersion.asset_id == world.phone_asset("IMG_7002.JPG").id).values(kind="VIDEO"))
        world.opened.commit()
        self.expect(world, "type_differs")

    def test_a_phone_live_photo_whose_still_lost_its_link_or_whose_video_is_not_hidden(self):
        for change in ("unlinked", "visible"):
            with self.subTest(change):
                world = clean_world(self)
                if change == "unlinked":
                    world.phone_asset("IMG_7002.JPG").live_video_id = None
                else:
                    world.phone_asset("IMG_7002.MOV").visibility = "timeline"
                self.expect(world, "link_broken")

    def test_a_takeout_compound_with_a_broken_link(self):
        world = ParityWorld.prepared(self, "mapped", with_live_photo, 1, False)[0]
        still = next(asset for asset in world.fake.state.assets if asset.live_video_id is not None)
        still.live_video_id = None
        self.expect(world, "link_broken")

    def test_a_takeout_compound_whose_receipts_are_not_its_members(self):
        world = ParityWorld.prepared(self, "mapped", with_live_photo, 1, False)[0]
        world.opened.execute(delete(ManagedCompoundMember).where(ManagedCompoundMember.role == "live_video"))
        world.opened.commit()
        self.expect(world, "compound_differs")

    def test_another_owner_is_a_mismatch_without_asking_immich(self):
        world = clean_world(self)
        reader = managed_parity_command.reader_for(world.settings, world.jo())
        claim = managed_parity.Claim("v1", "x", str(uuid.uuid4()), "a" * 40, 1, None, 1)
        self.assertEqual(managed_parity.judge(reader, claim, "gone", OWNER, True), (["other_owner"], False))

    def test_immich_that_stops_answering_stops_the_run_with_a_position_and_exit_two(self):
        world = clean_world(self)
        world.fake.state.intercept = lambda method, path, slug: 503 if path.startswith("/api/assets/") else None
        done = world.parity()
        self.assertEqual(done.code, managed_parity_command.NOT_RUN)
        self.assertIn(managed_parity_command.STOPPED.format(token="r0"), done.lines)
        self.assertEqual(done.lines[-1], "Parity: not complete")
        world.fake.state.intercept = None
        self.assertEqual(world.parity().code, managed_parity_command.COMPLETE)


class ExceptionTests(unittest.TestCase):
    def listed(self, world):
        return {(row.group, row.code): row for row in managed_parity.listed(world.opened, world.jo())}

    def test_files_in_google_only_and_phone_originals_with_no_mapping_are_exceptions(self):
        world = ParityWorld.prepared(self, "seeded")[0]
        found = self.listed(world)
        expected = world.opened.query(MediaItem).filter(MediaItem.path.startswith("jo/google-only/"), MediaItem.source == "takeout").count()
        self.assertEqual(found[("unmapped", "unmapped_google_only")].count, expected)
        self.assertEqual(found[("unmapped", "unmapped_phone")].count, 1)
        done = world.parity()
        self.assertEqual(done.code, managed_parity_command.NOT_COMPLETE)
        self.assertIn(f"  unmapped: unmapped_phone: 1 ({managed_parity.EXCEPTIONS['unmapped_phone']})", done.lines)

    def test_every_held_item_is_listed_with_the_backfills_own_text(self):
        world = ParityWorld.prepared(self, "seeded")[0]
        world.backfill()
        done = world.parity()
        reasons = backfill.exceptions(world.opened, world.ids["jo"])
        self.assertEqual({"unknown_offset", "same_shot", "no_instant", "no_source_account"}, set(reasons))
        for reason, ids in reasons.items():
            self.assertIn(f"  backfill: {reason}: {len(ids)} ({backfill.REASONS[reason]})", done.lines)
        self.assertEqual(done.code, managed_parity_command.NOT_COMPLETE)
        self.assertEqual(done.lines[-1], "Parity: not complete")

    def test_a_held_live_photo_compound_is_listed_with_its_reason(self):
        world = ParityWorld.prepared(self, "seeded")[0]
        world.backfill()
        found = self.listed(world)
        self.assertEqual(found[("compounds", "compound_held:unknown_offset")].count, 1)
        self.assertIn(backfill.REASONS["unknown_offset"], found[("compounds", "compound_held:unknown_offset")].text)

    def test_pending_same_shot_holds_are_listed_by_whether_the_copy_was_edited(self):
        world = clean_world(self)
        receipts = world.opened.execute(select(ManagedImportReceipt.id).order_by(ManagedImportReceipt.id)).scalars().all()
        for receipt_id, edited in zip(receipts, (True, False), strict=True):
            world.opened.add(ManagedSameShotHold(person_id=world.ids["jo"], owner_id=OWNER, receipt_id=receipt_id, found_at=NOW, candidates=json.dumps({"edited": edited})))
        world.opened.commit()
        found = self.listed(world)
        self.assertEqual((found[("same-shot", "same_shot")].count, found[("same-shot", "same_shot_edited")].count), (1, 1))
        self.assertEqual(world.parity().code, managed_parity_command.NOT_COMPLETE)

    def test_a_resolved_same_shot_hold_is_not_listed(self):
        world = clean_world(self)
        receipt_id = world.opened.execute(select(ManagedImportReceipt.id)).scalars().first()
        world.opened.add(ManagedSameShotHold(person_id=world.ids["jo"], owner_id=OWNER, receipt_id=receipt_id, found_at=NOW, candidates="{}", status="upload", resolved_at=NOW))
        world.opened.commit()
        self.assertEqual(self.listed(world), {})


class ImportWorld(ManagedWorld):
    carried = ()

    def parity(self, **options):
        self.opened.expire_all()
        return managed_parity_command.compare(self.opened, self.settings, self.jo(), **options)

    def receipt_rows(self):
        self.opened.expire_all()
        return self.opened.execute(select(ManagedImportReceipt).order_by(ManagedImportReceipt.id)).scalars().all()

    def review_only(self, builder):
        near = {"offset": "+02:00", "make": "Apple", "model": "iPhone 11", "colour": (90, 90, 200)}
        self.original("jo", "IMG_1005.JPG", self.scratch_jpeg("t4a.jpg", taken="2019:08:01 10:00:00", **near))
        builder.photo("IMG_1005.JPG", data=self.scratch_jpeg("t4b.jpg", taken="2019:08:01 10:00:01", **near), gps=None, part=0)

    def reopen_receipt(self, row, hold):
        kept = {} if hold is not None else {"verified_sha1": None, "verified_bytes": None, "bytes_verified_at": None}
        self.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == row.id).values(
            state="returned" if hold is None else "bytes_verified", metadata_evidence=None, metadata_verified_at=None, committed_at=None, metadata_hold=hold, **kept))
        self.opened.commit()


class ImportExceptionTests(unittest.TestCase):
    def world(self):
        return ImportWorld.ran(self, three, 1)[0]

    def test_a_clean_managed_import_is_at_parity(self):
        world = self.world()
        done = world.parity()
        self.assertEqual((done.code, done.lines[-1]), (managed_parity_command.COMPLETE, "Parity: complete"))
        self.assertIn("  Committed receipts (sent or mapped by an import or the backfill): 3 at parity of 3 checked", done.lines)

    def test_items_pending_enrichment_held_items_and_unfinished_imports_are_exceptions(self):
        world = self.world()
        rows = world.receipt_rows()
        world.reopen_receipt(rows[0], "not_enriched")
        world.reopen_receipt(rows[1], "unknown_offset")
        world.reopen_receipt(rows[2], None)
        done = world.parity()
        self.assertEqual(done.code, managed_parity_command.NOT_COMPLETE)
        self.assertIn(f"  pending enrichment: pending_enrichment: 1 ({managed_parity.EXCEPTIONS['pending_enrichment']})", done.lines)
        self.assertIn(f"  held: unknown_offset: 1 ({backfill.REASONS['unknown_offset']})", done.lines)
        self.assertIn(f"  in progress: in_progress: 1 ({managed_parity.EXCEPTIONS['in_progress']})", done.lines)
        self.assertIn("  Committed receipts (sent or mapped by an import or the backfill): 0 at parity of 0 checked", done.lines)

    def test_an_owner_decision_recorded_and_not_applied_is_an_exception(self):
        world = self.world()
        row = world.receipt_rows()[0]
        world.reopen_receipt(row, "not_enriched")
        world.opened.add(ManagedHoldResolution(receipt_id=row.id, hold="not_enriched", action="accept", decided_at=NOW))
        world.opened.commit()
        self.assertIn(f"  holds: resolution_recorded: 1 ({managed_parity.EXCEPTIONS['resolution_recorded']})", world.parity().lines)

    def test_a_receipt_held_for_the_same_shot_is_listed_once_through_its_hold(self):
        world = self.world()
        row = world.receipt_rows()[0]
        world.reopen_receipt(row, "same_shot")
        world.opened.add(ManagedSameShotHold(person_id=world.ids["jo"], owner_id=OWNER, receipt_id=row.id, found_at=NOW, candidates="{}"))
        world.opened.commit()
        lines = world.parity().lines
        self.assertIn(f"  same-shot: same_shot: 1 ({managed_parity.EXCEPTIONS['same_shot']})", lines)
        self.assertFalse([line for line in lines if line.startswith("  held:")])


class PendingReviewTests(unittest.TestCase):
    def pending(self):
        world = ImportWorld(self)
        world.run_managed(world.review_only, parts=1)
        world.opened.expire_all()
        review_item = world.opened.execute(select(ReviewItem)).scalar_one()
        self.assertEqual(review_item.status, "pending")
        return world, review_item.id

    def test_a_person_whose_only_unresolved_item_is_a_pending_review_pair_is_not_at_parity(self):
        world, _ = self.pending()
        done = world.parity()
        self.assertEqual(done.code, managed_parity_command.NOT_COMPLETE)
        self.assertEqual(done.lines[-1], "Parity: not complete")
        self.assertIn("Exceptions (not mapped, or held for a decision): 1", done.lines)
        self.assertIn(f"  review: review_pending: 1 ({managed_parity.EXCEPTIONS['review_pending']})", done.lines)
        self.assertIn("Mismatches (Darkroom believes the asset is in Immich, Immich disagrees): 0", done.lines)

    def test_keep_both_clears_the_exception_once_the_photo_is_in_immich(self):
        world, held = self.pending()
        review.resolve(world.opened, world.photos, held, "keep_both", NOW + 5, review.FileEffects())
        world.opened.commit()
        for at in (NOW + 10, NOW + 20):
            finish_export.finish_ready(world.opened, world.settings, at, world.tools)
        done = world.parity()
        self.assertEqual((done.code, done.lines[-1]), (managed_parity_command.COMPLETE, "Parity: complete"))
        self.assertIn("  Committed receipts (sent or mapped by an import or the backfill): 1 at parity of 1 checked", done.lines)

    def test_a_skip_is_not_an_action_so_the_pair_stays_pending_and_listed(self):
        world, held = self.pending()
        with self.assertRaises(review.WrongState):
            review.resolve(world.opened, world.photos, held, "skip", NOW + 5, review.FileEffects())
        self.assertEqual(world.parity().code, managed_parity_command.NOT_COMPLETE)

    def test_a_keep_both_that_has_not_reached_immich_yet_is_still_an_exception(self):
        world, held = self.pending()
        review.resolve(world.opened, world.photos, held, "keep_both", NOW + 5, review.FileEffects())
        world.opened.commit()
        done = world.parity()
        self.assertEqual(done.code, managed_parity_command.NOT_COMPLETE)
        self.assertIn(f"  in progress: in_progress: 1 ({managed_parity.EXCEPTIONS['in_progress']})", done.lines)

    def test_an_export_that_is_not_imported_and_a_photo_that_failed_or_waits_are_exceptions(self):
        world = ImportWorld.ran(self, three, 1)[0]
        self.assertEqual(world.parity().code, managed_parity_command.COMPLETE)
        world.opened.execute(update(Export).values(status="importing"))
        world.opened.commit()
        self.assertIn(f"  exports: export_unfinished: 1 ({managed_parity.EXCEPTIONS['export_unfinished']})", world.parity().lines)
        world.opened.execute(update(Export).values(status="imported"))
        entry = world.opened.execute(select(TakeoutEntry).where(TakeoutEntry.kind == "media")).scalars().first()
        world.opened.execute(update(TakeoutEntry).where(TakeoutEntry.id == entry.id).values(outcome="failed"))
        world.opened.commit()
        done = world.parity()
        self.assertEqual(done.code, managed_parity_command.NOT_COMPLETE)
        self.assertIn(f"  exports: entry_unsettled: 1 ({managed_parity.EXCEPTIONS['entry_unsettled']})", done.lines)


def failing_on(call):
    real = immich.ManagedReader.custody_all
    calls = []

    def custody_all(reader, asset_ids, deadline=None):
        calls.append(asset_ids)
        if len(calls) >= call:
            raise immich.ImmichFailed("Immich could not be reached (made up)")
        return real(reader, asset_ids, deadline)
    return mock.patch.object(immich.ManagedReader, "custody_all", custody_all)


class UnsentTests(unittest.TestCase):
    def test_a_photo_held_before_it_had_a_receipt_is_an_exception(self):
        world = ImportWorld(self)
        with mock.patch.object(managed_ingest, "nameable", lambda name: "IMG_5002" not in name):
            world.run_managed(three, parts=1)
        self.assertEqual(len(world.receipt_rows()), 2)
        done = world.parity()
        self.assertEqual(done.code, managed_parity_command.NOT_COMPLETE)
        self.assertIn(f"  exports: no_receipt: 1 ({managed_parity.EXCEPTIONS['no_receipt']})", done.lines)
        self.assertIn("Mismatches (Darkroom believes the asset is in Immich, Immich disagrees): 0", done.lines)

    def test_a_clean_import_has_none_and_a_deleted_receipt_brings_one_back(self):
        world = ImportWorld.ran(self, three, 1)[0]
        self.assertEqual(world.parity().code, managed_parity_command.COMPLETE)
        world.opened.execute(delete(ManagedImportReceipt).where(ManagedImportReceipt.id == world.receipt_rows()[0].id))
        world.opened.commit()
        self.assertIn(f"  exports: no_receipt: 1 ({managed_parity.EXCEPTIONS['no_receipt']})", world.parity().lines)

    def test_a_file_whose_contents_were_never_read_is_not_taken_for_parity(self):
        world = clean_world(self)
        world.opened.add(MediaItem(person_id=world.ids["jo"], source="takeout", path="jo/google-only/IMG_8.JPG", sha1="", bytes=3, indexed_at=1.0))
        world.opened.add(MediaItem(person_id=world.ids["jo"], source="phone", path="jo/originals/immich/2024/IMG_9.JPG", sha1="", bytes=3, indexed_at=1.0))
        world.opened.commit()
        done = world.parity()
        self.assertEqual(done.code, managed_parity_command.NOT_COMPLETE)
        self.assertIn(f"  unmapped: unmapped_unhashed: 2 ({managed_parity.EXCEPTIONS['unmapped_unhashed']})", done.lines)


class SharedVersionTests(unittest.TestCase):
    def shared(self):
        world = clean_world(self)
        still = world.phone_asset("IMG_7002.JPG")
        version = world.opened.execute(select(ManagedAssetVersion).where(ManagedAssetVersion.asset_id == still.id)).scalar_one()
        self.assertIsNotNone(version.linked_video_asset_id)
        intent = ManagedImportIntent(person_id=version.person_id, owner_id=version.owner_id, export_id=None, kind="backfill", resource_manifest="{}", created_at=1.0)
        world.opened.add(intent)
        world.opened.flush()
        receipt = ManagedImportReceipt(intent_id=intent.id, resource_key="backfill:media-item:9999", compound_key="backfill:media-item:9999", source_sha1=version.sha1,
                                       expected_bytes=version.bytes, expected_metadata="{}", state="committed", asset_id=version.asset_id, upload_outcome="duplicate",
                                       verified_sha1=version.sha1, verified_bytes=version.bytes, bytes_verified_at=1.0, metadata_evidence="{}", metadata_verified_at=1.0,
                                       committed_at=1.0, updated_at=1.0)
        world.opened.add(receipt)
        world.opened.flush()
        world.opened.add(ManagedAssetOrigin(version_id=version.id, person_id=version.person_id, owner_id=version.owner_id, asset_id=version.asset_id, sha1=version.sha1,
                                            kind="other", source_key="shared", intent_id=intent.id, receipt_id=receipt.id, receipt_state="committed",
                                            evidence_snapshot="{}", recorded_at=1.0))
        world.opened.commit()
        return world

    def test_a_phone_live_photo_whose_still_also_has_a_receipt_is_at_parity_when_intact(self):
        world = self.shared()
        done = world.parity()
        self.assertEqual((done.code, done.lines[-1]), (managed_parity_command.COMPLETE, "Parity: complete"))

    def test_the_recorded_link_is_checked_for_a_version_the_receipt_group_covers(self):
        for change in ("unlinked", "visible"):
            with self.subTest(change):
                world = self.shared()
                if change == "unlinked":
                    world.phone_asset("IMG_7002.JPG").live_video_id = None
                else:
                    world.phone_asset("IMG_7002.MOV").visibility = "timeline"
                status, found = world.mismatches()
                self.assertEqual((status, found), (managed_parity_command.NOT_COMPLETE, {"link_broken": 1}))


class BatchFailureTests(unittest.TestCase):
    def test_a_batch_read_that_fails_stops_the_run_with_a_position_and_exit_two(self):
        world = clean_world(self)
        first = world.opened.execute(select(ManagedImportReceipt.id).order_by(ManagedImportReceipt.id)).scalars().first()
        cases = ((1, "r0", 2), (2, f"r{first}", 2), (3, "v0", 2))
        for call, token, _ in cases:
            with self.subTest(call), mock.patch.object(managed_parity, "BATCH", 1), failing_on(call):
                done = world.parity()
                self.assertEqual(done.code, managed_parity_command.NOT_RUN)
                self.assertIn(managed_parity_command.STOPPED.format(token=token), done.lines)
                self.assertEqual(done.lines[-1], "Parity: not complete")

    def test_the_run_continues_from_the_printed_position(self):
        world = clean_world(self)
        with mock.patch.object(managed_parity, "BATCH", 1), failing_on(3):
            stopped = world.parity()
        self.assertIn(managed_parity_command.STOPPED.format(token="v0"), stopped.lines)
        resumed = world.parity(after="v0")
        self.assertEqual(resumed.code, managed_parity_command.PARTIAL)
        self.assertIn("  Other mapped versions (phone originals and owner decisions): 2 at parity of 2 checked", resumed.lines)


OUTAGES = (("down", immich.ImmichFailed("Immich could not be reached (made up)")), ("key rejected 401", immich.ImmichFailed("Immich refused the person key (401)", 401)),
           ("key rejected 403", immich.ImmichFailed("Immich refused the person key (403)", 403)), ("server error", immich.ImmichFailed("Immich answered 500", 500)),
           ("timeout", immich.ImmichFailed("Immich could not be reached (TimeoutError)")))


class FailureKindTests(unittest.TestCase):
    def run_with(self, world, read_back=True):
        reader = managed_parity_command.reader_for(world.settings, world.jo())
        return managed_parity.run(world.opened, world.jo(), reader, None, read_back)

    def assert_stopped(self, report, group=None):
        self.assertIsNotNone(report.stopped)
        self.assertEqual(report.stopped.group, group or report.stopped.group)
        self.assertEqual(dict(report.mismatches), {})

    def test_every_immich_call_site_ends_an_outage_or_a_rejected_key_in_the_stopped_report(self):
        for label, failure in OUTAGES:
            with self.subTest(site="the batch check", failure=label):
                world = clean_world(self)
                with mock.patch.object(immich.ManagedReader, "custody_all", side_effect=failure):
                    self.assert_stopped(self.run_with(world))
                    self.assertEqual(world.parity().code, managed_parity_command.NOT_RUN)
            with self.subTest(site="one asset's custody read", failure=label):
                world = clean_world(self)
                target = world.asset_of("IMG_5001.JPG").id
                real = immich.ManagedReader._read_custody

                def read_custody(reader, asset_id, failure=failure, target=target, real=real):
                    if asset_id == target:
                        raise failure
                    return real(reader, asset_id)
                with mock.patch.object(immich.ManagedReader, "_read_custody", read_custody):
                    self.assert_stopped(self.run_with(world))
                    self.assertEqual(world.parity().code, managed_parity_command.NOT_RUN)
            with self.subTest(site="the read-back download", failure=label):
                world = clean_world(self)
                with mock.patch.object(immich.ManagedReader, "verify_original", side_effect=failure):
                    self.assert_stopped(self.run_with(world))
                    self.assertEqual(world.parity().code, managed_parity_command.NOT_RUN)
            with self.subTest(site="a Live Photo's video read", failure=label):
                world = clean_world(self)
                video = world.phone_asset("IMG_7002.MOV").id
                real = immich.ManagedReader.custody

                def custody(reader, asset_id, failure=failure, video=video, real=real):
                    if asset_id == video:
                        raise failure
                    return real(reader, asset_id)
                with mock.patch.object(immich.ManagedReader, "custody", custody):
                    self.assert_stopped(self.run_with(world, read_back=False), "v")
            with self.subTest(site="a compound's still read", failure=label):
                world = ParityWorld.prepared(self, "mapped", with_live_photo, 1, False)[0]
                still = next(asset for asset in world.fake.state.assets if asset.live_video_id is not None).id
                real = immich.ManagedReader.custody

                def custody(reader, asset_id, failure=failure, still=still, real=real):
                    if asset_id == still:
                        raise failure
                    return real(reader, asset_id)
                with mock.patch.object(immich.ManagedReader, "custody", custody):
                    self.assert_stopped(self.run_with(world, read_back=False), "c")

    def test_only_a_definite_not_found_or_a_content_mismatch_is_a_mismatch(self):
        world = clean_world(self)
        with mock.patch.object(immich.ManagedReader, "verify_original", side_effect=immich.ImmichFailed("Immich answered 404", 404)):
            report = self.run_with(world)
        self.assertIsNone(report.stopped)
        self.assertEqual(dict(report.mismatches), {"gone": 4})
        with mock.patch.object(immich.ManagedReader, "verify_original", side_effect=immich.NotVisible("not readable", 400)):
            self.assertEqual(dict(self.run_with(world).mismatches), {"gone": 4})
        with mock.patch.object(immich.ManagedReader, "verify_original", side_effect=immich.ChecksumMismatch("other bytes")):
            self.assertEqual(dict(self.run_with(world).mismatches), {"read_back_differs": 4})
        with mock.patch.object(immich.ManagedReader, "verify_original", side_effect=immich.NotCustody("other", "other_bytes")):
            self.assertEqual(dict(self.run_with(world).mismatches), {"checksum_differs": 4})

    def test_a_failure_part_way_through_a_batch_resumes_after_the_last_asset_that_was_read_back(self):
        world = clean_world(self)
        receipts = world.opened.execute(select(ManagedImportReceipt.id).order_by(ManagedImportReceipt.id)).scalars().all()
        real = immich.ManagedReader.verify_original
        calls = []

        def verify(reader, asset_id, sha, size):
            calls.append(asset_id)
            if len(calls) == 2:
                raise immich.ImmichFailed("Immich could not be reached (made up)")
            return real(reader, asset_id, sha, size)
        with mock.patch.object(immich.ManagedReader, "verify_original", verify):
            report = self.run_with(world)
        self.assertEqual((report.stopped, report.checked["r"], report.read_back_done, dict(report.mismatches)), (managed_parity.Cursor("r", receipts[0]), 1, 1, {}))
        resumed = world.parity(after=f"r{receipts[0]}")
        self.assertEqual(resumed.code, managed_parity_command.PARTIAL)
        self.assertIn("  Committed receipts (sent or mapped by an import or the backfill): 1 at parity of 1 checked", resumed.lines)


class ReadOnlyTests(unittest.TestCase):
    def test_a_report_with_mismatches_and_exceptions_changes_no_file_row_or_immich_asset(self):
        world = ParityWorld.prepared(self, "seeded")[0]
        world.backfill()
        world.asset_trashed = next(asset for asset in world.fake.state.assets if asset.owner_id == OWNER)
        world.asset_trashed.trashed = True
        engine = world.opened.get_bind()
        files, rows, assets = tree(world.root), dump(engine), [(asset.id, asset.trashed, asset.data, asset.live_video_id, asset.visibility) for asset in world.fake.state.assets]
        before = len(world.fake.requests())
        done = managed_parity_command.compare(world.opened, world.settings, world.jo())
        self.assertEqual(done.code, managed_parity_command.NOT_COMPLETE)
        self.assertFalse(world.opened.new or world.opened.dirty or world.opened.deleted)
        self.assertEqual(tree(world.root), files)
        self.assertEqual(dump(engine), rows)
        self.assertEqual([(asset.id, asset.trashed, asset.data, asset.live_video_id, asset.visibility) for asset in world.fake.state.assets], assets)
        made = world.fake.requests()[before:]
        self.assertTrue(made)
        self.assertEqual({method for method, _ in made}, {"GET"})
        self.assertTrue(all(path.startswith("/api/") for _, path in made))

    def test_the_module_calls_no_writer_no_remover_and_only_reads_of_immich(self):
        forbidden = {"remove_losing_copy", "restore_losing_copy", "remove_part_zip", "remove_held_copy", "remove_review_hold", "remove_inbox_file", "remove_inbox_tree",
                     "remove_pixel_copy", "sweep_scratch", "sweep_placements", "prune", "prune_copy", "unlink", "rmdir", "rmtree", "remove", "rename", "replace",
                     "write_bytes", "write_text", "write_once", "write_xmp", "write_sidecar", "place_google_only", "resolve", "resolve_person", "delete", "chmod", "chown",
                     "open", "upload", "bulk_check", "upload_receipt", "call", "commit", "flush", "add", "add_all", "merge", "insert", "update", "write_lock", "record",
                     "free_part", "clean", "clean_export", "move", "send", "fetch", "run_person", "run_all"}
        for module in (managed_parity, managed_parity_command):
            with self.subTest(module=module.__name__):
                tree_of = ast.parse(Path(module.__file__).read_text())
                nodes = list(ast.walk(tree_of))
                calls = {node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "") for node in nodes if isinstance(node, ast.Call)}
                self.assertEqual(calls & forbidden, set())
                imported = {alias.name for node in nodes if isinstance(node, ast.Import | ast.ImportFrom) for alias in node.names}
                imported |= {node.module or "" for node in nodes if isinstance(node, ast.ImportFrom)}
                self.assertFalse(imported & {"takeout_copies", "cleanup", "part_free", "shutil", "managed_ingest", "managed_metadata_write", "darkroom.domain.takeout_copies", "events"})
                names = {node.id for node in nodes if isinstance(node, ast.Name)} | {node.attr for node in nodes if isinstance(node, ast.Attribute)}
                self.assertFalse(names & {"DuplicateRemoval", "remove_losing_copy", "write_lock", "Event"})
                reached = {node.attr for node in nodes if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "immich"}
                self.assertLessEqual(reached, {"ManagedReader", "Client", "ImmichFailed", "NotCustody", "NotVisible", "ChecksumMismatch", "Asset", "asset_of", "is_canonical_id"})


class LeakTests(unittest.TestCase):
    def test_a_report_with_mismatches_and_exceptions_carries_no_key_url_file_name_or_asset_id(self):
        world = ParityWorld.prepared(self, "seeded")[0]
        world.backfill()
        ids = [asset.id for asset in world.fake.state.assets]
        names = [asset.name for asset in world.fake.state.assets]
        next(asset for asset in world.fake.state.assets if asset.owner_id == OWNER).trashed = True
        with no_leaks(self, KEY, SECRET, "IMG_5001", "IMG_5002", "IMG_7001", "IMG_3001", world.fake.url, *ids, *names):
            done = managed_parity_command.compare(world.opened, world.settings, world.jo())
            print("\n".join(done.lines))
            self.assertEqual(done.code, managed_parity_command.NOT_COMPLETE)
        with no_leaks(self, KEY, SECRET, world.fake.url, database=world.opened.get_bind()):
            managed_parity_command.compare(world.opened, world.settings, world.jo())

    def test_a_refusal_carries_no_key_or_url(self):
        world = clean_world(self)
        world.fake.mode("401")
        with no_leaks(self, KEY, SECRET, world.fake.url):
            done = world.parity()
            print("\n".join(done.lines))
        self.assertEqual((done.code, done.refused), (managed_parity_command.NOT_RUN, True))
        self.assertIn("refused", done.lines[0])


class CliTests(CommandCase):
    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run.main(["managed-parity", *args])
        return code, out.getvalue(), err.getvalue()

    def events(self):
        with db.session(self.engine) as opened:
            return opened.query(Event).count()

    def test_a_person_with_nothing_recorded_is_at_parity_and_exits_zero_and_records_nothing(self):
        self.keyed()
        with no_leaks(self, CLI_KEY, self.fake.url, database=self.engine):
            code, out, err = self.call("--person", "jo")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Parity: complete", out)
        self.assertEqual(self.events(), 0)
        self.assertEqual({method for method, _ in self.fake.requests()}, {"GET"})

    def test_no_key_no_person_and_no_slug_exit_two_with_a_reason_on_stderr(self):
        self.keyed(key=None)
        code, out, err = self.call("--person", "jo")
        self.assertEqual((code, out), (2, ""))
        self.assertIn(managed_parity_command.NO_KEY, err)
        code, out, err = self.call("--person", "nobody")
        self.assertEqual((code, out, err), (2, "", "no person called nobody\n"))
        code, out, err = self.call()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("needs --person", err)

    def test_immich_refusing_the_key_or_being_down_exits_two_and_the_rest_exits_by_the_report(self):
        self.keyed()
        for mode in ("401", "down", "500"):
            with self.subTest(mode):
                self.fake.mode(mode)
                code, out, err = self.call("--person", "jo")
                self.assertEqual((code, out), (2, ""))
                self.assertIn("nothing was compared", err)
        self.fake.mode("ok")
        self.assertEqual(self.call("--person", "jo", "--after", "c0")[0], 3)
        self.assertEqual(self.call("--person", "jo", "--after", "nonsense")[0], 2)
        self.assertEqual(self.call("--person", "jo")[0], 0)

    def test_a_cli_run_whose_batch_read_fails_exits_two_and_prints_the_report_not_a_traceback(self):
        self.keyed()
        with db.session(self.engine, writing=True) as opened:
            person = opened.query(Person).one()
            opened.add(MediaItem(person_id=person.id, source="takeout", path="jo/google-only/IMG_1.JPG", sha1="b" * 40, bytes=3, indexed_at=1.0))
            intent = ManagedImportIntent(person_id=person.id, owner_id=person.immich_user_id, export_id=None, kind="backfill", resource_manifest="{}", created_at=1.0)
            opened.add(intent)
            opened.flush()
            opened.add(ManagedImportReceipt(intent_id=intent.id, resource_key="x", compound_key="x", source_sha1="c" * 40, expected_bytes=3, expected_metadata="{}", state="committed",
                                            asset_id=str(uuid.uuid4()), upload_outcome="created", verified_sha1="c" * 40, verified_bytes=3, bytes_verified_at=1.0,
                                            metadata_evidence="{}", metadata_verified_at=1.0, committed_at=1.0, updated_at=1.0))
        with failing_on(1):
            code, out, err = self.call("--person", "jo")
        self.assertEqual((code, err), (2, ""))
        self.assertIn(managed_parity_command.STOPPED.format(token="r0"), out)

    def test_an_unmapped_file_makes_the_exit_non_zero(self):
        self.keyed()
        with db.session(self.engine, writing=True) as opened:
            person = opened.query(Person).one()
            opened.add(MediaItem(person_id=person.id, source="takeout", path="jo/google-only/IMG_1.JPG", sha1="b" * 40, bytes=3, indexed_at=1.0))
        code, out, err = self.call("--person", "jo")
        self.assertEqual((code, err), (1, ""))
        self.assertIn("unmapped_google_only: 1", out)


class FixedTextTests(unittest.TestCase):
    def test_every_mismatch_code_has_a_fixed_text(self):
        self.assertTrue(all(isinstance(text, str) and text for text in managed_parity.MISMATCHES.values()))
        self.assertTrue(set(managed_parity.STATE_MISMATCH.values()) <= set(managed_parity.MISMATCHES))
        self.assertTrue(set(managed_parity.KIND_OF_READ.values()) <= set(managed_parity.MISMATCHES))

    def test_a_position_is_a_group_letter_and_a_number_and_resumes_in_that_group(self):
        self.assertEqual(managed_parity.Cursor.parse("r12"), managed_parity.Cursor("r", 12))
        self.assertIsNone(managed_parity.Cursor.parse("r"))
        self.assertIsNone(managed_parity.Cursor.parse("r-1"))
        self.assertIsNone(managed_parity.Cursor("v", 3).passed("r"))
        self.assertEqual((managed_parity.Cursor("v", 3).passed("v"), managed_parity.Cursor("v", 3).passed("c")), (3, 0))


if __name__ == "__main__":
    unittest.main()


if __name__ == "__main__":
    unittest.main()


class Probe2(unittest.TestCase):
    def test_probe(self):
        world = ImportWorld(self)
        world.run_managed()
        print("\n".join(world.parity().lines))
