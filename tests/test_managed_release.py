import base64
import json
from dataclasses import asdict, replace
from pathlib import Path
import unittest
from unittest import mock

from sqlalchemy import select

from darkroom.domain import alerts, retention_gate
from darkroom.domain.ingest import part_free, part_reader, unpack
from darkroom.providers import immich
from darkroom.storage import db, paths
from darkroom.storage.models import Alert, DedupeDecision, Event, Export, ImportRun, ManagedAssetVersion, ManagedBackfillItem, ManagedImportReceipt, MediaItem
from tests.import_world import DAY, NOW, built
from tests.privacy import no_leaks
from tests.test_managed_ingest import GRANTS, KEY, ManagedWorld, single
from tests.test_managed_live_photo import live
from tests.test_part_free import swap
from tests.test_part_ingest import Crash

PHOTO = "IMG_9137.JPG"
RELEASE_AT = NOW + 600.0


class ReleaseFixture(unittest.TestCase):
    def imported(self, key, make_build):
        def run(world):
            export = world.create(make_build(world), parts=1, google_id="export-1")
            world.ingest_all(export, (1,))
            world.finish(export)
            return export.id

        self.world, export_id = built(self, ("release", key), ManagedWorld, run)
        self.export = self.world.opened.get(Export, export_id)
        self.world.opened.expire_all()
        self.part = self.world.part(self.export, 1)
        self.zip = Path(self.export.inbox_dir) / self.part.filename

    def tick(self, *, enabled=True, at=RELEASE_AT):
        self.world.opened.expire_all()
        return part_free.free_ready(self.world.opened, replace(self.world.settings, managed_release=enabled), at)

    def reasons(self):
        return list(self.world.opened.scalars(select(Event.detail).where(Event.type.in_((part_free.KEPT, part_free.HELD_KEPT))).order_by(Event.id)))


class ReleaseTests(ReleaseFixture):
    def setUp(self):
        self.imported("single", lambda world: single(PHOTO))
        self.entry = self.world.entry(f"Photos from 2019/{PHOTO}")
        self.asset = self.world.fake.state.assets[0]
        self.assertEqual(self.world.receipts()[PHOTO][0], "committed")

    def hold(self):
        path = paths.write_held(self.world.photos, "jo", unpack.staging_name(self.export), part_reader.scratch_name(self.entry),
                                [self.asset.data], self.entry.sha1)
        self.entry.held_path = path.relative_to(self.world.root).as_posix()
        self.world.opened.commit()
        return path

    def journal(self):
        self.world.opened.expire_all()
        return (self.part.free_state, self.entry.held_state)

    def kept_untouched(self, held):
        self.assertEqual(self.journal(), (None, None))
        self.assertTrue(self.zip.is_file() and held.is_file())

    def test_a_finished_import_confirmed_in_immich_releases_each_file_with_no_other_condition(self):
        held = self.hold()
        start = len(self.world.fake.requests())
        confirm = retention_gate.confirm_release

        def custody_under_the_write_lock(*args):
            connection = self.world.opened.connection()
            if connection.dialect.name == "sqlite":
                self.assertTrue(connection.connection.driver_connection.in_transaction)
            else:
                self.assertTrue(connection.exec_driver_sql(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND granted AND pid = pg_backend_pid())").scalar_one())
            return confirm(*args)

        with no_leaks(self, PHOTO, self.asset.id, KEY), mock.patch.object(retention_gate, "confirm_release", side_effect=custody_under_the_write_lock):
            freed = self.tick()
        self.assertEqual((freed.parts, freed.held, freed.failed), (1, 1, 0), self.reasons())
        self.assertEqual(self.journal(), ("freed", "freed"))
        self.assertFalse(self.zip.exists())
        self.assertFalse(held.exists())
        self.assertEqual(self.world.fake.state.assets, [self.asset])
        requests = self.world.fake.requests()[start:]
        self.assertEqual(requests.count(("GET", "/api/users/me")), 2)
        self.assertEqual(requests.count(("GET", f"/api/assets/{self.asset.id}")), 2)
        self.assertEqual({method for method, _ in requests}, {"GET"})

    def test_the_files_go_on_the_first_tick_after_the_import_with_no_age_and_a_second_tick_does_nothing(self):
        held = self.hold()
        freed = self.tick(at=NOW + 61.0)
        self.assertEqual((freed.parts, freed.held, freed.failed), (1, 1, 0), self.reasons())
        self.assertFalse(self.zip.exists() or held.exists())
        start = len(self.world.fake.requests())
        again = self.tick(at=NOW + 120.0)
        self.assertEqual((again.parts, again.held, again.kept, again.failed), (0, 0, 0, 0))
        self.assertEqual(self.journal(), ("freed", "freed"))
        self.assertEqual(self.world.fake.requests()[start:], [])

    def test_the_setting_off_keeps_both_files_and_makes_no_immich_requests(self):
        held = self.hold()
        start = len(self.world.fake.requests())
        kept = self.tick(enabled=False)
        self.assertEqual((kept.parts, kept.held, kept.kept), (0, 0, 2))
        self.assertEqual(self.journal(), (None, None))
        self.assertTrue(self.zip.is_file() and held.is_file())
        self.assertEqual(self.world.fake.requests()[start:], [])
        self.assertEqual(self.reasons(), ["part 1: release_off", "held copy: release_off"])

    def test_an_import_that_is_not_finished_keeps_both_files(self):
        held = self.hold()
        self.world.opened.add(ImportRun(export_id=self.export.id, started=NOW + 1.0, status="running"))
        self.world.opened.commit()
        start = len(self.world.fake.requests())
        kept = self.tick()
        self.assertEqual((kept.parts, kept.held), (0, 0))
        self.kept_untouched(held)
        self.assertEqual(self.world.fake.requests()[start:], [])

    def test_the_old_backup_alerts_are_closed_and_no_new_one_opens(self):
        with db.session(self.world.engine, writing=True) as opened:
            for key in retention_gate.LEGACY_ALERT_KEYS:
                alerts.open_alert(opened, self.world.settings, key, key.split(":")[1], "recovery points", alerts.Wording("legacy", "legacy"), None, NOW,
                                  notifier=lambda *_: alerts.SENT, about=alerts.NOBODY, keep_open=True)
        with db.session(self.world.engine, writing=True) as opened:
            self.assertEqual(retention_gate.close_legacy_alerts(opened, RELEASE_AT), 2)
        with db.session(self.world.engine, writing=True) as opened:
            self.assertEqual(retention_gate.close_legacy_alerts(opened, RELEASE_AT + 1), 0)
        self.assertEqual(self.world.opened.scalars(select(Alert.closed).where(Alert.key.in_(retention_gate.LEGACY_ALERT_KEYS))).all(), [RELEASE_AT, RELEASE_AT])
        self.hold()
        self.assertEqual(self.tick().parts, 1)
        self.assertEqual(len(self.world.opened.scalars(select(Alert.id).where(Alert.key.in_(retention_gate.LEGACY_ALERT_KEYS))).all()), 2)

    def test_a_photo_missing_from_immich_keeps_both_files(self):
        held = self.hold()
        with mock.patch.object(self.world.fake.state, "assets", []):
            kept = self.tick()
        self.assertEqual((kept.parts, kept.held, kept.kept), (0, 0, 2))
        self.kept_untouched(held)
        self.assertEqual(self.reasons(), ["part 1: immich_unconfirmed", "held copy: immich_unconfirmed"])

    def test_a_fresh_refusal_of_trashed_offline_external_unowned_or_changed_bytes_clears_the_journal(self):
        held = self.hold()
        other_bytes = base64.b64encode(b"x" * 20).decode()
        for field, wrong in (("trashed", True), ("offline", True), ("library_id", "external"), ("owner_id", "elsewhere"), ("checksum", other_bytes)):
            with self.subTest(field=field), mock.patch.object(self.asset, field, wrong):
                kept = self.tick()
                self.assertEqual((kept.parts, kept.held, kept.kept), (0, 0, 2))
                self.kept_untouched(held)
        self.assertEqual(self.reasons(), ["part 1: immich_unconfirmed", "held copy: immich_unconfirmed"])

    def test_a_receipt_held_for_metadata_keeps_both_files(self):
        held = self.hold()
        receipt = self.world.opened.scalars(select(ManagedImportReceipt)).one()
        receipt.metadata_hold = "not_enriched"
        self.world.opened.commit()
        kept = self.tick()
        self.assertEqual((kept.parts, kept.held, kept.kept), (0, 0, 2))
        self.kept_untouched(held)
        self.assertEqual(self.reasons(), ["part 1: receipt_not_committed", "held copy: receipt_not_committed"])

    def test_a_failed_or_unaccounted_photo_in_the_zip_keeps_it(self):
        for outcome in ("failed", "listed"):
            with self.subTest(outcome=outcome):
                self.entry.outcome = outcome
                self.world.opened.commit()
                kept = self.tick()
                self.assertEqual((kept.parts, kept.kept), (0, 1))
                self.assertTrue(self.zip.is_file())
                self.assertEqual(self.journal()[0], None)
        self.entry.outcome = "placed"
        self.world.opened.commit()
        self.assertEqual(self.tick().parts, 1)

    def test_a_zip_whose_bytes_changed_before_the_tick_keeps_the_zip_and_asks_immich_nothing_more(self):
        swap(self.zip, b"unrelated generated file")
        kept = self.tick()
        self.assertEqual((kept.parts, kept.kept), (0, 1))
        self.assertEqual(self.zip.read_bytes(), b"unrelated generated file")
        self.assertEqual(self.journal()[0], None)

    def admin(self, permissions=("all",)):
        self.world.fake.state.admins = ("jo-managed",)
        self.world.fake.state.permissions = permissions

    def test_an_administrators_key_releases_only_what_the_custody_checks_prove(self):
        held = self.hold()
        self.admin()
        start = len(self.world.fake.requests())
        freed = self.tick()
        self.assertEqual((freed.parts, freed.held, freed.failed), (1, 1, 0), self.reasons())
        self.assertEqual(self.journal(), ("freed", "freed"))
        self.assertFalse(self.zip.exists() or held.exists())
        requests = self.world.fake.requests()[start:]
        self.assertNotIn(("GET", "/api/api-keys/me"), requests)
        self.assertEqual({method for method, _ in requests}, {"GET"})
        self.assertEqual(self.world.fake.state.assets, [self.asset])

    def test_an_administrators_key_keeps_both_files_when_the_reads_do_not_prove_custody(self):
        held = self.hold()
        self.admin()
        other_bytes = base64.b64encode(b"x" * 20).decode()
        for field, wrong in (("trashed", True), ("offline", True), ("library_id", "external"), ("owner_id", "elsewhere"), ("checksum", other_bytes)):
            with self.subTest(field=field), mock.patch.object(self.asset, field, wrong):
                kept = self.tick()
                self.assertEqual((kept.parts, kept.held, kept.kept), (0, 0, 2))
                self.kept_untouched(held)
        self.assertEqual(set(self.reasons()), {"part 1: immich_unconfirmed", "held copy: immich_unconfirmed"})

    def test_an_administrators_key_of_another_user_keeps_both_files(self):
        held = self.hold()
        self.admin()
        person = self.world.jo()
        person.immich_user_id = "33333333-3333-4333-8333-333333333333"
        self.world.opened.commit()
        kept = self.tick()
        self.assertEqual((kept.parts, kept.held), (0, 0))
        self.kept_untouched(held)

    def test_an_outage_or_a_key_refusal_stops_the_persons_releases_for_the_tick(self):
        held = self.hold()
        for refused in ((*GRANTS, "asset.update"), GRANTS):
            with self.subTest(grants=refused), mock.patch.object(self.world.fake.state, "permissions", refused):
                if refused == GRANTS:
                    self.world.fake.mode("500")
                kept = self.tick()
                self.assertEqual((kept.parts, kept.held, kept.kept), (0, 0, 1))
                self.kept_untouched(held)

    def test_an_unavailable_immich_alert_opens_after_a_day_and_closes_when_release_succeeds(self):
        self.world.fake.mode("500")
        self.assertEqual(self.tick().parts, 0)
        key = f"managed:release:{self.world.jo().id}"
        self.assertIsNone(self.world.alert(key))
        self.tick(at=RELEASE_AT + DAY + 1)
        self.tick(at=RELEASE_AT + DAY + 2)
        found = self.world.opened.scalars(select(Alert.closed).where(Alert.key == key)).all()
        self.assertEqual(found, [None])
        self.world.fake.mode("ok")
        resumed = RELEASE_AT + DAY + 3
        self.assertEqual(self.tick(at=resumed).parts, 1)
        self.assertAlmostEqual(self.world.alert(key).closed, resumed, delta=1.0)

    def test_a_deadline_keeps_the_files_and_never_performs_the_unlink(self):
        held = self.hold()
        with mock.patch.object(retention_gate, "READ_DEADLINE", 0):
            kept = self.tick()
        self.assertEqual((kept.parts, kept.held), (0, 0))
        self.kept_untouched(held)
        self.assertEqual(self.world.opened.scalars(select(Event.detail).where(Event.type == "managed_release_slow")).all(), ["0"])

    def test_a_receipt_that_stops_being_committed_after_the_first_proof_is_seen_under_the_lock_before_any_network_read(self):
        hashed = part_free.hash_first
        start = len(self.world.fake.requests())

        def uncommit(*args):
            hashed(*args)
            with db.session(self.world.engine, writing=True) as opened:
                opened.scalars(select(ManagedImportReceipt)).one().metadata_hold = "not_enriched"

        with mock.patch.object(part_free, "hash_first", side_effect=uncommit):
            kept = self.tick()
        self.assertEqual((kept.parts, kept.kept), (0, 1))
        self.assertTrue(self.zip.is_file())
        self.assertEqual(self.journal()[0], None)
        self.assertEqual(self.world.fake.requests()[start:], [])
        self.assertEqual(self.reasons(), ["part 1: receipt_not_committed"])

    def test_a_crash_before_unlink_requires_fresh_custody_when_retried(self):
        with mock.patch.object(paths, "remove_part_zip", side_effect=Crash), self.assertRaises(Crash):
            self.tick()
        self.world.opened.rollback()
        self.assertEqual(self.journal(), ("freeing", None))
        self.asset.trashed = True
        self.assertEqual(self.tick().parts, 0)
        self.assertEqual(self.journal(), (None, None))
        self.assertTrue(self.zip.is_file())

    def test_a_crash_after_unlink_is_recorded_freed_without_a_new_immich_read_when_the_file_is_absent(self):
        delete = paths.remove_part_zip

        def remove_then_crash(*args):
            delete(*args)
            raise Crash()

        with mock.patch.object(paths, "remove_part_zip", side_effect=remove_then_crash), self.assertRaises(Crash):
            self.tick()
        self.world.opened.rollback()
        self.assertEqual(self.journal(), ("freeing", None))
        self.assertFalse(self.zip.exists())
        start = len(self.world.fake.requests())
        self.assertEqual(self.tick(enabled=False).parts, 1)
        self.assertEqual(self.journal(), ("freed", None))
        self.assertEqual(self.world.fake.requests()[start:], [])

    def test_a_zip_swapped_after_immich_answers_survives_and_the_journal_is_cleared(self):
        read = retention_gate.confirm_release
        replacement = b"unrelated generated file"

        def read_then_swap(*args):
            found = read(*args)
            swap(self.zip, replacement)
            return found

        with mock.patch.object(retention_gate, "confirm_release", side_effect=read_then_swap):
            self.assertEqual(self.tick().parts, 0)
        self.assertEqual(self.zip.read_bytes(), replacement)
        self.assertEqual(self.journal(), (None, None))
        self.assertEqual(self.world.opened.scalars(select(ManagedImportReceipt.state)).all(), ["committed"])

    def test_stale_keeper_metadata_in_the_database_cannot_authorize_removal(self):
        opened = self.world.opened
        person = self.world.jo()
        claimed = MediaItem(person_id=person.id, path="jo/originals/immich/fixture.jpg", source="phone", sha1=self.entry.sha1,
                            bytes=self.entry.bytes, indexed_at=NOW)
        snapshot = immich.extracted_of(self.asset.exif)
        version = ManagedAssetVersion(person_id=person.id, owner_id=self.asset.owner_id, asset_id=self.asset.id, sha1=self.entry.sha1,
                                      bytes=self.entry.bytes, kind="IMAGE", state="bytes_verified", metadata_snapshot=json.dumps(asdict(snapshot)),
                                      seen_at=NOW, bytes_verified_at=NOW)
        opened.add_all([claimed, version])
        opened.flush()
        opened.add(ManagedBackfillItem(person_id=person.id, item_id=claimed.id, outcome="mapped", version_id=version.id, checked_at=NOW, since=NOW))
        decision = opened.get_one(DedupeDecision, self.entry.decision_id)
        decision.tier, decision.matched_item_id = 1, claimed.id
        self.entry.outcome = "skipped"
        opened.commit()
        with mock.patch.object(self.asset, "exif", self.asset.exif | {"description": "changed on the server"}):
            self.assertEqual(self.tick().parts, 0)
        self.assertTrue(self.zip.is_file())
        self.assertEqual(self.reasons(), ["part 1: metadata_not_in_immich"])
        version.metadata_snapshot = "{}"
        opened.commit()
        self.assertEqual(self.tick().parts, 1)
        self.assertEqual(self.journal(), ("freed", None))

    def test_held_copy_crash_after_unlink_recovers_only_after_confirming_absence(self):
        self.assertEqual(self.tick(enabled=False).parts, 0)
        held = self.hold()
        delete = paths.remove_held_copy

        def remove_then_crash(*args):
            delete(*args)
            raise Crash()

        with mock.patch.object(paths, "remove_held_copy", side_effect=remove_then_crash), self.assertRaises(Crash):
            self.tick()
        self.world.opened.rollback()
        self.assertEqual(self.journal(), ("freed", "freeing"))
        self.assertFalse(held.exists())
        self.assertEqual(self.tick(enabled=False).held, 1)
        self.assertEqual(self.journal(), ("freed", "freed"))


class LiveReleaseTests(ReleaseFixture):
    def test_a_live_photo_still_must_link_to_its_confirmed_video_at_release(self):
        self.imported("live", lambda world: live)
        still = next(asset for asset in self.world.fake.state.assets if asset.kind == "IMAGE")
        self.assertIsNotNone(still.live_video_id)
        with mock.patch.object(still, "live_video_id", None):
            self.assertEqual(self.tick().parts, 0)
        self.assertTrue(self.zip.is_file())
        self.assertEqual(self.reasons(), ["part 1: immich_unconfirmed"])
        self.assertEqual(self.tick().parts, 1)
        self.assertFalse(self.zip.exists())

    def test_a_live_photo_whose_video_is_trashed_keeps_the_zip(self):
        self.imported("live", lambda world: live)
        video = next(asset for asset in self.world.fake.state.assets if asset.kind == "VIDEO")
        with mock.patch.object(video, "trashed", True):
            self.assertEqual(self.tick().parts, 0)
        self.assertTrue(self.zip.is_file())
