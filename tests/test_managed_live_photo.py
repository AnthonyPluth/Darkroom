import dataclasses
import hashlib
import unittest
import uuid
from pathlib import Path
from unittest import mock

from sqlalchemy import select, update

from darkroom.domain import dedupe, hold_automatic, holds, managed_compound, managed_ingest, managed_metadata, managed_parity, managed_upload, review, same_shot
from darkroom.domain.ingest import finish_export, hold_readback, part_free, part_reader
from darkroom.providers import exiftool
from darkroom.storage.models import (DedupeDecision, Export, ManagedCompound, ManagedCompoundMember, ManagedCoveredEntry, ManagedEnrichmentGap, ManagedHoldResolution,
                                     ManagedImportReceipt, ReviewItem, TakeoutEntry)
from tests.fakes.immich import FakeAsset, extract
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_backfill import (LIVE_MP_STILL, LIVE_MP_VIDEO, LONE_CLIP, MOTION_STILL, MOTION_VIDEO, MP4_STILL, MP4_VIDEO, live_mp, lone_motion_clip, motion_differs,
                                 motion_mp_differs, motion_same, motion_same_mp4)
from tests.test_managed_ingest import ALLOWED, KEY, OWNER, PHOTOS, SECRET, ManagedWorld
from tests.test_part_ingest import Crash, short


PLACE = (40.7, -74.0)


def live(builder):
    builder.live_photo("IMG_3001", part=0, video_gps=PLACE)


def borrowed(builder):
    builder.live_photo("IMG_3001", part=0, video_sidecar=False)


def with_single(builder):
    builder.live_photo("IMG_3001", part=0, video_gps=PLACE)
    builder.photo("IMG_3002.JPG", part=0)


class LiveWorld(ManagedWorld):
    def run_live(self, build=live, parts=1):
        export = self.create(build, parts=parts)
        self.ingest_all(export, range(1, parts + 1))
        with mock.patch.object(managed_ingest.time, "sleep"):
            self.finish(export)
        return export

    def compound(self):
        self.opened.expire_all()
        return self.opened.execute(select(ManagedCompound)).scalar_one_or_none()

    def members(self):
        self.opened.expire_all()
        names = {f"takeout-entry:{row.id}": short(row.name).removeprefix(PHOTOS) for row in self.opened.execute(select(TakeoutEntry)).scalars()}
        return {names[row.resource_key]: row.role for row in self.opened.execute(select(ManagedCompoundMember)).scalars()}

    def uploads(self):
        return self.fake.requests().count(("POST", "/api/assets"))

    def asset_named(self, name):
        return next(asset for asset in self.fake.state.assets if asset.name == name)

    def immich_copy(self, export, name, **fields):
        row = self.opened.execute(select(TakeoutEntry).where(TakeoutEntry.name.like(f"%{name}"))).scalars().one()
        data = self.bytes_of(export, name) if row.part_number == 1 else None
        kind = "VIDEO" if name.endswith(".MOV") else "IMAGE"
        asset = FakeAsset(str(uuid.uuid4()), OWNER, data, name=name, kind=kind, exif=extract(data, None), **fields)
        self.fake.add_asset(asset)
        return asset


class KeepBothTests(unittest.TestCase):
    def reviewed(self, world, still, video, build=live, video_suffix=".MOV"):
        decide = dedupe.decide

        def chosen(index, item, settings):
            result = decide(index, item, settings)
            tier = video if result.source_path.endswith(video_suffix) else still
            return dataclasses.replace(result, tier=tier, action={1: "skip", 4: "review", 5: "google_only"}[tier])

        with mock.patch.object(dedupe, "decide", chosen):
            export = world.run_live(build)
        self.assertEqual(world.status(export), ("imported", "done"))
        self.assertEqual((world.receipts(), world.uploads()), ({}, 0))
        reviews = world.opened.execute(select(ReviewItem, DedupeDecision.source_path).join(DedupeDecision)).all()
        return {short(path).removeprefix(PHOTOS): row.id for row, path in reviews}

    def keep(self, world, review_id):
        with review.saving(world.opened) as effects:
            review.resolve(world.opened, world.photos, review_id, "keep_both", NOW + 1, effects)

    def tick(self, world, at=NOW + 2):
        with mock.patch.object(managed_ingest.time, "sleep"):
            finish_export.finish_ready(world.opened, world.settings, at, world.tools)

    def test_keep_both_sends_the_reviewed_and_automatic_halves_as_one_compound(self):
        for still, video in ((4, 5), (5, 4)):
            with self.subTest(still=still, video=video):
                world = LiveWorld(self)
                review_id = next(iter(self.reviewed(world, still, video).values()))
                self.assertIsNone(world.alert("managed:held:1"))
                with no_leaks(self, KEY, SECRET, "IMG_3001.HEIC", "IMG_3001.MOV", world.fake.url):
                    self.keep(world, review_id)
                    self.assertEqual((world.opened.get(ReviewItem, review_id).status, world.compound().committed_at, world.uploads()),
                                     ("kept_both", None, 0))
                    self.tick(world)
                    self.tick(world, NOW + 3)
                self.assertEqual(world.receipts(),
                                 {"IMG_3001.HEIC": ("committed", "created", None), "IMG_3001.MOV": ("committed", "created", None)})
                still_asset, video_asset = world.asset_named("IMG_3001.HEIC"), world.asset_named("IMG_3001.MOV")
                self.assertEqual((still_asset.live_video_id, video_asset.visibility, world.uploads()), (video_asset.id, "hidden", 2))
                self.assertEqual([asset.name for asset in world.fake.state.assets if asset.owner_id == OWNER], ["IMG_3001.MOV", "IMG_3001.HEIC"])
                self.assertEqual([f"{m} {p}" for m, p in world.fake.requests() if not ALLOWED.fullmatch(f"{m} {p}")], [])
                self.assertEqual(world.google_only(), set())
                self.assertEqual((world.fake.downloads(), world.fake.bytes_served()), ([], 0))

    def test_keep_both_on_a_live_photo_whose_video_is_named_mp_sends_the_video_as_mp4_linked_to_its_still(self):
        world = LiveWorld(self)
        reviews = self.reviewed(world, 4, 5, live_mp, ".MP")
        self.assertEqual(set(reviews), {LIVE_MP_STILL})
        before = world.files()
        self.keep(world, reviews[LIVE_MP_STILL])
        self.tick(world)
        self.tick(world, NOW + 3)
        committed = ("committed", "created", None)
        self.assertEqual(world.receipts(), {LIVE_MP_STILL: committed, LIVE_MP_VIDEO: committed})
        still, clip = world.asset_named(LIVE_MP_STILL), world.asset_named(f"{LIVE_MP_VIDEO}.mp4")
        self.assertEqual((still.live_video_id, clip.kind, clip.visibility), (clip.id, "VIDEO", "hidden"))
        self.assertEqual(sorted(asset.name for asset in world.fake.state.assets), sorted([LIVE_MP_STILL, f"{LIVE_MP_VIDEO}.mp4"]))
        after = world.files()
        self.assertEqual({key: after.get(key) for key in before}, before)

    def test_two_reviewed_halves_wait_for_both_and_a_failed_transaction_keeps_the_second_pending(self):
        world = LiveWorld(self)
        reviews = self.reviewed(world, 4, 4)
        still, video = reviews["IMG_3001.HEIC"], reviews["IMG_3001.MOV"]
        self.keep(world, video)
        self.tick(world)
        self.assertEqual((world.opened.get(ReviewItem, video).status, world.opened.get(ReviewItem, still).status),
                         ("kept_both", "pending"))
        self.assertEqual((world.receipts(), world.uploads(), world.compound()), ({}, 0, None))
        with self.assertRaisesRegex(review.WrongState, "kept in Immich"), review.saving(world.opened) as effects:
            review.undo(world.opened, world.photos, video, NOW + 2, effects)
        with mock.patch("darkroom.domain.review.events.record", side_effect=Crash()), self.assertRaises(Crash):
            self.keep(world, still)
        self.assertEqual(world.opened.get(ReviewItem, still).status, "pending")
        self.assertEqual((world.receipts(), world.compound()), ({}, None))
        self.keep(world, still)
        self.tick(world)
        self.assertIsNotNone(world.compound().committed_at)
        self.assertEqual(world.uploads(), 2)

    def test_keep_both_refuses_when_the_other_half_matched_in_either_direction(self):
        for still, video in ((4, 1), (1, 4)):
            with self.subTest(still=still, video=video):
                world = LiveWorld(self)
                review_id = next(iter(self.reviewed(world, still, video).values()))
                with self.assertRaisesRegex(review.WrongState, "live_partial"):
                    self.keep(world, review_id)
                self.tick(world)
                self.assertEqual((world.opened.get(ReviewItem, review_id).status, world.receipts(), world.uploads()),
                                 ("pending", {}, 0))

    def test_tick_rechecks_both_frozen_sources_before_sending_either_and_alerts_if_a_copy_changed(self):
        world = LiveWorld(self)
        review_id = next(iter(self.reviewed(world, 4, 5).values()))
        self.keep(world, review_id)
        held = world.opened.get(ReviewItem, review_id)
        path = world.root / held.hold_path
        original = path.read_bytes()
        path.write_bytes(b"changed")
        self.tick(world)
        self.assertIsNone(world.alert(f"managed:kept:{review_id}"))
        self.tick(world, NOW + 1 + managed_ingest.SETTLE_SECONDS)
        self.assertEqual(world.uploads(), 0)
        self.assertIsNotNone(world.alert(f"managed:kept:{review_id}"))
        path.write_bytes(original)
        self.tick(world)
        self.assertIsNotNone(world.compound().committed_at)
        self.assertEqual(world.uploads(), 2)

    def test_a_kept_compound_with_a_standalone_duplicate_video_holds_and_alerts_once(self):
        world = LiveWorld(self)
        review_id = next(iter(self.reviewed(world, 4, 5).values()))
        self.keep(world, review_id)
        video = world.entry(f"{PHOTOS}IMG_3001.MOV")
        world.immich_copy(world.opened.get(Export, video.export_id), "IMG_3001.MOV")
        self.tick(world)
        self.assertEqual((world.compound().hold, world.uploads()), ("compound_conflict", 0))
        alert_id = world.alert(f"managed:kept:{review_id}").id
        requests = len(world.fake.requests())
        self.tick(world, NOW + 3)
        self.assertEqual((world.alert(f"managed:kept:{review_id}").id, len(world.fake.requests())), (alert_id, requests))

    def test_keep_both_retains_review_if_either_halfs_metadata_cannot_be_uploaded(self):
        world = LiveWorld(self)
        review_id = next(iter(self.reviewed(world, 4, 5).values()))
        intend = managed_metadata.intend

        def no_offset(tags, google, kind, role="single", corrects=True, name=None):
            found = intend(tags, google, kind, role, corrects, name=name)
            return dataclasses.replace(found, hold="unknown_offset") if role == "live_video" else found

        with mock.patch.object(managed_metadata, "intend", no_offset), self.assertRaisesRegex(review.WrongState, "offset"):
            self.keep(world, review_id)
        self.assertEqual((world.opened.get(ReviewItem, review_id).status, world.compound(), world.receipts(), world.uploads()),
                         ("pending", None, {}, 0))

    def test_keep_both_retains_review_when_the_automatic_half_has_an_unreadable_archive(self):
        world = LiveWorld(self)
        review_id = next(iter(self.reviewed(world, 4, 5).values()))
        video = world.entry(f"{PHOTOS}IMG_3001.MOV")
        export = world.opened.get(Export, video.export_id)
        archive = world.part(export, video.part_number)
        (Path(export.inbox_dir) / archive.filename).write_bytes(b"damaged archive")
        with self.assertRaisesRegex(review.WrongState, "could not be read"):
            self.keep(world, review_id)
        self.assertEqual((world.opened.get(ReviewItem, review_id).status, world.compound(), world.receipts(), world.uploads()),
                         ("pending", None, {}, 0))


class FinishTests(unittest.TestCase):
    def test_a_takeout_live_photo_is_uploaded_video_first_linked_hidden_and_committed_as_one_compound(self):
        world = LiveWorld(self)
        with no_leaks(self, KEY, SECRET, "IMG_3001.HEIC", "IMG_3001.MOV", world.fake.url):
            export = world.run_live(with_single)
        self.assertEqual(world.status(export), ("imported", "done"))
        committed = ("committed", "created", None)
        self.assertEqual(world.receipts(), {"IMG_3001.HEIC": committed, "IMG_3001.MOV": committed, "IMG_3002.JPG": committed})
        self.assertEqual(world.members(), {"IMG_3001.HEIC": "live_still", "IMG_3001.MOV": "live_video"})
        compound = world.compound()
        self.assertEqual((compound.hold, compound.committed_at), (None, NOW))
        still, video = world.asset_named("IMG_3001.HEIC"), world.asset_named("IMG_3001.MOV")
        self.assertEqual((still.live_video_id, video.visibility, video.kind), (video.id, "hidden", "VIDEO"))
        uploaded = [asset.name for asset in world.fake.state.assets]
        self.assertLess(uploaded.index("IMG_3001.MOV"), uploaded.index("IMG_3001.HEIC"))
        self.assertEqual(world.uploads(), 3)
        self.assertEqual([f"{m} {p}" for m, p in world.fake.requests() if not ALLOWED.fullmatch(f"{m} {p}")], [])
        self.assertEqual(world.google_only(), set())
        self.assertIsNone(world.alert("managed:held:1"))
        self.assertIsNone(world.alert("managed:pending:1"))

    def test_a_takeout_live_photo_whose_video_is_named_mp_goes_to_immich_linked_with_the_video_as_mp4(self):
        world, export = LiveWorld.prepared(self, "ingested", live_mp, 1)
        before = world.files()
        with no_leaks(self, KEY, SECRET, "PXL_20190706", world.fake.url), mock.patch.object(managed_ingest.time, "sleep"):
            world.finish(export)
        committed = ("committed", "created", None)
        self.assertEqual((world.status(export), world.receipts()), (("imported", "done"), {LIVE_MP_STILL: committed, LIVE_MP_VIDEO: committed}))
        self.assertEqual(world.members(), {LIVE_MP_STILL: "live_still", LIVE_MP_VIDEO: "live_video"})
        still, clip = world.asset_named(LIVE_MP_STILL), world.asset_named(f"{LIVE_MP_VIDEO}.mp4")
        self.assertEqual((still.live_video_id, clip.kind, clip.visibility), (clip.id, "VIDEO", "hidden"))
        self.assertEqual((sha1(clip.data), sha1(still.data)), (world.entry(f"{PHOTOS}{LIVE_MP_VIDEO}").sha1, world.entry(f"{PHOTOS}{LIVE_MP_STILL}").sha1))
        self.assertEqual(world.google_only(), set())
        after = world.files()
        self.assertEqual({key: after.get(key) for key in before}, before)

    def test_a_video_with_no_sidecar_of_its_own_is_sent_with_the_stills_place_and_a_borrowed_sidecar_never_corrects_it(self):
        world = LiveWorld(self)
        export = world.run_live(borrowed)
        self.assertEqual(world.status(export), ("imported", "done"))
        video = world.asset_named("IMG_3001.MOV")
        still = world.asset_named("IMG_3001.HEIC")
        self.assertEqual((video.exif["latitude"], video.exif["longitude"]), (still.exif["latitude"], still.exif["longitude"]))
        row = world.opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.state == "committed")).scalars().first()
        self.assertEqual(world.compound().committed_at, NOW)
        intended = [managed_metadata.intended_of(each.expected_metadata) for each in world.opened.execute(select(ManagedImportReceipt)).scalars()]
        self.assertEqual(sorted(found.role for found in intended), ["live_still", "live_video"])
        self.assertIsNotNone(row)

    def test_both_halves_wait_together_when_either_is_not_wanted_and_nothing_is_sent_for_them(self):
        for half in ("IMG_3001.HEIC", "IMG_3001.MOV"):
            with self.subTest(half):
                world = LiveWorld(self)
                real = managed_ingest.wanted

                def only_one(opened, export, root, real=real, half=half):
                    return real(opened, export, root) and not root.name.endswith(half)
                with mock.patch.object(managed_ingest, "wanted", only_one):
                    world.run_live(with_single)
                self.assertEqual(sorted(world.receipts()), ["IMG_3002.JPG"])
                self.assertEqual((world.uploads(), world.compound()), (1, None))
                self.assertIn("1 item of export 1", world.alert("managed:held:1").message)

    def test_a_pair_the_grouping_refuses_is_held_and_nothing_of_it_is_sent(self):
        world = LiveWorld(self)

        def build(builder):
            builder.live_photo("IMG_3001", part=0, video_gps=PLACE)
            builder.video("IMG_3001.MP4", part=0)
        world.run_live(build)
        self.assertEqual((world.receipts(), world.uploads(), world.compound()), ({}, 0, None))
        self.assertIn("3 items of export 1 were not uploaded", world.alert("managed:held:1").message)

    def test_a_still_marked_as_carrying_motion_with_no_video_read_out_of_it_sends_both_halves_alone_and_nothing_is_frozen(self):
        world = LiveWorld(self)
        with mock.patch.object(managed_compound, "embedded_motion", return_value=True):
            export = world.run_live()
        self.assertEqual(world.status(export), ("imported", "done"))
        committed = ("committed", "created", None)
        self.assertEqual((world.receipts(), world.uploads(), world.compound(), world.count(ManagedCoveredEntry)),
                         ({"IMG_3001.HEIC": committed, "IMG_3001.MOV": committed}, 2, None, 0))
        self.assertEqual((world.asset_named("IMG_3001.HEIC").live_video_id, world.asset_named("IMG_3001.MOV").visibility), (None, "timeline"))
        self.assertIsNone(world.alert("managed:held:1"))

    def test_a_half_that_cannot_go_as_it_is_freezes_the_compound_held_and_nothing_is_sent_for_either(self):
        world = LiveWorld(self)
        real = managed_metadata.intend

        def video_unknown(tags, google, kind, role="single", corrects=True, name=None):
            found = real(tags, google, kind, role, corrects, name=name)
            return dataclasses.replace(found, hold="unknown_offset") if role == "live_video" else found
        with mock.patch.object(managed_metadata, "intend", video_unknown):
            world.run_live()
        self.assertEqual((world.compound().hold, world.uploads()), ("unknown_offset", 0))
        self.assertEqual(sorted(state for state, _, _ in world.receipts().values()), ["prepared", "prepared"])
        self.assertIn("2 items of export 1", world.alert("managed:held:1").message)

    def test_a_pair_that_reaches_the_same_chunk_is_never_split_across_two(self):
        rows = [TakeoutEntry(id=number, bytes=5) for number in range(1, 5)]
        groups = [(rows[0],), (rows[1], rows[2]), (rows[3],)]

        def chunked(files, size):
            return [[[row.id for row in group] for group in chunk] for chunk in part_reader.grouped_batches_of(groups, files, size)]
        self.assertEqual(chunked(3, 100), [[[1], [2, 3]], [[4]]])
        self.assertEqual(chunked(100, 8), [[[1]], [[2, 3]], [[4]]])
        self.assertEqual(chunked(100, 100), [[[1], [2, 3], [4]]])
        self.assertEqual(list(part_reader.grouped_batches_of([], 3, 8)), [])


class ResumeTests(unittest.TestCase):
    def test_an_interruption_between_the_halves_resumes_with_only_the_still_and_one_video_in_immich(self):
        world, export = LiveWorld.prepared(self, "ingested", live, 1)
        sent = []

        def still_fails(method, path, slug):
            if (method, path) == ("POST", "/api/assets"):
                sent.append(path)
                return 503 if len(sent) > 1 else None
            return None
        world.fake.state.intercept = still_fails
        with mock.patch.object(managed_ingest.time, "sleep"):
            world.finish(export)
        self.assertEqual(world.status(export), ("downloading", "placed"))
        self.assertEqual(sorted(world.receipts().values()), [("metadata_verified", "created", None), ("outcome_unknown", None, None)])
        self.assertEqual([asset.name for asset in world.fake.state.assets], ["IMG_3001.MOV"])
        self.assertIn("2 uploads of export 1", world.alert("managed:pending:1").message)
        world.fake.state.intercept = None
        with mock.patch.object(managed_ingest.time, "sleep"):
            world.finish(export, at=NOW + 2 * managed_upload.LEASE_SECONDS)
        self.assertEqual(world.status(export), ("imported", "done"))
        self.assertEqual(sorted(asset.name for asset in world.fake.state.assets), ["IMG_3001.HEIC", "IMG_3001.MOV"])
        self.assertEqual(world.compound().committed_at, NOW + 2 * managed_upload.LEASE_SECONDS)
        self.assertEqual(world.asset_named("IMG_3001.MOV").visibility, "hidden")

    def test_a_lost_answer_for_the_video_and_then_for_the_still_is_found_by_checksum_and_never_sent_twice(self):
        world, export = LiveWorld.prepared(self, "ingested", live, 1)
        world.fake.state.lose_uploads = 1
        with mock.patch.object(managed_ingest.time, "sleep"):
            world.finish(export)
        self.assertEqual((world.status(export), world.uploads()), (("imported", "done"), 2))
        self.assertEqual(sorted(asset.name for asset in world.fake.state.assets), ["IMG_3001.HEIC", "IMG_3001.MOV"])
        self.assertEqual(world.asset_named("IMG_3001.HEIC").live_video_id, world.asset_named("IMG_3001.MOV").id)

        twin = LiveWorld(self)
        export = twin.create(live, parts=1)
        twin.ingest_all(export, (1,))
        counted = []

        def lose_still(method, path, slug):
            if (method, path) == ("POST", "/api/assets"):
                counted.append(path)
                if len(counted) == 2:
                    twin.fake.state.lose_uploads = 1
            return None
        twin.fake.state.intercept = lose_still
        with mock.patch.object(managed_ingest.time, "sleep"):
            twin.finish(export)
        self.assertEqual((twin.status(export), twin.uploads()), (("imported", "done"), 2))
        self.assertEqual(sorted(asset.name for asset in twin.fake.state.assets), ["IMG_3001.HEIC", "IMG_3001.MOV"])
        self.assertEqual(twin.compound().committed_at, NOW)

    def test_a_crash_after_the_freeze_resumes_to_the_uninterrupted_result(self):
        world, export = LiveWorld.prepared(self, "ingested", live, 1)
        export_id = export.id
        real, crashed = managed_upload.returned, []

        def crash_once(*args, **kwargs):
            if not crashed:
                crashed.append(True)
                raise Crash()
            return real(*args, **kwargs)
        with mock.patch.object(managed_upload, "returned", crash_once), mock.patch.object(managed_ingest.time, "sleep"), self.assertRaises(Crash):
            world.finish(export)
        world.reopen()
        self.assertEqual(world.count(ManagedCompound), 1)
        with mock.patch.object(managed_ingest.time, "sleep"):
            world.finish(world.opened.get(finish_export.Export, export_id), at=NOW + 2 * managed_upload.LEASE_SECONDS)
        self.assertEqual(world.status(world.opened.get(finish_export.Export, export_id)), ("imported", "done"))
        self.assertEqual(sorted(asset.name for asset in world.fake.state.assets), ["IMG_3001.HEIC", "IMG_3001.MOV"])
        self.assertEqual(world.count(ManagedCompound), 1)

    def test_a_pair_that_is_no_longer_grouped_is_never_sent_as_two_singles(self):
        world, export = LiveWorld.prepared(self, "ingested", live, 1)
        world.fake.state.intercept = lambda method, path, slug: 503 if (method, path) == ("POST", "/api/assets") else None
        with mock.patch.object(managed_ingest.time, "sleep"):
            world.finish(export)
        before = world.uploads()
        world.fake.state.intercept = None
        ungrouped = managed_compound.Grouping((), {})
        with mock.patch.object(managed_compound, "groups", return_value=ungrouped), mock.patch.object(finish_export, "live_roots", return_value=set()):
            world.finish(export, at=NOW + 2 * managed_upload.LEASE_SECONDS)
        self.assertEqual(world.uploads(), before)
        self.assertEqual(world.count(ManagedCompound), 1)
        self.assertIn("2 items of export 1", world.alert("managed:held:1").message)


class PreflightTests(unittest.TestCase):
    def prepared(self, build=live):
        world, export = LiveWorld.prepared(self, "ingested", build, 1)
        return world, export

    def settle(self, world, export):
        with mock.patch.object(managed_ingest.time, "sleep"):
            world.finish(export)

    def held_untouched(self, world, export, reason):
        self.settle(world, export)
        self.assertEqual((world.compound().hold, world.uploads(), world.status(export)), (reason, 0, ("imported", "done")))
        self.assertEqual(sorted(state for state, _, _ in world.receipts().values()), ["prepared", "prepared"])
        self.assertIn("2 items of export 1", world.alert("managed:held:1").message)
        self.assertEqual(world.count(ManagedCompound), 1)

    def test_a_visible_standalone_duplicate_video_is_a_conflict_and_nothing_is_sent(self):
        world, export = self.prepared()
        world.immich_copy(export, "IMG_3001.MOV")
        self.held_untouched(world, export, "compound_conflict")
        self.assertEqual(world.fake.state.assets[0].visibility, "timeline")

    def test_a_duplicate_still_linked_to_another_video_or_to_none_is_a_conflict(self):
        for linked in (True, False):
            with self.subTest(linked=linked):
                world, export = self.prepared()
                other = world.fake.add_asset(FakeAsset(str(uuid.uuid4()), OWNER, b"another video", name="OTHER.MOV", kind="VIDEO", visibility="hidden",
                                                       exif={"dateTimeOriginal": None}))
                world.immich_copy(export, "IMG_3001.HEIC", live_video_id=other.id if linked else None)
                self.held_untouched(world, export, "compound_conflict")

    def test_a_trashed_duplicate_of_either_half_is_a_conflict(self):
        for name in ("IMG_3001.MOV", "IMG_3001.HEIC"):
            with self.subTest(name):
                world, export = self.prepared()
                world.immich_copy(export, name, trashed=True)
                self.held_untouched(world, export, "compound_conflict")

    def test_a_checksum_only_another_user_owns_is_not_a_conflict(self):
        world, export = self.prepared()
        data = world.bytes_of(export, "IMG_3001.MOV")
        world.fake.add_asset(FakeAsset(str(uuid.uuid4()), "22222222-2222-4222-8222-222222222222", data, name="IMG_3001.MOV", kind="VIDEO", exif=extract(data, None)))
        self.settle(world, export)
        self.assertEqual((world.compound().committed_at, world.status(export)), (NOW, ("imported", "done")))

    def test_a_whole_live_photo_already_in_immich_is_not_a_conflict_and_is_never_uploaded_again(self):
        world, export = self.prepared()
        video = world.immich_copy(export, "IMG_3001.MOV", visibility="hidden")
        still = world.immich_copy(export, "IMG_3001.HEIC", live_video_id=video.id)
        self.settle(world, export)
        self.assertEqual((world.compound().hold, world.uploads(), len(world.fake.state.assets)), (None, 1, 2))
        self.assertEqual(world.receipts()["IMG_3001.MOV"], ("bytes_verified", "duplicate", "not_enriched"))
        self.assertEqual((still.live_video_id, video.visibility), (video.id, "hidden"))
        self.assertEqual(world.status(export), ("imported", "done"))

    def test_a_whole_live_photo_already_in_immich_that_lacks_googles_details_is_accepted_by_the_tick_and_what_each_half_lacks_is_kept(self):
        world, export = self.prepared()
        video = world.immich_copy(export, "IMG_3001.MOV", visibility="hidden")
        still = world.immich_copy(export, "IMG_3001.HEIC", live_video_id=video.id)
        with mock.patch.object(hold_automatic, "on_finding", return_value=0):
            self.settle(world, export)
        self.assertEqual(world.receipts(), {"IMG_3001.MOV": ("bytes_verified", "duplicate", "not_enriched"), "IMG_3001.HEIC": ("prepared", None, None)})
        self.assertEqual(hold_automatic.due(world.opened), sorted(receipt.id for receipt in world.opened.scalars(select(ManagedImportReceipt))
                                                                  if receipt.metadata_hold == "not_enriched"))
        before, sent = world.files(), len(world.fake.requests())
        with mock.patch.object(hold_readback.time, "sleep"), mock.patch.object(managed_ingest.time, "sleep"), no_leaks(self, KEY, SECRET, world.fake.url):
            for at in (NOW + 120, NOW + 240):
                finish_export.finish_ready(world.opened, world.settings, at, world.tools)
        world.opened.expire_all()
        self.assertEqual({name: row[0] for name, row in world.receipts().items()}, {"IMG_3001.MOV": "committed", "IMG_3001.HEIC": "committed"})
        self.assertEqual({name: row[2] for name, row in world.receipts().items()}, {"IMG_3001.MOV": None, "IMG_3001.HEIC": None})
        self.assertIsNotNone(world.compound().committed_at)
        receipts = {receipt.id: receipt for receipt in world.opened.scalars(select(ManagedImportReceipt))}
        gaps = world.opened.scalars(select(ManagedEnrichmentGap).order_by(ManagedEnrichmentGap.id)).all()
        self.assertEqual(sorted((receipts[gap.receipt_id].asset_id, gap.filled_at) for gap in gaps), sorted((asset.id, None) for asset in (video, still)))
        self.assertEqual([request for request in world.fake.requests()[sent:] if request[0] != "GET" and request[1] != "/api/assets/bulk-upload-check"],
                         [("POST", "/api/assets")])
        self.assertEqual(holds.listing(world.opened, None, None, None, NOW), ([], 0))
        self.assertEqual((world.files(), still.live_video_id, video.visibility, len(world.fake.state.assets)), (before, video.id, "hidden", 2))
        self.assertIsNotNone(world.alert("managed:held:1").closed)

    def test_an_import_that_holds_a_live_photo_half_lacking_only_googles_details_decides_it_at_once_and_the_tick_commits_the_pair(self):
        world, export = self.prepared()
        video = world.immich_copy(export, "IMG_3001.MOV", visibility="hidden")
        still = world.immich_copy(export, "IMG_3001.HEIC", live_video_id=video.id)
        with no_leaks(self, KEY, SECRET, world.fake.url):
            self.settle(world, export)
        held = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.metadata_hold == "not_enriched")).one()
        decided = world.opened.execute(select(ManagedHoldResolution.receipt_id, ManagedHoldResolution.state, ManagedHoldResolution.decided_by_person_id,
                                              ManagedHoldResolution.decided_at)).all()
        self.assertEqual((held.asset_id, decided), (video.id, [(held.id, "recorded", None, held.updated_at)]))
        self.assertEqual((hold_automatic.due(world.opened), holds.listing(world.opened, None, None, None, NOW)), ([], ([], 0)))
        before, sent = world.files(), len(world.fake.requests())
        with mock.patch.object(hold_readback.time, "sleep"), mock.patch.object(managed_ingest.time, "sleep"):
            finish_export.finish_ready(world.opened, world.settings, NOW + 120, world.tools)
            finish_export.finish_ready(world.opened, world.settings, NOW + 240, world.tools)
        world.opened.expire_all()
        self.assertEqual({name: row[0] for name, row in world.receipts().items()}, {"IMG_3001.MOV": "committed", "IMG_3001.HEIC": "committed"})
        self.assertEqual([request for request in world.fake.requests()[sent:] if request[0] != "GET" and request[1] != "/api/assets/bulk-upload-check"],
                         [("POST", "/api/assets")])
        self.assertEqual([method for method, _ in world.fake.requests() if method in ("DELETE", "PUT", "PATCH")], [])
        self.assertEqual((world.files(), still.live_video_id, video.visibility, len(world.fake.state.assets)), (before, video.id, "hidden", 2))

    def test_a_live_photo_half_whose_copy_differs_in_more_than_enrichment_stays_for_the_owner_and_its_still_is_not_sent(self):
        for name, change, kind in (("other bytes", lambda asset: setattr(asset, "data", asset.data + b"changed in Immich"), "other_bytes"),
                                   ("offline", lambda asset: setattr(asset, "offline", True), "offline"),
                                   ("in an external library", lambda asset: setattr(asset, "library_id", str(uuid.uuid4())), "external"),
                                   ("another kind", lambda asset: setattr(asset, "kind", "IMAGE"), "unavailable")):
            with self.subTest(name):
                world, export = self.prepared()
                video = world.immich_copy(export, "IMG_3001.MOV", visibility="hidden")
                world.immich_copy(export, "IMG_3001.HEIC", live_video_id=video.id)
                self.settle(world, export)
                change(video)
                before, sent = world.files(), len(world.fake.requests())
                with mock.patch.object(hold_readback.time, "sleep"), mock.patch.object(managed_ingest.time, "sleep"):
                    for at in (NOW + 120, NOW + 240):
                        finish_export.finish_ready(world.opened, world.settings, at, world.tools)
                world.opened.expire_all()
                receipt = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.asset_id == video.id)).one()
                self.assertEqual((receipt.state, receipt.metadata_hold, receipt.hold_facts), ("bytes_verified", "unusable", f'{{"kind": "{kind}"}}'))
                self.assertEqual((world.receipts()["IMG_3001.HEIC"][0], world.compound().committed_at), ("prepared", None))
                self.assertEqual((world.count(ManagedEnrichmentGap), world.files()), (0, before))
                self.assertEqual([request for request in world.fake.requests()[sent:] if request[0] != "GET"], [])
                self.assertEqual([row["hold"] for row in holds.listing(world.opened, None, None, None, NOW)[0]], ["unusable"])

    def test_an_immich_that_cannot_answer_the_check_leaves_the_pair_pending_with_nothing_sent(self):
        world, export = self.prepared()
        world.fake.state.intercept = lambda method, path, slug: 503 if (method, path) == ("POST", "/api/assets/bulk-upload-check") else None
        self.settle(world, export)
        self.assertEqual((world.uploads(), world.status(export), world.compound().hold), (0, ("downloading", "placed"), None))
        self.assertIn("2 uploads of export 1", world.alert("managed:pending:1").message)


class SequenceTests(unittest.TestCase):
    def test_a_video_trashed_before_its_still_is_sent_holds_the_compound_unusable_and_the_still_is_never_sent(self):
        world, export = LiveWorld.prepared(self, "ingested", live, 1)
        real = managed_metadata.complete_receipt
        calls = []

        def trash_after_video(*args, **kwargs):
            report = real(*args, **kwargs)
            if not calls and report.outcome == "verified":
                calls.append(True)
                world.asset_named("IMG_3001.MOV").trashed = True
            return report
        with mock.patch.object(managed_metadata, "complete_receipt", trash_after_video), mock.patch.object(managed_ingest.time, "sleep"):
            world.finish(export)
        self.assertEqual((world.compound().hold, world.uploads(), world.status(export)), ("unusable", 1, ("imported", "done")))
        self.assertEqual([asset.name for asset in world.fake.state.assets], ["IMG_3001.MOV"])
        self.assertIn("2 items of export 1", world.alert("managed:held:1").message)
        finish_export.finish_ready(world.opened, world.settings, NOW + 10, world.tools)
        self.assertEqual(world.uploads(), 1)

    def test_a_video_changed_in_immich_before_its_still_is_sent_is_not_linked(self):
        world, export = LiveWorld.prepared(self, "ingested", live, 1)
        real = managed_metadata.complete_receipt
        calls = []

        def swap_after_video(*args, **kwargs):
            report = real(*args, **kwargs)
            if not calls and report.outcome == "verified":
                calls.append(True)
                world.asset_named("IMG_3001.MOV").kind = "IMAGE"
            return report
        with mock.patch.object(managed_metadata, "complete_receipt", swap_after_video), mock.patch.object(managed_ingest.time, "sleep"):
            world.finish(export)
        self.assertEqual((world.compound().hold, world.uploads()), ("unusable", 1))

    def test_a_still_returned_unlinked_is_pending_for_a_day_and_then_not_settled_and_the_export_completes(self):
        world, export = LiveWorld.prepared(self, "ingested", live, 1)
        world.fake.state.keep_unlinked = True
        with mock.patch.object(managed_ingest.time, "sleep"):
            world.finish(export)
            self.assertEqual(world.status(export), ("downloading", "placed"))
            self.assertEqual(world.receipts()["IMG_3001.HEIC"], ("bytes_verified", "created", "not_linked"))
            world.finish(export, at=NOW + managed_ingest.SETTLE_SECONDS - 1)
            self.assertEqual((world.status(export), world.receipts()["IMG_3001.HEIC"][2]), (("downloading", "placed"), "not_linked"))
            world.finish(export, at=NOW + managed_ingest.SETTLE_SECONDS)
        self.assertEqual(world.status(export), ("imported", "done"))
        self.assertEqual(world.receipts()["IMG_3001.HEIC"], ("bytes_verified", "created", managed_ingest.NOT_SETTLED))
        self.assertEqual(world.receipts()["IMG_3001.MOV"][0], "metadata_verified")
        self.assertIsNone(world.compound().committed_at)
        self.assertIn("2 items of export 1", world.alert("managed:held:1").message)

    def test_a_third_receipt_or_a_changed_member_stops_the_commit(self):
        world, export = LiveWorld.prepared(self, "ingested", live, 1)
        world.fake.state.keep_unlinked = False
        real = managed_compound.freeze

        def altered(opened, intent_id, key, members, now, wanted):
            frozen = real(opened, intent_id, key, members, now, wanted)
            opened.execute(update(ManagedCompoundMember).where(ManagedCompoundMember.role == "live_video").values(source_sha1="c" * 40))
            opened.commit()
            return frozen
        with mock.patch.object(managed_compound, "freeze", altered), mock.patch.object(managed_ingest.time, "sleep"):
            world.finish(export)
        self.assertEqual((world.compound().committed_at, world.status(export)), (None, ("downloading", "placed")))
        self.assertEqual(sorted(state for state, _, _ in world.receipts().values()), ["metadata_verified", "metadata_verified"])


class SameShotTests(unittest.TestCase):
    def test_a_live_photo_is_sent_as_one_compound_with_no_same_shot_check_before_anything_is_sent(self):
        world, export = LiveWorld.prepared(self, "ingested", live, 1)
        with mock.patch.object(managed_ingest.time, "sleep"):
            world.finish(export)
        self.assertEqual((world.uploads(), world.status(export)), (2, ("imported", "done")))
        self.assertNotIn(("POST", "/api/search/metadata"), world.fake.requests())
        self.assertEqual([hold for _, _, hold in world.receipts().values() if hold], [])
        self.assertFalse(hasattr(same_shot, "gate"))
        self.assertIsNotNone(world.compound().committed_at)


class ManifestTests(unittest.TestCase):
    def test_an_unknown_manifest_sends_nothing_for_a_pair_either(self):
        world, export = LiveWorld.prepared(self, "ingested", live, 1)
        world.opened.execute(update(managed_ingest.ManagedImportIntent).values(resource_manifest="{}"))
        world.opened.commit()
        world.finish(export)
        self.assertEqual((world.uploads(), world.count(ManagedCompound), world.status(export)), (0, 0, ("downloading", "placed")))


def sha1(data):
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


class MotionPhotoTests(unittest.TestCase):
    def prepared(self, build=motion_same):
        world, export = LiveWorld.prepared(self, "ingested", build, 1)
        return world, export, world.files()

    def settle(self, world, export, at=NOW, motion=None):
        tools = world.tools if motion is None else dataclasses.replace(world.tools, motion=motion)
        with mock.patch.object(managed_ingest.time, "sleep"):
            world.finish(export, at=at, tools=tools)

    def entry(self, world, name):
        world.opened.expire_all()
        return world.entry(f"{PHOTOS}{name}")

    def covers(self, world):
        world.opened.expire_all()
        return [(row.resource_key, row.still_receipt_id, row.source_sha1, row.expected_bytes, row.motion)
                for row in world.opened.execute(select(ManagedCoveredEntry).order_by(ManagedCoveredEntry.id)).scalars()]

    def still_receipt(self, world):
        key = f"takeout-entry:{self.entry(world, MOTION_STILL).id}"
        return world.opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == key)).scalar_one()

    def unsent(self, world):
        return managed_parity.counted(world.opened, managed_parity.unsent_entries(world.jo()))

    def kept(self, world, before):
        after = world.files()
        self.assertEqual({key: after.get(key) for key in before}, before)

    def test_a_still_carrying_the_same_video_goes_alone_and_its_separate_video_is_covered_with_no_exception_and_nothing_deleted(self):
        world, export, before = self.prepared()
        with no_leaks(self, KEY, SECRET, "PXL_20190704", world.fake.url):
            self.settle(world, export)
        self.assertEqual(world.status(export), ("imported", "done"))
        self.assertEqual((world.receipts(), world.uploads(), world.compound()), ({MOTION_STILL: ("committed", "created", None)}, 1, None))
        still, video = self.entry(world, MOTION_STILL), self.entry(world, MOTION_VIDEO)
        asset, = world.fake.state.assets
        self.assertEqual((asset.kind, asset.name, sha1(asset.data), asset.live_video_id), ("IMAGE", MOTION_STILL, still.sha1, None))
        self.assertEqual(self.covers(world), [(f"takeout-entry:{video.id}", self.still_receipt(world).id, video.sha1, video.bytes, "covered")])
        self.assertIsNone(world.alert("managed:held:1"))
        self.assertIsNone(world.alert("managed:pending:1"))
        self.assertEqual(self.unsent(world), 0)
        self.assertNotIn("no_receipt", [row.code for row in managed_parity.listed(world.opened, world.jo())])
        self.assertEqual([f"{m} {p}" for m, p in world.fake.requests() if not ALLOWED.fullmatch(f"{m} {p}")], [])
        self.assertEqual(world.google_only(), set())
        self.assertEqual(len(world.zips(export)), 1)
        self.kept(world, before)

    def test_freeing_the_zip_after_a_cover_keeps_the_separate_videos_bytes_in_the_inbox(self):
        world = LiveWorld(self)
        export = world.create(motion_same, parts=1, google_id="export-1")
        world.ingest_all(export, (1,))
        self.settle(world, export)
        reports = []
        for at in (NOW + 600, NOW + 1200):
            world.opened.expire_all()
            reports.append(part_free.free_ready(world.opened, world.settings, at))
        self.assertEqual([(report.parts, report.held, report.kept) for report in reports], [(1, 0, 1), (0, 0, 1)])
        video = self.entry(world, MOTION_VIDEO)
        self.assertEqual(world.zips(export), [])
        held = world.root / str(video.held_path)
        self.assertEqual((held.is_file(), sha1(held.read_bytes()), video.held_state), (True, video.sha1, None))
        self.assertEqual(len(self.covers(world)), 1)

    def test_a_still_whose_own_video_differs_goes_alone_and_the_separate_video_is_uploaded_alone_too(self):
        world, export, before = self.prepared(motion_differs)
        self.settle(world, export)
        committed = ("committed", "created", None)
        self.assertEqual((world.status(export), world.receipts(), world.uploads(), world.compound(), self.covers(world)),
                         (("imported", "done"), {MP4_STILL: committed, MP4_VIDEO: committed}, 2, None, []))
        still, video = world.asset_named(MP4_STILL), world.asset_named(MP4_VIDEO)
        self.assertEqual((still.kind, still.live_video_id, video.kind, video.visibility), ("IMAGE", None, "VIDEO", "timeline"))
        self.assertEqual((sha1(still.data), sha1(video.data)), (self.entry(world, MP4_STILL).sha1, self.entry(world, MP4_VIDEO).sha1))
        self.assertIsNone(world.alert("managed:held:1"))
        self.assertEqual(self.unsent(world), 0)
        self.kept(world, before)

    def test_a_still_whose_own_video_differs_sends_its_separate_clip_named_mp_alone_as_mp4_and_the_inbox_keeps_its_name(self):
        world, export, before = self.prepared(motion_mp_differs)
        with no_leaks(self, KEY, SECRET, "PXL_20190704", world.fake.url):
            self.settle(world, export)
        committed = ("committed", "created", None)
        self.assertEqual((world.status(export), world.receipts(), world.uploads(), self.covers(world)),
                         (("imported", "done"), {MOTION_STILL: committed, MOTION_VIDEO: committed}, 2, []))
        self.assertEqual(sorted(asset.name for asset in world.fake.state.assets), sorted([MOTION_STILL, f"{MOTION_VIDEO}.mp4"]))
        clip = world.asset_named(f"{MOTION_VIDEO}.mp4")
        self.assertEqual((clip.kind, sha1(clip.data), clip.visibility), ("VIDEO", self.entry(world, MOTION_VIDEO).sha1, "timeline"))
        self.assertIsNone(world.alert("managed:pending:1"))
        self.kept(world, before)

    def test_a_lone_clip_named_mp_goes_to_immich_as_mp4(self):
        world, export, before = self.prepared(lone_motion_clip)
        self.settle(world, export)
        self.assertEqual((world.status(export), world.receipts()), (("imported", "done"), {LONE_CLIP: ("committed", "created", None)}))
        asset, = world.fake.state.assets
        self.assertEqual((asset.name, asset.kind, sha1(asset.data)), (f"{LONE_CLIP}.mp4", "VIDEO", self.entry(world, LONE_CLIP).sha1))
        self.kept(world, before)

    def test_a_clip_named_mp_refused_by_an_earlier_version_is_sent_as_mp4_on_the_next_tick_without_anyone_acting(self):
        world, export, before = self.prepared(lone_motion_clip)
        with mock.patch.object(managed_metadata, "sendable_name", lambda name, handle: name):
            self.settle(world, export)
        self.assertEqual((world.status(export), world.fake.state.assets, world.uploads()), (("downloading", "placed"), [], 1))
        self.assertNotEqual(world.receipts()[LONE_CLIP][0], "committed")
        self.settle(world, export, at=NOW + 10)
        self.assertEqual((world.status(export), world.receipts()), (("imported", "done"), {LONE_CLIP: ("committed", "created", None)}))
        self.assertEqual([asset.name for asset in world.fake.state.assets], [f"{LONE_CLIP}.mp4"])
        self.kept(world, before)

    def test_no_video_read_out_of_the_still_uploads_both_halves_alone(self):
        world, export, before = self.prepared(motion_same_mp4)
        self.settle(world, export, motion=lambda path: None)
        committed = ("committed", "created", None)
        self.assertEqual((world.status(export), world.receipts(), world.uploads(), self.covers(world)),
                         (("imported", "done"), {MP4_STILL: committed, MP4_VIDEO: committed}, 2, []))
        self.assertIsNone(world.alert("managed:held:1"))
        self.kept(world, before)

    def test_a_video_that_cannot_be_read_out_of_the_still_sends_nothing_and_waits_and_the_next_run_covers_it(self):
        world, export, before = self.prepared()

        def broken(path):
            raise exiftool.Unreadable("exiftool could not read the embedded video")

        self.settle(world, export, motion=broken)
        self.assertEqual((world.status(export), world.receipts(), world.uploads(), self.covers(world)), (("downloading", "placed"), {}, 0, []))
        self.assertIn("2 uploads of export 1", world.alert("managed:pending:1").message)
        self.assertIsNone(world.alert("managed:held:1"))
        self.kept(world, before)
        self.settle(world, export, at=NOW + 10)
        self.assertEqual((world.status(export), world.uploads(), len(self.covers(world))), (("imported", "done"), 1, 1))
        self.assertIsNone(world.alert("managed:held:1"))

    def test_a_separate_video_waits_while_its_still_is_not_committed_and_is_covered_once_it_is(self):
        world, export, before = self.prepared()
        world.fake.state.intercept = lambda method, path, slug: 503 if (method, path) == ("POST", "/api/assets") else None
        self.settle(world, export)
        self.assertEqual((world.status(export), self.covers(world)), (("downloading", "placed"), []))
        self.assertIn("2 uploads of export 1", world.alert("managed:pending:1").message)
        world.fake.state.intercept = None
        self.settle(world, export, at=NOW + 2 * managed_upload.LEASE_SECONDS)
        self.assertEqual((world.status(export), len(self.covers(world)), world.receipts()),
                         (("imported", "done"), 1, {MOTION_STILL: ("committed", "created", None)}))
        self.assertEqual(len([asset for asset in world.fake.state.assets if sha1(asset.data) == self.entry(world, MOTION_STILL).sha1]), 1)
        self.assertIsNone(world.alert("managed:held:1"))
        self.kept(world, before)

    def test_a_run_interrupted_after_the_still_is_committed_covers_the_video_on_the_next_runs_without_sending_again(self):
        world, export, before = self.prepared()
        export_id = export.id
        real, crashed = managed_ingest.Uploads.cover, []

        def crash_once(*args, **kwargs):
            if not crashed:
                crashed.append(True)
                raise Crash()
            return real(*args, **kwargs)
        with mock.patch.object(managed_ingest.Uploads, "cover", crash_once), self.assertRaises(Crash):
            self.settle(world, export)
        world.reopen()
        self.assertEqual((world.receipts(), world.uploads(), self.covers(world)), ({MOTION_STILL: ("committed", "created", None)}, 1, []))
        export = world.opened.get(Export, export_id)
        self.settle(world, export, at=NOW + 10)
        with mock.patch.object(managed_ingest.time, "sleep"):
            finish_export.finish_ready(world.opened, world.settings, NOW + 20, world.tools)
        self.assertEqual((world.status(export), world.uploads(), len(self.covers(world)), world.count(ManagedImportReceipt)), (("imported", "done"), 1, 1, 1))
        self.assertIsNone(world.alert("managed:held:1"))
        self.kept(world, before)

    def test_a_separate_video_recorded_again_with_other_bytes_after_it_was_compared_is_not_covered_and_stays_in_the_inbox(self):
        world, export, before = self.prepared()
        real = managed_ingest.Uploads.motion_of

        def then_recorded_again(uploads, still, video, source):
            found = real(uploads, still, video, source)
            with world.engine.begin() as connection:
                connection.execute(update(TakeoutEntry).where(TakeoutEntry.id == video.root.id).values(sha1="d" * 40))
            return found
        with mock.patch.object(managed_ingest.Uploads, "motion_of", then_recorded_again):
            self.settle(world, export)
        self.assertEqual((world.receipts(), world.uploads(), self.covers(world)), ({MOTION_STILL: ("committed", "created", None)}, 1, []))
        self.assertIn("1 item of export 1", world.alert("managed:held:1").message)
        self.assertEqual(self.unsent(world), 1)
        self.kept(world, before)

    def test_a_still_whose_copy_changed_sends_nothing_and_is_held_with_its_video(self):
        world, export, before = self.prepared()
        real = managed_ingest.Uploads.motion_of

        def changed(uploads, still, video, source):
            return real(uploads, dataclasses.replace(still, root=mock.Mock(sha1="e" * 40, bytes=still.root.bytes)), video, source)
        with mock.patch.object(managed_ingest.Uploads, "motion_of", changed):
            self.settle(world, export)
        self.assertEqual((world.receipts(), world.uploads(), self.covers(world)), ({}, 0, []))
        self.assertIn("2 items of export 1", world.alert("managed:held:1").message)
        self.kept(world, before)

