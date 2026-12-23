import hashlib
import inspect
import io
import json
import unittest
import uuid
from datetime import UTC, datetime
from pathlib import PurePosixPath
from unittest import mock

from sqlalchemy import delete, func, select, update

from darkroom.domain import backfill, dedupe, hold_automatic, holds, managed_backfill_command, managed_metadata, managed_upload, pixel_folder, review, same_shot, trashed_pairs, xmp
from darkroom.domain.ingest import finish_export, hold_apply, hold_readback, offset_release, place
from darkroom.providers import exiftool, immich
from darkroom.server import jobs
from darkroom.storage.models import (Alert, DedupeDecision, DuplicateRemoval, Event, Export, ImmichAsset, ManagedAssetOrigin, ManagedAssetVersion, ManagedBackfillDecision,
                                     ManagedBackfillItem,
                                     ManagedEnrichmentGap, ManagedHoldResolution,
                                     ManagedCompound, ManagedCompoundMember, ManagedImportIntent, ManagedImportReceipt, ManagedPixelSource, MediaItem,
                                     ManagedSameShotHold, Person, PixelCopy, TakeoutEntry)
from tests.fakes.immich import FakeAsset, extract
from tests.fixtures import media as fixtures
from tests.fixtures.media import TINY_VIDEO
from tests.import_world import NOW, tree
from tests.privacy import no_leaks
from tests.shared import every_pixel
from tests.test_managed_ingest import KEY, OWNER, SECRET, ManagedWorld
from tests.test_part_ingest import Crash

PHONE = "immich/2024/IMG_7001.JPG"
MOMENT = {"taken": "2019:09:04 08:30:15", "offset": "+02:00", "make": "Apple", "model": "iPhone 11"}
NO_PAUSE = backfill.Tools(pause=lambda seconds: None)


def sha1(data):
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


class BackfillWorld(ManagedWorld):
    carried = ("phone_data",)

    def __init__(self, test, state=None, **kept):
        super().__init__(test, state=None, **kept)
        self.phone_data = b""

    @classmethod
    def seeded_world(cls, test):
        return cls.prepared(test, "seeded")[0]

    def earlier_imports(self, builder):
        self.phone_data = self.scratch_jpeg("phone.jpg", colour=(30, 60, 90), **MOMENT | {"taken": "2024:05:01 09:00:00"})
        self.original("jo", PHONE, self.phone_data)
        builder.photo("IMG_5001.JPG", gps=(45.4, 12.3), description="A made-up quay", part=0)
        builder.photo("IMG_5002.JPG", gps=(46.1, 11.2), part=0)
        builder.photo("IMG_5003.JPG", gps=(44.2, 10.1), part=0)
        builder.photo("IMG_5004.JPG", gps=(43.3, 11.9), part=0)
        builder.photo("IMG_5005.JPG", form=None, part=0)
        builder.photo("IMG_6001.JPG", data=self.scratch_jpeg("shot-takeout.jpg", colour=(50, 60, 70), **MOMENT), gps=None, taken=1567578615, part=0)
        builder.live_photo("IMG_3001", part=0)

    def seeded(self):
        export = self.run_managed(self.earlier_imports, parts=1)
        self.original("jo", "IMG_6001.JPG", self.scratch_jpeg("shot-phone.jpg", colour=(52, 58, 73), **MOMENT))
        self.index_all()
        phone = self.item(f"jo/originals/{PHONE}")
        asset_id = str(uuid.uuid4())
        self.fake.add_asset(FakeAsset(asset_id, OWNER, self.phone_data, name="IMG_7001.JPG"))
        self.opened.add(ImmichAsset(person_id=self.ids["jo"], asset_id=asset_id, kind="photo", status="stored", sha1=phone.sha1, original_item_id=phone.id, seen_at=NOW))
        self.opened.add(PixelCopy(pixel_id=self.pixel, item_id=phone.id, person_id=self.ids["jo"], state="queued", sha1=phone.sha1, bytes=phone.bytes,
                                  queued_at=NOW, always_send=True))
        self.opened.commit()
        held = self.google_only_item("IMG_5002.JPG")
        self.fake.add_asset(FakeAsset(str(uuid.uuid4()), OWNER, self.data(held), name="IMG_9002.JPG", exif=self.extracted(held)))
        self.same_instant(self.google_only_item("IMG_6001.JPG"), name="IMG_6001.JPG", seconds=0.3)
        external = self.google_only_item("IMG_5004.JPG")
        self.fake.add_asset(FakeAsset(str(uuid.uuid4()), OWNER, self.data(external), name="IMG_5004.JPG", library_id=str(uuid.uuid4())))
        self.opened.execute(update(MediaItem).where(MediaItem.id == self.google_only_item("IMG_5003.JPG").id).values(export_id=None))
        self.opened.commit()
        return export

    def same_instant(self, item, seconds=0.0, **changes):
        taken = datetime.fromtimestamp(item.captured_utc + seconds, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        fields = {"name": "IMG_0001.JPG", "file_created_at": taken} | changes
        owner = fields.pop("owner_id", OWNER)
        return self.fake.add_asset(FakeAsset(str(uuid.uuid4()), owner, b"neighbour bytes " + uuid.uuid4().bytes, **fields))

    def item(self, path):
        self.opened.expire_all()
        return self.opened.execute(select(MediaItem).where(MediaItem.path == path)).scalar_one()

    def google_only_item(self, name):
        self.opened.expire_all()
        rows = self.opened.execute(select(MediaItem).where(MediaItem.path.startswith("jo/google-only/"), MediaItem.source == "takeout")).scalars()
        return next(row for row in rows if PurePosixPath(row.path).name == name)

    def data(self, item):
        return (self.root / item.path).read_bytes()

    def extracted(self, item, still=None):
        path = self.root / item.path
        kind = "VIDEO" if path.suffix.lower() == ".mov" else "IMAGE"
        google = xmp.GoogleMetadata.of(item.sidecar_json if still is None else still.sidecar_json)
        intended = managed_metadata.intend(exiftool.read([path])[path], google, kind, corrects=still is None and not item.sidecar_from_still)
        packet = managed_metadata.sidecar_source(intended)
        return extract(self.data(item), None if packet is None else packet.reader.read())

    def backfill(self, opt_in=backfill.ON, at=NOW + 100, tools=NO_PAUSE):
        jo = self.jo()
        jo.managed_backfill = opt_in
        self.opened.commit()
        return backfill.run_all(self.opened, self.settings, self.photos, at, tools=tools)

    def library(self):
        return tree(self.root / "jo") | {f"sam/{key}": value for key, value in tree(self.root / "sam").items()}

    def names(self, ids):
        self.opened.expire_all()
        return sorted(PurePosixPath(self.opened.get(MediaItem, item_id).path).name for item_id in ids)

    def report(self):
        return {reason: self.names(ids) for reason, ids in backfill.exceptions(self.opened, self.ids["jo"]).items()}

    def uploads(self):
        return [request for request in self.fake.requests() if request == ("POST", "/api/assets")]

    def by_id(self, asset_id):
        return next(asset for asset in self.fake.state.assets if asset.id == asset_id)

    def phone_live(self, visibility="hidden"):
        still_name, video_name = "IMG_7002.JPG", "IMG_7002.MOV"
        self.original("jo", f"immich/2024/{still_name}", self.scratch_jpeg("phone-live.jpg", colour=(3, 2, 1), **MOMENT))
        self.original("jo", f"immich/2024/{video_name}", TINY_VIDEO.read_bytes())
        self.index_all()
        still, video = (self.item(f"jo/originals/immich/2024/{name}") for name in (still_name, video_name))
        still_id, video_id = (str(uuid.uuid4()) for _ in range(2))
        for item, asset, linked, role in ((still, still_id, video_id, "photo"), (video, video_id, still_id, "live_video")):
            self.opened.add(ImmichAsset(person_id=item.person_id, asset_id=asset, kind=role, status="stored", sha1=item.sha1, linked_asset_id=linked,
                                        original_item_id=item.id, seen_at=NOW))
        self.opened.commit()
        still_asset = FakeAsset(still_id, OWNER, self.data(still), name=still_name, live_video_id=video_id)
        video_asset = FakeAsset(video_id, OWNER, self.data(video), name=video_name, kind="VIDEO", visibility=visibility)
        for asset in (still_asset, video_asset):
            self.fake.add_asset(asset)
        return still_asset, video_asset


class BackfillTests(unittest.TestCase):
    def test_an_exact_duplicate_in_this_persons_immich_is_mapped_and_never_uploaded(self):
        world = BackfillWorld.seeded_world(self)
        world.backfill()
        held = world.google_only_item("IMG_5002.JPG")
        receipt = world.opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.source_sha1 == held.sha1)).scalar_one()
        self.assertEqual((receipt.upload_outcome, receipt.state), ("duplicate", "committed"))
        self.assertEqual(len([asset for asset in world.fake.state.assets if sha1(asset.data) == held.sha1]), 1)
        self.assertEqual(len(world.uploads()), 6)
        lines = managed_backfill_command.status_lines(world.opened, world.jo(), NOW + 200)
        self.assertIn("  of them already in Immich with the same bytes (not uploaded again): 1", lines)

    def test_a_backfill_run_checks_the_key_once_instead_of_before_every_call(self):
        counts = {}
        for label, patched in (("once", False), ("every call", True)):
            world = BackfillWorld.seeded_world(self)
            with mock.patch.object(immich.AccessPass, "holds", return_value=False) if patched else mock.MagicMock():
                summary = world.backfill()
            requests = world.fake.requests()
            counts[label] = (len(requests), requests.count(("GET", "/api/users/me")), requests.count(("GET", "/api/api-keys/me")), summary.mapped)
        self.assertEqual(counts["once"][1:3], (1, 1))
        self.assertEqual(counts["every call"][3], counts["once"][3])
        checks = counts["every call"][1] + counts["every call"][2]
        self.assertEqual(counts["every call"][0] - counts["once"][0], checks - 2)
        self.assertLess(counts["once"][0], counts["every call"][0] * 0.5)

    def test_a_same_shot_with_other_bytes_is_uploaded_like_any_other(self):
        world = BackfillWorld.seeded_world(self)
        world.backfill()
        shot = world.google_only_item("IMG_6001.JPG")
        self.assertNotIn("same_shot", world.report())
        self.assertEqual(len([asset for asset in world.fake.state.assets if sha1(asset.data) == shot.sha1]), 1)
        self.assertEqual(world.count(ManagedSameShotHold), 0)

    def test_a_photo_without_gps_is_uploaded_like_any_other(self):
        world = BackfillWorld.seeded_world(self)
        without = world.google_only_item("IMG_5001.JPG")
        world.opened.execute(update(MediaItem).where(MediaItem.id == without.id).values(lat=None, lon=None))
        world.opened.commit()
        world.backfill()
        self.assertNotIn("no_gps", world.report())
        self.assertEqual(world.opened.execute(select(ManagedBackfillItem.outcome).where(ManagedBackfillItem.item_id == without.id)).scalar_one(), "mapped")
        self.assertIsNotNone(world.opened.scalar(select(ManagedImportReceipt.id).where(ManagedImportReceipt.source_sha1 == without.sha1)))

    def test_a_photo_recorded_as_no_gps_by_the_removed_option_is_revisited_and_uploaded_on_the_next_run(self):
        world = BackfillWorld.seeded_world(self)
        without = world.google_only_item("IMG_5001.JPG")
        world.opened.execute(update(MediaItem).where(MediaItem.id == without.id).values(lat=None, lon=None))
        backfill.note(world.opened, world.jo(), without.id, "no_gps", NOW + 50)
        self.assertEqual(world.report()["no_gps"], ["IMG_5001.JPG"])
        self.assertIn("no_gps", backfill.REASONS)
        self.assertIn("no_gps", backfill.REVISIT)
        self.assertEqual(world.opened.scalar(select(ManagedImportReceipt.id).where(ManagedImportReceipt.source_sha1 == without.sha1)), None)
        world.backfill(at=NOW + 100)
        self.assertNotIn("no_gps", world.report())
        self.assertEqual(world.opened.execute(select(ManagedBackfillItem.outcome, ManagedBackfillItem.reason).where(ManagedBackfillItem.item_id == without.id)).one(), ("mapped", None))
        receipt = world.opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.source_sha1 == without.sha1)).scalar_one()
        self.assertEqual((receipt.upload_outcome, receipt.state), ("created", "committed"))

    def test_earlier_imports_in_google_only_are_uploaded_or_mapped_with_a_receipt_each_and_no_file_changes(self):
        world, export = BackfillWorld.prepared(self, "seeded")
        before = world.library()
        with no_leaks(self, KEY, SECRET, "IMG_5001", "IMG_7001", world.fake.url):
            summary = world.backfill()
        self.assertEqual(world.library(), before)
        self.assertEqual(world.report(), {"no_instant": ["IMG_5005.JPG"]})
        self.assertEqual(summary.mapped, 8)
        live = {name: world.opened.get(ManagedImportReceipt, row.receipt_id) for row in world.opened.execute(select(ManagedBackfillItem)).scalars()
                if row.outcome == "mapped" and row.receipt_id is not None for name in world.names([row.item_id]) if name.startswith("IMG_3001")}
        self.assertEqual({name: (row.state, row.upload_outcome) for name, row in live.items()},
                         {"IMG_3001.HEIC": ("committed", "created"), "IMG_3001.MOV": ("committed", "created")})
        self.assertEqual({name: json.loads(row.expected_metadata)["taken_from"] for name, row in live.items()}, {"IMG_3001.HEIC": "sidecar", "IMG_3001.MOV": "google"})
        mapped = {name: world.opened.get(ManagedImportReceipt, row.receipt_id) for row in world.opened.execute(select(ManagedBackfillItem)).scalars()
                  if row.outcome == "mapped" and row.receipt_id is not None for name in world.names([row.item_id]) if not name.startswith("IMG_3001")}
        self.assertEqual(sorted(mapped), ["IMG_5001.JPG", "IMG_5002.JPG", "IMG_5003.JPG", "IMG_5004.JPG", "IMG_6001.JPG"])
        self.assertEqual({name: row.upload_outcome for name, row in mapped.items()},
                         {"IMG_5001.JPG": "created", "IMG_5002.JPG": "duplicate", "IMG_5003.JPG": "created", "IMG_5004.JPG": "created", "IMG_6001.JPG": "created"})
        for name, row in mapped.items():
            with self.subTest(name):
                item, asset = world.google_only_item(name), world.by_id(row.asset_id)
                self.assertEqual((row.state, row.source_sha1, row.verified_sha1, row.verified_bytes), ("committed", item.sha1, item.sha1, item.bytes))
                self.assertEqual((asset.owner_id, asset.library_id, sha1(asset.data), len(asset.data), asset.live_video_id), (OWNER, None, item.sha1, item.bytes, None))
                self.assertIsNotNone(row.metadata_evidence)
                version = world.opened.execute(select(ManagedAssetVersion).where(ManagedAssetVersion.asset_id == row.asset_id)).scalar_one()
                self.assertEqual((version.state, version.sha1, version.bytes, version.library_id), ("bytes_verified", item.sha1, item.bytes, None))
        external = [asset for asset in world.fake.state.assets if sha1(asset.data) == world.google_only_item("IMG_5004.JPG").sha1]
        self.assertEqual(sorted(asset.library_id is None for asset in external), [False, True])
        self.assertEqual(len(world.uploads()), 6)
        intents = world.opened.execute(select(ManagedImportIntent.kind, ManagedImportIntent.export_id).order_by(ManagedImportIntent.id)).all()
        self.assertEqual(sorted(intents, key=str), sorted([("backfill", export.id), ("backfill", None)], key=str))
        self.assertFalse(place.managed_import(world.opened, world.opened.get(Export, export.id)))
        origins = dict(world.opened.execute(select(ManagedAssetOrigin.source_key, ManagedAssetOrigin.kind)).all())
        phone = world.item(f"jo/originals/{PHONE}")
        self.assertEqual(origins[f"media-item:{phone.id}"], "phone")
        self.assertEqual(origins[f"media-item:{world.google_only_item('IMG_5003.JPG').id}"], "other")
        self.assertEqual(origins[f"media-item:{world.google_only_item('IMG_5001.JPG').id}"], "takeout")
        references = world.opened.execute(select(ManagedPixelSource.item_id, ManagedPixelSource.copy_id)).all()
        copy_id = world.opened.execute(select(PixelCopy.id).where(PixelCopy.item_id == phone.id)).scalar_one()
        self.assertEqual(references, [(phone.id, copy_id)])
        self.assertEqual(world.opened.execute(select(PixelCopy.item_id)).scalars().all(), [phone.id])
        alert = world.opened.execute(select(Alert).where(Alert.key.startswith("managed:backfill:"))).scalar_one()
        self.assertIn("1 photo of jo need a look", alert.message)
        held = world.opened.execute(select(ManagedImportReceipt.hold_facts).where(ManagedImportReceipt.metadata_hold == "no_instant")).scalar_one()
        self.assertEqual(json.loads(held), {"wall_clock": None, "file_utc": None, "google_utc": None, "place_known": False,
                                            "description_length": None, "description_unwritable": False})

    def test_live_photo_halves_renamed_on_a_name_collision_are_linked_using_recorded_paths(self):
        world, export = BackfillWorld.ran(self, live_only, 1)
        renamed = []
        for name, new_name in (("IMG_3001.HEIC", "IMG_3001-0a1b2c3d.HEIC"), ("IMG_3001.MOV", "IMG_3001-4e5f6a7b.MOV")):
            item = world.google_only_item(name)
            moved = str(PurePosixPath(item.path).with_name(new_name))
            (world.root / item.path).rename(world.root / moved)
            if (world.root / f"{item.path}.xmp").exists():
                (world.root / f"{item.path}.xmp").rename(world.root / f"{moved}.xmp")
            world.opened.execute(update(MediaItem).where(MediaItem.id == item.id).values(path=moved, captured_utc=None))
            world.opened.add(ManagedBackfillItem(person_id=item.person_id, item_id=item.id, outcome="exception", reason="live_photo", checked_at=NOW, since=NOW))
            renamed.append(new_name)
        world.opened.commit()
        before = world.library()
        with no_leaks(self, KEY, SECRET, *renamed, world.fake.url):
            self.assertEqual(world.backfill().mapped, 2)
        self.assertEqual(world.report(), {})
        self.assertEqual(world.library(), before)
        video, still = world.fake.state.assets
        self.assertEqual((still.name, video.name, still.live_video_id, video.visibility), (*renamed, video.id, "hidden"))
        self.assertEqual((video.exif["latitude"], video.exif["longitude"]), (still.exif["latitude"], still.exif["longitude"]))
        compound = world.opened.execute(select(ManagedCompound)).scalar_one()
        still_item, video_item = (world.google_only_item(name) for name in renamed)
        self.assertEqual((compound.compound_key, compound.committed_at), (f"backfill-live:{still_item.id}", NOW + 100))
        intent = world.opened.get(ManagedImportIntent, compound.intent_id)
        self.assertEqual((intent.kind, intent.export_id, json.loads(intent.resource_manifest)),
                         ("backfill", export.id, {"compound": "members", "resource": "media_item", "schema": 2}))
        members = world.opened.execute(select(ManagedCompoundMember.resource_key, ManagedCompoundMember.role)).all()
        self.assertCountEqual(members, [(f"media-item:{item.id}", role) for item, role in ((still_item, "live_still"), (video_item, "live_video"))])
        for item, asset in ((still_item, still), (video_item, video)):
            mapped = world.opened.execute(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item.id)).scalar_one()
            receipt = world.opened.get(ManagedImportReceipt, mapped.receipt_id)
            version = world.opened.get(ManagedAssetVersion, mapped.version_id)
            self.assertEqual((receipt.state, receipt.asset_id, receipt.verified_sha1, receipt.verified_bytes), ("committed", asset.id, item.sha1, item.bytes))
            self.assertEqual((version.linked_video_asset_id, version.owner_id, version.bytes), (asset.live_video_id, OWNER, item.bytes))
            self.assertEqual((sha1(asset.data), len(asset.data)), (item.sha1, item.bytes))
            self.assertTrue(backfill.copied(world.opened, item.id))
        self.assertEqual((world.backfill(at=NOW + 200).mapped, len(world.uploads())), (0, 2))

    def test_a_live_photo_whose_halves_were_recorded_as_no_gps_by_the_removed_option_is_uploaded_on_the_next_run(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        for name in ("IMG_3001.HEIC", "IMG_3001.MOV"):
            item = world.google_only_item(name)
            world.opened.execute(update(MediaItem).where(MediaItem.id == item.id).values(lat=None, lon=None))
            backfill.note(world.opened, world.jo(), item.id, "no_gps", NOW + 50)
        self.assertEqual(sorted(world.report()["no_gps"]), ["IMG_3001.HEIC", "IMG_3001.MOV"])
        self.assertEqual(world.backfill(at=NOW + 100).mapped, 2)
        self.assertEqual((world.report(), len(world.uploads())), ({}, 2))
        still = next(asset for asset in world.fake.state.assets if asset.kind != "VIDEO")
        self.assertIsNotNone(still.live_video_id)

    def test_live_photo_backfill_resumes_the_frozen_pair_after_a_failed_still_send(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]

        def refuse_still(method, path, slug):
            return 503 if (method, path) == ("POST", "/api/assets") and world.fake.state.assets else None

        world.fake.state.intercept = refuse_still
        self.assertEqual(world.backfill().mapped, 0)
        self.assertEqual(world.report(), {"pending": ["IMG_3001.HEIC", "IMG_3001.MOV"]})
        video, = world.fake.state.assets
        self.assertEqual((video.kind, video.name), ("VIDEO", "IMG_3001.MOV"))
        before = world.library()
        world.opened.execute(delete(DedupeDecision))
        world.opened.commit()
        world.fake.state.intercept = None
        self.assertEqual(world.backfill(at=NOW + 2 * managed_upload.LEASE_SECONDS).mapped, 2)
        self.assertEqual((world.report(), world.library()), ({}, before))
        matched_video, still = world.fake.state.assets
        self.assertEqual((matched_video.id, still.live_video_id), (video.id, video.id))

    def test_a_whole_existing_managed_live_photo_maps_both_duplicates_without_an_upload(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        still_item, video_item = (world.google_only_item(name) for name in ("IMG_3001.HEIC", "IMG_3001.MOV"))
        still_id, video_id = (str(uuid.uuid4()) for _ in range(2))
        world.fake.add_asset(FakeAsset(video_id, OWNER, world.data(video_item), kind="VIDEO", visibility="hidden", exif=world.extracted(video_item, still_item)))
        world.fake.add_asset(FakeAsset(still_id, OWNER, world.data(still_item), live_video_id=video_id, exif=world.extracted(still_item)))
        self.assertEqual(world.backfill().mapped, 2)
        self.assertEqual((world.report(), world.uploads()), ({}, []))
        rows = world.opened.execute(select(ManagedImportReceipt.asset_id, ManagedImportReceipt.upload_outcome, ManagedImportReceipt.state)).all()
        self.assertCountEqual(rows, [(still_id, "duplicate", "committed"), (video_id, "duplicate", "committed")])

    def test_a_whole_existing_live_photo_that_lacks_googles_details_is_accepted_by_the_import_tick_and_mapped_by_the_next_run(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        still_item, video_item = (world.google_only_item(name) for name in ("IMG_3001.HEIC", "IMG_3001.MOV"))
        video = FakeAsset(str(uuid.uuid4()), OWNER, world.data(video_item), name="IMG_3001.MOV", kind="VIDEO", visibility="hidden",
                          exif=extract(world.data(video_item), None))
        still = FakeAsset(str(uuid.uuid4()), OWNER, world.data(still_item), name="IMG_3001.HEIC", live_video_id=video.id, exif=extract(world.data(still_item), None))
        world.fake.add_asset(video)
        world.fake.add_asset(still)
        before = world.library()

        def receipts():
            world.opened.expire_all()
            return dict(world.opened.execute(select(ManagedImportReceipt.resource_key, ManagedImportReceipt.metadata_hold)).all())

        def tick(at):
            with mock.patch.object(hold_readback.time, "sleep"), no_leaks(self, KEY, SECRET, "IMG_3001", world.fake.url):
                finish_export.finish_ready(world.opened, world.settings, at, world.tools)

        with mock.patch.object(hold_automatic, "record", return_value=0), mock.patch.object(hold_automatic, "on_finding", return_value=0):
            world.backfill()
        video_key, still_key = f"media-item:{video_item.id}", f"media-item:{still_item.id}"
        self.assertEqual((world.report(), receipts()), ({"not_enriched": ["IMG_3001.HEIC", "IMG_3001.MOV"]}, {video_key: "not_enriched", still_key: None}))
        self.assertEqual(len(hold_automatic.due(world.opened)), 1)
        self.assertEqual([row["source"] for row in holds.listing(world.opened, None, "backfill", None, NOW)[0]], ["backfill"])
        tick(NOW + 150)
        self.assertEqual((world.report(), receipts()[video_key]), ({"pending": ["IMG_3001.HEIC", "IMG_3001.MOV"]}, None))
        world.backfill(at=NOW + 200)
        self.assertEqual(receipts()[still_key], "not_enriched")
        tick(NOW + 300)
        summary = world.backfill(at=NOW + 400)
        world.opened.expire_all()
        states = dict(world.opened.execute(select(ManagedImportReceipt.asset_id, ManagedImportReceipt.state)).all())
        self.assertEqual((summary.mapped, world.report(), states), (2, {}, {video.id: "committed", still.id: "committed"}))
        gaps = world.opened.execute(select(ManagedEnrichmentGap.asset_id, ManagedEnrichmentGap.person_id)).all()
        self.assertCountEqual(gaps, [(video.id, world.ids["jo"]), (still.id, world.ids["jo"])])
        self.assertEqual(managed_backfill_command.progress(world.opened, world.jo()).left, 0)
        self.assertEqual((world.uploads(), world.library(), still.live_video_id, video.visibility, len(world.fake.state.assets)), ([], before, video.id, "hidden", 2))
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])

    def test_a_standalone_duplicate_video_is_mapped_as_it_is_and_its_still_is_sent_alone_without_linking_or_hiding(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        video = world.google_only_item("IMG_3001.MOV")
        asset = FakeAsset(str(uuid.uuid4()), OWNER, world.data(video), kind="VIDEO")
        world.fake.add_asset(asset)
        before = world.library()
        with no_leaks(self, KEY, SECRET, world.fake.url):
            summary = world.backfill()
            self.assertEqual(world.report(), {"not_enriched": ["IMG_3001.MOV"]})
            with mock.patch.object(hold_readback.time, "sleep"):
                finish_export.finish_ready(world.opened, world.settings, NOW + 300, world.tools)
            again = world.backfill(at=NOW + 400)
        self.assertEqual((summary.mapped + again.mapped, world.report()), (2, {}))
        self.assertEqual(world.opened.scalars(select(ManagedCompound.hold)).all(), ["compound_conflict"])
        uploaded = [found for found in world.fake.state.assets if found.id != asset.id]
        self.assertEqual([(found.name, found.kind, found.live_video_id, found.visibility) for found in uploaded], [("IMG_3001.HEIC", "IMAGE", None, "timeline")])
        self.assertEqual((asset.visibility, asset.trashed, len(world.fake.state.assets), world.library()), ("timeline", False, 2, before))
        world.opened.expire_all()
        singles = world.opened.execute(select(ManagedImportReceipt.resource_key, ManagedImportReceipt.state, ManagedImportReceipt.upload_outcome)
                                       .where(ManagedImportReceipt.resource_key.startswith(backfill.KEY))).all()
        self.assertEqual(sorted((state, outcome) for _, state, outcome in singles), [("committed", "created"), ("committed", "duplicate")])
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])

    def test_a_conflicting_pair_sent_as_singles_keeps_a_halfs_unusable_exception_instead_of_pending(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        video = world.google_only_item("IMG_3001.MOV")
        asset = FakeAsset(str(uuid.uuid4()), OWNER, world.data(video), kind="VIDEO", offline=True)
        world.fake.add_asset(asset)
        before = world.library()
        with no_leaks(self, KEY, SECRET, world.fake.url):
            world.backfill()
        world.opened.expire_all()
        row = world.opened.execute(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == video.id)).scalar_one()
        receipt = world.opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{video.id}")).scalar_one()
        self.assertEqual((row.outcome, row.reason), ("exception", "unusable"))
        self.assertEqual((receipt.metadata_hold, json.loads(str(receipt.hold_facts))), ("unusable", {"kind": "offline"}))
        self.assertEqual(world.report().get("unusable"), ["IMG_3001.MOV"])
        self.assertNotIn("IMG_3001.MOV", world.report().get("pending", []))
        world.backfill(at=NOW + 400)
        self.assertEqual((world.report().get("unusable"), world.opened.get(ManagedImportReceipt, receipt.id).send_attempts), (["IMG_3001.MOV"], receipt.send_attempts))
        self.assertEqual((asset.offline, asset.trashed, asset.visibility, world.library()), (True, False, "timeline", before))
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])

    def test_a_live_photo_half_sent_before_as_a_single_lets_its_partner_go_alone(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]

        def still_alone(run, pair, items, frozen):
            run.handled.update(pair.items)
            run.takeout(items[0])

        with mock.patch.object(backfill.Backfill, "takeout_pair", still_alone):
            world.backfill()
        self.assertEqual([(found.name, found.live_video_id) for found in world.fake.state.assets], [("IMG_3001.HEIC", None)])
        before = world.library()
        with no_leaks(self, KEY, SECRET, world.fake.url):
            world.backfill(at=NOW + 400)
        self.assertEqual(world.report(), {})
        self.assertEqual([(found.name, found.kind, found.live_video_id, found.visibility) for found in world.fake.state.assets],
                         [("IMG_3001.HEIC", "IMAGE", None, "timeline"), ("IMG_3001.MOV", "VIDEO", None, "timeline")])
        self.assertEqual((world.library(), world.count(ManagedCompound)), (before, 0))
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])

    def test_a_live_photo_half_sent_before_as_a_single_and_then_trashed_keeps_its_partner_held_and_is_not_checked_again(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]

        def still_alone(run, pair, items, frozen):
            run.handled.update(pair.items)
            run.takeout(items[0])

        with mock.patch.object(backfill.Backfill, "takeout_pair", still_alone):
            world.backfill()
        still = next(found for found in world.fake.state.assets if found.name == "IMG_3001.HEIC")
        still.trashed = True
        uploads, before = len(world.uploads()), world.library()
        world.backfill(at=NOW + 400)
        self.assertEqual((world.report(), len(world.uploads())), ({"compound_conflict": ["IMG_3001.MOV"]}, uploads))
        self.assertEqual(managed_backfill_command.progress(world.opened, world.jo()).left, 0)
        checks = self.bulk_checks(world)
        world.backfill(at=NOW + 500)
        self.assertEqual((self.bulk_checks(world), len(world.uploads()), world.report()), (checks, uploads, {"compound_conflict": ["IMG_3001.MOV"]}))
        self.assertEqual([found.name for found in world.fake.state.assets], ["IMG_3001.HEIC"])
        self.assertEqual((still.trashed, world.library(), world.count(ManagedCompound)), (True, before, 0))
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])

    def test_an_unfinished_single_whose_partner_was_then_trashed_is_not_resumed_by_the_release_tick(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]

        def still_alone(run, pair, items, frozen):
            run.handled.update(pair.items)
            run.takeout(items[0])

        with mock.patch.object(backfill.Backfill, "takeout_pair", still_alone):
            world.backfill()
        world.fake.state.extraction_delay = 10 ** 9
        world.backfill(at=NOW + 400)
        video = world.google_only_item("IMG_3001.MOV")
        receipt = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{video.id}")).one()
        self.assertEqual((receipt.state, world.report()), ("returned", {"pending": ["IMG_3001.MOV"]}))
        world.fake.state.extraction_delay = 0
        for found in world.fake.state.assets:
            found.ready_at = 0.0
            found.trashed = found.name == "IMG_3001.HEIC"
        world.backfill(at=NOW + 500)
        self.assertEqual(world.report(), {"compound_conflict": ["IMG_3001.MOV"]})
        before, requests = world.library(), len(world.fake.requests())

        def no_import(*args):
            raise AssertionError("a backfill receipt never reads an import")

        with self.assertRaises(hold_apply.UnreadableSource):
            offset_release.resume_one(world.opened, world.settings, world.photos, receipt.id, NOW + 600, world.tools, no_import)
        world.opened.rollback()
        world.opened.expire_all()
        self.assertEqual((world.opened.get(ManagedImportReceipt, receipt.id).state, world.report()), ("returned", {"compound_conflict": ["IMG_3001.MOV"]}))
        self.assertEqual((len(world.fake.requests()), world.library()), (requests, before))

    def test_a_live_photo_half_whose_single_upload_is_unfinished_is_resumed_beside_its_partner(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]

        def still_alone(run, pair, items, frozen):
            run.handled.update(pair.items)
            run.takeout(items[0])

        world.fake.state.extraction_delay = 10 ** 9
        with mock.patch.object(backfill.Backfill, "takeout_pair", still_alone):
            world.backfill()
        world.opened.expire_all()
        still = world.google_only_item("IMG_3001.HEIC")
        receipt = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{still.id}")).one()
        self.assertEqual((receipt.state, backfill.copied(world.opened, still.id), world.report()), ("returned", True, {"pending": ["IMG_3001.HEIC"]}))
        world.fake.state.extraction_delay = 0
        for found in world.fake.state.assets:
            found.ready_at = 0.0
        before = world.library()
        with no_leaks(self, KEY, SECRET, world.fake.url):
            world.backfill(at=NOW + 400)
            world.backfill(at=NOW + 500)
        world.opened.expire_all()
        outcomes = sorted(world.opened.execute(select(ManagedBackfillItem.outcome, ManagedBackfillItem.reason)).all())
        self.assertEqual((world.report(), outcomes), ({}, [("mapped", None), ("mapped", None)]))
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt.id).state, "committed")
        self.assertEqual(sorted((found.name, found.live_video_id, found.visibility) for found in world.fake.state.assets),
                         [("IMG_3001.HEIC", None, "timeline"), ("IMG_3001.MOV", None, "timeline")])
        self.assertEqual((world.library(), world.count(ManagedCompound)), (before, 0))
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])

    def recorded_before(self, world):
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.reason == "compound_conflict").values(receipt_id=None))
        world.opened.commit()

    def bulk_checks(self, world):
        return len([request for request in world.fake.requests() if request == ("POST", "/api/assets/bulk-upload-check")])

    def test_a_conflict_recorded_by_an_earlier_version_is_checked_once_more_and_sent_as_singles(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        video = world.google_only_item("IMG_3001.MOV")
        asset = FakeAsset(str(uuid.uuid4()), OWNER, world.data(video), kind="VIDEO")
        world.fake.add_asset(asset)
        with mock.patch.object(backfill.Backfill, "conflict_alone", return_value="compound_conflict"):
            world.backfill()
        self.recorded_before(world)
        self.assertEqual((world.report(), world.uploads()), ({"compound_conflict": ["IMG_3001.HEIC", "IMG_3001.MOV"]}, []))
        self.assertEqual(managed_backfill_command.progress(world.opened, world.jo()).left, 2)
        before = world.library()
        with no_leaks(self, KEY, SECRET, world.fake.url):
            world.backfill(at=NOW + 400)
            with mock.patch.object(hold_readback.time, "sleep"):
                finish_export.finish_ready(world.opened, world.settings, NOW + 500, world.tools)
            world.backfill(at=NOW + 600)
        self.assertEqual(world.report(), {})
        uploaded = [found for found in world.fake.state.assets if found.id != asset.id]
        self.assertEqual([(found.name, found.live_video_id) for found in uploaded], [("IMG_3001.HEIC", None)])
        self.assertEqual((asset.visibility, asset.trashed, world.library()), ("timeline", False, before))
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])

    def test_a_trashed_pair_recorded_by_an_earlier_version_is_checked_once_more_left_out_and_not_checked_again(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        video = world.google_only_item("IMG_3001.MOV")
        asset = FakeAsset(str(uuid.uuid4()), OWNER, world.data(video), kind="VIDEO", trashed=True)
        world.fake.add_asset(asset)
        with mock.patch.object(backfill.Backfill, "leave_trashed_pair", return_value="compound_conflict"):
            world.backfill()
        self.recorded_before(world)
        self.assertEqual(managed_backfill_command.progress(world.opened, world.jo()).left, 2)
        checks = self.bulk_checks(world)
        world.backfill(at=NOW + 400)
        self.assertGreater(self.bulk_checks(world), checks)
        self.assertEqual((world.report(), managed_backfill_command.progress(world.opened, world.jo()).left), ({}, 0))
        outcomes = world.opened.execute(select(ManagedBackfillItem.outcome, ManagedBackfillItem.reason)).all()
        self.assertEqual(sorted(tuple(row) for row in outcomes), [("declined", None), ("declined", None)])
        checks = self.bulk_checks(world)
        world.backfill(at=NOW + 500)
        self.assertEqual((self.bulk_checks(world), world.uploads(), asset.trashed), (checks, [], True))
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])

    def test_a_live_photo_whose_half_is_in_immichs_trash_is_left_out_and_nothing_is_sent(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        video = world.google_only_item("IMG_3001.MOV")
        asset = FakeAsset(str(uuid.uuid4()), OWNER, world.data(video), kind="VIDEO", trashed=True)
        world.fake.add_asset(asset)
        before = world.library()
        world.backfill()
        world.backfill(at=NOW + 400)
        self.assertEqual((world.report(), world.uploads(), asset.trashed, world.library()), ({}, [], True, before))
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])

    def trashed_pair_world(self, still_in_immich):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        trashed = FakeAsset(str(uuid.uuid4()), OWNER, world.data(world.google_only_item("IMG_3001.MOV")), kind="VIDEO", trashed=True)
        world.fake.add_asset(trashed)
        kept = None
        if still_in_immich:
            kept = FakeAsset(str(uuid.uuid4()), OWNER, world.data(world.google_only_item("IMG_3001.HEIC")))
            world.fake.add_asset(kept)
        return world, trashed, kept

    def outcomes(self, world):
        return sorted(tuple(row) for row in world.opened.execute(select(ManagedBackfillItem.outcome, ManagedBackfillItem.reason)).all())

    def settle(self, world):
        with mock.patch.object(hold_readback.time, "sleep"):
            finish_export.finish_ready(world.opened, world.settings, NOW + 500, world.tools)
        world.backfill(at=NOW + 600)

    def trashed_pair_events(self, world):
        return world.opened.scalar(select(func.count()).select_from(Event).where(Event.type == trashed_pairs.EVENT[0]))

    def test_a_trashed_live_photo_half_stays_in_the_trash_and_the_half_immich_still_has_is_matched_as_it_is(self):
        world, trashed, kept = self.trashed_pair_world(True)
        before = world.library()
        world.backfill()
        self.settle(world)
        self.assertEqual((world.report(), world.uploads(), trashed.trashed, kept.trashed, world.library()), ({}, [], True, False, before))
        self.assertEqual(self.outcomes(world), [("declined", None), ("mapped", None)])
        self.assertEqual(self.trashed_pair_events(world), 2)
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])

    def test_a_trashed_pair_held_by_an_earlier_version_with_its_receipts_clears_on_the_next_run(self):
        world, trashed, kept = self.trashed_pair_world(True)
        with mock.patch.object(backfill.Backfill, "leave_trashed_pair", return_value="compound_conflict"):
            world.backfill()
        self.assertEqual(world.report(), {"compound_conflict": ["IMG_3001.HEIC", "IMG_3001.MOV"]})
        held = world.opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.reason == "compound_conflict")).all()
        self.assertTrue(held and all(row.receipt_id is not None for row in held))
        self.assertEqual(backfill.retried_of(world.opened, [row.id for row in held]), {row.id for row in held})
        world.backfill(at=NOW + 400)
        self.settle(world)
        self.assertEqual((world.report(), world.uploads(), trashed.trashed, kept.trashed), ({}, [], True, False))
        self.assertEqual(self.outcomes(world), [("declined", None), ("mapped", None)])
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])

    def test_a_trashed_pair_that_cannot_be_checked_waits_and_changes_nothing(self):
        world, trashed, _ = self.trashed_pair_world(False)
        with mock.patch.object(managed_upload, "matches", side_effect=immich.ImmichFailed("down", status=503)):
            world.backfill()
        self.assertNotIn("declined", [outcome for outcome, _ in self.outcomes(world)])
        self.assertEqual((world.uploads(), trashed.trashed, self.trashed_pair_events(world)), ([], True, 0))
        world.backfill(at=NOW + 400)
        self.assertEqual((world.report(), world.uploads(), trashed.trashed), ({}, [], True))

    def test_the_half_of_a_trashed_pair_that_immich_stops_showing_is_never_uploaded(self):
        world, trashed, _ = self.trashed_pair_world(False)
        shown = immich.BulkMatch(str(uuid.uuid4()), False)
        with mock.patch.object(managed_upload, "matches", return_value=[shown, immich.BulkMatch(trashed.id, True)]):
            world.backfill()
        self.assertEqual((world.uploads(), trashed.trashed), ([], True))
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])
        self.assertEqual(self.trashed_pair_events(world), 2)

    def vanished_half_world(self):
        world = BackfillWorld(self)
        world.run_managed(live_pair_with_a_utc_clip, parts=1)
        trashed = FakeAsset(str(uuid.uuid4()), OWNER, world.data(world.google_only_item("IMG_3001.JPG")), trashed=True)
        world.fake.add_asset(trashed)
        with mock.patch.object(managed_upload, "matches", return_value=[immich.BulkMatch(trashed.id, True), immich.BulkMatch(str(uuid.uuid4()), False)]):
            world.backfill()
        video = world.google_only_item("IMG_3001.MOV")
        receipt = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{video.id}")).one()
        self.assertEqual((receipt.state, receipt.metadata_hold, managed_metadata.intended_of(receipt.expected_metadata).taken_from), ("prepared", None, "file_utc"))
        return world, trashed, video, receipt.id

    def test_a_vanished_half_of_a_trashed_pair_is_not_uploaded_by_the_next_import_tick_either(self):
        world, trashed, _, receipt_id = self.vanished_half_world()
        self.settle(world)
        self.assertEqual((world.uploads(), trashed.trashed), ([], True))
        self.assertEqual(self.outcomes(world), [("declined", None), ("declined", None)])
        self.assertEqual(world.opened.get(ManagedImportReceipt, receipt_id, populate_existing=True).state, "prepared")

    def test_a_vanished_half_of_a_trashed_pair_is_never_uploaded_by_the_shared_send(self):
        world, _, _, receipt_id = self.vanished_half_world()

        def no_import(*args):
            raise AssertionError("a backfill receipt never reads an import")

        self.assertNotIn(receipt_id, offset_release.unsent_due(world.opened))
        with mock.patch.object(hold_readback.time, "sleep"):
            self.assertEqual(offset_release.resume_one(world.opened, world.settings, world.photos, receipt_id, NOW + 300, world.tools, no_import), "unsent")
        receipt = managed_upload.fresh(world.opened, receipt_id)
        self.assertEqual((world.uploads(), receipt.state, receipt.send_attempts), ([], "prepared", 0))
        with self.assertRaises(managed_upload.Moved):
            managed_upload.claim(world.opened, receipt, NOW + 300)

    def test_a_vanished_half_of_a_trashed_pair_is_matched_once_immich_shows_it_again(self):
        world, trashed, video, _ = self.vanished_half_world()
        shown = FakeAsset(str(uuid.uuid4()), OWNER, world.data(video), kind="VIDEO")
        world.fake.add_asset(shown)
        world.backfill(at=NOW + 400)
        self.settle(world)
        self.assertEqual((world.uploads(), trashed.trashed, shown.trashed, self.outcomes(world)), ([], True, False, [("declined", None), ("mapped", None)]))

    def test_a_vanished_half_of_a_trashed_pair_stays_left_out_once_immichs_trash_is_emptied(self):
        world, trashed, _, _ = self.vanished_half_world()
        world.fake.state.assets.remove(trashed)
        world.backfill(at=NOW + 400)
        self.settle(world)
        self.assertEqual((world.uploads(), self.outcomes(world)), ([], [("declined", None), ("declined", None)]))

    def test_only_its_owners_choice_to_send_it_alone_lets_a_half_of_a_left_out_pair_be_uploaded(self):
        world, _, video, _ = self.vanished_half_world()
        row = world.opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == video.id)).one()
        key, jo = f"{backfill.KEY}{video.id}", world.jo().id
        for action, by, held in (("half_alone", None, True), ("half_alone", jo, False), ("split", None, False)):
            with self.subTest(action=action, by=by):
                decision = ManagedBackfillDecision(backfill_item_id=row.id, action=action, prior_reason="live_partial", prior_since=NOW, decided_by_person_id=by,
                                                   decided_at=NOW)
                world.opened.add(decision)
                world.opened.commit()
                self.assertEqual(trashed_pairs.matched_only(world.opened, key), held)
                world.opened.delete(decision)
                world.opened.commit()
        self.assertFalse(trashed_pairs.matched_only(world.opened, "takeout-entry:1"))

    def test_a_changed_live_photo_half_blocks_both_uploads(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        item = world.google_only_item("IMG_3001.HEIC")
        (world.root / item.path).write_bytes(b"the original changed")
        before = world.library()
        self.assertEqual(world.backfill().mapped, 0)
        self.assertEqual((world.report(), world.uploads(), world.library()), ({"changed": ["IMG_3001.HEIC", "IMG_3001.MOV"]}, [], before))

    def test_a_live_photo_with_a_missing_file_is_held_without_a_receipt(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        (world.root / world.google_only_item("IMG_3001.MOV").path).unlink()
        before = world.library()
        self.assertEqual(world.backfill().mapped, 0)
        self.assertEqual((world.report(), world.uploads(), world.library(), world.count(ManagedCompound)),
                         ({"missing": ["IMG_3001.HEIC", "IMG_3001.MOV"]}, [], before, 0))

    def test_a_reversed_decision_while_reading_a_pair_leaves_neither_receipt_nor_upload(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        video_id = world.google_only_item("IMG_3001.MOV").id
        taken_back = False

        def read_and_reverse(paths):
            nonlocal taken_back
            if not taken_back:
                taken_back = True
                with world.engine.begin() as connection:
                    connection.execute(update(DedupeDecision).where(DedupeDecision.takeout_item_id == video_id).values(reversed_at=NOW))
            return exiftool.read(paths)

        self.assertEqual(world.backfill(tools=backfill.Tools(read=read_and_reverse, pause=lambda seconds: None)).mapped, 0)
        self.assertEqual((world.report(), world.uploads(), world.count(ManagedImportReceipt)), ({}, [], 0))

    def test_a_live_photo_retries_after_an_immich_preflight_outage(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        world.fake.state.intercept = lambda method, path, slug: 503 if (method, path) == ("POST", "/api/assets/bulk-upload-check") else None
        self.assertEqual(world.backfill().mapped, 0)
        self.assertEqual((world.report(), world.uploads(), world.count(ManagedImportReceipt)), ({"pending": ["IMG_3001.HEIC", "IMG_3001.MOV"]}, [], 2))
        world.fake.state.intercept = None
        self.assertEqual((world.backfill(at=NOW + 200).mapped, len(world.uploads())), (2, 2))

    def test_a_pair_whose_still_claims_motion_but_holds_no_video_that_can_be_read_out_sends_both_halves_alone(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]

        def read(paths):
            return {path: original | {"XMP:MotionPhoto": 1} for path, original in exiftool.read(paths).items()}

        before = world.library()
        self.assertEqual(world.backfill(tools=backfill.Tools(read=read, pause=lambda seconds: None)).mapped, 1)
        self.assertEqual((world.report(), len(world.uploads()), world.count(ManagedCompound), world.library()), ({"no_instant": ["IMG_3001.MOV"]}, 1, 0, before))
        self.assertEqual([(asset.name, asset.live_video_id) for asset in world.fake.state.assets], [("IMG_3001.HEIC", None)])
        rows = world.opened.execute(select(ManagedBackfillItem.outcome, ManagedBackfillItem.motion, ManagedBackfillItem.covered_by_item_id)
                                    .order_by(ManagedBackfillItem.outcome)).all()
        self.assertEqual(rows, [("exception", backfill.NOT_EXTRACTED, None), ("mapped", backfill.NOT_EXTRACTED, None)])

    def test_a_pair_with_unreadable_tags_is_held_and_a_temporary_read_error_can_retry(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]

        def temporarily_unreadable(paths):
            raise OSError("metadata reader unavailable")

        self.assertEqual(world.backfill(tools=backfill.Tools(read=temporarily_unreadable)).mapped, 0)
        self.assertEqual((world.report(), world.uploads()), ({"pending": ["IMG_3001.HEIC", "IMG_3001.MOV"]}, []))
        self.assertEqual(world.backfill(at=NOW + 200, tools=backfill.Tools(read=lambda paths: {})).mapped, 0)
        self.assertEqual((world.report(), world.uploads(), world.count(ManagedImportReceipt)),
                         ({"unreadable": ["IMG_3001.HEIC", "IMG_3001.MOV"]}, [], 0))

    def test_a_backfilled_video_that_becomes_unusable_blocks_the_still_upload(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        complete = managed_metadata.complete_receipt

        def trash_after_video(opened, reader, resource, *args):
            result = complete(opened, reader, resource, *args)
            if resource.filename.endswith(".MOV") and result.outcome == "verified":
                world.fake.state.assets[0].trashed = True
            return result

        with mock.patch.object(managed_metadata, "complete_receipt", side_effect=trash_after_video):
            self.assertEqual(world.backfill().mapped, 0)
        self.assertEqual((world.report(), len(world.uploads())), ({"unusable": ["IMG_3001.HEIC", "IMG_3001.MOV"]}, 1))
        self.assertEqual(world.opened.scalar(select(ManagedCompound.hold)), "unusable")
        self.assertEqual((world.backfill(at=NOW + 200).mapped, len(world.uploads())), (0, 1))

    def test_a_live_photo_whose_placement_decisions_are_missing_is_never_linked_and_its_halves_go_alone(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        world.opened.execute(delete(DedupeDecision))
        world.opened.commit()
        self.assertEqual(world.backfill().mapped, 1)
        self.assertEqual((world.report(), world.count(ManagedCompound)), ({"no_instant": ["IMG_3001.MOV"]}, 0))
        self.assertEqual([(asset.name, asset.live_video_id) for asset in world.fake.state.assets], [("IMG_3001.HEIC", None)])
        decided = world.opened.scalars(select(ManagedBackfillDecision.action).join(ManagedBackfillItem, ManagedBackfillItem.id == ManagedBackfillDecision.backfill_item_id)).all()
        self.assertEqual(decided, ["half_alone", "half_alone"])

    def test_two_videos_claiming_one_still_leave_all_halves_held(self):
        world = BackfillWorld(self)

        def ambiguous(builder):
            live_only(builder)
            builder.video("IMG_3001.MP4", form=None)

        world.run_managed(ambiguous, parts=1)
        self.assertEqual(world.backfill().mapped, 0)
        self.assertEqual((world.report(), world.uploads(), world.count(ManagedCompound)),
                         ({"live_ambiguous": ["IMG_3001.HEIC", "IMG_3001.MOV", "IMG_3001.MP4"]}, [], 0))

    def test_phone_live_photo_maps_both_verified_originals_and_link_without_upload(self):
        world = BackfillWorld(self)
        still, video = world.phone_live("timeline")
        before = world.library()
        self.assertEqual(world.backfill().mapped, 0)
        self.assertEqual((world.report(), world.uploads()), ({"unusable": [still.name, video.name]}, []))
        self.assertEqual(world.count(ManagedAssetVersion), 0)
        backfill_rows = world.opened.execute(select(ManagedBackfillItem)).scalars().all()
        for row in backfill_rows:
            world.opened.delete(row)
        world.opened.commit()
        video.visibility = "hidden"
        self.assertEqual(world.backfill(at=NOW + 200).mapped, 2)
        versions = world.opened.execute(select(ManagedAssetVersion.asset_id, ManagedAssetVersion.linked_video_asset_id)).all()
        self.assertCountEqual(versions, [(still.id, video.id), (video.id, None)])
        kinds = world.opened.execute(select(ManagedAssetOrigin.kind)).scalars().all()
        self.assertEqual((world.report(), world.uploads(), world.library(), kinds), ({}, [], before, ["phone", "phone"]))

    def test_a_phone_live_photo_with_an_incomplete_local_mapping_is_held_without_reading_another_asset(self):
        for missing in (True, False):
            with self.subTest(missing=missing):
                world = BackfillWorld(self)
                still, video = world.phone_live()
                if missing:
                    world.opened.execute(delete(ImmichAsset).where(ImmichAsset.asset_id == video.id))
                else:
                    world.opened.execute(update(ImmichAsset).where(ImmichAsset.asset_id == video.id).values(status="waiting"))
                world.opened.commit()
                world.fake.state.requests.clear()
                self.assertEqual(world.backfill().mapped, 0)
                self.assertEqual((world.fake.requests(), world.count(ManagedAssetVersion)), ([], 0))
                expected = {"live_partial": [still.name]}
                if missing:
                    expected["not_in_immich"] = [video.name]
                else:
                    expected["live_partial"].append(video.name)
                self.assertEqual(world.report(), expected)

    def test_a_phone_live_photo_with_a_changed_immich_half_does_not_map_either_member(self):
        world = BackfillWorld(self)
        still, video = world.phone_live()
        video.data += b"changed"
        self.assertEqual(world.backfill().mapped, 0)
        self.assertEqual((world.report(), world.uploads(), world.count(ManagedAssetVersion)), ({"changed": [still.name, video.name]}, [], 0))

    def test_a_phone_live_photo_whose_owner_changes_after_the_read_back_is_not_mapped(self):
        world = BackfillWorld(self)
        _, video = world.phone_live()

        def changed_owner(method, path, slug):
            if path.startswith(f"/api/assets/{video.id}/original"):
                with world.engine.begin() as connection:
                    connection.execute(update(Person).where(Person.id == world.ids["jo"]).values(immich_user_id=str(uuid.uuid4())))
            return None

        world.fake.state.intercept = changed_owner
        self.assertEqual(world.backfill().mapped, 0)
        self.assertEqual((world.report(), world.uploads(), world.count(ManagedAssetVersion)), ({}, [], 0))

    def test_pixel_copies_left_unconverted_are_converted_on_a_later_run_without_another_upload(self):
        world = BackfillWorld.seeded_world(self)
        phone = world.item(f"jo/originals/{PHONE}")
        removal = DuplicateRemoval(person_id=world.ids["jo"], kept_item_id=world.google_only_item("IMG_5001.JPG").id, removed_item_id=phone.id,
                                   kept_path="jo/google-only/kept.jpg", kept_sha1="b" * 40, removed_path=phone.path, removed_sha1=phone.sha1,
                                   removed_source="phone", rule="takeout_better", tier=2, state="pending", created_at=NOW)
        for pending, references, reason in ((True, 0, "pixel_refused"), (False, 1, None)):
            with self.subTest(pending=pending):
                if pending:
                    world.opened.add(removal)
                elif removal.id is not None:
                    removal.state = "refused"
                world.opened.commit()
                uploads = len(world.uploads())
                world.backfill()
                world.opened.expire_all()
                self.assertEqual(len(world.opened.execute(select(ManagedPixelSource.id)).all()), references)
                self.assertEqual(world.opened.execute(select(ManagedBackfillItem.outcome, ManagedBackfillItem.reason)
                                                      .where(ManagedBackfillItem.item_id == phone.id)).one(), ("mapped", reason))
                if not pending:
                    self.assertEqual(len(world.uploads()), uploads)

    def test_a_live_photo_half_whose_companion_matched_a_phone_original_is_listed_and_not_uploaded(self):
        world = BackfillWorld(self)

        def one_half_each(builder):
            still = builder.image_bytes(".HEIC")
            world.original("jo", "IMG_3002.HEIC", still)
            builder.photo("IMG_3002.HEIC", data=still, part=0)
            builder.add("IMG_3002.MOV", builder.video_bytes(), "Photos from 2019", 0, "json", None, None, "")
            builder.manifest.live_pairs["IMG_3002.MOV"] = "IMG_3002.HEIC"
            video = builder.video_bytes()
            world.original("jo", "IMG_3003.MOV", video)
            builder.photo("IMG_3003.JPG", part=0)
            builder.add("IMG_3003.MOV", video, "Photos from 2019", 0, "json", None, None, "")
            builder.manifest.live_pairs["IMG_3003.MOV"] = "IMG_3003.JPG"
        world.run_managed(one_half_each, parts=1)
        placed = sorted(PurePosixPath(path).name for path in world.opened.execute(select(MediaItem.path).where(MediaItem.path.startswith("jo/google-only/"),
                                                                                                                 MediaItem.source == "takeout")).scalars())
        self.assertEqual(placed, ["IMG_3002.MOV", "IMG_3003.JPG"])
        world.backfill()
        self.assertEqual((world.report(), world.uploads()), ({"live_partial": ["IMG_3002.MOV", "IMG_3003.JPG"]}, []))

    def test_settled_items_do_not_rescan_for_live_photo_companions(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        with mock.patch.object(backfill, "live_halves", wraps=backfill.live_halves) as scanned:
            world.backfill()
            world.backfill()
        self.assertEqual(scanned.call_count, 1)

    def test_companions_are_found_by_index_lookups_not_by_comparing_every_pair(self):
        world = BackfillWorld(self)
        items = [MediaItem(id=number, person_id=world.ids["jo"], source="takeout", path=f"jo/google-only/2019/07/IMG_{number:05d}.JPG", sha1="a" * 40,
                           bytes=1, captured_utc=1_500_000_000.0 + number * 10, sidecar_from_still=False, indexed_at=NOW) for number in range(1, 4001)]
        items.append(MediaItem(id=5000, person_id=world.ids["jo"], source="takeout", path="jo/google-only/2019/07/IMG_00007.MOV", sha1="b" * 40, bytes=1,
                               captured_utc=None, sidecar_from_still=False, indexed_at=NOW))
        items.append(MediaItem(id=5001, person_id=world.ids["jo"], source="takeout", path="jo/google-only/2019/07/CLIP_9.MOV", sha1="c" * 40, bytes=1,
                               captured_utc=1_500_000_000.0 + 90.4, sidecar_from_still=False, indexed_at=NOW))
        items[10].export_id = 77
        index = backfill.Companions()
        index.add(("ledger", 77), PurePosixPath("Takeout/Google Photos/Photos from 2017/CLIP_11.MOV"), items[10].captured_utc + 0.3)
        halves = backfill.live_halves(world.opened, world.jo(), items, items, index)
        self.assertEqual(halves, {7, 5000, 9, 5001, 11})
        self.assertLessEqual(index.lookups, 5 * len(items))

    def test_the_scheduled_pixel_job_places_a_backfilled_copy_with_the_same_key_and_only_reads(self):
        world = BackfillWorld.seeded_world(self)
        world.backfill()
        world.fake.state.requests.clear()
        readers = jobs.pixel_readers(world.settings)
        tended = pixel_folder.tend(world.opened, world.photos, pixel_folder.DEFAULT_CAP_BYTES, NOW + 300, readers, every_pixel(world.opened))
        self.assertEqual((tended.placed, tended.blocked), (1, 0))
        phone = world.item(f"jo/originals/{PHONE}")
        self.assertEqual(world.opened.execute(select(PixelCopy.state).where(PixelCopy.item_id == phone.id)).scalar_one(), "placed")
        self.assertEqual({method for method, _ in world.fake.requests()}, {"GET"})

    def test_a_photo_of_an_export_still_being_imported_waits_for_its_last_part(self):
        world = BackfillWorld(self)

        def split_pair(builder):
            builder.photo("IMG_3005.JPG", part=0)
            builder.add("IMG_3005.MOV", builder.video_bytes(), "Photos from 2019", 1, "json", None, None, "")
            builder.manifest.live_pairs["IMG_3005.MOV"] = "IMG_3005.JPG"
        export = world.create(split_pair, parts=2)
        world.ingest(export, 1)
        world.backfill()
        self.assertEqual((world.report(), world.uploads(), world.count(ManagedBackfillItem)), ({}, [], 0))
        world.ingest(export, 2)
        world.finish(export)
        world.backfill(at=NOW + 200)
        self.assertEqual((world.report(), len(world.uploads())), ({}, 2))
        video, still = world.fake.state.assets
        self.assertEqual((still.name, still.live_video_id, video.visibility), ("IMG_3005.JPG", video.id, "hidden"))

    def test_retries_rotate_so_every_waiting_photo_is_tried_again(self):
        world = BackfillWorld(self)
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        rows = [MediaItem(person_id=jo.id, source="takeout", path=f"jo/google-only/2030/01/IMG_{number:04d}.JPG", sha1=f"{number:040x}", bytes=1,
                          sidecar_from_still=False, indexed_at=NOW) for number in range(1, 61)]
        world.opened.add_all(rows)
        world.opened.flush()
        world.opened.add_all(ManagedBackfillItem(person_id=jo.id, item_id=row.id, outcome="exception", reason="pending", checked_at=NOW, since=NOW) for row in rows)
        world.opened.commit()
        for at in (NOW + 10, NOW + 20):
            backfill.run_person(world.opened, world.settings, world.photos, world.jo(), at, tools=NO_PAUSE, limit=50)
        world.opened.expire_all()
        checked = world.opened.execute(select(ManagedBackfillItem.checked_at, ManagedBackfillItem.reason)).all()
        self.assertEqual((len(checked), min(at for at, _ in checked), {reason for _, reason in checked}), (60, NOW + 10, {"pending"}))

    def test_the_default_batch_is_the_named_constant(self):
        self.assertEqual((backfill.BATCH, inspect.signature(backfill.run_person).parameters["limit"].default), (1000, backfill.BATCH))

    def test_a_run_takes_at_most_the_batch_of_items(self):
        world = BackfillWorld(self)
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        rows = [MediaItem(person_id=jo.id, source="takeout", path=f"jo/google-only/2030/01/IMG_{number:04d}.JPG", sha1=f"{number:040x}", bytes=1,
                          sidecar_from_still=False, indexed_at=NOW) for number in range(1, backfill.BATCH + 11)]
        world.opened.add_all(rows)
        world.opened.commit()
        taken: list[int] = []
        with mock.patch.object(backfill.Backfill, "takeout", lambda self, item: taken.append(item.id)):
            backfill.run_person(world.opened, world.settings, world.photos, world.jo(), NOW + 10, tools=NO_PAUSE)
            self.assertEqual(len(taken), backfill.BATCH)
            taken.clear()
            backfill.run_person(world.opened, world.settings, world.photos, world.jo(), NOW + 20, tools=NO_PAUSE, limit=7)
            self.assertEqual(len(taken), 7)

    def test_running_again_uploads_nothing_more(self):
        world = BackfillWorld.seeded_world(self)
        world.backfill()
        uploads, rows = len(world.uploads()), world.count(ManagedImportReceipt)
        second = world.backfill()
        self.assertEqual((len(world.uploads()), world.count(ManagedImportReceipt), second.mapped), (uploads, rows, 0))

    def test_a_crash_after_the_upload_resumes_from_the_receipt_without_a_second_upload(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        real = managed_metadata.verify_metadata

        def crash(*args, **kwargs):
            raise Crash()
        with mock.patch.object(managed_metadata, "verify_metadata", crash), self.assertRaises(Crash):
            world.backfill()
        world.opened.rollback()
        self.assertEqual(world.opened.execute(select(ManagedImportReceipt.state)).scalars().all(), ["bytes_verified"])
        with mock.patch.object(managed_metadata, "verify_metadata", real):
            world.backfill()
        self.assertEqual(world.opened.execute(select(ManagedImportReceipt.state)).scalars().all(), ["committed"])
        self.assertEqual((len(world.uploads()), len(world.fake.state.assets)), (1, 1))

    def test_a_lost_upload_answer_is_recovered_by_checksum_and_not_sent_twice(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        world.fake.state.lose_uploads = 1
        world.backfill()
        self.assertEqual(world.opened.execute(select(ManagedImportReceipt.state)).scalars().all(), ["committed"])
        self.assertEqual(len(world.fake.state.assets), 1)

    def test_a_photo_whose_immich_copy_is_unusable_is_held_with_its_kind_and_is_not_read_again_by_the_next_run(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        item = world.google_only_item("IMG_5001.JPG")
        offline = FakeAsset(str(uuid.uuid4()), OWNER, world.data(item), name="IMG_9001.JPG", exif=world.extracted(item), offline=True)
        world.fake.add_asset(offline)
        world.backfill()
        row = world.opened.execute(select(ManagedImportReceipt)).scalar_one()
        self.assertEqual((row.state, row.metadata_hold, json.loads(str(row.hold_facts))), ("returned", "unusable", {"kind": "offline"}))
        self.assertEqual(world.report(), {"unusable": ["IMG_5001.JPG"]})
        offline.offline = False
        seen = len(world.fake.requests())
        world.backfill(at=NOW + 200)
        self.assertEqual(len(world.fake.requests()), seen)
        self.assertEqual(world.report(), {"unusable": ["IMG_5001.JPG"]})
        self.assertEqual(world.opened.execute(select(ManagedImportReceipt.state, ManagedImportReceipt.metadata_hold)).one(), ("returned", "unusable"))

    def outcome(self, world, item):
        world.opened.expire_all()
        return world.opened.execute(select(ManagedBackfillItem.outcome, ManagedBackfillItem.reason, ManagedBackfillItem.version_id)
                                    .where(ManagedBackfillItem.item_id == item.id)).one()

    def test_a_photo_whose_immich_copy_is_in_immichs_trash_is_declined_not_listed_not_left_and_never_sent_again(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        item = world.google_only_item("IMG_5001.JPG")
        trashed = FakeAsset(str(uuid.uuid4()), OWNER, world.data(item), name="IMG_9001.JPG", exif=world.extracted(item), trashed=True)
        world.fake.add_asset(trashed)
        before = world.library()
        with no_leaks(self, KEY, SECRET, "IMG_5001", world.fake.url):
            summary = world.backfill()
        row = world.opened.execute(select(ManagedImportReceipt)).scalar_one()
        self.assertEqual((row.state, row.metadata_hold, json.loads(str(row.hold_facts)), row.asset_id), ("returned", "declined", {"kind": "trashed"}, trashed.id))
        self.assertEqual((world.report(), dict(summary.exceptions), summary.declined, summary.mapped), ({}, {}, 1, 0))
        self.assertEqual(self.outcome(world, item), ("declined", None, None))
        progress = managed_backfill_command.progress(world.opened, world.jo())
        self.assertEqual((progress.left, progress.exceptions, progress.declined), (0, (), 1))
        self.assertIn("Declined (in Immich's trash, not sent again): 1", managed_backfill_command.status_lines(world.opened, world.jo(), NOW + 200))
        self.assertEqual([alert.key for alert in world.opened.scalars(select(Alert)) if alert.key.startswith("managed:")], [])
        seen = len(world.fake.requests())
        world.backfill(at=NOW + 200)
        world.backfill(at=NOW + 300)
        self.assertEqual((len(world.fake.requests()), world.uploads(), self.outcome(world, item)), (seen, [("POST", "/api/assets")], ("declined", None, None)))
        self.assertEqual((world.library(), trashed.trashed, len(world.fake.state.assets)), (before, True, 1))
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])

    def test_a_phone_original_in_immichs_trash_is_declined_and_one_offline_or_in_an_external_library_stays_listed(self):
        for name, change, expected in (("trashed", {"trashed": True}, ("declined", None, None)), ("offline", {"offline": True}, ("exception", "unusable", None)),
                                       ("external", {"library_id": str(uuid.uuid4())}, ("exception", "unusable", None))):
            with self.subTest(name):
                world = BackfillWorld(self)
                world.original("jo", PHONE, world.scratch_jpeg("phone.jpg", colour=(30, 60, 90), **MOMENT))
                world.index_all()
                phone = world.item(f"jo/originals/{PHONE}")
                asset = FakeAsset(str(uuid.uuid4()), OWNER, world.data(phone), name="IMG_7001.JPG", **change)
                world.fake.add_asset(asset)
                world.opened.add(ImmichAsset(person_id=world.ids["jo"], asset_id=asset.id, kind="photo", status="stored", sha1=phone.sha1, original_item_id=phone.id,
                                             seen_at=NOW))
                world.opened.commit()
                before = world.library()
                summary = world.backfill()
                self.assertEqual(self.outcome(world, phone), expected)
                self.assertEqual((summary.declined, dict(summary.exceptions)), (1, {}) if name == "trashed" else (0, {"unusable": 1}))
                self.assertEqual(world.report(), {} if name == "trashed" else {"unusable": ["IMG_7001.JPG"]})
                self.assertEqual((world.library(), world.uploads(), world.count(ManagedAssetVersion)), (before, [], 0))

    def test_a_photo_left_unusable_by_an_earlier_version_is_checked_once_more_and_declined_only_when_in_immichs_trash(self):
        for name, change, expected in (("trashed", {"trashed": True}, ("declined", None, None)), ("offline", {"offline": True}, ("exception", "unusable", None))):
            with self.subTest(name):
                world = BackfillWorld(self)
                world.original("jo", PHONE, world.scratch_jpeg("phone.jpg", colour=(30, 60, 90), **MOMENT))
                world.index_all()
                phone = world.item(f"jo/originals/{PHONE}")
                asset = FakeAsset(str(uuid.uuid4()), OWNER, world.data(phone), name="IMG_7001.JPG", **change)
                world.fake.add_asset(asset)
                world.opened.add(ImmichAsset(person_id=world.ids["jo"], asset_id=asset.id, kind="photo", status="stored", sha1=phone.sha1, original_item_id=phone.id,
                                             seen_at=NOW))
                world.opened.add(ManagedBackfillItem(person_id=world.ids["jo"], item_id=phone.id, outcome="exception", reason=backfill.UNUSABLE_RECHECK,
                                                     checked_at=NOW - 3 * 86400, since=NOW - 3 * 86400))
                world.opened.commit()
                self.assertEqual(managed_backfill_command.progress(world.opened, world.jo()).left, 1)
                world.backfill()
                self.assertEqual(self.outcome(world, phone), expected)
                self.assertEqual(managed_backfill_command.progress(world.opened, world.jo()).left, 0)
                self.assertEqual([alert.key for alert in world.opened.scalars(select(Alert)) if ":stuck:" in alert.key], [])
                seen = len(world.fake.requests())
                world.backfill(at=NOW + 200)
                self.assertEqual((len(world.fake.requests()), self.outcome(world, phone)), (seen, expected))

    def test_a_duplicate_whose_immich_copy_lacks_googles_details_is_decided_by_the_backfill_that_holds_it(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        item = world.google_only_item("IMG_5001.JPG")
        asset = FakeAsset(str(uuid.uuid4()), OWNER, world.data(item), name="IMG_5001.JPG", exif=extract(world.data(item), None))
        world.fake.add_asset(asset)
        before = world.library()
        with no_leaks(self, KEY, SECRET, "IMG_5001", "A made-up quay", world.fake.url):
            world.backfill()
        receipt = world.opened.execute(select(ManagedImportReceipt)).scalar_one()
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.upload_outcome), ("bytes_verified", "not_enriched", "duplicate"))
        decided = world.opened.execute(select(ManagedHoldResolution.hold, ManagedHoldResolution.action, ManagedHoldResolution.state,
                                              ManagedHoldResolution.decided_by_person_id, ManagedHoldResolution.decided_at)).all()
        self.assertEqual([row[:4] for row in decided], [("not_enriched", decided[0][1], "recorded", None)])
        self.assertIn(decided[0][1], hold_automatic.DECISIONS)
        self.assertEqual(decided[0][4], receipt.updated_at)
        self.assertEqual((hold_automatic.due(world.opened), holds.listing(world.opened, None, "backfill", None, NOW)), ([], ([], 0)))
        with mock.patch.object(hold_readback.time, "sleep"):
            finish_export.finish_ready(world.opened, world.settings, NOW + 150, world.tools)
        summary = world.backfill(at=NOW + 200)
        self.assertEqual((world.report(), summary.mapped, self.outcome(world, item)[0]), ({}, 1, "mapped"))
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])
        self.assertEqual((world.library(), world.uploads(), asset.exif, asset.sidecar, asset.trashed), (before, [], extract(world.data(item), None), None, False))

    def test_a_whole_existing_live_photo_that_lacks_googles_details_has_each_half_decided_by_the_backfill_that_holds_it(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        still_item, video_item = (world.google_only_item(name) for name in ("IMG_3001.HEIC", "IMG_3001.MOV"))
        video = FakeAsset(str(uuid.uuid4()), OWNER, world.data(video_item), name="IMG_3001.MOV", kind="VIDEO", visibility="hidden",
                          exif=extract(world.data(video_item), None))
        still = FakeAsset(str(uuid.uuid4()), OWNER, world.data(still_item), name="IMG_3001.HEIC", live_video_id=video.id, exif=extract(world.data(still_item), None))
        world.fake.add_asset(video)
        world.fake.add_asset(still)
        before = world.library()

        def decided():
            world.opened.expire_all()
            rows = world.opened.execute(select(ManagedImportReceipt.resource_key, ManagedHoldResolution.state, ManagedHoldResolution.decided_by_person_id)
                                        .join(ManagedHoldResolution, ManagedHoldResolution.receipt_id == ManagedImportReceipt.id)).all()
            return {key: (state, by) for key, state, by in rows}

        video_key, still_key = f"media-item:{video_item.id}", f"media-item:{still_item.id}"
        world.backfill()
        self.assertEqual((decided(), hold_automatic.due(world.opened)), ({video_key: ("recorded", None)}, []))
        with mock.patch.object(hold_readback.time, "sleep"):
            finish_export.finish_ready(world.opened, world.settings, NOW + 150, world.tools)
            world.backfill(at=NOW + 200)
            self.assertEqual(decided()[still_key], ("recorded", None))
            finish_export.finish_ready(world.opened, world.settings, NOW + 300, world.tools)
        summary = world.backfill(at=NOW + 400)
        self.assertEqual((summary.mapped, world.report()), (2, {}))
        self.assertEqual(decided(), {video_key: ("applied", None), still_key: ("applied", None)})
        self.assertEqual((world.uploads(), world.library(), still.live_video_id, video.visibility, len(world.fake.state.assets)), ([], before, video.id, "hidden", 2))
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])

    def test_a_duplicate_whose_immich_copy_lacks_googles_details_is_accepted_by_the_import_tick_and_mapped_by_the_next_run(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        item = world.google_only_item("IMG_5001.JPG")
        asset = FakeAsset(str(uuid.uuid4()), OWNER, world.data(item), name="IMG_5001.JPG", exif=extract(world.data(item), None))
        world.fake.add_asset(asset)
        before = world.library()
        with mock.patch.object(hold_automatic, "record", return_value=0), mock.patch.object(hold_automatic, "on_finding", return_value=0):
            world.backfill()
        self.assertEqual(world.report(), {"not_enriched": ["IMG_5001.JPG"]})
        receipt = world.opened.execute(select(ManagedImportReceipt)).scalar_one()
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.upload_outcome), ("bytes_verified", "not_enriched", "duplicate"))
        differs = sorted(json.loads(str(receipt.hold_facts))["differs"])
        with mock.patch.object(hold_readback.time, "sleep"), no_leaks(self, KEY, SECRET, "IMG_5001", "A made-up quay", world.fake.url):
            finish_export.finish_ready(world.opened, world.settings, NOW + 150, world.tools)
        world.opened.expire_all()
        receipt = world.opened.get(ManagedImportReceipt, receipt.id)
        self.assertEqual((receipt.state, receipt.metadata_hold), ("committed", None))
        gap = world.opened.execute(select(ManagedEnrichmentGap)).scalar_one()
        self.assertEqual((gap.receipt_id, gap.person_id, gap.asset_id, json.loads(gap.differs)), (receipt.id, world.ids["jo"], asset.id, differs))
        self.assertEqual(self.outcome(world, item), ("exception", "pending", None))
        summary = world.backfill(at=NOW + 200)
        version = world.opened.execute(select(ManagedAssetVersion).where(ManagedAssetVersion.asset_id == asset.id)).scalar_one()
        self.assertEqual((world.report(), summary.mapped, self.outcome(world, item)), ({}, 1, ("mapped", None, version.id)))
        self.assertEqual(managed_backfill_command.progress(world.opened, world.jo()).left, 0)
        self.assertEqual((world.library(), world.uploads(), asset.exif, asset.sidecar), (before, [], extract(world.data(item), None), None))

    def test_nothing_is_backfilled_without_the_persons_own_opt_in(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        jo = world.jo()
        jo.managed_imports = "on"
        world.opened.commit()
        summary = world.backfill(opt_in=None)
        self.assertEqual((summary.mapped, world.uploads(), world.count(ManagedImportIntent), world.count(ManagedBackfillItem)), (0, [], 0, 0))

    def test_an_immich_outage_leaves_the_photo_pending_and_it_is_tried_again(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        world.fake.mode("500")
        world.backfill()
        self.assertEqual((world.report(), world.fake.state.assets), ({"pending": ["IMG_5001.JPG"]}, []))
        world.fake.mode("ok")
        self.assertEqual(world.backfill().mapped, 1)
        self.assertEqual(world.report(), {})

    def test_a_file_that_is_gone_a_link_or_unreadable_is_listed_and_not_uploaded(self):
        cases = {"gone": ("missing", lambda path: path.unlink()), "a link": ("missing", lambda path: (path.unlink(), path.symlink_to(path.with_name("x.JPG")))),
                 "unreadable": ("unreadable", None)}
        for name, (reason, change) in cases.items():
            with self.subTest(name):
                world = BackfillWorld.ran(self, single_photo, 1)[0]
                path = world.root / world.google_only_item("IMG_5001.JPG").path
                if change is not None:
                    change(path)
                tools = backfill.Tools(read=lambda found: {key: {"Error": "File format error"} for key in found}, pause=lambda seconds: None)
                world.backfill(tools=tools if change is None else NO_PAUSE)
                self.assertEqual((world.report(), world.uploads()), ({reason: ["IMG_5001.JPG"]}, []))

    def test_a_transient_read_or_exiftool_error_stays_pending_is_retried_and_alerts_after_a_day(self):
        def timed_out(found):
            raise exiftool.TimedOut("exiftool took too long to read the files")
        failures = {"read error": (mock.patch.object(backfill.paths, "open_library_file", side_effect=PermissionError(13, "Permission denied")), NO_PAUSE),
                    "exiftool timeout": (mock.patch.object(backfill, "sha1_of", backfill.sha1_of), backfill.Tools(read=timed_out, pause=lambda seconds: None))}
        for name, (patched, tools) in failures.items():
            with self.subTest(name):
                world = BackfillWorld.ran(self, single_photo, 1)[0]
                with patched:
                    world.backfill(tools=tools)
                    world.backfill(tools=tools, at=NOW + 2 * 86400)
                self.assertEqual((world.report(), world.uploads()), ({"pending": ["IMG_5001.JPG"]}, []))
                stuck = world.opened.execute(select(Alert).where(Alert.key.contains(":stuck:"))).scalar_one()
                self.assertIn("1 photo of jo could not be backfilled", stuck.message)
                self.assertEqual(world.backfill(at=NOW + 3 * 86400).mapped, 1)
                self.assertEqual(world.report(), {})

    def test_a_folder_or_photo_root_that_is_not_there_leaves_the_photo_pending_until_it_is_back(self):
        for name, folder in (("person folder", ("jo",)), ("photo root", ())):
            with self.subTest(name):
                world = BackfillWorld.ran(self, single_photo, 1)[0]
                gone = world.root.joinpath(*folder)
                aside = gone.with_name(f"{gone.name}-unmounted")
                gone.rename(aside)
                if not folder:
                    gone.mkdir()
                world.backfill()
                self.assertEqual((world.report(), world.uploads()), ({"pending": ["IMG_5001.JPG"]}, []))
                if not folder:
                    gone.rmdir()
                aside.rename(gone)
                self.assertEqual(world.backfill(at=NOW + 200).mapped, 1)
                self.assertEqual(world.report(), {})

    def test_a_photo_taken_back_while_the_run_reads_it_is_left_alone_and_the_run_goes_on(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        item_id, real = world.google_only_item("IMG_5001.JPG").id, backfill.sha1_of

        def taken_back(handle):
            with world.engine.begin() as connection:
                connection.execute(delete(MediaItem).where(MediaItem.id == item_id))
            return real(handle)
        with mock.patch.object(backfill, "sha1_of", taken_back):
            summary = world.backfill()
        self.assertEqual((dict(summary.exceptions), world.uploads(), world.count(ManagedBackfillItem), world.count(ManagedImportReceipt)), ({}, [], 0, 0))

    def test_an_exception_for_a_photo_taken_back_before_it_is_written_is_neither_counted_nor_alerted(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        item_id = world.google_only_item("IMG_5001.JPG").id

        def taken_back(*args):
            with world.engine.begin() as connection:
                connection.execute(delete(MediaItem).where(MediaItem.id == item_id))
            return {item_id}
        with mock.patch.object(backfill, "live_halves", taken_back):
            summary = world.backfill()
        self.assertEqual((dict(summary.exceptions), world.count(ManagedBackfillItem)), ({}, 0))
        self.assertEqual(world.opened.execute(select(Alert.id).where(Alert.key.startswith("managed:backfill:"))).all(), [])

    def test_an_exception_recorded_for_another_person_does_not_settle_the_photo_for_its_owner(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        item = world.google_only_item("IMG_5001.JPG")
        world.opened.add(ManagedBackfillItem(person_id=world.ids["sam"], item_id=item.id, outcome="exception", reason="same_shot", checked_at=NOW, since=NOW))
        world.opened.commit()
        self.assertEqual(world.backfill().mapped, 1)
        world.opened.expire_all()
        self.assertEqual(world.opened.execute(select(ManagedBackfillItem.person_id, ManagedBackfillItem.outcome)).one(), (world.ids["jo"], "mapped"))

    def test_an_edited_copy_beside_a_different_byte_asset_is_uploaded_like_any_other_whatever_became_of_its_original(self):
        for evidence in ("decision", "ledger", "library name"):
            for phone in (False, True):
                with self.subTest(evidence=evidence, phone=phone):
                    world = BackfillWorld.ran(self, single_photo, 1)[0]
                    item = world.google_only_item("IMG_5001.JPG")
                    if evidence == "decision":
                        world.opened.execute(update(DedupeDecision).where(DedupeDecision.takeout_item_id == item.id)
                                             .values(source_path="Takeout/Google Photos/Photos from 2019/IMG_5001-edited.JPG"))
                    elif evidence == "ledger":
                        world.opened.execute(update(TakeoutEntry).where(TakeoutEntry.item_id == item.id).values(is_edited=True, edited_of="IMG_5000.JPG"))
                    else:
                        moved = str(PurePosixPath(item.path).with_name("IMG_5001-edited.JPG"))
                        (world.root / item.path).rename(world.root / moved)
                        world.opened.execute(update(MediaItem).where(MediaItem.id == item.id).values(path=moved))
                    world.opened.commit()
                    if phone:
                        world.original("jo", "IMG_8001.JPG", world.scratch_jpeg("unrelated.jpg", colour=(1, 2, 3)))
                        world.index_all()
                    world.same_instant(item, 0.2)
                    world.backfill()
                    self.assertEqual((world.report(), len(world.uploads()), world.count(ManagedSameShotHold)), ({}, 1, 0))

    def test_an_edited_copy_with_no_different_byte_asset_in_immich_is_uploaded_like_any_other(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        item = world.google_only_item("IMG_5001.JPG")
        world.opened.execute(update(TakeoutEntry).where(TakeoutEntry.item_id == item.id).values(is_edited=True, edited_of="IMG_5000.JPG"))
        world.opened.commit()
        self.assertEqual(world.backfill().mapped, 1)
        self.assertEqual((world.report(), len(world.uploads()), world.count(ManagedSameShotHold)), ({}, 1, 0))

    def test_a_photo_of_a_failed_or_expired_export_is_listed_and_backfilled_once_the_export_is_imported(self):
        for status in ("failed", "expired"):
            with self.subTest(status=status):
                world, export = BackfillWorld.ran(self, single_photo, 1)
                world.opened.execute(update(Export).where(Export.id == export.id).values(status=status))
                world.opened.commit()
                world.backfill()
                self.assertEqual((world.report(), world.uploads()), ({"export_unfinished": ["IMG_5001.JPG"]}, []))
                world.opened.execute(update(Export).where(Export.id == export.id).values(status="imported"))
                world.opened.commit()
                self.assertEqual(world.backfill(at=NOW + 200).mapped, 1)
                self.assertEqual(world.report(), {})

    def test_a_photo_whose_export_stays_failed_or_expired_is_not_left_or_read_again_until_the_export_changes(self):
        for status in ("failed", "expired"):
            with self.subTest(status=status):
                world, export = BackfillWorld.ran(self, single_photo, 1)
                left = lambda world=world: world.opened.scalars(select(MediaItem.id).where(*backfill.left_to_do(world.jo()))).all()
                world.opened.execute(update(Export).where(Export.id == export.id).values(status=status))
                world.opened.commit()
                self.assertEqual(len(left()), 1)
                world.backfill()
                self.assertEqual((left(), world.report()), ([], {"export_unfinished": ["IMG_5001.JPG"]}))
                self.assertEqual(world.backfill(at=NOW + 200).handled, 0)
                self.assertEqual(world.report(), {"export_unfinished": ["IMG_5001.JPG"]})
                world.opened.execute(update(Export).where(Export.id == export.id).values(status="importing"))
                world.opened.commit()
                self.assertEqual(left(), [])
                world.opened.execute(update(Export).where(Export.id == export.id).values(status="imported"))
                world.opened.commit()
                self.assertEqual(len(left()), 1)
                self.assertEqual(world.backfill(at=NOW + 300).mapped, 1)
                self.assertEqual((left(), world.report()), ([], {}))

    def test_the_batch_logs_its_exceptions_by_reason_and_what_was_left_before_and_after(self):
        world, export = BackfillWorld.ran(self, single_photo, 1)
        world.opened.execute(update(Export).where(Export.id == export.id).values(status="expired"))
        world.opened.commit()
        with no_leaks(self, "IMG_5001.JPG", KEY, SECRET), mock.patch.object(backfill.monitoring, "log", wraps=backfill.monitoring.log) as logged:
            world.backfill()
        lines = {call.args[0]: call.kwargs for call in logged.call_args_list}
        self.assertEqual(lines["backfill batch started"], {"person": world.ids["jo"], "limit": backfill.BATCH})
        self.assertEqual(lines["backfill exceptions"], {"person": world.ids["jo"], "export_unfinished": 1})
        self.assertEqual((lines["backfill batch"]["left_before"], lines["backfill batch"]["left_after"]), (1, 0))

    def test_the_heartbeat_is_told_which_persons_batch_runs(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        seen = []
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        world.opened.commit()
        backfill.run_all(world.opened, world.settings, world.photos, NOW + 100, tools=NO_PAUSE, doing=lambda name, person: seen.append((name, person)))
        self.assertEqual(seen, [("backfill", world.ids["jo"])])

    def test_an_export_retried_while_the_run_decides_is_not_uploaded_from(self):
        world, export = BackfillWorld.ran(self, single_photo, 1)
        world.opened.execute(update(Export).where(Export.id == export.id).values(status="failed"))
        world.opened.commit()
        real = backfill.live_halves

        def retried(*args):
            with world.engine.begin() as connection:
                connection.execute(update(Export).where(Export.id == export.id).values(status="downloading"))
            return real(*args)
        with mock.patch.object(backfill, "live_halves", retried):
            world.backfill()
        self.assertEqual((world.uploads(), world.count(ManagedImportReceipt)), ([], 0))
        rows = world.opened.execute(select(ManagedBackfillItem.outcome, ManagedBackfillItem.reason, ManagedBackfillItem.version_id,
                                           ManagedBackfillItem.receipt_id)).tuples().all()
        self.assertEqual(rows, [("exception", "export_unfinished", None, None)])
        self.assertEqual(world.report(), {"export_unfinished": ["IMG_5001.JPG"]})

    def test_an_export_retried_after_the_run_read_it_as_imported_is_refused_under_the_write_lock(self):
        world, export = BackfillWorld.ran(self, single_photo, 1)
        real = backfill.sha1_of

        def retried(handle):
            with world.engine.begin() as connection:
                connection.execute(update(Export).where(Export.id == export.id).values(status="importing", stage="unpacked"))
            return real(handle)
        with mock.patch.object(backfill, "sha1_of", retried):
            world.backfill()
        self.assertEqual((world.uploads(), world.count(ManagedImportReceipt), world.count(ManagedBackfillItem), world.report()), ([], 0, 0, {}))
        world.opened.execute(update(Export).where(Export.id == export.id).values(status="imported"))
        world.opened.commit()
        self.assertEqual(world.backfill(at=NOW + 200).mapped, 1)
        self.assertEqual((world.count(ManagedImportReceipt), world.report()), (1, {}))

    def test_an_export_imported_after_the_run_read_its_ledger_waits_for_the_next_run(self):
        world, export = BackfillWorld.ran(self, single_photo, 1)
        world.opened.execute(update(Export).where(Export.id == export.id).values(status="failed"))
        world.opened.commit()
        real = backfill.live_halves

        def imported_meanwhile(*args):
            found = real(*args)
            with world.engine.begin() as connection:
                connection.execute(update(Export).where(Export.id == export.id).values(status="imported"))
            return found
        with mock.patch.object(backfill, "live_halves", imported_meanwhile):
            world.backfill()
        self.assertEqual((world.report(), world.uploads()), ({"export_unfinished": ["IMG_5001.JPG"]}, []))
        self.assertEqual(world.backfill(at=NOW + 200).mapped, 1)

    def test_a_changed_file_is_reported_and_not_uploaded(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        item = world.google_only_item("IMG_5001.JPG")
        world.opened.execute(update(MediaItem).where(MediaItem.id == item.id).values(sha1="f" * 40))
        world.opened.commit()
        world.backfill()
        self.assertEqual((world.report(), world.uploads()), ({"changed": ["IMG_5001.JPG"]}, []))


class LivePairSameShotTests(unittest.TestCase):
    def pair(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        return world, world.google_only_item("IMG_3001.HEIC"), world.google_only_item("IMG_3001.MOV")

    def phone_twin(self, world, still):
        world.opened.execute(update(MediaItem).where(MediaItem.id == still.id).values(captured_utc=1567578615.0, make="Apple", model="iPhone 11", width=64, height=48))
        world.opened.add(MediaItem(person_id=still.person_id, source="phone", path="jo/originals/immich/2024/IMG_8001.HEIC", sha1="e" * 40, bytes=999, captured_utc=1567578615.0,
                                   make="Apple", model="iPhone 11", width=64, height=48, indexed_at=NOW))
        world.opened.commit()
        twin = world.item("jo/originals/immich/2024/IMG_8001.HEIC")
        self.assertTrue(dedupe.same_shot(dedupe.shot_of(world.opened.get(MediaItem, still.id)), dedupe.shot_of(twin)))

    def assert_uploaded_once_as_a_linked_compound(self, world, still, listed=None):
        summary = world.backfill()
        self.assertEqual((summary.mapped, world.report(), world.count(ManagedSameShotHold)), (2, listed or {}, 0))
        self.assertEqual(len(world.uploads()), 2)
        video_asset = next(asset for asset in world.fake.state.assets if asset.kind == "VIDEO")
        still_asset = next(asset for asset in world.fake.state.assets if asset.kind != "VIDEO")
        self.assertEqual((still_asset.live_video_id, video_asset.visibility), (video_asset.id, "hidden"))
        compound = world.opened.execute(select(ManagedCompound)).scalar_one()
        self.assertEqual((compound.committed_at, compound.hold, compound.compound_key), (NOW + 100, None, f"backfill-live:{still.id}"))
        self.assertEqual(world.count(ManagedCompound), 1)
        self.assertEqual((world.backfill(at=NOW + 200).mapped, len(world.uploads()), world.count(ManagedSameShotHold)), (0, 2, 0))
        self.assertFalse([row for row in world.opened.execute(select(ManagedBackfillItem.reason)).scalars() if row == "same_shot"])

    def test_a_pair_whose_still_matches_a_phone_original_at_tier_2_is_uploaded_once_as_a_linked_compound_and_leaves_no_hold(self):
        world, still, _ = self.pair()
        self.phone_twin(world, still)
        self.assert_uploaded_once_as_a_linked_compound(world, still, {"not_in_immich": ["IMG_8001.HEIC"]})

    def test_an_edited_pair_is_uploaded_once_as_a_linked_compound_and_leaves_no_hold(self):
        for evidence in ("ledger", "library name"):
            with self.subTest(evidence=evidence):
                world, still, _ = self.pair()
                if evidence == "ledger":
                    world.opened.execute(update(TakeoutEntry).where(TakeoutEntry.item_id == still.id).values(is_edited=True, edited_of="IMG_3000.HEIC"))
                else:
                    moved = str(PurePosixPath(still.path).with_name("IMG_3001-edited.HEIC"))
                    (world.root / still.path).rename(world.root / moved)
                    world.opened.execute(update(MediaItem).where(MediaItem.id == still.id).values(path=moved))
                world.opened.commit()
                self.assert_uploaded_once_as_a_linked_compound(world, still)

    def test_a_pair_that_fails_the_kept_compound_checks_is_still_held_beside_a_phone_original(self):
        world, still, _ = self.pair()
        self.phone_twin(world, still)

        self.assertEqual(world.backfill(tools=backfill.Tools(read=lambda paths: {}, pause=lambda seconds: None)).mapped, 0)
        self.assertEqual((world.report(), world.uploads(), world.count(ManagedImportReceipt), world.count(ManagedSameShotHold)),
                         ({"unreadable": ["IMG_3001.HEIC", "IMG_3001.MOV"], "not_in_immich": ["IMG_8001.HEIC"]}, [], 0, 0))


class MotionPhotoTests(unittest.TestCase):
    def world(self, build=None):
        world = BackfillWorld.ran(self, build or motion_same, 1)[0]
        names = (MOTION_STILL, MOTION_VIDEO) if build in (None, motion_same, motion_mp_differs) else (MP4_STILL, MP4_VIDEO)
        return world, world.google_only_item(names[0]), world.google_only_item(names[1])

    def row(self, world, item):
        world.opened.expire_all()
        return world.opened.execute(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item.id)).scalar_one_or_none()

    def left(self, world):
        return world.opened.scalar(select(func.count(MediaItem.id)).where(*backfill.left_to_do(world.jo())))

    def test_a_still_carrying_the_same_video_goes_alone_and_its_separate_video_is_covered_without_an_exception(self):
        world, still, video = self.world()
        before = world.library()
        with no_leaks(self, KEY, SECRET, "PXL_20190704", world.fake.url):
            summary = world.backfill()
        self.assertEqual((summary.mapped, summary.covered, dict(summary.exceptions)), (1, 1, {}))
        asset, = world.fake.state.assets
        self.assertEqual((asset.kind, asset.name, sha1(asset.data), asset.live_video_id), ("IMAGE", MOTION_STILL, still.sha1, None))
        self.assertEqual((world.report(), len(world.uploads()), world.count(ManagedCompound), world.library()), ({}, 1, 0, before))
        kept, covered = self.row(world, still), self.row(world, video)
        self.assertEqual((kept.outcome, kept.reason, kept.motion), ("mapped", None, backfill.COVERED))
        self.assertEqual((covered.outcome, covered.reason, covered.version_id, covered.receipt_id, covered.covered_by_item_id, covered.motion),
                         ("covered", None, kept.version_id, None, still.id, backfill.COVERED))
        self.assertEqual(world.opened.get(ManagedAssetVersion, kept.version_id).asset_id, asset.id)
        self.assertEqual(self.left(world), 0)
        self.assertEqual(managed_backfill_command.progress(world.opened, world.jo()).left, 0)
        lines = managed_backfill_command.status_lines(world.opened, world.jo(), NOW + 200)
        self.assertIn("Motion videos already inside their uploaded still (not uploaded again): 1", lines)
        self.assertIn("Exceptions: none", lines)
        self.assertFalse(backfill.takeout_held(world.opened, world.jo(), world.google_only_item(MOTION_STILL)))
        self.assertTrue(backfill.copied(world.opened, video.id))
        details = world.opened.execute(select(Event.detail)).scalars().all()
        self.assertTrue(details and not any("PXL" in str(detail) for detail in details))
        self.assertEqual((world.backfill(at=NOW + 300).mapped, len(world.uploads()), world.library()), (0, 1, before))

    def test_a_still_whose_own_video_differs_goes_alone_and_the_separate_video_is_uploaded_alone_too(self):
        world, still, video = self.world(motion_differs)
        before = world.library()
        summary = world.backfill()
        self.assertEqual((summary.mapped, summary.covered, world.report(), len(world.uploads()), world.library()), (2, 0, {}, 2, before))
        by_name = {asset.name: asset for asset in world.fake.state.assets}
        self.assertEqual((by_name[MP4_STILL].kind, by_name[MP4_VIDEO].kind, by_name[MP4_VIDEO].visibility, by_name[MP4_STILL].live_video_id),
                         ("IMAGE", "VIDEO", "timeline", None))
        self.assertEqual((sha1(by_name[MP4_STILL].data), sha1(by_name[MP4_VIDEO].data)), (still.sha1, video.sha1))
        for item in (still, video):
            row = self.row(world, item)
            self.assertEqual((row.outcome, row.reason, row.motion, row.covered_by_item_id), ("mapped", None, backfill.DIFFERS, None))
        self.assertEqual(self.left(world), 0)

    def test_a_video_that_cannot_be_read_out_of_the_still_leaves_both_halves_pending_and_sends_nothing_until_it_can(self):
        world, _still, video = self.world()

        def broken(path):
            raise exiftool.Unreadable("exiftool could not read the embedded video")

        before = world.library()
        summary = world.backfill(tools=backfill.Tools(motion=broken, pause=lambda seconds: None))
        self.assertEqual((summary.mapped, summary.covered, world.report(), world.uploads(), world.library()),
                         (0, 0, {"pending": [MOTION_VIDEO, MOTION_STILL]}, [], before))
        summary = world.backfill(at=NOW + 200)
        self.assertEqual((summary.mapped, summary.covered, world.report(), len(world.uploads())), (1, 1, {}, 1))
        self.assertEqual(self.row(world, video).outcome, "covered")

    def test_no_video_read_out_of_the_still_uploads_both_halves_alone(self):
        world, still, video = self.world(motion_same_mp4)
        summary = world.backfill(tools=backfill.Tools(motion=lambda path: None, pause=lambda seconds: None))
        self.assertEqual((summary.mapped, summary.covered, world.report(), len(world.uploads())), (2, 0, {}, 2))
        self.assertEqual({self.row(world, item).motion for item in (still, video)}, {backfill.NOT_EXTRACTED})

    def test_a_motion_clip_named_mp_whose_still_holds_other_video_goes_to_immich_as_mp4_with_its_bytes_and_its_file_keeps_its_name(self):
        world, still, video = self.world(motion_mp_differs)
        before = world.library()
        with no_leaks(self, KEY, SECRET, "PXL_20190704", world.fake.url):
            summary = world.backfill()
        self.assertEqual((summary.mapped, summary.covered, dict(summary.causes), world.report(), len(world.uploads()), world.library()),
                         (2, 0, {}, {}, 2, before))
        by_name = {asset.name: asset for asset in world.fake.state.assets}
        self.assertEqual(set(by_name), {MOTION_STILL, f"{MOTION_VIDEO}.mp4"})
        clip = by_name[f"{MOTION_VIDEO}.mp4"]
        self.assertEqual((clip.kind, sha1(clip.data), len(clip.data)), ("VIDEO", video.sha1, video.bytes))
        self.assertEqual(sha1(by_name[MOTION_STILL].data), still.sha1)
        for item in (still, video):
            row = self.row(world, item)
            self.assertEqual((row.outcome, row.reason, row.motion), ("mapped", None, backfill.DIFFERS))
        self.assertEqual(world.opened.get(ManagedAssetVersion, self.row(world, video).version_id).asset_id, clip.id)
        self.assertTrue((world.root / video.path).is_file())
        self.assertEqual(self.left(world), 0)

    def test_a_motion_clip_left_pending_by_an_earlier_version_is_sent_as_mp4_on_the_next_run_without_anyone_acting(self):
        world, _still, video = self.world(motion_mp_differs)
        with mock.patch.object(managed_metadata, "sendable_name", lambda name, handle: name):
            summary = world.backfill()
        self.assertEqual((summary.mapped, dict(summary.causes)), (1, {"refused_http_400_unsupported_type": 1}))
        self.assertEqual((world.report(), self.row(world, video).reason), ({"pending": [MOTION_VIDEO]}, "pending"))
        self.assertEqual(world.count(ManagedImportReceipt), 2)
        summary = world.backfill(at=NOW + 3700)
        self.assertEqual((summary.mapped, dict(summary.causes), world.report()), (1, {}, {}))
        self.assertEqual(sorted(asset.name for asset in world.fake.state.assets), sorted([MOTION_STILL, f"{MOTION_VIDEO}.mp4"]))
        self.assertEqual((self.row(world, video).outcome, world.count(ManagedImportReceipt)), ("mapped", 2))

    def test_a_lone_motion_clip_named_mp_goes_to_immich_as_mp4(self):
        world = BackfillWorld.ran(self, lone_motion_clip, 1)[0]
        video = world.google_only_item(LONE_CLIP)
        before = world.library()
        summary = world.backfill()
        self.assertEqual((summary.mapped, world.report(), world.library()), (1, {}, before))
        asset, = world.fake.state.assets
        self.assertEqual((asset.name, asset.kind, sha1(asset.data)), (f"{LONE_CLIP}.mp4", "VIDEO", video.sha1))

    def test_a_live_photo_whose_video_is_named_mp_goes_to_immich_linked_with_the_video_as_mp4(self):
        world = BackfillWorld.ran(self, live_mp, 1)[0]
        still, video = world.google_only_item(LIVE_MP_STILL), world.google_only_item(LIVE_MP_VIDEO)
        summary = world.backfill()
        self.assertEqual((summary.mapped, world.report(), world.count(ManagedCompound)), (2, {}, 1))
        by_name = {asset.name: asset for asset in world.fake.state.assets}
        self.assertEqual(set(by_name), {LIVE_MP_STILL, f"{LIVE_MP_VIDEO}.mp4"})
        clip = by_name[f"{LIVE_MP_VIDEO}.mp4"]
        self.assertEqual((by_name[LIVE_MP_STILL].live_video_id, sha1(clip.data), sha1(by_name[LIVE_MP_STILL].data)), (clip.id, video.sha1, still.sha1))

    def test_only_a_motion_clip_named_mp_that_holds_iso_media_is_sent_under_an_mp4_name(self):
        iso = b"\0\0\0\x18ftypisom" + b"\0" * 20
        cases = (("PXL_1.MP", iso, "PXL_1.MP.mp4"), ("PXL_1.mp", iso, "PXL_1.mp.mp4"), ("PXL_1.MP", b"RIFF\0\0\0\0AVI " + b"\0" * 20, "PXL_1.MP"),
                 ("PXL_1.MP", b"\0\0\0\x18fty", "PXL_1.MP"), ("PXL_1.MP", b"", "PXL_1.MP"), ("PXL_1.MP4", iso, "PXL_1.MP4"), ("PXL_1.MP.jpg", iso, "PXL_1.MP.jpg"),
                 ("PXL_1.mv", iso, "PXL_1.mv"))
        for name, data, sent in cases:
            with self.subTest(name=name, data=data[:12]):
                handle = io.BytesIO(data)
                handle.seek(len(data))
                self.assertEqual(managed_metadata.sendable_name(name, handle), sent)
                self.assertEqual(handle.tell(), 0 if PurePosixPath(name).suffix.lower() == ".mp" else len(data))

    def test_a_separate_video_recorded_again_with_other_bytes_after_it_was_compared_is_not_covered(self):
        world, still, video = self.world()
        compare = backfill.Backfill.motion_pair

        def then_recorded_again(runner, items, motion):
            compare(runner, items, motion)
            with world.engine.begin() as connection:
                connection.execute(update(MediaItem).where(MediaItem.id == video.id).values(sha1="d" * 40))

        with mock.patch.object(backfill.Backfill, "motion_pair", then_recorded_again):
            summary = world.backfill()
        self.assertEqual((summary.mapped, summary.covered, self.row(world, still).outcome, self.row(world, video)), (1, 0, "mapped", None))

    def test_a_changed_or_missing_separate_video_covers_nothing_and_sends_nothing(self):
        for change in ("changed", "missing"):
            with self.subTest(change=change):
                world, _still, video = self.world()
                if change == "changed":
                    (world.root / video.path).write_bytes(b"made-up other video bytes")
                else:
                    (world.root / video.path).unlink()
                before = world.library()
                summary = world.backfill()
                self.assertEqual((summary.mapped, summary.covered, world.report(), world.uploads(), world.library()),
                                 (0, 0, {change: [MOTION_VIDEO, MOTION_STILL]}, [], before))

    def test_a_separate_video_waits_while_its_still_is_not_verified_and_is_covered_once_it_is(self):
        world, still, video = self.world()
        world.fake.state.intercept = lambda method, path, slug: 503 if (method, path) == ("POST", "/api/assets") else None
        summary = world.backfill()
        self.assertEqual((summary.mapped, summary.covered), (0, 0))
        self.assertEqual(world.report(), {"pending": [MOTION_VIDEO, MOTION_STILL]})
        self.assertEqual((self.row(world, video).outcome, self.row(world, video).covered_by_item_id), ("exception", still.id))
        self.assertEqual(self.left(world), 2)
        world.fake.state.intercept = None
        summary = world.backfill(at=NOW + 2 * managed_upload.LEASE_SECONDS)
        self.assertEqual((summary.mapped, summary.covered, world.report(), self.row(world, video).outcome, self.left(world)), (1, 1, {}, "covered", 0))
        self.assertEqual(len([asset for asset in world.fake.state.assets if sha1(asset.data) == still.sha1]), 1)

    def trash_still(self, world, still):
        trashed = FakeAsset(str(uuid.uuid4()), OWNER, world.data(still), name=MOTION_STILL, exif=world.extracted(still), trashed=True)
        world.fake.add_asset(trashed)
        return trashed

    def assert_both_declined_for_good(self, world, still, video, at):
        self.assertEqual((world.report(), self.left(world)), ({}, 0))
        for item in (still, video):
            row = self.row(world, item)
            self.assertEqual((row.outcome, row.reason, row.version_id, row.receipt_id), ("declined", None, None, None))
        self.assertEqual((self.row(world, video).covered_by_item_id, self.row(world, video).motion), (still.id, backfill.COVERED))
        seen = len(world.fake.requests())
        again = world.backfill(at=at)
        self.assertEqual((again.handled, again.declined, dict(again.exceptions), len(world.fake.requests())), (0, 0, {}, seen))

    def test_a_separate_video_whose_still_is_in_immichs_trash_is_declined_with_it_and_not_left_to_retry(self):
        world, still, video = self.world()
        trashed = self.trash_still(world, still)
        before = world.library()
        summary = world.backfill()
        self.assertEqual((summary.mapped, summary.covered, summary.declined, dict(summary.exceptions)), (0, 0, 2, {}))
        self.assert_both_declined_for_good(world, still, video, NOW + 300)
        self.assertEqual((world.library(), trashed.trashed, world.fake.state.assets), (before, True, [trashed]))

    def test_a_separate_video_left_pending_behind_a_declined_still_by_an_earlier_version_is_declined_on_the_next_run(self):
        world, still, video = self.world()
        self.trash_still(world, still)
        world.backfill()
        row = self.row(world, video)
        row.outcome, row.reason = "exception", "pending"
        world.opened.commit()
        self.assertEqual(self.left(world), 1)
        summary = world.backfill(at=NOW + 3700)
        self.assertEqual((summary.handled, dict(summary.exceptions)), (1, {}))
        self.assert_both_declined_for_good(world, still, video, NOW + 7300)

    def test_a_separate_video_mirrors_its_stills_hold_and_both_come_back_when_the_hold_is_resolved(self):
        world, still, video = self.world()
        backfill.note(world.opened, world.jo(), still.id, "unknown_offset", NOW)
        with mock.patch.object(backfill.Backfill, "takeout", lambda self, item, track=True: None):
            world.backfill()
        self.assertEqual(world.report(), {"unknown_offset": [MOTION_VIDEO, MOTION_STILL]})
        self.assertEqual((world.uploads(), self.row(world, video).covered_by_item_id, self.left(world)), ([], still.id, 0))
        intent = ManagedImportIntent(person_id=world.ids["jo"], export_id=still.export_id, owner_id=OWNER, kind=backfill.KIND, resource_manifest=backfill.MANIFEST,
                                     created_at=NOW)
        world.opened.add(intent)
        world.opened.flush()
        key = f"{backfill.KEY}{still.id}"
        receipt = ManagedImportReceipt(intent_id=intent.id, resource_key=key, compound_key=key, source_sha1=still.sha1, expected_bytes=still.bytes,
                                       expected_metadata="{}", updated_at=NOW)
        world.opened.add(receipt)
        world.opened.commit()
        backfill.revisit_resolution(world.opened, world.jo(), intent, receipt, still.id, None, NOW + 50)
        world.opened.commit()
        self.assertEqual(world.report(), {"pending": [MOTION_VIDEO, MOTION_STILL]})
        self.assertEqual(self.left(world), 2)

    def test_photos_an_earlier_version_left_as_embedded_motion_are_picked_up_in_bounded_batches_and_settled(self):
        world, still, video = self.world()
        world.opened.add(MediaItem(person_id=still.person_id, source="takeout", path="jo/google-only/2019/IMG_0001.JPG", sha1="f" * 40, bytes=5, indexed_at=NOW))
        world.opened.commit()
        for item in (still, video):
            backfill.note(world.opened, world.jo(), item.id, "embedded_motion", NOW)
        self.assertIn("embedded_motion", backfill.REVISIT)
        self.assertEqual((world.report(), self.left(world)), ({"embedded_motion": [MOTION_VIDEO, MOTION_STILL]}, 3))
        self.assertIn("next run", backfill.REASONS["embedded_motion"])
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        world.opened.commit()
        first = backfill.run_person(world.opened, world.settings, world.photos, world.jo(), NOW + 100, tools=NO_PAUSE, limit=1)
        self.assertEqual((first.handled, first.mapped, first.covered), (1, 0, 0))
        second = backfill.run_person(world.opened, world.settings, world.photos, world.jo(), NOW + 200, tools=NO_PAUSE, limit=1)
        self.assertEqual((second.handled, second.mapped, second.covered), (1, 1, 1))
        self.assertNotIn("embedded_motion", world.report())
        self.assertEqual((self.row(world, still).outcome, self.row(world, video).outcome), ("mapped", "covered"))

    def test_the_backfill_deletes_nothing_under_the_persons_folders_whatever_the_motion_photo_turns_out_to_be(self):
        for build in (motion_same, motion_differs):
            with self.subTest(build=build.__name__):
                world = BackfillWorld.ran(self, build, 1)[0]
                before = world.library()
                self.assertTrue(any(path.endswith((f"/{MOTION_VIDEO}", f"/{MP4_VIDEO}")) for path in before))
                world.backfill()
                world.backfill(at=NOW + 200)
                self.assertEqual(world.library(), before)


class SameShotBackfillTests(unittest.TestCase):
    def photo(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        item = world.google_only_item("IMG_5001.JPG")
        return world, item, world.same_instant(item, 0.3)

    def receipt(self, world):
        world.opened.expire_all()
        return world.opened.execute(select(ManagedImportReceipt)).scalar_one()

    def waiting(self, world, status, asset=None):
        with mock.patch.object(managed_metadata, "complete_receipt", return_value=managed_upload.Report("pending", "waiting")):
            world.backfill()
        receipt = self.receipt(world)
        receipt.metadata_hold = same_shot.HOLD if status == "pending" else None
        hold = ManagedSameShotHold(person_id=world.ids["jo"], owner_id=OWNER, receipt_id=receipt.id, found_at=NOW, status=status, candidates=json.dumps({"candidates": []}),
                                  resolved_at=None if status == "pending" else NOW + 1, asset_id=asset)
        world.opened.add(hold)
        world.opened.commit()
        return receipt, hold

    def test_an_item_beside_a_different_byte_asset_is_uploaded_without_a_hold_or_a_search(self):
        world, _, found = self.photo()
        with no_leaks(self, KEY, SECRET, "IMG_5001", world.fake.url):
            summary = world.backfill()
        self.assertEqual((summary.mapped, dict(summary.exceptions), world.count(ManagedSameShotHold), len(world.uploads())), (1, {}, 0, 1))
        self.assertEqual((len(world.fake.state.assets), found in world.fake.state.assets), (2, True))
        self.assertNotIn(("POST", "/api/search/metadata"), world.fake.requests())
        self.assertEqual((self.receipt(world).state, self.receipt(world).upload_outcome, self.receipt(world).metadata_hold), ("committed", "created", None))

    def test_a_pair_that_looks_like_a_phone_original_is_no_longer_listed_as_a_same_shot(self):
        self.assertNotIn("same_shots", dir(backfill))
        self.assertNotIn("NEAR_TIERS", dir(backfill))

    def test_an_exception_recorded_as_same_shot_by_an_earlier_version_is_revisited_and_uploaded(self):
        world, item, _ = self.photo()
        world.opened.add(ManagedBackfillItem(person_id=world.ids["jo"], item_id=item.id, outcome="exception", reason="same_shot", checked_at=NOW, since=NOW))
        world.opened.commit()
        summary = world.backfill()
        self.assertEqual((summary.mapped, dict(summary.exceptions), len(world.uploads()), world.report()), (1, {}, 1, {}))

    def test_a_photo_released_from_a_same_shot_hold_is_uploaded_once_by_the_next_run(self):
        world, _, _ = self.photo()
        _, hold = self.waiting(world, "pending")
        from darkroom.domain import same_shot_resolution
        self.assertEqual(same_shot_resolution.release_pending(world.opened, NOW + 150), 1)
        self.assertEqual(world.backfill(at=NOW + 200).mapped, 1)
        for number in range(2):
            self.assertEqual(world.backfill(at=NOW + 300 + number).mapped, 0)
        world.opened.expire_all()
        self.assertEqual((len(world.uploads()), world.opened.get(ManagedSameShotHold, hold.id).status, self.receipt(world).state), (1, "upload", "committed"))

    def test_an_already_in_immich_decision_made_on_the_page_still_maps_the_item_to_that_version_and_sends_nothing(self):
        world, _, found = self.photo()
        receipt, hold = self.waiting(world, "represented", found.id)
        person = world.opened.get(Person, world.ids["jo"])
        snapshot = json.dumps({"origin": "takeout", "same_shot_hold": hold.id, "owner_decision": True}, sort_keys=True)
        version = backfill.version_of(world.opened, person, found.id, sha1(found.data), len(found.data), "IMAGE", None, snapshot, NOW)
        world.opened.add(ManagedAssetOrigin(version_id=version.id, person_id=version.person_id, owner_id=version.owner_id, asset_id=version.asset_id, sha1=version.sha1,
                                            kind="takeout", source_key=f"same-shot:{hold.id}", intent_id=receipt.intent_id, evidence_snapshot=snapshot, recorded_at=NOW))
        world.opened.commit()
        before = world.library()
        summary = world.backfill(at=NOW + 200)
        self.assertEqual((summary.mapped, dict(summary.exceptions), world.uploads(), world.library()), (1, {}, [], before))
        row = world.opened.execute(select(ManagedBackfillItem)).scalar_one()
        self.assertEqual((row.outcome, row.reason, row.version_id, row.receipt_id), ("mapped", None, version.id, receipt.id))

    def test_an_unusable_version_behind_an_already_in_immich_decision_is_listed_and_not_mapped(self):
        world, _, found = self.photo()
        receipt, hold = self.waiting(world, "represented", found.id)
        person = world.opened.get(Person, world.ids["jo"])
        snapshot = "{}"
        version = backfill.version_of(world.opened, person, found.id, sha1(found.data), len(found.data), "IMAGE", None, snapshot, NOW)
        world.opened.add(ManagedAssetOrigin(version_id=version.id, person_id=version.person_id, owner_id=version.owner_id, asset_id=version.asset_id, sha1=version.sha1,
                                            kind="takeout", source_key=f"same-shot:{hold.id}", intent_id=receipt.intent_id, evidence_snapshot=snapshot, recorded_at=NOW))
        world.opened.execute(update(ManagedAssetVersion).values(state="missing"))
        world.opened.commit()
        summary = world.backfill(at=NOW + 200)
        self.assertEqual((summary.mapped, dict(summary.exceptions), world.uploads()), (0, {"unusable": 1}, []))

    def test_a_pending_backfill_hold_blocks_reversing_and_reassigning_its_item_and_a_resolved_one_allows_the_reversal(self):
        world, item, _ = self.photo()
        _, hold = self.waiting(world, "pending")
        decision = world.opened.execute(select(DedupeDecision).where(DedupeDecision.takeout_item_id == item.id)).scalars().first()
        if decision is None:
            export = world.opened.get(Export, item.export_id)
            decision = DedupeDecision(export_id=export.id, account_id=export.account_id, person_id=world.ids["jo"], takeout_item_id=item.id, tier=5, reason="no match",
                                      decided_by="auto", decided_at=NOW)
            world.opened.add(decision)
            world.opened.commit()
        self.assertTrue(same_shot.pending_for_item(world.opened, item.id))
        self.assertTrue(same_shot.pending_for_decision(world.opened, decision.id))
        with self.assertRaises(review.WrongState) as raised:
            review.reverse(world.opened, decision.id, NOW + 5)
        self.assertEqual(str(raised.exception), same_shot.WAITS_FOR_REVERSAL)
        with self.assertRaises(review.WrongState) as raised:
            review.reassign(world.opened, world.photos, item.id, world.ids["sam"], NOW + 5, review.FileEffects())
        self.assertEqual(str(raised.exception), same_shot.WAITS_FOR_REASSIGNMENT)
        hold.status, hold.resolved_at = "void", NOW + 6
        world.opened.commit()
        self.assertFalse(same_shot.pending_for_item(world.opened, item.id))
        self.assertEqual(review.reverse(world.opened, decision.id, NOW + 7).reversed_at, NOW + 7)


MOTION_STILL, MOTION_VIDEO = "PXL_20190704_123015123.MP.jpg", "PXL_20190704_123015123.MP"
MP4_STILL, MP4_VIDEO = "PXL_20190705_101500456.jpg", "PXL_20190705_101500456.MP4"


def motion_photo(builder, same, names=(MOTION_STILL, MOTION_VIDEO)):
    video = builder.video_bytes()
    inside = video if same else builder.video_bytes()
    still = builder.photo(names[0], data=fixtures.motion_jpeg(builder.image_bytes(".jpg"), inside), gps=(45.4, 12.3), part=0)
    clip = builder.add(names[1], video, "Photos from 2019", 0, "json", None, (45.4, 12.3), "")
    builder.manifest.live_pairs[clip.media_name] = still.media_name


def motion_same(builder):
    motion_photo(builder, True)


def motion_same_mp4(builder):
    motion_photo(builder, True, (MP4_STILL, MP4_VIDEO))


def motion_differs(builder):
    motion_photo(builder, False, (MP4_STILL, MP4_VIDEO))


def motion_mp_differs(builder):
    motion_photo(builder, False)


LONE_CLIP = "PXL_20190707_111500321.MP"
LIVE_MP_STILL, LIVE_MP_VIDEO = "PXL_20190706_090000789.MP.jpg", "PXL_20190706_090000789.MP"


def lone_motion_clip(builder):
    builder.video(LONE_CLIP)


def live_mp(builder):
    builder.live_photo("PXL_20190706_090000789.MP", still_extension=".jpg", video_extension="")


def single_photo(builder):
    builder.photo("IMG_5001.JPG", gps=(45.4, 12.3), description="A made-up quay", part=0)


def live_pair_with_a_utc_clip(builder):
    clip = fixtures.make_video(builder.root / "scratch-live.mov", quicktime_utc="2016:04:24 17:01:08")
    unusable = int(datetime(2999, 4, 24, 17, 1, 8, tzinfo=UTC).timestamp())
    zoned = fixtures.make_jpeg(builder.root / "scratch-live.jpg", colour=(10, 90, 30), **MOMENT)
    still = builder.photo("IMG_3001.JPG", part=0, gps=None, taken=unusable, data=zoned.read_bytes())
    video = builder.add("IMG_3001.MOV", clip.read_bytes(), "Photos from 2019", 0, None, None, None, "")
    builder.manifest.live_pairs[video.media_name] = still.media_name


def live_only(builder):
    builder.live_photo("IMG_3001", part=0, video_sidecar=False)


def held_before(opened, person, item):
    takeouts = backfill.takeout_sources(opened, person)
    if not any(source.id == item.id for source in takeouts) or item.id in backfill.live_halves(opened, person, takeouts, [item]):
        return True
    return item.id in backfill.backfill_live.frozen(opened, person.id, str(person.immich_user_id), [item.id]).holds


class TakeoutHeldTests(unittest.TestCase):
    def test_takeout_held_answers_what_reading_every_takeout_photo_answered(self):
        world = BackfillWorld.seeded_world(self)
        jo = world.jo()
        items = world.opened.scalars(select(MediaItem).where(MediaItem.person_id == jo.id, MediaItem.source == "takeout").order_by(MediaItem.id)).all()
        answers = {item.id: backfill.takeout_held(world.opened, jo, item) for item in items}
        self.assertEqual(answers, {item.id: held_before(world.opened, jo, item) for item in items})
        self.assertIn(True, answers.values())
        self.assertIn(False, answers.values())

    def test_a_companion_in_another_folder_does_not_hold_a_photo_and_one_beside_it_does(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        jo = world.jo()
        halves = world.opened.scalars(select(MediaItem).where(MediaItem.person_id == jo.id, MediaItem.source == "takeout").order_by(MediaItem.id)).all()
        self.assertEqual([backfill.takeout_held(world.opened, jo, item) for item in halves], [True, True])
        for item in halves:
            self.assertEqual(backfill.takeout_held(world.opened, jo, item), held_before(world.opened, jo, item))
        moved = halves[0]
        world.opened.execute(update(MediaItem).where(MediaItem.id == moved.id).values(path=f"jo/google-only/elsewhere_%/{PurePosixPath(moved.path).name}"))
        world.opened.execute(delete(TakeoutEntry))
        world.opened.execute(delete(DedupeDecision).where(DedupeDecision.takeout_item_id == moved.id))
        world.opened.commit()
        for item in halves:
            world.opened.refresh(item)
            self.assertEqual(backfill.takeout_held(world.opened, jo, item), held_before(world.opened, jo, item))
