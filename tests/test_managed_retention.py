import contextlib
import io
import json
import os
import tempfile
import unittest
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from sqlalchemy import delete, select, update

import run
from darkroom.domain import retention_gate
from darkroom.domain.ingest import cleanup
from darkroom.storage import db
from darkroom.storage.models import (
    DedupeDecision,
    Event,
    Export,
    ExportPart,
    GoogleAccount,
    ImportRun,
    ManagedAssetVersion,
    ManagedBackfillItem,
    ManagedCompound,
    ManagedCompoundMember,
    ManagedImportIntent,
    ManagedImportReceipt,
    MediaItem,
    Person,
    ReviewItem,
    TakeoutEntry,
    TakeoutSidecar,
)
from darkroom.storage.paths import Photos
from tests.privacy import no_leaks
from tests.shared import own_database_url

NOW = 2_000_000.0
DAY = 24 * 3600.0
OWNER = "retention-owner-canary"
ASSET = "retention-asset-canary"
DIGEST = "a" * 40
SIDECAR = {"photoTakenTime": {"timestamp": "1000000"}, "description": "description-canary", "geoData": {"latitude": 45.4, "longitude": 12.3}}
METADATA = {"taken": datetime.fromtimestamp(1_000_000.0, UTC).isoformat(), "zone": "UTC+01:00", "description": "description-canary", "latitude": 45.4, "longitude": 12.3}


class RetentionWorld(unittest.TestCase):
    def setUp(self):
        self.url = own_database_url(self)
        self.engine = db.make_engine(self.url)
        self.addCleanup(self.engine.dispose)
        db.migrate(self.engine)
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.environment = {"DARKROOM_PHOTOS_ROOT": data.name, "DARKROOM_DATA_DIR": data.name, "DATABASE_URL": self.engine.url.render_as_string(hide_password=False)}

    def retention(self, *argv):
        with mock.patch.dict(os.environ, self.environment, clear=True), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = run.main(["retention", *argv])
        return code, out.getvalue(), err.getvalue()


class ProofWorld(RetentionWorld):
    def setUp(self):
        super().setUp()
        with db.session(self.engine, writing=True) as opened:
            opened.add(Person(id=1, name="Jo", slug="jo", originals_path="o", google_only_path="g", created=1.0, immich_user_id=OWNER))
            opened.flush()
            opened.add(GoogleAccount(id=1, email="jo@example.test", default_person_id=1, created=1.0))
            opened.flush()
            opened.add(Export(id=1, account_id=1, kind="manual", status="imported"))
            opened.flush()
            opened.add_all([
                ImportRun(id=1, export_id=1, started=0, finished=NOW - 60.0, status="done"),
                ManagedImportIntent(id=1, person_id=1, owner_id=OWNER, export_id=1, resource_manifest="{}", kind="import", created_at=1.0),
                ExportPart(id=1, export_id=1, number=1, filename="fixture.zip", status="done", ingest_state="ingested", entries=1),
                DedupeDecision(id=1, export_id=1, account_id=1, person_id=1, tier=5, reason="fixture", decided_by="auto", decided_at=1.0),
            ])
            opened.flush()
            opened.add(TakeoutEntry(id=1, export_id=1, part_number=1, name="generated-canary.jpg", kind="media", bytes=2, crc32=0,
                                    outcome="placed", decision_id=1, sha1=DIGEST, listed_at=1.0, held_path="held-path-canary"))

    def update(self, model, **values):
        with self.engine.begin() as connection:
            connection.execute(update(model).values(**values))

    def reason(self, *, unit=ExportPart):
        with db.session(self.engine) as opened:
            return retention_gate.refusal(opened, opened.get_one(unit, 1))

    def release(self, *, unit=ExportPart):
        with db.session(self.engine) as opened:
            return retention_gate.release_check(opened, opened.get_one(unit, 1), confirm_metadata_live=True)

    def assertHeldForTheZip(self, ids=frozenset({1}), *, entry_reason="receipt_not_committed"):
        found = self.release()
        self.assertIsInstance(found, retention_gate.Release)
        self.assertEqual(found.unfinished, frozenset(ids))
        self.assertEqual(found.needs, frozenset())
        self.assertIsNone(self.reason())
        if entry_reason is not None:
            self.assertEqual(self.reason(unit=TakeoutEntry), entry_reason)

    def receipt(self, state="committed", key="takeout-entry:1", at=3.0, hold=None, size=2, *, group=None, asset=ASSET, digest=DIGEST):
        with db.session(self.engine, writing=True) as opened:
            opened.add(ManagedImportReceipt(intent_id=1, resource_key=key, compound_key=group or key, source_sha1=digest, expected_bytes=size,
                                            expected_metadata="{}", state=state, asset_id=asset, upload_outcome="created", verified_sha1=digest,
                                            verified_bytes=size, bytes_verified_at=2.0, metadata_evidence="{}", metadata_verified_at=2.0,
                                            committed_at=at if state == "committed" else None, metadata_hold=hold, updated_at=at))

    def keeper(self, *, owner=OWNER, state="bytes_verified", mapped=True, snapshot=None):
        with db.session(self.engine, writing=True) as opened:
            opened.add(MediaItem(id=1, person_id=1, source="phone", path="keeper-path-canary", sha1=DIGEST, bytes=2, indexed_at=1.0))
            opened.flush()
            found = opened.get_one(DedupeDecision, 1)
            found.tier, found.matched_item_id = 1, 1
            opened.get_one(TakeoutEntry, 1).outcome = "skipped"
            if mapped:
                opened.add(ManagedAssetVersion(id=1, person_id=1, owner_id=owner, asset_id=ASSET, sha1=DIGEST, bytes=2, state=state, kind="IMAGE",
                                               metadata_snapshot=json.dumps(METADATA) if snapshot is None else snapshot, seen_at=1.0, bytes_verified_at=2.0))
                opened.flush()
                opened.add(ManagedBackfillItem(id=1, person_id=1, item_id=1, outcome="mapped", version_id=1, checked_at=2.0, since=2.0))

    def google(self, raw):
        with db.session(self.engine, writing=True) as opened:
            opened.add(TakeoutEntry(id=2, export_id=1, part_number=1, name="sidecar-canary.json", kind="sidecar", bytes=1, crc32=0, listed_at=1.0))
            opened.flush()
            opened.add(TakeoutSidecar(export_id=1, part_number=1, entry_id=2, folder="", name="sidecar-canary.json", text=raw))
            opened.get_one(ExportPart, 1).entries = 2
            opened.get_one(TakeoutEntry, 1).sidecar_entry_id = 2

    def review(self, status="pending", hold="review-path-canary"):
        with db.session(self.engine, writing=True) as opened:
            opened.get_one(TakeoutEntry, 1).outcome = "review"
            opened.get_one(DedupeDecision, 1).tier = 4
            opened.add(ReviewItem(id=1, decision_id=1, status=status, hold_sha1=DIGEST, hold_path=hold,
                                  resolved_at=None if status == "pending" else NOW - 60.0))


class FinishedImportTests(ProofWorld):
    def test_a_finished_import_whose_receipts_are_committed_releases_both_files_at_once(self):
        self.receipt()
        self.assertIsNone(self.reason())
        self.assertIsNone(self.reason(unit=TakeoutEntry))

    def test_a_run_that_is_not_done_keeps_both_files(self):
        self.receipt()
        with db.session(self.engine, writing=True) as opened:
            opened.add(ImportRun(id=2, export_id=1, started=NOW - 30.0, status="running"))
        self.assertEqual(self.reason(), "import_not_finished")
        self.assertEqual(self.reason(unit=TakeoutEntry), "import_not_finished")
        self.update(ImportRun, status="done")
        self.update(ImportRun, status="running", finished=None)
        self.assertEqual(self.reason(), "import_not_finished")

    def test_an_export_that_is_not_imported_keeps_its_files(self):
        self.receipt()
        for status in ("failed", "importing", "downloading"):
            with self.subTest(status=status):
                self.update(Export, status=status)
                self.assertEqual(self.reason(), "import_not_finished")

    def test_an_export_without_a_finished_run_keeps_its_files(self):
        self.receipt()
        with self.engine.begin() as connection:
            connection.execute(delete(ImportRun))
        self.assertEqual(self.reason(), "import_not_finished")

    def test_no_age_is_needed_after_the_run_finished(self):
        self.receipt()
        self.update(ImportRun, finished=NOW - 1.0)
        self.assertIsNone(self.reason())


class ReceiptTests(ProofWorld):
    def test_a_missing_receipt_and_a_metadata_verified_receipt_keep_the_held_copy_and_hold_the_photo_for_the_zip(self):
        for found in (None, "metadata_verified"):
            if found is not None:
                self.receipt(state=found)
            self.assertHeldForTheZip()

    def test_a_held_receipt_and_a_receipt_for_other_bytes_hold_the_photo_for_the_zip(self):
        self.receipt(hold="not_enriched")
        self.assertHeldForTheZip()
        self.update(ManagedImportReceipt, metadata_hold=None)
        self.update(TakeoutEntry, bytes=10)
        self.assertHeldForTheZip()

    def test_one_uncommitted_receipt_anywhere_in_the_export_keeps_every_held_copy_but_no_zip(self):
        self.receipt()
        self.receipt(state="metadata_verified", key="takeout-entry:other", asset="other-asset", digest="c" * 40)
        self.assertEqual(self.reason(unit=TakeoutEntry), "receipt_not_committed")
        found = self.release()
        self.assertEqual((found.unfinished, {need.asset_id for need in found.needs}), (frozenset(), {ASSET}))

    def test_an_import_intent_whose_owner_changed_cannot_prove_custody(self):
        self.receipt()
        self.update(Person, immich_user_id="another-owner")
        self.assertEqual(self.reason(), "keeper_not_managed")


class DependencyTests(ProofWorld):

    def test_failed_unknown_or_missing_ledger_entries_keep_the_zip(self):
        for outcome in ("failed", "listed", "waiting_sidecar", "waiting_export"):
            self.update(TakeoutEntry, outcome=outcome)
            self.assertEqual(self.reason(), "keeper_not_managed")
        self.update(ExportPart, entries=2)
        self.assertEqual(self.reason(), "keeper_not_managed")

    def test_a_tier_1_keeper_in_an_old_folder_holds_the_photo_for_the_zip(self):
        self.keeper(mapped=False)
        self.assertHeldForTheZip(entry_reason="keeper_not_managed")

    def test_a_keeper_version_of_another_owner_or_wrong_checksum_holds_the_photo_for_the_zip(self):
        self.keeper(owner="other-owner")
        self.assertHeldForTheZip(entry_reason="keeper_not_managed")
        self.update(ManagedAssetVersion, owner_id=OWNER, sha1="2" * 40)
        self.assertHeldForTheZip(entry_reason="keeper_not_managed")

    def test_an_unverified_keeper_version_holds_the_photo_for_the_zip(self):
        self.keeper(state="observed")
        self.assertHeldForTheZip(entry_reason="keeper_not_managed")

    def test_a_keeper_without_all_google_values_keeps_the_zip(self):
        self.keeper()
        self.google(json.dumps(SIDECAR))
        self.assertIsNone(self.reason())
        for field in ("latitude", "longitude", "taken", "zone", "description"):
            with self.subTest(field=field):
                self.update(ManagedAssetVersion, metadata_snapshot=json.dumps(METADATA | {field: None}))
                self.assertEqual(self.reason(), "metadata_not_in_immich")
        for snapshot in ("broken", "[]", "{}"):
            self.update(ManagedAssetVersion, metadata_snapshot=snapshot)
            self.assertEqual(self.reason(), "metadata_not_in_immich")
        self.update(TakeoutSidecar, text="broken")
        self.assertEqual(self.reason(), "metadata_not_in_immich")

    def test_a_keeper_without_google_metadata_can_pass_and_a_missing_sidecar_holds_the_photo_for_the_zip(self):
        self.keeper(snapshot="{}")
        self.assertIsNone(self.reason())
        self.google(json.dumps({"title": "generated"}))
        self.assertIsNone(self.reason())
        self.assertEqual(self.release().unfinished, frozenset())
        with self.engine.begin() as connection:
            connection.execute(delete(TakeoutSidecar))
        self.assertHeldForTheZip(entry_reason="metadata_not_in_immich")

    def second_photo(self, outcome="placed", digest="d" * 40, **values):
        with db.session(self.engine, writing=True) as opened:
            opened.get_one(ExportPart, 1).entries = 2
            opened.add(TakeoutEntry(id=2, export_id=1, part_number=1, name="second-canary.jpg", kind="media", bytes=3, crc32=0, outcome=outcome,
                                    decision_id=1, sha1=digest, listed_at=1.0, **values))

    def test_a_confirmed_photo_is_read_in_immich_and_only_the_unfinished_one_is_held_for_the_zip(self):
        self.receipt()
        self.second_photo()
        found = self.release()
        self.assertEqual((found.unfinished, {need.asset_id for need in found.needs}), (frozenset({2}), {ASSET}))
        self.receipt(key="takeout-entry:2", asset="second-asset", digest="d" * 40, size=3)
        found = self.release()
        self.assertEqual((found.unfinished, {need.asset_id for need in found.needs}), (frozenset(), {ASSET, "second-asset"}))

    def test_a_failed_or_unlisted_photo_still_pins_the_zip_whatever_else_is_held(self):
        self.second_photo()
        self.assertEqual(self.release().unfinished, frozenset({1, 2}))
        for outcome in ("failed", "listed", "waiting_sidecar", "waiting_export"):
            with self.subTest(outcome=outcome):
                self.update(TakeoutEntry, outcome="placed")
                with self.engine.begin() as connection:
                    connection.execute(update(TakeoutEntry).where(TakeoutEntry.id == 2).values(outcome=outcome))
                self.assertEqual(self.reason(), "keeper_not_managed")

    def test_a_photo_with_no_recorded_checksum_cannot_be_held_so_it_pins_the_zip(self):
        self.update(TakeoutEntry, sha1=None)
        self.assertEqual(self.reason(), "keeper_not_managed")

    def test_a_copy_of_a_photo_in_another_part_is_held_through_its_root(self):
        self.second_photo(outcome="copy", copy_of_id=1, digest=DIGEST, held_path=None)
        found = self.release()
        self.assertEqual(found.unfinished, frozenset({1}))

    def test_a_copy_requires_the_matching_root_and_uses_its_receipt(self):
        with db.session(self.engine, writing=True) as opened:
            opened.get_one(ExportPart, 1).entries = 2
            opened.add(TakeoutEntry(id=2, export_id=1, part_number=1, name="copy.jpg", kind="media", bytes=2, crc32=0,
                                    outcome="copy", copy_of_id=1, sha1=DIGEST, listed_at=1.0))
        self.assertHeldForTheZip(entry_reason=None)
        self.receipt()
        self.assertIsNone(self.reason())
        self.assertEqual(self.release().unfinished, frozenset())
        with self.engine.begin() as connection:
            connection.execute(update(TakeoutEntry).where(TakeoutEntry.id == 2).values(sha1="b" * 40))
        self.assertEqual(self.reason(), "keeper_not_managed")

    def test_a_live_photo_part_needs_both_members_committed(self):
        group, video_asset, video_digest = "live-pair", "video-asset", "b" * 40
        self.receipt(group=group)
        self.receipt(key="takeout-entry:2", group=group, asset=video_asset, digest=video_digest)
        self.assertHeldForTheZip(entry_reason=None)
        with db.session(self.engine, writing=True) as opened:
            opened.add(ManagedCompound(id=1, intent_id=1, compound_key=group, kind="live_photo", frozen_at=1.0, committed_at=3.0))
            opened.flush()
            opened.add_all([
                ManagedCompoundMember(compound_id=1, intent_id=1, resource_key="takeout-entry:1", role="live_still", source_sha1=DIGEST, expected_bytes=2),
                ManagedCompoundMember(compound_id=1, intent_id=1, resource_key="takeout-entry:2", role="live_video", source_sha1=video_digest, expected_bytes=2),
            ])
        self.assertIsNone(self.reason())
        self.assertEqual(self.release().unfinished, frozenset())
        self.update(ManagedImportReceipt, state="metadata_verified", committed_at=None)
        self.assertHeldForTheZip(entry_reason=None)

    def test_a_pending_review_is_kept_by_its_hold_so_the_zip_may_go_and_it_is_not_itself_a_release_candidate(self):
        self.review()
        found = self.release()
        self.assertEqual((found.unfinished, found.needs), (frozenset(), frozenset()))
        self.assertEqual(self.reason(unit=ReviewItem), "import_not_finished")

    def test_a_pending_review_whose_hold_is_gone_or_for_other_bytes_still_keeps_the_zip(self):
        self.review()
        self.update(ReviewItem, hold_path=None)
        self.assertEqual(self.reason(), "keeper_not_managed")
        self.update(ReviewItem, hold_path="review-path-canary", hold_sha1="b" * 40)
        self.assertEqual(self.reason(), "keeper_not_managed")

    def test_a_pending_review_in_a_ledger_that_does_not_name_its_hold_keeps_the_zip(self):
        self.review()
        self.update(TakeoutEntry, sha1="c" * 40)
        self.assertEqual(self.reason(), "keeper_not_managed")

    def test_an_undone_review_keeps_the_zip(self):
        self.review(status="undone")
        self.assertEqual(self.reason(), "keeper_not_managed")

    def test_a_resolved_review_hold_goes_as_soon_as_it_is_resolved(self):
        self.review(status="kept_both")
        self.receipt(key="review:1")
        self.update(ReviewItem, resolved_at=NOW - 1.0)
        self.assertIsNone(self.reason(unit=ReviewItem))
        self.update(ReviewItem, resolved_at=None)
        self.assertEqual(self.reason(unit=ReviewItem), "import_not_finished")

    def test_a_kept_review_hold_requires_its_committed_receipt(self):
        self.review(status="kept_both")
        self.assertEqual(self.reason(unit=ReviewItem), "receipt_not_committed")
        self.receipt(key="review:1")
        self.assertIsNone(self.reason(unit=ReviewItem))
        self.assertIsNone(self.reason())

    def test_a_resolved_review_for_the_other_copy_needs_the_keeper(self):
        self.keeper()
        self.review(status="skipped")
        self.assertIsNone(self.reason(unit=ReviewItem))
        self.update(DedupeDecision, reversed_at=1.0)
        self.assertEqual(self.reason(unit=ReviewItem), "keeper_not_managed")

    def test_a_recorded_owner_skip_needs_no_asset(self):
        self.update(TakeoutEntry, outcome="skipped")
        self.update(DedupeDecision, decided_by="owner")
        self.assertIsNone(self.reason())


class StatusTests(ProofWorld):
    def test_status_and_cleanup_use_the_current_refusal_and_only_safe_counts(self):
        photos = Photos(Path(self.environment["DARKROOM_PHOTOS_ROOT"]))
        with db.session(self.engine, writing=True) as opened:
            self.assertEqual(retention_gate.export_refusals(opened, 1), Counter({"release_pending": 1, "held_copy_needed": 1, "receipt_not_committed": 1}))
            report = cleanup.CleanupReport()
            cleanup.clean_export(opened, photos, opened.get_one(Export, 1), NOW, report)
            cleanup.clean_export(opened, photos, opened.get_one(Export, 1), NOW, report)
            self.assertEqual((report.kept, report.parts, report.holds), (2, 0, 0))
            statuses = [event.detail for event in opened.execute(select(Event).where(Event.type == "cleanup_kept")).scalars()]
            self.assertEqual(statuses, ["receipt_not_committed"])
        self.receipt()
        with db.session(self.engine, writing=True) as opened:
            cleanup.clean_export(opened, photos, opened.get_one(Export, 1), NOW, cleanup.CleanupReport())
            statuses = [event.detail for event in opened.execute(select(Event).where(Event.type == "cleanup_kept").order_by(Event.id)).scalars()]
            self.assertEqual(statuses, ["receipt_not_committed"])
            self.assertEqual(retention_gate.release_status(opened), ["Managed files waiting:", "  release_pending: 2"])
        with no_leaks(self, OWNER, ASSET, DIGEST, "held-path-canary", "generated-canary.jpg"):
            code, out, err = self.retention("status")
            self.assertEqual((code, err), (0, ""))
            self.assertIn("  release_pending: 2", out)
            self.assertIn(run.RETENTION_RULE, out)

    def test_status_says_what_the_rule_is_and_counts_the_files_that_can_go_and_the_photos_to_copy(self):
        with db.session(self.engine) as opened:
            self.assertEqual(retention_gate.release_status(opened), ["Managed files waiting:", "  receipt_not_committed: 1", "  release_pending: 1", "  held_copy_needed: 1"])
        code, out, err = self.retention("status")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("  held_copy_needed: 1", out)
        self.assertIn(run.RETENTION_RULE, out)
        self.receipt()
        code, out, err = self.retention("status")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("  release_pending: 2", out)
        self.assertNotIn("held_copy_needed", out)

    def test_an_unmigrated_database_is_refused_cleanly_without_creating_anything(self):
        blank = Path(self.environment["DARKROOM_DATA_DIR"]) / "blank.db"
        with mock.patch.dict(os.environ, self.environment | {"DATABASE_URL": f"sqlite:///{blank}"}, clear=True), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = run.main(["retention", "status"])
        self.assertEqual((code, out.getvalue()), (1, ""))
        self.assertEqual(err.getvalue().strip(), run.RETENTION_NOT_MIGRATED)
        self.assertNotIn("Traceback", err.getvalue())

    def test_status_says_when_the_old_switch_is_still_set_and_does_not_count_it(self):
        with mock.patch.dict(os.environ, self.environment | {"DARKROOM_MANAGED_RELEASE": "1"}, clear=True), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            code = run.main(["retention", "status"])
        self.assertEqual(code, 0)
        self.assertIn(run.RETENTION_OLD_SWITCH, out.getvalue())
        self.assertIn(run.RETENTION_RULE, out.getvalue())

    def test_the_old_retention_commands_are_gone(self):
        for argv in (("record-rehearsal",), ("accept-boundary",), ("withdraw", "rehearsal")):
            with self.subTest(argv=argv), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.retention(*argv)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()), mock.patch.dict(os.environ, self.environment, clear=True):
            run.main(["recovery-point", "begin"])

    def test_a_covered_resolved_hold_counts_as_release_pending(self):
        self.review(status="kept_both")
        self.receipt(key="review:1")
        photos = Photos(Path(self.environment["DARKROOM_PHOTOS_ROOT"]))
        with db.session(self.engine, writing=True) as opened:
            self.assertEqual(retention_gate.export_refusals(opened, 1), Counter({"release_pending": 3}))
            self.assertIsNone(retention_gate.cleanup_detail(opened, 1))
            self.assertEqual(retention_gate.release_status(opened), ["Managed files waiting:", "  release_pending: 3"])
            report = cleanup.CleanupReport()
            cleanup.clean_export(opened, photos, opened.get_one(Export, 1), NOW, report)
            self.assertEqual((report.kept, report.holds, report.parts), (1, 0, 0))
            self.assertEqual(opened.execute(select(Event.detail).where(Event.type == "cleanup_kept")).all(), [])

    def test_a_hold_is_counted_by_its_own_refusal_and_its_zip_is_kept_by_the_hold(self):
        self.review(status="kept_both")
        with db.session(self.engine, writing=True) as opened:
            self.assertEqual(retention_gate.export_refusals(opened, 1), Counter({"release_pending": 1, "receipt_not_committed": 2}))
        self.receipt(key="review:1")
        self.update(ReviewItem, resolved_at=None)
        with db.session(self.engine, writing=True) as opened:
            self.assertEqual(retention_gate.export_refusals(opened, 1), Counter({"release_pending": 2, "import_not_finished": 1}))

    def test_a_skipped_review_with_a_keeper_missing_googles_place_is_pending_because_immich_is_read_live(self):
        self.keeper(snapshot="{}")
        self.review(status="skipped")
        self.update(ReviewItem, sidecar_json=json.dumps(SIDECAR))
        with db.session(self.engine, writing=True) as opened:
            found = retention_gate.export_refusals(opened, 1)
        self.assertEqual(found, Counter({"release_pending": 3}))
        self.assertEqual(self.reason(unit=ReviewItem), "metadata_not_in_immich")


if __name__ == "__main__":
    unittest.main()
