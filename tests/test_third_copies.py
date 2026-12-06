import ast
import contextlib
import dataclasses
import hashlib
import io
import json
import os
import sqlite3
from datetime import UTC, datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

import run
from darkroom import config, monitoring
from darkroom.domain import app_settings, share_check, third_copies, takeout_copies
from darkroom.server import jobs
from darkroom.storage import db, paths, secretbox
from darkroom.storage.models import (
    DedupeDecision, DuplicateRemoval, Event, Export, ExportPart, GoogleAccount, ManagedAssetVersion, ManagedBackfillItem, ManagedEnrichmentGap, ManagedImportIntent,
    ManagedHoldResolution, ManagedImportReceipt, ManagedPixelSource, ManagedSameShotHold, MediaItem, Person, Pixel, PixelCopy, ReviewItem, StoredSetting, ThirdCopyCheck, ThirdCopyRemoval, Transfer,
    TransferItem,
)
from tests.fakes.immich import FakeAsset, FakeImmich, FakePerson
from tests.privacy import no_leaks
from tests.shared import add_person, bound_share, own_database

OWNER = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
PERSON_KEY = "third-copy-person-key-canary"
ADMIN_KEY = "third-copy-admin-key-canary"
SECRET = "third-copy-secret-key-canary-0123456789abcdef"
GRANTS = ("asset.download", "asset.read", "asset.upload", "server.about", "user.read")
DAY = 86400.0
NOW = 1_900_000_000.0
OLD = NOW - 60 * DAY
FOLDER = "jo/originals/immich/2024"
NAME_CANARY = "IMG_PRIVATECANARY"


def sha1(data):
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def uuid(number):
    return f"{number:08x}-0000-4000-8000-{number:012x}"


class World(unittest.TestCase):
    SWITCH = "1"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.photos = paths.Photos(self.root)
        self.engine = own_database(self)
        self.opened = Session(self.engine, expire_on_commit=False)
        self.addCleanup(self.opened.close)
        self.fake = FakeImmich([FakePerson("jo", OWNER, "lib-jo", PERSON_KEY), FakePerson("sam", OTHER, "lib-sam", "third-copy-other-key")], ADMIN_KEY).start()
        self.addCleanup(self.fake.stop)
        self.fake.state.version, self.fake.state.permissions = "v3.4.1", GRANTS
        self.jo = self.opened.get(Person, add_person(self.opened, "jo"))
        self.jo.immich_user_id, self.jo.immich_api_key_sealed, self.jo.managed_imports = OWNER, secretbox.seal(PERSON_KEY, SECRET), "on"
        self.account = GoogleAccount(email="family@x.test", default_person_id=self.jo.id, created=1.0)
        self.opened.add(self.account)
        self.opened.flush()
        self.first = self.export("g-1")
        self.second = self.export("g-2")
        self.intent = ManagedImportIntent(person_id=self.jo.id, kind="backfill", owner_id=OWNER, resource_manifest="{}", created_at=1.0)
        self.opened.add(self.intent)
        self.opened.commit()
        self.settings = dataclasses.replace(config.load(), third_copy_removal=True, third_copy_min_age_days=30, third_copy_per_run=20, secret_key=SECRET,
                                            immich_url=self.fake.url, immich_admin_key=ADMIN_KEY, demo=False)
        self.counter = 0
        if self.SWITCH is not None:
            self.store_switch(self.SWITCH)

    def store_switch(self, text):
        with db.session(self.engine, writing=True) as opened:
            db.upsert(opened, StoredSetting, {"name": "third_copy_removal", "value": text, "value_sealed": None, "updated": 1.0}, ("name",))

    def export(self, google_id, status="imported"):
        self.exports = getattr(self, "exports", 0) + 1
        export = Export(account_id=self.account.id, kind="initial", google_id=google_id, created_at=OLD - 100 * DAY + self.exports * DAY, status=status,
                        owner_person_id=self.jo.id)
        self.opened.add(export)
        self.opened.flush()
        self.opened.add(ExportPart(export_id=export.id, number=1, free_state="freed"))
        self.opened.flush()
        return export

    def photo(self, name="IMG_0001.JPG", data=None, folder=FOLDER, source="phone", kind="IMAGE", live=None, mapped=True, google=True, captured=1_600_000_000.0,
              person=None, **fields):
        person = person or self.jo
        self.counter += 1
        data = data if data is not None else f"generated third copy bytes {self.counter}".encode()
        relative = f"{folder}/{name}"
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        item = MediaItem(person_id=person.id, source=source, path=relative, sha1=sha1(data), bytes=len(data), indexed_at=1.0, captured_utc=captured, **fields)
        self.opened.add(item)
        self.opened.flush()
        asset = uuid(self.counter)
        if mapped:
            version = ManagedAssetVersion(person_id=person.id, owner_id=person.immich_user_id, asset_id=asset, sha1=item.sha1, bytes=item.bytes, kind=kind, state="bytes_verified",
                                          linked_video_asset_id=live, metadata_snapshot="{}", seen_at=OLD, bytes_verified_at=OLD)
            self.opened.add(version)
            self.opened.flush()
            self.opened.add(ManagedBackfillItem(person_id=person.id, item_id=item.id, outcome="mapped", version_id=version.id, checked_at=OLD, since=OLD))
            self.fake.add_asset(FakeAsset(asset, person.immich_user_id, data, kind=kind, live_video_id=live))
        if google:
            self.decide(item, person=person)
        self.opened.commit()
        return item

    def decide(self, item, tier=1, export=None, decided_at=OLD, person=None, **fields):
        person = person or self.jo
        export = export or (self.second if person is self.jo else self.sam_export)
        self.decisions = getattr(self, "decisions", 0) + 1
        decision = DedupeDecision(export_id=export.id, account_id=export.account_id, source_path=f"takeout/{item.id}/{self.decisions}", person_id=person.id,
                                  matched_item_id=item.id, tier=tier, reason="generated", decided_by="auto", decided_at=decided_at, **fields)
        self.opened.add(decision)
        self.opened.flush()
        return decision

    def add_sam(self):
        self.sam = self.opened.get(Person, add_person(self.opened, "sam"))
        self.sam.immich_user_id, self.sam.immich_api_key_sealed, self.sam.managed_imports = OTHER, secretbox.seal("third-copy-other-key", SECRET), "on"
        account = GoogleAccount(email="other@x.test", default_person_id=self.sam.id, created=1.0)
        self.opened.add(account)
        self.opened.flush()
        self.sam_export = Export(account_id=account.id, kind="initial", google_id="g-sam", created_at=1.0, status="imported", owner_person_id=self.sam.id)
        self.opened.add(self.sam_export)
        self.opened.flush()
        self.opened.add(ExportPart(export_id=self.sam_export.id, number=1, free_state="freed"))
        self.opened.commit()
        return self.sam

    def version(self, item):
        return self.opened.scalars(select(ManagedAssetVersion).join(ManagedBackfillItem, ManagedBackfillItem.version_id == ManagedAssetVersion.id)
                                   .where(ManagedBackfillItem.item_id == item.id)).one()

    def asset(self, item):
        asset_id = self.version(item).asset_id
        return next(asset for asset in self.fake.state.assets if asset.id == asset_id)

    def remove(self, dry_run=False, **changes):
        settings = dataclasses.replace(self.settings, **changes)
        return third_copies.run_all(self.opened, settings, self.photos, NOW, dry_run=dry_run)

    def on_disk(self, item):
        return (self.root / item.path).exists()

    def removals(self):
        return list(self.opened.scalars(select(ThirdCopyRemoval).order_by(ThirdCopyRemoval.id)))

    def receipt(self, item, state):
        committed = state == "committed"
        receipt = ManagedImportReceipt(intent_id=self.intent.id, resource_key=f"backfill:media-item:{item.id}", compound_key=f"generated-{item.id}", source_sha1=item.sha1,
                                       expected_bytes=item.bytes, expected_metadata="{}", state=state, updated_at=OLD,
                                       **({"asset_id": self.version(item).asset_id, "upload_outcome": "duplicate", "verified_sha1": item.sha1, "verified_bytes": item.bytes,
                                           "bytes_verified_at": OLD, "metadata_evidence": "{}", "metadata_verified_at": OLD, "committed_at": OLD} if committed else {}))
        self.opened.add(receipt)
        self.opened.flush()
        return receipt

    def pixel_copy(self, item, state):
        pixel = Pixel(name="Generated Pixel", google_account_id=self.account.id, created=1.0)
        self.opened.add(pixel)
        self.opened.flush()
        copy = PixelCopy(pixel_id=pixel.id, item_id=item.id, person_id=self.jo.id, state=state, bytes=item.bytes, sha1=item.sha1, queued_at=OLD,
                         placed_at=OLD, pruned_at=OLD if state == "pruned" else None)
        self.opened.add(copy)
        self.opened.commit()
        return copy

    def takeout_copy(self):
        item = self.photo(folder="jo/google-only/2024", source="takeout", google=False, export_id=self.first.id, sidecar_json='{"title": "generated"}')
        self.decide(item, export=self.second)
        self.opened.commit()
        (self.root / f"{item.path}.xmp").write_text("generated sidecar")
        return item

    def sidecar(self, item):
        return self.root / f"{item.path}.xmp"

    def crash_after_claim(self):
        with mock.patch.object(paths, "drop_third_copy", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.remove()
        self.opened.rollback()

    def assert_kept(self, item, reason, **changes):
        report = self.remove(**changes)
        self.assertEqual((report.removed, report.refused[reason]), (0, 1), report.refused)
        self.assertTrue(self.on_disk(item))
        self.assertEqual([row for row in self.removals() if row.state != "refused"], [])
        self.assertTrue(all(method == "GET" for method, _ in self.fake.requests()))


class HappyPath(World):
    def test_a_photo_proven_in_immich_and_google_is_removed_and_recorded_first(self):
        item = self.photo()
        report = self.remove()
        self.assertEqual((report.removed, dict(report.refused)), (1, {}))
        self.assertFalse(self.on_disk(item))
        row, = self.removals()
        decision = self.opened.scalars(select(DedupeDecision).where(DedupeDecision.matched_item_id == item.id)).one()
        self.assertEqual((row.state, row.person_id, row.item_id, row.path, row.sha1, row.bytes, row.asset_id, row.owner_id, row.google_decision_id, row.google_tier, row.removed_at),
                         ("removed", self.jo.id, item.id, item.path, item.sha1, item.bytes, self.version(item).asset_id, OWNER, decision.id, 1, NOW))
        self.assertEqual(json.loads(row.google_evidence)["export_id"], self.second.id)
        self.assertEqual(json.loads(row.immich_evidence)["sha1"], item.sha1)
        self.assertIsNotNone(self.opened.get(MediaItem, item.id))
        self.assertEqual(os.listdir(self.root / FOLDER), [])
        self.assertEqual(self.opened.scalars(select(Event.type).where(Event.type.like("third_copy%"))).all(), ["third_copy_removed"])

    def test_only_get_requests_reach_immich(self):
        self.photo()
        self.remove()
        self.assertTrue(self.fake.requests())
        self.assertEqual({method for method, _ in self.fake.requests()}, {"GET"})
        self.assertEqual(self.fake.downloads(), [])

    def test_the_cap_limits_removals_per_run(self):
        items = [self.photo(name=f"IMG_{number:04d}.JPG", captured=1_600_000_000.0 + 100 * number) for number in range(5)]
        report = self.remove(third_copy_per_run=2)
        self.assertEqual(report.removed, 2)
        self.assertEqual(sum(not self.on_disk(item) for item in items), 2)
        self.assertEqual(report.refused["not_checked"], 3)

    def test_a_whole_live_photo_goes_when_both_halves_are_proven(self):
        video = self.photo(name="IMG_0002.MOV", kind="VIDEO")
        still = self.photo(name="IMG_0002.HEIC", live=self.version(video).asset_id)
        report = self.remove()
        self.assertEqual(report.removed, 2)
        self.assertFalse(self.on_disk(still) or self.on_disk(video))
        self.assertEqual(len({row.group_key for row in self.removals()}), 1)

    def test_nothing_is_logged_but_counts_and_fixed_texts(self):
        self.photo(name=f"{NAME_CANARY}.JPG")
        with no_leaks(self, NAME_CANARY, PERSON_KEY, SECRET, FOLDER):
            report = self.remove()
        self.assertEqual(report.removed, 1)

    def test_a_google_only_takeout_copy_seen_again_in_a_later_takeout_is_removed(self):
        item = self.photo(folder="jo/google-only/2024", source="takeout", google=False, export_id=self.first.id)
        self.decide(item, export=self.second)
        self.opened.commit()
        self.assertEqual(self.remove().removed, 1)
        self.assertFalse(self.on_disk(item))

    def test_the_losing_copy_step_leaves_a_removed_item_alone(self):
        item = self.photo()
        self.remove()
        self.assertIn(item.id, takeout_copies.held_back(self.opened, self.jo))


class Refusals(World):
    def test_the_setting_off_removes_nothing(self):
        item = self.photo()
        report = third_copies.run_person(self.opened, dataclasses.replace(self.settings, third_copy_removal=False), self.photos, self.jo, NOW,
                                         third_copies.reader_for(self.settings), dry_run=False)
        self.assertEqual((report.removed, report.refused["removal_off"]), (0, 1))
        self.assertEqual(self.remove(third_copy_removal=False).removed, 0)
        self.assertTrue(self.on_disk(item))
        self.assertEqual(self.fake.requests(), [])

    def test_a_dry_run_lists_without_removing(self):
        item = self.photo()
        kept = self.photo(name="IMG_0009.JPG", google=False, captured=1_600_100_000.0)
        report = self.remove(dry_run=True, third_copy_removal=False)
        self.assertEqual(([planned.item_id for planned in report.planned], report.removed, report.refused["google_unproven"]), ([item.id], 0, 1))
        self.assertTrue(self.on_disk(item) and self.on_disk(kept))
        self.assertEqual(self.removals(), [])
        lines = third_copies.report_lines(report, dry_run=True)
        self.assertIn(f"  1 kept: {third_copies.REASONS['google_unproven']}", lines)
        self.assertTrue(all(method == "GET" for method, _ in self.fake.requests()))

    def test_immich_holding_other_bytes(self):
        item = self.photo()
        self.asset(item).checksum = "AAAAAAAAAAAAAAAAAAAAAAAAAAA="
        self.assert_kept(item, "immich_other_bytes")

    def test_immich_reporting_another_size(self):
        item = self.photo()
        self.asset(item).reported_size = item.bytes + 1
        self.assert_kept(item, "immich_size_differs")

    def test_immich_trashed(self):
        item = self.photo()
        self.asset(item).trashed = True
        self.assert_kept(item, "immich_trashed")

    def test_immich_offline(self):
        item = self.photo()
        self.asset(item).offline = True
        self.assert_kept(item, "immich_offline")

    def test_immich_external_library(self):
        item = self.photo()
        self.asset(item).library_id = "lib-jo"
        self.assert_kept(item, "immich_external")

    def test_immich_asset_gone(self):
        item = self.photo()
        self.fake.state.assets.clear()
        self.assert_kept(item, "immich_missing")

    def test_a_version_that_is_not_bytes_verified(self):
        item = self.photo()
        self.version(item).state = "observed"
        self.version(item).bytes_verified_at = None
        self.opened.commit()
        self.assert_kept(item, "version_not_verified")

    def test_not_mapped_by_the_backfill(self):
        item = self.photo(mapped=False)
        report = self.remove(dry_run=True)
        self.assertEqual(report.candidates, 0)
        self.assertTrue(self.on_disk(item))

    def test_google_unproven(self):
        item = self.photo(google=False)
        self.assert_kept(item, "google_unproven")

    def test_a_reversed_or_owner_or_weak_match_does_not_prove_google(self):
        for label, fields in (("reversed", {"reversed_at": OLD}), ("owner", {"decided_by": "owner"}), ("tier 3", {"tier": 3})):
            with self.subTest(label):
                item = self.photo(name=f"IMG_{label.replace(' ', '')}.JPG", google=False, captured=1_600_000_000.0 + 10_000 * self.counter)
                values = {"tier": 1, "decided_by": "auto"} | fields
                decision = self.decide(item, tier=values.pop("tier"))
                for name, value in values.items():
                    setattr(decision, name, value)
                self.opened.commit()
                report = self.remove(dry_run=True)
                self.assertNotIn(item.id, [planned.item_id for planned in report.planned])

    def test_a_takeout_copy_matched_only_in_its_own_takeout_is_unproven(self):
        item = self.photo(folder="jo/google-only/2024", source="takeout", google=False, export_id=self.second.id)
        self.decide(item, export=self.second)
        self.opened.commit()
        self.assert_kept(item, "google_unproven")

    def test_a_takeout_copy_matched_in_an_older_takeout_imported_later_is_unproven(self):
        item = self.photo(folder="jo/google-only/2024", source="takeout", google=False, export_id=self.second.id)
        self.decide(item, export=self.first)
        self.opened.commit()
        self.assert_kept(item, "google_unproven")

    def test_a_takeout_copy_matched_in_a_takeout_uploaded_by_hand_is_unproven(self):
        item = self.photo(folder="jo/google-only/2024", source="takeout", google=False, export_id=self.first.id)
        manual = self.export("20240101T000000Z")
        manual.kind, manual.created_at = "manual", NOW - 40 * DAY
        self.decide(item, export=manual)
        self.opened.commit()
        self.assert_kept(item, "google_unproven")

    def test_a_takeout_copy_matched_in_a_takeout_of_the_same_time_is_unproven(self):
        item = self.photo(folder="jo/google-only/2024", source="takeout", google=False, export_id=self.first.id)
        self.decide(item, export=self.second)
        self.second.created_at = self.first.created_at
        self.opened.commit()
        self.assert_kept(item, "google_unproven")

    def test_a_takeout_copy_whose_takeouts_cannot_be_ordered_is_unproven(self):
        for label, change in (("source", lambda: setattr(self.first, "created_at", None)), ("confirming", lambda: setattr(self.second, "created_at", None))):
            with self.subTest(label):
                self.first.created_at, self.second.created_at = OLD - 99 * DAY, OLD - 98 * DAY
                item = self.photo(name=f"IMG_{label}.JPG", folder="jo/google-only/2024", source="takeout", google=False, export_id=self.first.id,
                                  captured=1_600_000_000.0 + 10_000 * self.counter)
                self.decide(item, export=self.second)
                change()
                self.opened.commit()
                report = self.remove(dry_run=True)
                self.assertNotIn(item.id, [planned.item_id for planned in report.planned])
                self.assertGreaterEqual(report.refused["google_unproven"], 1)
                self.assertTrue(self.on_disk(item))

    def test_an_unfinished_export_does_not_prove_google(self):
        item = self.photo(google=False)
        self.decide(item, export=self.export("g-3", status="importing"))
        self.opened.commit()
        self.assert_kept(item, "google_unproven")

    def test_an_open_same_shot_hold(self):
        item = self.photo()
        receipt = self.receipt(item, "committed")
        self.opened.add(ManagedSameShotHold(person_id=self.jo.id, owner_id=OWNER, receipt_id=receipt.id, found_at=OLD, candidates="[]"))
        self.opened.commit()
        self.assert_kept(item, "hold_open")

    def test_a_pending_receipt(self):
        item = self.photo()
        self.receipt(item, "prepared")
        self.opened.commit()
        self.assert_kept(item, "receipt_open")

    def test_a_pending_losing_copy_removal(self):
        item = self.photo()
        other = self.photo(name="IMG_0005.JPG", captured=1_600_500_000.0)
        self.opened.add(DuplicateRemoval(person_id=self.jo.id, kept_item_id=other.id, removed_item_id=item.id, state="pending",
                                         kept_path=other.path, kept_sha1=other.sha1, removed_path=item.path, removed_sha1=item.sha1, removed_source="phone", rule="identical",
                                         tier=1, created_at=OLD))
        self.opened.commit()
        report = self.remove()
        self.assertEqual(report.refused["duplicate_removal_pending"], 2)
        self.assertTrue(self.on_disk(item) and self.on_disk(other))

    def test_an_open_enrichment_gap(self):
        item = self.photo()
        receipt = self.receipt(item, "committed")
        resolution = ManagedHoldResolution(receipt_id=receipt.id, hold="not_enriched", action="accept", state="applied", result="cleared", decided_at=OLD, applied_at=OLD)
        self.opened.add(resolution)
        self.opened.flush()
        self.opened.add(ManagedEnrichmentGap(receipt_id=receipt.id, resolution_id=resolution.id, person_id=self.jo.id, asset_id=self.version(item).asset_id,
                                             differs='["description"]', facts='{"generated": 1}', recorded_at=OLD))
        self.opened.commit()
        self.assert_kept(item, "enrichment_gap_open")

    def test_a_pixel_copy_not_yet_pruned(self):
        item = self.photo()
        self.pixel_copy(item, "placed")
        self.assert_kept(item, "pixel_copy_unplaced")

    def test_a_pruned_pixel_copy_without_an_immich_source(self):
        item = self.photo()
        self.pixel_copy(item, "pruned")
        self.assert_kept(item, "pixel_copy_from_file")

    def test_a_pruned_pixel_copy_with_an_immich_source_is_no_obstacle(self):
        item = self.photo()
        copy = self.pixel_copy(item, "pruned")
        version = self.version(item)
        self.opened.add(ManagedPixelSource(copy_id=copy.id, pixel_id=copy.pixel_id, item_id=item.id, person_id=self.jo.id, version_id=version.id, owner_id=OWNER,
                                           asset_id=version.asset_id, sha1=item.sha1, bytes=item.bytes, generation=0, google_account_id=self.account.id,
                                           destination_email="family@x.test", copy_snapshot="{}", recorded_at=OLD))
        self.opened.commit()
        self.assertEqual(self.remove().removed, 1)

    def test_an_export_zip_not_yet_freed(self):
        item = self.photo(folder="jo/google-only/2024", source="takeout", google=False, export_id=self.first.id)
        self.decide(item, export=self.second)
        self.opened.add(ExportPart(export_id=self.first.id, number=2, free_state=None))
        self.opened.commit()
        self.assert_kept(item, "export_zip_kept")

    def test_a_file_changed_on_disk(self):
        item = self.photo()
        (self.root / item.path).write_bytes(b"other generated bytes of the same file")
        self.assert_kept(item, "file_changed")

    def test_a_file_missing_from_disk(self):
        item = self.photo()
        (self.root / item.path).unlink()
        report = self.remove()
        self.assertEqual((report.removed, report.refused["file_missing"]), (0, 1))
        self.assertEqual(self.removals(), [])

    def test_a_hard_linked_file(self):
        item = self.photo()
        os.link(self.root / item.path, self.root / "elsewhere")
        self.assert_kept(item, "file_not_plain")

    def test_a_symlink_escaping_the_root(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        item = self.photo()
        target = Path(outside.name) / "target.jpg"
        target.write_bytes((self.root / item.path).read_bytes())
        (self.root / item.path).unlink()
        (self.root / item.path).symlink_to(target)
        self.assert_kept(item, "file_not_plain")
        self.assertTrue(target.exists())

    def test_a_linked_folder_on_the_way(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        item = self.photo()
        moved = Path(outside.name) / "2024"
        (self.root / FOLDER).rename(moved)
        (self.root / FOLDER).symlink_to(moved)
        self.assert_kept(item, "file_not_plain")
        self.assertTrue((moved / Path(item.path).name).exists())

    def test_too_recent_immich_proof(self):
        item = self.photo()
        self.version(item).bytes_verified_at = NOW - DAY
        self.opened.commit()
        self.assert_kept(item, "too_recent")

    def test_too_recent_google_proof(self):
        item = self.photo(google=False)
        self.decide(item, decided_at=NOW - 29 * DAY)
        self.opened.commit()
        self.assert_kept(item, "too_recent")

    def test_half_a_live_photo_unproven_keeps_both(self):
        video = self.photo(name="IMG_0002.MOV", kind="VIDEO", google=False)
        still = self.photo(name="IMG_0002.HEIC", live=self.version(video).asset_id)
        report = self.remove()
        self.assertEqual((report.removed, report.refused["google_unproven"], report.refused["pair_unproven"]), (0, 1, 1))
        self.assertTrue(self.on_disk(still) and self.on_disk(video))

    def test_half_a_live_photo_never_mapped_keeps_both(self):
        video = self.photo(name="IMG_0002.MOV", kind="VIDEO", mapped=False)
        still = self.photo(name="IMG_0002.HEIC")
        self.remove()
        self.assertTrue(self.on_disk(still) and self.on_disk(video))

    def test_a_motion_video_covered_by_its_still_keeps_both(self):
        still = self.photo(name="PXL_0001.MP.jpg")
        video = self.photo(name="PXL_0001.MP", kind="VIDEO", mapped=False)
        self.opened.add(ManagedBackfillItem(person_id=self.jo.id, item_id=video.id, outcome="covered", version_id=self.version(still).id, covered_by_item_id=still.id,
                                            motion="covered", checked_at=OLD, since=OLD))
        self.opened.commit()
        report = self.remove()
        self.assertEqual((report.removed, report.refused["covered_motion_video"], report.refused["pair_unproven"]), (0, 1, 1))
        self.assertTrue(self.on_disk(still) and self.on_disk(video))

    def test_managed_imports_not_on(self):
        item = self.photo()
        self.jo.managed_imports = "stopped"
        self.opened.commit()
        self.assert_kept(item, "managed_imports_off")

    def test_no_immich_key(self):
        item = self.photo()
        self.jo.immich_api_key_sealed = None
        self.opened.commit()
        self.assert_kept(item, "no_immich_key")

    def test_a_sidecar_that_may_hold_the_only_google_metadata(self):
        item = self.photo()
        (self.root / f"{item.path}.xmp").write_text("generated sidecar")
        self.assert_kept(item, "sidecar_only_metadata")

    def test_a_legacy_original_is_never_a_candidate(self):
        item = self.photo(folder="jo/originals/legacy/2024")
        self.assertEqual(self.remove(dry_run=True).candidates, 0)
        self.assertEqual(self.remove().removed, 0)
        self.assertTrue(self.on_disk(item))
        self.assertEqual(self.removals(), [])

    def test_the_persons_own_legacy_source_folder_is_never_a_candidate(self):
        item = self.photo(folder="jo/legacy-source/2024")
        self.assertEqual(self.remove(dry_run=True).candidates, 0)
        self.assertTrue(self.on_disk(item))


class CrashResume(World):
    def test_a_removal_recorded_but_not_done_is_finished_after_rechecking(self):
        item = self.photo()
        with mock.patch.object(third_copies, "remove", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.remove()
        self.opened.rollback()
        row, = self.removals()
        self.assertEqual(row.state, "pending")
        self.assertTrue(self.on_disk(item))
        report = self.remove()
        self.assertEqual((report.removed, report.resumed), (1, 1))
        self.assertFalse(self.on_disk(item))
        self.assertEqual([row.state for row in self.removals()], ["removed"])

    def test_a_claimed_file_is_put_back_when_the_proof_no_longer_holds(self):
        item = self.photo()
        with mock.patch.object(paths, "drop_third_copy", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.remove()
        self.opened.rollback()
        self.assertFalse(self.on_disk(item))
        self.asset(item).trashed = True
        report = self.remove()
        self.assertEqual((report.removed, report.resumed, report.refused["immich_trashed"]), (0, 1, 2))
        self.assertTrue(self.on_disk(item))
        self.assertEqual([(row.state, row.reason) for row in self.removals()], [("refused", "immich_trashed")])
        self.assertEqual(self.remove(third_copy_removal=False).removed, 0)

    def test_a_file_gone_before_it_was_set_aside_is_recorded_as_found_gone_not_removed(self):
        item = self.photo()
        with mock.patch.object(paths, "claim_third_copy", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.remove()
        self.opened.rollback()
        (self.root / item.path).unlink()
        report = self.remove()
        self.assertEqual((report.removed, report.gone, report.resumed), (0, 1, 1))
        self.assertEqual([(row.state, row.reason) for row in self.removals()], [("removed", third_copies.FOUND_GONE)])
        self.assertEqual(self.opened.scalars(select(Event.type).where(Event.type.like("third_copy%"))).all(), ["third_copy_found_gone"])
        self.assertIn("recorded: 1 removed (of which 1 found gone after a restart), 0 pending, 0 refused at removal time",
                      third_copies.status_lines(self.opened, self.settings))
        self.assertIn("removed: 0, found gone after a restart: 1, failed: 0, recorded removals taken up again: 1", third_copies.report_lines(report, dry_run=False))

    def test_a_file_unlinked_before_the_record_was_marked_is_recorded_as_found_gone(self):
        item = self.photo()
        real = paths.drop_third_copy

        def then_crash(*args, **kwargs):
            real(*args, **kwargs)
            raise KeyboardInterrupt

        with mock.patch.object(paths, "drop_third_copy", side_effect=then_crash):
            with self.assertRaises(KeyboardInterrupt):
                self.remove()
        self.opened.rollback()
        self.assertFalse(self.on_disk(item))
        self.assertEqual([row.state for row in self.removals()], ["pending"])
        report = self.remove()
        self.assertEqual((report.removed, report.gone, report.resumed), (0, 1, 1))
        self.assertEqual([(row.state, row.reason) for row in self.removals()], [("removed", third_copies.FOUND_GONE)])
        self.assertEqual(os.listdir(self.root / FOLDER), [])


    def test_a_file_that_vanishes_after_the_record_is_recorded_as_refused(self):
        item = self.photo()
        real = third_copies.record

        def then_vanish(*args, **kwargs):
            rows = real(*args, **kwargs)
            (self.root / item.path).unlink()
            return rows

        with mock.patch.object(third_copies, "record", side_effect=then_vanish):
            report = self.remove()
        self.assertEqual((report.removed, report.refused["file_missing"]), (0, 1))
        self.assertEqual([(row.state, row.reason) for row in self.removals()], [("refused", "file_missing")])


    def test_a_pending_removal_without_a_key_puts_the_file_back(self):
        item = self.photo()
        with mock.patch.object(paths, "drop_third_copy", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.remove()
        self.opened.rollback()
        self.jo.immich_api_key_sealed = None
        self.opened.commit()
        report = self.remove()
        self.assertEqual((report.removed, report.resumed), (0, 1))
        self.assertTrue(self.on_disk(item))
        self.assertEqual([(row.state, row.reason) for row in self.removals()], [("refused", "no_immich_key")])


class MoreRefusals(World):
    def test_an_open_review(self):
        item = self.photo()
        decision = self.decide(item, tier=3)
        self.opened.add(ReviewItem(decision_id=decision.id, status="pending"))
        self.opened.commit()
        self.assert_kept(item, "review_open")

    def test_the_takeout_it_came_from_not_imported(self):
        item = self.photo(folder="jo/google-only/2024", source="takeout", google=False, export_id=self.first.id)
        self.decide(item, export=self.second)
        self.first.status = "importing"
        self.opened.commit()
        self.assert_kept(item, "export_unfinished")

    def test_too_many_halves(self):
        items = [self.photo(name=f"IMG_0003.{suffix}", kind="VIDEO" if suffix in ("MOV", "MP4") else "IMAGE") for suffix in ("HEIC", "JPG", "PNG", "MOV", "MP4")]
        report = self.remove()
        self.assertEqual(report.removed, 0)
        self.assertGreaterEqual(report.refused["pair_too_large"], 1)
        self.assertTrue(all(self.on_disk(item) for item in items))

    def test_immich_failing_now(self):
        item = self.photo()
        self.fake.state.intercept = lambda method, path, slug: 500 if method == "GET" and path.startswith("/api/assets/") else None
        self.assert_kept(item, "immich_unavailable")

    def test_immich_holding_another_kind(self):
        item = self.photo()
        self.asset(item).kind = "VIDEO"
        self.assert_kept(item, "version_not_verified")

    def test_a_proof_that_fails_under_the_lock_removes_nothing(self):
        item = self.photo()
        with mock.patch.object(third_copies, "still_proved", return_value=False):
            report = self.remove()
        self.assertEqual((report.removed, report.refused["file_changed"]), (0, 1))
        self.assertTrue(self.on_disk(item))
        self.assertEqual([(row.state, row.reason) for row in self.removals()], [("refused", "file_changed")])

    def test_a_pair_larger_than_the_room_left_waits(self):
        video = self.photo(name="IMG_0002.MOV", kind="VIDEO")
        still = self.photo(name="IMG_0002.HEIC", live=self.version(video).asset_id)
        report = self.remove(third_copy_per_run=1)
        self.assertEqual((report.removed, report.refused["not_checked"]), (0, 2))
        self.assertTrue(self.on_disk(still) and self.on_disk(video))

    def test_status_and_report_lines(self):
        self.photo()
        dry = third_copies.run_all(self.opened, self.settings, self.photos, NOW, dry_run=True, slug="jo")
        self.assertEqual(len(dry.planned), 1)
        self.assertEqual(third_copies.run_all(self.opened, self.settings, self.photos, NOW, dry_run=True, slug="nobody").candidates, 0)
        report = self.remove()
        lines = third_copies.status_lines(self.opened, self.settings) + third_copies.report_lines(report, dry_run=False)
        self.assertIn("third-copy removal: on", lines)
        self.assertIn("recorded: 1 removed (of which 0 found gone after a restart), 0 pending, 0 refused at removal time", lines)
        self.assertIn("removed: 1, found gone after a restart: 0, failed: 0, recorded removals taken up again: 0", lines)


class ClaimAndDrop(World):
    def test_a_swapped_file_is_put_back_and_never_unlinked(self):
        item = self.photo()
        claimed = paths.claim_third_copy(self.photos, "jo", item.path, item.sha1, item.bytes)
        private = next(entry for entry in os.listdir(self.root / FOLDER) if entry.startswith(paths.THIRD))
        target = self.root / FOLDER / private / paths.CLAIMED
        target.unlink()
        target.write_bytes(b"swapped generated bytes")
        with self.assertRaises(paths.NotAThirdCopy):
            paths.drop_third_copy(self.photos, "jo", item.path, item.sha1, claimed, False)
        self.assertEqual((self.root / item.path).read_bytes(), b"swapped generated bytes")

    def test_outside_the_library_folders_is_refused(self):
        for relative in ("jo/inbox/a.jpg", "jo/legacy-source/a.jpg", "jo/originals/legacy/a.jpg", "sam/originals/immich/a.jpg", "jo/originals/immich/../../x.jpg", "jo/originals/immich/a.jpg.xmp",
                         "jo/originals/immich/.third-x/copy"):
            with self.subTest(relative), self.assertRaises((paths.NotAThirdCopy, paths.OutsideRoot)):
                paths.claim_third_copy(self.photos, "jo", relative, "0" * 40, 1)

    def test_a_wrong_hash_puts_the_copy_back(self):
        item = self.photo()
        with self.assertRaises(paths.NotAThirdCopy):
            paths.claim_third_copy(self.photos, "jo", item.path, "0" * 40, item.bytes)
        self.assertTrue(self.on_disk(item))
        self.assertEqual(os.listdir(self.root / FOLDER), [Path(item.path).name])


class LockedRemoval(World):
    def write_blocked(self):
        if self.engine.dialect.name == "postgresql":
            with self.engine.connect() as connection:
                taken = connection.execute(select(func.pg_try_advisory_xact_lock(db.WRITE_LOCK_KEY))).scalar_one()
                connection.rollback()
            return not taken
        other = sqlite3.connect(self.engine.url.database, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
            return False
        except sqlite3.OperationalError:
            return True
        finally:
            other.close()

    def after_claim(self, change):
        real = paths.claim_third_copy

        def claim_then_change(*args, **kwargs):
            found = real(*args, **kwargs)
            with Session(self.engine) as other, other.begin():
                change(other)
            return found

        return mock.patch.object(paths, "claim_third_copy", side_effect=claim_then_change)

    def test_a_reversal_after_the_intent_is_recorded_keeps_the_file(self):
        item = self.photo()
        with self.after_claim(lambda other: other.execute(update(DedupeDecision).values(reversed_at=NOW))):
            report = self.remove()
        self.assertEqual((report.removed, report.refused["google_unproven"]), (0, 1))
        self.assertTrue(self.on_disk(item))
        self.assertEqual([(row.state, row.reason) for row in self.removals()], [("refused", "google_unproven")])

    def test_a_person_whose_immich_user_changes_after_the_intent_is_recorded_keeps_the_file(self):
        item = self.photo()
        with self.after_claim(lambda other: other.execute(update(Person).where(Person.id == self.jo.id).values(immich_user_id=OTHER))):
            report = self.remove()
        self.assertEqual((report.removed, report.refused["immich_user_changed"]), (0, 1))
        self.assertEqual(sha1((self.root / item.path).read_bytes()), item.sha1)
        self.assertEqual([(row.state, row.reason) for row in self.removals()], [("refused", "immich_user_changed")])

    def test_a_pixel_copy_queued_after_the_intent_is_recorded_keeps_the_file(self):
        item = self.photo()

        def queue(other):
            pixel = Pixel(name="Generated Pixel", google_account_id=self.account.id, created=1.0)
            other.add(pixel)
            other.flush()
            other.add(PixelCopy(pixel_id=pixel.id, item_id=item.id, person_id=self.jo.id, state="queued", bytes=item.bytes, sha1=item.sha1, queued_at=NOW))

        with self.after_claim(queue):
            report = self.remove()
        self.assertEqual((report.removed, report.refused["pixel_copy_unplaced"]), (0, 1))
        self.assertTrue(self.on_disk(item))

    def test_the_unlink_and_a_last_immich_read_happen_under_the_write_lock_and_the_hashing_outside_it(self):
        self.photo()
        unlinking, slow = [], []
        real_drop, real_claim = paths.drop_third_copy, paths.claim_third_copy

        def drop(*args, **kwargs):
            unlinking.append(self.write_blocked())
            return real_drop(*args, **kwargs)

        def claim(*args, **kwargs):
            slow.append(self.write_blocked())
            return real_claim(*args, **kwargs)

        def watch(method, path, slug):
            reads.append(self.write_blocked())

        reads = []
        self.fake.state.intercept = watch
        with mock.patch.object(paths, "drop_third_copy", side_effect=drop), mock.patch.object(paths, "claim_third_copy", side_effect=claim):
            self.assertEqual(self.remove().removed, 1)
        self.assertEqual(unlinking, [True])
        self.assertEqual(slow, [False])
        self.assertIn(False, reads)
        self.assertEqual(reads[-1], True)


class Budgets(World):
    def test_the_cap_is_shared_across_people(self):
        sam = self.add_sam()
        mine = [self.photo(name=f"IMG_{n}.JPG", captured=1_600_000_000.0 + 100 * n) for n in range(2)]
        theirs = [self.photo(name=f"IMG_{n}.JPG", folder="sam/originals/immich/2024", person=sam, captured=1_600_000_000.0 + 100 * n) for n in range(2)]
        report = self.remove(third_copy_per_run=3)
        self.assertEqual(report.removed, 3)
        self.assertEqual(sum(not self.on_disk(item) for item in mine + theirs), 3)

    def test_finishing_pending_removals_counts_against_the_cap(self):
        items = [self.photo(name=f"IMG_{n}.JPG", captured=1_600_000_000.0 + 100 * n) for n in range(3)]
        with mock.patch.object(paths, "claim_third_copy", side_effect=OSError("generated")):
            self.remove()
        self.assertEqual([row.state for row in self.removals()], ["pending"] * 3)
        self.assertTrue(all(self.on_disk(item) for item in items))
        report = self.remove(third_copy_per_run=2)
        self.assertEqual(report.removed, 2)
        self.assertEqual(sorted(row.state for row in self.removals()), ["pending", "removed", "removed"])
        self.assertEqual(self.remove(third_copy_per_run=2).removed, 1)

    def test_refused_candidates_do_not_starve_later_ones(self):
        for n in range(3):
            self.photo(name=f"IMG_{n}.JPG", google=False, captured=1_600_000_000.0 + 100 * n)
        eligible = self.photo(name="IMG_9.JPG", captured=1_600_900_000.0)
        settings = dataclasses.replace(self.settings, third_copy_per_run=1)
        for _ in range(3):
            third_copies.run_all(self.opened, settings, self.photos, NOW, checks=2)
        self.assertFalse(self.on_disk(eligible))

    def test_people_take_turns_when_one_persons_refusals_use_up_the_checks(self):
        sam = self.add_sam()
        for n in range(3):
            self.photo(name=f"IMG_{n}.JPG", google=False, captured=1_600_000_000.0 + 100 * n)
        theirs = self.photo(name="IMG_9.JPG", folder="sam/originals/immich/2024", person=sam, captured=1_600_900_000.0)
        third_copies.run_all(self.opened, self.settings, self.photos, NOW, checks=2)
        self.assertTrue(self.on_disk(theirs))
        third_copies.run_all(self.opened, self.settings, self.photos, NOW + 1, checks=2)
        self.assertFalse(self.on_disk(theirs))

    def test_a_dry_run_checks_every_candidate(self):
        for n in range(3):
            self.photo(name=f"IMG_{n}.JPG", google=False, captured=1_600_000_000.0 + 100 * n)
        self.photo(name="IMG_9.JPG", captured=1_600_900_000.0)
        report = third_copies.run_all(self.opened, self.settings, self.photos, NOW, dry_run=True)
        self.assertEqual((len(report.planned), report.refused["google_unproven"], report.refused["not_checked"]), (1, 3, 0))


class Recovery(World):
    def test_a_missing_folder_keeps_the_removal_pending(self):
        item = self.photo()
        with mock.patch.object(paths, "drop_third_copy", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.remove()
        self.opened.rollback()
        self.assertEqual([row.state for row in self.removals()], ["pending"])
        away = self.root / "away"
        (self.root / FOLDER).rename(away)
        report = self.remove()
        self.assertEqual((report.removed, report.refused["folder_unavailable"]), (0, 1))
        self.assertEqual([row.state for row in self.removals()], ["pending"])
        away.rename(self.root / FOLDER)
        report = self.remove()
        self.assertEqual(report.removed, 1)
        self.assertEqual([row.state for row in self.removals()], ["removed"])
        self.assertFalse(self.on_disk(item))
        self.assertEqual(os.listdir(self.root / FOLDER), [])

    def test_a_missing_folder_before_the_claim_keeps_the_removal_pending(self):
        item = self.photo()
        with mock.patch.object(paths, "claim_third_copy", side_effect=OSError("generated")):
            self.remove()
        away = self.root / "away"
        (self.root / FOLDER).rename(away)
        self.remove()
        self.assertEqual([row.state for row in self.removals()], ["pending"])
        away.rename(self.root / FOLDER)
        self.assertEqual(self.remove().removed, 1)
        self.assertFalse(self.on_disk(item))

    def test_a_set_aside_file_that_cannot_be_put_back_stays_pending(self):
        item = self.photo()
        self.crash_after_claim()
        (self.root / item.path).write_bytes(b"another generated file at the name")
        report = self.remove()
        self.assertEqual((report.removed, report.refused["claim_kept"]), (0, 1))
        self.assertEqual([row.state for row in self.removals()], ["pending"])
        self.assertEqual((self.root / item.path).read_bytes(), b"another generated file at the name")
        private, = [entry for entry in os.listdir(self.root / FOLDER) if entry.startswith(paths.THIRD)]
        self.assertEqual(sha1((self.root / FOLDER / private / paths.CLAIMED).read_bytes()), item.sha1)


class SwitchedOff(World):
    def test_turning_removal_off_puts_a_set_aside_file_back_and_deletes_nothing(self):
        item = self.photo()
        self.crash_after_claim()
        self.assertFalse(self.on_disk(item))
        asked = len(self.fake.requests())
        with mock.patch.object(paths, "drop_third_copy", side_effect=AssertionError("nothing is deleted while removal is off")):
            report = self.remove(third_copy_removal=False)
        self.assertEqual((report.removed, report.refused["removal_off"]), (0, 1))
        self.assertEqual(sha1((self.root / item.path).read_bytes()), item.sha1)
        self.assertEqual(os.listdir(self.root / FOLDER), [Path(item.path).name])
        self.assertEqual([(row.state, row.reason) for row in self.removals()], [("refused", "removal_off")])
        self.assertEqual(len(self.fake.requests()), asked)

    def test_with_removal_off_a_file_already_gone_waits_and_its_sidecar_stays(self):
        item = self.takeout_copy()
        with mock.patch.object(paths, "drop_losing_sidecar", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.remove()
        self.opened.rollback()
        self.assertFalse(self.on_disk(item))
        report = self.remove(third_copy_removal=False)
        self.assertEqual(report.removed, 0)
        self.assertTrue(self.sidecar(item).exists())
        self.assertEqual([row.state for row in self.removals()], ["pending"])
        report = self.remove()
        self.assertEqual((report.gone, report.resumed), (1, 1))
        self.assertFalse(self.sidecar(item).exists())
        self.assertEqual([row.state for row in self.removals()], ["removed"])


class SwitchedOffDuringARun(World):
    def turn_off(self, other):
        app_settings.change(other, {"third_copy_removal": False}, None, NOW)

    def test_turning_removal_off_between_two_removals_of_one_run_keeps_the_second_file(self):
        first = self.photo()
        second = self.photo(name="IMG_0002.JPG", captured=1_600_100_000.0)
        real = paths.claim_third_copy
        claimed = []

        def turn_off_before_the_second_claim(*args, **kwargs):
            if claimed:
                with db.session(self.engine, writing=True) as other:
                    self.turn_off(other)
            claimed.append(args[2])
            return real(*args, **kwargs)

        with mock.patch.object(paths, "claim_third_copy", side_effect=turn_off_before_the_second_claim):
            report = self.remove()
        self.assertEqual((report.removed, report.refused["removal_off"]), (1, 1))
        self.assertEqual(len(claimed), 2)
        kept = second if claimed[0] == first.path else first
        self.assertFalse(self.on_disk(first if kept is second else second))
        self.assertEqual(sha1((self.root / kept.path).read_bytes()), kept.sha1)
        self.assertEqual(sorted((row.state, row.reason) for row in self.removals()), [("refused", "removal_off"), ("removed", None)])
        self.assertEqual(next(row for row in self.removals() if row.state == "refused").path, kept.path)

    def test_turning_removal_off_after_a_file_is_set_aside_puts_it_back(self):
        item = self.photo()
        real = paths.claim_third_copy

        def claim_then_turn_off(*args, **kwargs):
            found = real(*args, **kwargs)
            with db.session(self.engine, writing=True) as other:
                self.turn_off(other)
            return found

        with mock.patch.object(paths, "claim_third_copy", side_effect=claim_then_turn_off), \
                mock.patch.object(paths, "drop_third_copy", side_effect=AssertionError("nothing is deleted once removal is off")):
            report = self.remove()
        self.assertEqual((report.removed, report.refused["removal_off"]), (0, 1))
        self.assertEqual(sha1((self.root / item.path).read_bytes()), item.sha1)
        self.assertEqual([(row.state, row.reason) for row in self.removals()], [("refused", "removal_off")])

    def test_a_run_built_while_removal_was_on_removes_nothing_once_the_stored_switch_is_off_or_unreadable(self):
        for text in ("0", "maybe"):
            with self.subTest(text=text):
                item = self.photo(name=f"IMG_{text}.JPG")
                self.store_switch(text)
                with mock.patch.object(paths, "drop_third_copy", side_effect=AssertionError("nothing is deleted while removal is off")):
                    report = self.remove()
                self.assertEqual(report.removed, 0)
                self.assertTrue(self.on_disk(item))
        self.assertEqual(self.removals(), [])

    def test_a_recorded_removal_is_not_finished_once_the_stored_switch_is_off(self):
        item = self.photo()
        self.crash_after_claim()
        self.assertFalse(self.on_disk(item))
        self.store_switch("0")
        with mock.patch.object(paths, "drop_third_copy", side_effect=AssertionError("nothing is deleted while removal is off")):
            report = self.remove()
        self.assertEqual((report.removed, report.resumed, report.refused["removal_off"]), (0, 0, 1))
        self.assertEqual(sha1((self.root / item.path).read_bytes()), item.sha1)
        self.assertEqual([(row.state, row.reason) for row in self.removals()], [("refused", "removal_off")])

    def test_a_minimum_age_raised_during_a_run_applies_under_the_lock(self):
        item = self.photo()
        real = paths.claim_third_copy

        def claim_then_raise(*args, **kwargs):
            found = real(*args, **kwargs)
            with db.session(self.engine, writing=True) as other:
                app_settings.change(other, {"third_copy_min_age_days": 3650}, None, NOW)
            return found

        with mock.patch.object(paths, "claim_third_copy", side_effect=claim_then_raise):
            report = self.remove()
        self.assertEqual((report.removed, report.refused["too_recent"]), (0, 1))
        self.assertEqual(sha1((self.root / item.path).read_bytes()), item.sha1)
        self.assertEqual([(row.state, row.reason) for row in self.removals()], [("refused", "too_recent")])


class SwitchedOffBeforeARecordedRemovalIsFinished(World):
    def half_finished(self):
        item = self.takeout_copy()
        with mock.patch.object(paths, "drop_losing_sidecar", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.remove()
        self.opened.rollback()
        self.assertFalse(self.on_disk(item))
        self.assertTrue(self.sidecar(item).exists())
        return item

    def test_turning_removal_off_while_immich_access_is_checked_leaves_a_half_finished_removal_pending_and_its_sidecar_on_disk(self):
        item = self.half_finished()
        real = third_copies.person_reader

        def turn_off_then_read(*args, **kwargs):
            with db.session(self.engine, writing=True) as other:
                app_settings.change(other, {"third_copy_removal": False}, None, NOW)
            return real(*args, **kwargs)

        with mock.patch.object(third_copies, "person_reader", side_effect=turn_off_then_read), \
                mock.patch.object(paths, "drop_third_copy", side_effect=AssertionError("nothing is deleted once removal is off")):
            report = self.remove()
        self.assertEqual((report.removed, report.gone, report.refused["removal_off"]), (0, 0, 1))
        self.assertTrue(self.sidecar(item).exists())
        self.assertEqual([(row.state, row.removed_at) for row in self.removals()], [("pending", None)])
        self.store_switch("1")
        report = self.remove()
        self.assertEqual((report.gone, report.resumed), (1, 1))
        self.assertFalse(self.sidecar(item).exists())
        self.assertEqual([row.state for row in self.removals()], ["removed"])

    def test_a_half_finished_removal_is_finished_under_the_write_lock(self):
        self.half_finished()
        blocked = []
        real = paths.drop_third_copy

        def drop(*args, **kwargs):
            blocked.append(LockedRemoval.write_blocked(self))
            return real(*args, **kwargs)

        with mock.patch.object(paths, "drop_third_copy", side_effect=drop):
            self.assertEqual(self.remove().gone, 1)
        self.assertEqual(blocked, [True])


class EveryDeletionReadsTheSwitchUnderTheLock(unittest.TestCase):
    CHANGES = {"drop_third_copy", "claim_third_copy", "restore_third_copy"}
    READS = {"third_copy_state", "third_copy_contents", "third_copy_sidecar", "NotAThirdCopy", "OutsideRoot"}

    def test_every_drop_follows_a_lock_and_a_read_of_the_stored_switch_and_every_other_change_is_a_reversible_set_aside_or_put_back(self):
        source = Path(third_copies.__file__).read_text()
        found = {}
        for function in ast.walk(ast.parse(source)):
            if not isinstance(function, ast.FunctionDef):
                continue
            calls = sorted(((node.lineno, node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", ""), node)
                            for node in ast.walk(function) if isinstance(node, ast.Call)), key=lambda call: (call[2].lineno, call[2].col_offset))
            for line, name, node in calls:
                if isinstance(node.func, ast.Attribute) and getattr(node.func.value, "id", "") == "paths":
                    self.assertIn(name, self.CHANGES | self.READS, f"{function.name} calls paths.{name}, which this test does not know")
                    found.setdefault(name, set()).add(function.name)
                    if name == "drop_third_copy":
                        before = [called for at, called, _ in calls if at < line]
                        self.assertIn("lock", before, f"{function.name} drops a file without the write lock")
                        self.assertIn("stored_now", before, f"{function.name} drops a file without reading the stored switch")
        self.assertEqual(found["drop_third_copy"], {"remove", "resume"})
        self.assertEqual(found["claim_third_copy"], {"claim"})
        self.assertEqual(found["restore_third_copy"], {"restored"})


class ImmichUnderTheLock(World):
    def test_an_asset_trashed_in_immich_just_before_the_lock_keeps_the_file(self):
        item = self.photo()
        real = third_copies.lock

        def trash_then_lock(*args, **kwargs):
            self.asset(item).trashed = True
            return real(*args, **kwargs)

        with mock.patch.object(third_copies, "lock", side_effect=trash_then_lock):
            report = self.remove()
        self.assertEqual((report.removed, report.refused["immich_trashed"]), (0, 1))
        self.assertEqual(sha1((self.root / item.path).read_bytes()), item.sha1)
        self.assertEqual([(row.state, row.reason) for row in self.removals()], [("refused", "immich_trashed")])


class EveryRefusal(World):
    def test_a_backfill_row_that_is_not_a_mapping(self):
        item = self.photo()
        row = self.opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item.id)).one()
        row.outcome, row.reason = "exception", "generated"
        self.opened.commit()
        self.assert_kept(item, "not_mapped")

    def kept_for_version(self, changes):
        item = self.photo()
        version = self.version(item)
        for name, value in changes(item).items():
            setattr(version, name, value)
        self.opened.commit()
        self.assert_kept(item, "version_not_verified")

    def test_a_version_of_another_person(self):
        sam = self.add_sam()
        self.kept_for_version(lambda item: {"person_id": sam.id})

    def test_a_version_owned_by_another_immich_user(self):
        self.kept_for_version(lambda item: {"owner_id": OTHER})

    def test_a_version_of_other_bytes(self):
        self.kept_for_version(lambda item: {"sha1": "0" * 40})

    def test_a_version_of_another_size(self):
        self.kept_for_version(lambda item: {"bytes": item.bytes + 1})

    def test_a_version_in_an_external_library(self):
        item = self.photo()
        stored = self.version(item)
        self.assertIs(third_copies.mapped_version(self.opened, self.jo, item), stored)
        external = ManagedAssetVersion(**{column.key: getattr(stored, column.key) for column in ManagedAssetVersion.__table__.columns} | {"library_id": "lib-jo"})
        real = self.opened.get

        def get(model, key, **options):
            return external if model is ManagedAssetVersion else real(model, key, **options)

        with mock.patch.object(self.opened, "get", side_effect=get), self.assertRaises(third_copies.Refused) as refused:
            third_copies.mapped_version(self.opened, self.jo, item)
        self.assertEqual(refused.exception.reason, "version_not_verified")

    def test_immich_asset_of_someone_else(self):
        item = self.photo()
        self.asset(item).owner_id = OTHER
        self.fake.state.shared.add(self.asset(item).id)
        self.assert_kept(item, "immich_other_owner")

    def test_a_recorded_hold_resolution(self):
        item = self.photo()
        receipt = self.receipt(item, "committed")
        self.opened.add(ManagedHoldResolution(receipt_id=receipt.id, hold="not_enriched", action="accept", state="recorded", decided_at=OLD))
        self.opened.commit()
        self.assert_kept(item, "hold_open")

    def transfer(self, item, state, asset_id=None):
        sam = self.add_sam()
        transfer = Transfer(source_person_id=self.jo.id, target_person_id=sam.id, created_at=OLD, updated_at=OLD)
        self.opened.add(transfer)
        self.opened.flush()
        finished = {"trash_requested_at": OLD, "trashed_at": OLD} if state == "trashed" else {}
        self.opened.add(TransferItem(transfer_id=transfer.id, source_person_id=self.jo.id, source_asset_id=asset_id or self.version(item).asset_id, source_sha1=item.sha1,
                                     state=state, created_at=OLD, updated_at=OLD, **finished))
        self.opened.commit()

    def test_a_planned_move_to_another_person(self):
        item = self.photo()
        self.transfer(item, "planned")
        self.assert_kept(item, "transfer_open")

    def test_a_finished_move_of_the_same_bytes(self):
        item = self.photo()
        self.transfer(item, "trashed", asset_id=uuid(900))
        self.assert_kept(item, "transfer_open")

    def test_a_still_linked_to_another_video_in_the_database(self):
        video = self.photo(name="IMG_0002.MOV", kind="VIDEO")
        still = self.photo(name="IMG_0002.HEIC", live=uuid(900))
        report = self.remove()
        self.assertEqual((report.removed, report.refused["pair_link_differs"], report.refused["pair_unproven"]), (0, 1, 1))
        self.assertTrue(self.on_disk(still) and self.on_disk(video))

    def test_immich_linking_the_still_to_no_video(self):
        video = self.photo(name="IMG_0002.MOV", kind="VIDEO")
        still = self.photo(name="IMG_0002.HEIC", live=self.version(video).asset_id)
        self.asset(still).live_video_id = None
        report = self.remove()
        self.assertEqual((report.removed, report.refused["pair_link_differs"], report.refused["pair_unproven"]), (0, 1, 1))
        self.assertTrue(self.on_disk(still) and self.on_disk(video))
        self.assertEqual([row.state for row in self.removals()], [])


class Sidecars(World):
    def test_the_sidecar_goes_with_its_photo(self):
        item = self.takeout_copy()
        self.assertEqual(self.remove().removed, 1)
        self.assertFalse(self.on_disk(item) or self.sidecar(item).exists())
        self.assertEqual(os.listdir(self.root / "jo/google-only/2024"), [])

    def test_the_sidecar_stays_when_a_photo_is_back_at_the_name(self):
        item = self.takeout_copy()
        real = paths.unlink_claimed

        def then_replace(private, claim, expected):
            real(private, claim, expected)
            if claim == paths.CLAIMED:
                (self.root / item.path).write_bytes(b"a generated photo back at the name")

        with mock.patch.object(paths, "unlink_claimed", side_effect=then_replace):
            self.assertEqual(self.remove().removed, 1)
        self.assertEqual(self.sidecar(item).read_text(), "generated sidecar")
        self.assertEqual((self.root / item.path).read_bytes(), b"a generated photo back at the name")

    def test_a_sidecar_left_by_a_crash_goes_when_the_removal_is_finished(self):
        item = self.takeout_copy()
        with mock.patch.object(paths, "drop_losing_sidecar", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.remove()
        self.opened.rollback()
        self.assertFalse(self.on_disk(item))
        self.assertTrue(self.sidecar(item).exists())
        report = self.remove()
        self.assertEqual((report.gone, report.resumed), (1, 1))
        self.assertEqual(os.listdir(self.root / "jo/google-only/2024"), [])

    def crash_after_the_sidecar_is_set_aside(self, item):
        real = paths.unlink_claimed

        def crash_on_the_sidecar(private, claim, expected):
            if claim == paths.CLAIMED_SIDECAR:
                raise KeyboardInterrupt
            real(private, claim, expected)

        with mock.patch.object(paths, "unlink_claimed", side_effect=crash_on_the_sidecar), self.assertRaises(KeyboardInterrupt):
            self.remove()
        self.opened.rollback()
        self.assertFalse(self.on_disk(item) or self.sidecar(item).exists())
        self.assertEqual([row.state for row in self.removals()], ["pending"])

    def assert_finished(self, item):
        self.assertEqual([row.state for row in self.removals()], ["removed"])
        self.assertFalse(self.on_disk(item) or self.sidecar(item).exists())
        self.assertEqual(os.listdir(self.root / "jo/google-only/2024"), [])
        self.assertEqual(self.opened.scalars(select(Event.type).where(Event.type.like("third_copy%"))).all(), ["third_copy_removed"])

    def test_a_crash_after_the_sidecar_is_set_aside_is_recorded_as_removed(self):
        item = self.takeout_copy()
        self.crash_after_the_sidecar_is_set_aside(item)
        report = self.remove()
        self.assertEqual((report.removed, report.resumed, sum(report.refused.values())), (1, 1, 0))
        self.assert_finished(item)

    def test_with_removal_off_a_crash_after_the_sidecar_is_set_aside_stays_pending_until_it_is_on(self):
        item = self.takeout_copy()
        self.crash_after_the_sidecar_is_set_aside(item)
        report = self.remove(third_copy_removal=False)
        self.assertEqual((report.removed, report.refused["removal_off"]), (0, 0))
        self.assertEqual([row.state for row in self.removals()], ["pending"])
        self.assertFalse(self.on_disk(item))
        self.assertEqual(self.remove().removed, 1)
        self.assert_finished(item)

    def test_a_sidecar_whose_photo_is_back_at_the_name_stays_when_a_removal_is_finished(self):
        item = self.takeout_copy()
        with mock.patch.object(paths, "drop_losing_sidecar", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.remove()
        self.opened.rollback()
        (self.root / item.path).write_bytes(b"a generated photo back at the name")
        report = self.remove()
        self.assertEqual(report.removed, 0)
        self.assertEqual(self.sidecar(item).read_text(), "generated sidecar")
        self.assertEqual((self.root / item.path).read_bytes(), b"a generated photo back at the name")


class DailyJob(World):
    SWITCH = None

    def setUp(self):
        super().setUp()
        self.settings = dataclasses.replace(self.settings, photos_root=self.root)

    def run_job(self, third_copy_removal=True, scheduler=None, **changes):
        self.store_switch("1" if third_copy_removal else "0")
        return self.run_built(scheduler or jobs.build(dataclasses.replace(self.settings, **changes), self.engine, NOW))

    def run_built(self, scheduler):
        with mock.patch.object(monitoring, "log", wraps=monitoring.log) as log:
            scheduler.run_one("third_copies", NOW)
        self.opened.expire_all()
        return [call.args[0] for call in log.call_args_list], log

    def test_with_nothing_stored_the_job_removes_nothing_whatever_the_settings_it_was_built_with(self):
        item = self.photo()
        bound_share(self.engine, self.root)
        self.run_built(jobs.build(dataclasses.replace(self.settings, third_copy_removal=True), self.engine, NOW))
        self.assertTrue(self.on_disk(item))
        self.assertEqual(self.removals(), [])
        self.assertEqual(self.fake.requests(), [])

    def test_an_unreadable_stored_switch_is_off(self):
        item = self.photo()
        bound_share(self.engine, self.root)
        for text in ("yes", "true", "", "2"):
            with self.subTest(text=text):
                self.store_switch(text)
                self.run_built(jobs.build(self.settings, self.engine, NOW))
                self.assertTrue(self.on_disk(item))
                self.assertEqual(self.removals(), [])

    def test_the_job_reads_the_stored_switch_and_limits_at_each_run_without_a_restart(self):
        first = self.photo()
        bound_share(self.engine, self.root)
        scheduler = jobs.build(dataclasses.replace(self.settings, third_copy_removal=False), self.engine, NOW)
        self.run_job(third_copy_removal=True, scheduler=scheduler)
        self.assertFalse(self.on_disk(first))
        second = self.photo(name="IMG_0002.JPG")
        self.run_job(third_copy_removal=False, scheduler=scheduler)
        self.assertTrue(self.on_disk(second))
        with db.session(self.engine, writing=True) as opened:
            db.upsert(opened, StoredSetting, {"name": "third_copy_min_age_days", "value": "3650", "value_sealed": None, "updated": 1.0}, ("name",))
        self.run_job(third_copy_removal=True, scheduler=scheduler)
        self.assertTrue(self.on_disk(second))
        self.assertEqual([row.state for row in self.removals()], ["removed"])

    def test_the_job_runs_daily_at_its_hour(self):
        job = jobs.build(self.settings, self.engine, NOW).jobs["third_copies"]
        self.assertEqual((job.hour, job.interval), (jobs.THIRD_COPY_HOUR, None))

    def test_with_the_share_bound_the_job_removes(self):
        item = self.photo()
        bound_share(self.engine, self.root)
        _, log = self.run_job()
        self.assertFalse(self.on_disk(item))
        self.assertEqual([row.state for row in self.removals()], ["removed"])
        log.assert_any_call("third copies removed", removed=1, gone=0, resumed=0, failed=0, refused=0)

    def test_the_share_check_failing_stops_the_job(self):
        item = self.photo()
        logged, log = self.run_job()
        log.assert_any_call("third copies not removed: the share check failed", reason=share_check.NOT_BOUND)
        self.assertNotIn("third copies removed", logged)
        self.assertTrue(self.on_disk(item))
        self.assertEqual(self.removals(), [])
        self.assertEqual(self.fake.requests(), [])

    def test_demo_mode_stops_the_job(self):
        item = self.photo()
        bound_share(self.engine, self.root)
        logged, _ = self.run_job(demo=True)
        self.assertNotIn("third copies removed", logged)
        self.assertTrue(self.on_disk(item))
        self.assertEqual(self.removals(), [])
        self.assertEqual(self.fake.requests(), [])

    def test_with_the_switch_off_the_job_removes_nothing(self):
        item = self.photo()
        bound_share(self.engine, self.root)
        self.run_job(third_copy_removal=False)
        self.assertTrue(self.on_disk(item))
        self.assertEqual(self.removals(), [])
        self.assertEqual(self.fake.requests(), [])

    def test_with_the_switch_off_the_job_puts_a_set_aside_file_back(self):
        item = self.photo()
        self.store_switch("1")
        self.crash_after_claim()
        bound_share(self.engine, self.root)
        self.run_job(third_copy_removal=False)
        self.assertEqual(sha1((self.root / item.path).read_bytes()), item.sha1)
        self.assertEqual([(row.state, row.reason) for row in self.removals()], [("refused", "removal_off")])


class Command(World):
    SWITCH = None

    def call(self, *args, url=None, extra=None):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        values = {"DARKROOM_PHOTOS_ROOT": str(self.root), "DARKROOM_DATA_DIR": data.name, "DARKROOM_SECRET_KEY": SECRET, "DARKROOM_PUBLIC_URL": "https://d.example",
                  "DATABASE_URL": url or self.engine.url.render_as_string(hide_password=False), "IMMICH_URL": self.fake.url, "IMMICH_ADMIN_KEY": ADMIN_KEY} | (extra or {})
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, values, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(run, "utc_now", return_value=datetime.fromtimestamp(NOW, UTC)):
            code = run.main(["third-copies", *args])
        self.opened.expire_all()
        return code, out.getvalue(), err.getvalue()

    def test_status_says_removal_is_off_and_what_is_recorded(self):
        self.photo()
        code, out, err = self.call("status")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("third-copy removal: off (turn it on on the Settings page)", out.splitlines())
        self.assertIn("recorded: 0 removed (of which 0 found gone after a restart), 0 pending, 0 refused at removal time", out.splitlines())
        self.assertNotIn("would remove", out)

    def test_status_reads_the_switch_and_limits_from_the_settings_page_not_the_environment(self):
        with db.session(self.engine, writing=True) as opened:
            for name, text in (("third_copy_removal", "1"), ("third_copy_min_age_days", "45"), ("third_copy_per_run", "5")):
                db.upsert(opened, StoredSetting, {"name": name, "value": text, "value_sealed": None, "updated": 1.0}, ("name",))
        code, out, err = self.call("status", extra={"DARKROOM_THIRD_COPY_REMOVAL": "0", "DARKROOM_THIRD_COPY_PER_RUN": "9"})
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines()[:3], ["third-copy removal: on", "minimum age of both proofs: 45 days", "most files removed per run: 5"])

    def test_a_dry_run_lists_and_removes_nothing(self):
        item = self.photo(name=f"{NAME_CANARY}.JPG")
        kept = self.photo(name="IMG_0009.JPG", google=False, captured=1_600_100_000.0)
        code, out, err = self.call("dry-run", "--person", "jo")
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertIn("would remove: 1", lines)
        self.assertIn(f"  item {item.id} (originals/immich): Immich asset {self.version(item).asset_id}, Google tier 1", lines)
        self.assertIn(f"  1 kept: {third_copies.REASONS['google_unproven']}", lines)
        self.assertNotIn(NAME_CANARY, out)
        self.assertTrue(self.on_disk(item) and self.on_disk(kept))
        self.assertEqual(self.removals(), [])
        self.assertEqual(self.opened.scalars(select(ThirdCopyCheck)).all(), [])
        self.assertEqual({method for method, _ in self.fake.requests()}, {"GET"})

    def test_an_unknown_person(self):
        self.photo()
        code, out, err = self.call("dry-run", "--person", "nobody")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("no person called nobody", err)
        self.assertEqual(self.fake.requests(), [])

    def test_a_database_that_is_not_migrated(self):
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        code, out, err = self.call("status", url=f"sqlite:///{empty.name}/empty.db")
        self.assertEqual((code, out), (1, ""))
        self.assertIn(run.THIRD_COPIES_NOT_MIGRATED, err)


class EveryReasonIsTested(unittest.TestCase):
    def test_every_reason_is_asserted_by_some_test(self):
        asserted = set()
        for node in ast.walk(ast.parse(Path(__file__).read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")).startswith("assert"):
                asserted.update(inner.value for inner in ast.walk(node) if isinstance(inner, ast.Constant) and isinstance(inner.value, str))
        self.assertEqual(sorted(set(third_copies.REASONS) - asserted), [])
