import base64
import unittest
from unittest import mock

from sqlalchemy import select

from darkroom.domain import immich_catalogue, pixel_folder, pixels
from darkroom.domain import immich_reconcile as reconcile
from darkroom.providers import immich
from darkroom.server import jobs
from darkroom.storage.models import DuplicateRemoval, ImmichAsset, ManagedAssetOrigin, ManagedAssetVersion, ManagedPixelSource, MediaItem, Pixel, PixelPerson
from darkroom.storage.paths import Photos
from tests.fakes.immich import FakeAsset
from tests.import_world import NOW, tree
from tests.privacy import no_leaks
from tests.shared import every_pixel
from tests.test_immich_catalogue import OWNER, CatalogueCase
from tests.test_immich_reconcile import SECRET


class BacklogCase(CatalogueCase):
    def stored_before_managed_imports(self, *assets):
        self.set_state(None)
        self.run_it()
        self.set_state("on")
        rows = self.rows()
        return [self.world.opened.get(MediaItem, rows[asset.id].original_item_id) for asset in assets]

    def swept(self, at=NOW + 3600):
        logged = []
        with mock.patch.object(immich_catalogue.monitoring, "log", side_effect=lambda event, **fields: logged.append((event, fields))):
            report = self.run_it(at=at)
        lines = [fields for event, fields in logged if event == "pixel backlog swept"]
        self.assertEqual(len(lines), 1)
        return report, lines[0]

    def tend(self, at):
        photos = Photos(self.settings.photos_root)
        return pixel_folder.tend(self.world.opened, photos, pixel_folder.DEFAULT_CAP_BYTES, at, jobs.pixel_readers(self.settings), every_pixel(self.world.opened))


class SilentDropTests(BacklogCase):
    def test_a_photo_stored_before_managed_imports_is_proved_from_immich_and_queued_for_the_pixel(self):
        asset = self.asset()
        (item,) = self.stored_before_managed_imports(asset)
        self.assertEqual((self.copies(), self.versions()), ([], []))
        report, line = self.swept()
        (copy,) = self.copies()
        self.assertEqual((copy.item_id, copy.pixel_id, copy.state, copy.always_send, report.queued), (item.id, self.world.pixel, "queued", False, 1))
        (version,) = self.versions()
        self.assertEqual((version.asset_id, version.sha1, version.bytes, version.state, version.owner_id), (asset.id, item.sha1, item.bytes, "bytes_verified", OWNER))
        self.assertEqual(self.world.opened.execute(select(ManagedAssetOrigin.kind).where(ManagedAssetOrigin.version_id == version.id)).scalars().all(), ["phone"])
        source = self.world.opened.execute(select(ManagedPixelSource).where(ManagedPixelSource.copy_id == copy.id)).scalar_one()
        self.assertEqual((source.version_id, source.asset_id), (version.id, asset.id))
        self.assertEqual((line["queued"], line["held_back"], line["already"], line["waiting"], line["not_queueable"]), (1, 0, 0, 0, 0))
        self.assertEqual(self.rows()[asset.id].pixel_refusal, None)

    def test_a_photo_matched_to_an_original_outside_the_immich_folder_is_queued_and_one_google_already_has_is_held_back(self):
        confirmed = self.world.fake.add_asset(FakeAsset(id="aaaaaaaa-aaaa-4aaa-8aaa-000000000001", owner_id=OWNER,
                                                         data=(self.world.root / "jo/originals/IMG_1001.JPG").read_bytes(), name="IMG_1001.JPG"))
        (item,) = self.stored_before_managed_imports(confirmed)
        self.assertEqual(item.path, "jo/originals/IMG_1001.JPG")
        self.assertTrue(pixel_folder.confirmed_for(self.world.opened, self.world.account, item.id, item.person_id))
        report, line = self.swept()
        (copy,) = self.copies()
        self.assertEqual((copy.item_id, copy.state, copy.placed_at, copy.always_send, report.queued), (item.id, "pruned", None, False, 0))
        self.assertEqual((line["queued"], line["held_back"], line["already"], line["not_queueable"]), (0, 1, 0, 0))

    def test_a_photo_that_arrives_in_immich_already_in_originals_is_queued_like_any_arrival(self):
        asset = self.asset()
        target = self.world.root / "jo" / "originals" / "immich"
        target.mkdir(parents=True)
        (target / "earlier.jpg").write_bytes(asset.data)
        self.world.index_all()
        report = self.run_it()
        (copy,) = self.copies()
        self.assertEqual((report.stored, report.queued, copy.state, copy.always_send), (1, 1, "queued", True))

    def test_a_photo_catalogued_after_the_pixel_already_holds_a_copy_is_queued_too(self):
        self.asset()
        self.assertEqual(self.run_it().queued, 1)
        later = self.asset(updated_at=reconcile.stamp(NOW + 600))
        report = self.run_it(at=NOW + 3600)
        self.assertEqual((report.cataloged, report.queued), (1, 1))
        self.assertEqual(len(self.copies()), 2)
        self.assertIsNotNone(self.rows()[later.id].queued_at)

    def test_a_later_pixel_gets_a_proved_backlog_photo_the_same_way(self):
        asset = self.asset()
        self.stored_before_managed_imports(asset)
        self.swept()
        other = Pixel(name="Kitchen Pixel", google_account_id=self.world.account, created=2.0)
        self.world.opened.add(other)
        self.world.opened.flush()
        self.world.opened.add(PixelPerson(pixel_id=other.id, person_id=self.jo.id))
        self.world.opened.commit()
        self.swept(at=NOW + 7200)
        self.assertEqual(sorted((copy.pixel_id, copy.state, copy.always_send) for copy in self.copies()),
                         sorted([(self.world.pixel, "queued", False), (other.id, "queued", False)]))

    def test_a_proved_copy_is_placed_from_the_immich_original_and_verified(self):
        asset = self.asset()
        self.stored_before_managed_imports(asset)
        self.swept()
        self.assertEqual(self.tend(NOW + 3700).placed, 1)
        (copy,) = self.copies()
        placed = Photos(self.settings.photos_root).pixel_root(self.world.pixel) / "jo" / copy.name
        self.assertEqual(placed.read_bytes(), asset.data)


class UnprovableTests(BacklogCase):
    def refused(self, asset, reason, line):
        self.assertEqual((self.copies(), self.versions()), ([], []))
        self.assertEqual(self.rows()[asset.id].pixel_refusal, reason)
        self.assertEqual((line["queued"], line["not_queueable"], line[f"not_queueable_{reason}"]), (0, 1, 1))

    def test_an_asset_whose_immich_bytes_differ_from_the_original_is_not_queued(self):
        asset = self.asset()
        self.stored_before_managed_imports(asset)
        asset.data = asset.data + b"edited in immich"
        _, line = self.swept()
        self.refused(asset, "other_bytes", line)

    def test_an_asset_whose_download_does_not_match_its_checksum_is_not_queued(self):
        asset = self.asset()
        (item,) = self.stored_before_managed_imports(asset)
        asset.checksum = base64.b64encode(bytes.fromhex(item.sha1)).decode()
        asset.data = b"truncated"
        _, line = self.swept()
        self.refused(asset, "changed", line)

    def test_a_trashed_asset_is_not_queued(self):
        asset = self.asset()
        self.stored_before_managed_imports(asset)
        asset.trashed = True
        _, line = self.swept()
        self.refused(asset, "not_custody", line)

    def test_an_asset_now_owned_by_another_person_is_not_queued(self):
        asset = self.asset()
        self.stored_before_managed_imports(asset)
        asset.owner_id = "22222222-2222-4222-8222-222222222222"
        _, line = self.swept()
        self.refused(asset, "not_custody", line)

    def test_an_asset_with_an_id_immich_could_not_hand_out_is_not_queued(self):
        asset = self.photo(id="a-short-id")
        asset.owner_id = OWNER
        self.stored_before_managed_imports(asset)
        _, line = self.swept()
        self.refused(asset, "not_custody", line)

    def test_an_original_that_is_not_in_originals_is_not_proved(self):
        asset = self.asset()
        (item,) = self.stored_before_managed_imports(asset)
        item.path = "jo/google-only/elsewhere.jpg"
        self.world.opened.commit()
        _, line = self.swept()
        self.refused(asset, "not_an_original", line)

    def test_an_unreachable_immich_stops_the_sweep_and_the_rest_wait(self):
        first, second = self.asset(), self.asset()
        self.stored_before_managed_imports(first, second)
        with mock.patch.object(immich.ManagedReader, "verify_original", side_effect=immich.ImmichFailed("Immich answered 502", 502)):
            _, line = self.swept()
        self.assertEqual((self.copies(), self.versions()), ([], []))
        self.assertEqual((line["not_queueable_immich_unavailable"], line["waiting"]), (1, 1))
        self.assertEqual(self.swept(at=NOW + 7200)[1]["queued"], 2)

    def test_an_asset_immich_no_longer_has_is_not_queued_and_the_sweep_goes_on(self):
        first, second = self.asset(), self.asset()
        self.stored_before_managed_imports(first, second)
        with mock.patch.object(immich.ManagedReader, "verify_original", side_effect=immich.ImmichFailed("Immich answered 404", 404)):
            _, line = self.swept()
        self.assertEqual((self.copies(), line["not_queueable_not_custody"], line["waiting"]), ([], 2, 0))

    def test_a_refused_key_stops_the_sweep_without_failing_the_reconcile(self):
        asset = self.asset()
        self.stored_before_managed_imports(asset)
        with mock.patch.object(immich.ManagedReader, "verify_original", side_effect=immich.ImmichFailed("Immich answered 401", 401)):
            report, line = self.swept()
        self.assertEqual((report.failed, self.copies(), line["not_queueable_immich_unavailable"]), (0, [], 1))

    def test_a_photo_whose_duplicate_removal_is_pending_is_counted_and_not_queued(self):
        asset = self.asset()
        (item,) = self.stored_before_managed_imports(asset)
        self.world.opened.add(DuplicateRemoval(person_id=self.jo.id, kept_item_id=item.id, removed_item_id=item.id, kept_path=item.path, kept_sha1=item.sha1,
                                               removed_path=item.path, removed_sha1=item.sha1, removed_source="phone", rule="phone_better", tier=1,
                                               state="pending", created_at=NOW))
        self.world.opened.commit()
        _, line = self.swept()
        self.assertEqual((self.copies(), self.rows()[asset.id].pixel_refusal, line["not_queueable_removal_pending"]), ([], "removal_pending", 1))

    def test_a_photo_moved_to_another_person_is_counted_and_not_queued(self):
        asset = self.asset()
        self.stored_before_managed_imports(asset)
        with mock.patch.object(immich_catalogue.transfer_ledger, "transferred", return_value=True):
            _, line = self.swept()
        self.refused(asset, "transferred", line)

    def test_a_recorded_version_that_is_no_longer_usable_is_not_proved_again_or_queued(self):
        asset = self.asset()
        (item,) = self.stored_before_managed_imports(asset)
        self.world.opened.add(ManagedAssetVersion(person_id=self.jo.id, owner_id=OWNER, asset_id=asset.id, sha1=item.sha1, bytes=item.bytes, kind="IMAGE",
                                                  state="trashed", metadata_snapshot="{}", seen_at=NOW))
        self.world.opened.commit()
        with mock.patch.object(immich.ManagedReader, "verify_original", side_effect=AssertionError("proved again")):
            _, line = self.swept()
        self.assertEqual((self.copies(), self.rows()[asset.id].pixel_refusal, line["not_queueable_version_unusable"]), ([], "version_unusable", 1))
        self.assertEqual([version.state for version in self.versions()], ["trashed"])

    def test_a_photo_a_pixel_still_lacks_after_queueing_is_counted(self):
        asset = self.asset()
        self.stored_before_managed_imports(asset)
        with mock.patch.object(pixel_folder, "queue_managed", return_value=0):
            _, line = self.swept()
        self.assertEqual((self.copies(), self.rows()[asset.id].pixel_refusal, line["not_queueable_pixel_skipped"]), ([], "pixel_skipped", 1))

    def test_a_refusal_that_needs_another_immich_read_waits_a_day(self):
        asset = self.asset()
        self.stored_before_managed_imports(asset)
        asset.trashed = True
        self.swept()
        asset.trashed = False
        with mock.patch.object(immich.ManagedReader, "verify_original", side_effect=AssertionError("read again within the day")):
            self.assertEqual(self.swept(at=NOW + 7200)[1]["not_queueable_not_custody"], 1)
        self.assertEqual(self.swept(at=NOW + 3600 + immich_catalogue.RECHECK_SECONDS)[1]["queued"], 1)

    def test_nothing_is_deleted_or_written_under_originals_and_nothing_private_is_logged(self):
        asset = self.asset(name="CANARY_BACKLOG_NAME.JPG")
        other = self.asset(name="CANARY_BACKLOG_OTHER.JPG")
        self.stored_before_managed_imports(asset, other)
        other.trashed = True
        before = tree(self.world.root)
        with no_leaks(self, "CANARY_BACKLOG", SECRET, self.world.fake.url):
            self.run_it(at=NOW + 3600)
        self.assertEqual(tree(self.world.root), before)


class BoundTests(BacklogCase):
    def test_the_sweep_stops_at_its_cap_and_resumes_on_the_next_tick(self):
        assets = [self.asset() for _ in range(3)]
        self.stored_before_managed_imports(*assets)
        with mock.patch.object(immich_catalogue, "SWEEP_CAP", 2):
            first, line = self.swept()
            self.assertEqual((first.queued, line["waiting"], len(self.copies())), (2, 1, 2))
            second, line = self.swept(at=NOW + 7200)
        self.assertEqual((second.queued, line["waiting"], line["already"], len(self.copies())), (1, 0, 2, 3))
        self.assertEqual((first.sweep_unfinished, second.sweep_unfinished), (True, False))

    def test_a_sweep_stopped_at_its_cap_without_queueing_anything_does_not_ask_to_run_again(self):
        assets = [self.asset() for _ in range(3)]
        self.stored_before_managed_imports(*assets)
        for asset in assets:
            asset.trashed = True
        with mock.patch.object(immich_catalogue, "SWEEP_CAP", 2):
            report, line = self.swept()
        self.assertEqual((report.queued, line["waiting"], report.sweep_unfinished), (0, 1, False))

    def test_the_sweep_stops_when_its_time_is_spent_and_resumes_on_the_next_tick(self):
        assets = [self.asset() for _ in range(3)]
        self.stored_before_managed_imports(*assets)
        ticks = iter([0.0, 0.0, immich_catalogue.SWEEP_SECONDS + 1])
        with mock.patch.object(immich_catalogue, "clock", side_effect=lambda: next(ticks, immich_catalogue.SWEEP_SECONDS + 1)):
            first, line = self.swept()
        self.assertEqual((first.queued, line["waiting"], first.sweep_unfinished), (1, 2, True))
        self.assertEqual(self.swept(at=NOW + 7200)[0].queued, 2)

    def test_a_woken_reconcile_queues_rows_never_tried_and_leaves_refused_rows_to_the_scheduled_run(self):
        refused, fresh = self.asset(), self.asset()
        self.stored_before_managed_imports(refused, fresh)
        self.world.opened.execute(ImmichAsset.__table__.update().where(ImmichAsset.asset_id == refused.id).values(pixel_refusal="not_managed", pixel_checked_at=NOW))
        self.world.opened.commit()
        report = reconcile.reconcile_person(self.world.opened, self.settings, self.jo, NOW + 3600, fresh_only=True)
        (copy,) = self.copies()
        self.assertEqual((copy.item_id, report.queued), (self.rows()[fresh.id].original_item_id, 1))
        self.assertEqual(self.rows()[refused.id].pixel_refusal, "not_managed")
        self.swept(at=NOW + 7200)
        self.assertEqual(len(self.copies()), 2)

    def test_a_row_refused_earlier_goes_behind_rows_never_tried(self):
        first, second = self.asset(), self.asset()
        self.stored_before_managed_imports(first, second)
        self.world.opened.execute(ImmichAsset.__table__.update().where(ImmichAsset.asset_id == first.id).values(pixel_refusal="not_managed", pixel_checked_at=NOW))
        self.world.opened.commit()
        with mock.patch.object(immich_catalogue, "SWEEP_CAP", 1):
            self.swept()
        (copy,) = self.copies()
        self.assertEqual(copy.item_id, self.rows()[second.id].original_item_id)


class PixelCountsTests(BacklogCase):
    def test_a_pixel_lists_its_queued_placed_held_and_not_queueable_photos(self):
        queued, trashed, placed = self.asset(), self.asset(), self.asset()
        self.stored_before_managed_imports(queued, trashed, placed)
        trashed.trashed = True
        self.swept()
        pixel = self.world.opened.get(Pixel, self.world.pixel)
        self.assertEqual(pixels.as_dict(self.world.opened, pixel)["queue"], {"queued": 2, "placed": 0, "held": 0, "not_queueable": {"not_custody": 1}})
        queued.trashed = True
        self.tend(NOW + 3700)
        self.assertEqual(pixels.as_dict(self.world.opened, pixel)["queue"], {"queued": 1, "placed": 1, "held": 1, "not_queueable": {"not_custody": 1}})

    def test_a_photo_held_before_its_first_placement_is_not_counted_as_held_once_placed(self):
        asset = self.asset()
        self.stored_before_managed_imports(asset)
        self.swept()
        (copy,) = self.copies()
        pixel = self.world.opened.get(Pixel, self.world.pixel)
        pixel_folder.held(self.world.opened, copy, NOW + 3650, "source_unavailable")
        self.assertEqual(pixels.as_dict(self.world.opened, pixel)["queue"]["held"], 1)
        copy.state, copy.placed_at = "placed", NOW + 3700
        self.world.opened.flush()
        self.assertEqual(pixels.as_dict(self.world.opened, pixel)["queue"], {"queued": 0, "placed": 1, "held": 0, "not_queueable": {}})
        pixel_folder.held(self.world.opened, copy, NOW + 3800, "source_unavailable")
        self.assertEqual(pixels.as_dict(self.world.opened, pixel)["queue"]["held"], 1)

    def test_a_pixel_with_nothing_lists_zero_counts(self):
        pixel = self.world.opened.get(Pixel, self.world.pixel)
        self.assertEqual(pixels.as_dict(self.world.opened, pixel)["queue"], {"queued": 0, "placed": 0, "held": 0, "not_queueable": {}})


if __name__ == "__main__":
    unittest.main()
