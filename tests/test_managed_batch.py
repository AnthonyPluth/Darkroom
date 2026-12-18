import contextlib
import dataclasses
import itertools
import types
import unittest
from collections import Counter
from unittest import mock

from sqlalchemy import event

from darkroom.domain import managed_ingest, managed_metadata, managed_upload
from darkroom.providers import immich
from darkroom.storage.models import ManagedImportReceipt
from tests import shared
from tests.fakes import immich as fake_immich
from tests.test_managed_ingest import ManagedWorld
from tests.test_managed_live_photo import LiveWorld, live
from tests.test_part_ingest import Crash

PHOTOS = 4
EXTRACTION_SECONDS = 3.0


def chunk(builder):
    for number in range(PHOTOS):
        builder.photo(f"IMG_{4001 + number}.JPG", gps=(45.4, 12.3), description="A made-up quay", part=0)
    builder.live_photo("IMG_3001", part=0, video_gps=(40.7, -74.0))


class Clock:
    def __init__(self):
        self.at, self.paused = 0.0, []

    def monotonic(self):
        return self.at

    def pause(self, seconds):
        self.paused.append(seconds)
        self.at += seconds


class ReceiptReads:
    def __init__(self):
        self.inside, self.rows = False, 0
        self.real = managed_ingest.Uploads.receipt

    def receipt(self, uploads, item, tags):
        self.inside = True
        try:
            return self.real(uploads, item, tags)
        finally:
            self.inside = False

    def loaded(self, *args):
        self.rows += self.inside

    def __enter__(self):
        event.listen(ManagedImportReceipt, "load", self.loaded)
        event.listen(ManagedImportReceipt, "refresh", self.loaded)
        self.patched = mock.patch.object(managed_ingest.Uploads, "receipt", lambda uploads, item, tags: self.receipt(uploads, item, tags))
        self.patched.start()
        return self

    def __exit__(self, *exc):
        self.patched.stop()
        event.remove(ManagedImportReceipt, "load", self.loaded)
        event.remove(ManagedImportReceipt, "refresh", self.loaded)


class BatchedWaitTests(unittest.TestCase):
    def finished(self, clock, crash_after=None):
        world = ManagedWorld(self)
        export = world.create(chunk, parts=1)
        world.ingest_all(export, (1,))
        world.fake.state.extraction_delay = EXTRACTION_SECONDS
        before = len(world.fake.requests())

        def pause(seconds):
            if crash_after is not None and len(clock.paused) == crash_after:
                raise Crash()
            clock.pause(seconds)
        fake_time = types.SimpleNamespace(monotonic=clock.monotonic, sleep=lambda seconds: None)
        with mock.patch.object(fake_immich, "time", fake_time), mock.patch.object(managed_ingest.time, "sleep", pause):
            try:
                world.finish(export)
            except Crash:
                world.opened.rollback()
        return world, export, world.fake.requests()[before:]

    def test_a_chunk_waits_once_per_polling_round_and_asks_immich_no_more_than_before(self):
        clock = Clock()
        world, export, asked = self.finished(clock)
        self.assertEqual(world.status(export), ("imported", "done"))
        self.assertEqual(Counter(state for state, _, _ in world.receipts().values()), Counter(committed=PHOTOS + 2))
        self.assertEqual((len(clock.paused), sum(clock.paused)), (4, 4 * managed_upload.POLL_SECONDS))
        self.assertEqual(Counter(asked)[("POST", "/api/assets")], PHOTOS + 2)
        self.assertEqual(len(asked), 65)

    def test_a_size_never_reported_leaves_each_photo_pending_after_its_five_reads_with_one_wait_per_round(self):
        clock = Clock()
        world = ManagedWorld(self)
        export = world.create(chunk, parts=1)
        world.ingest_all(export, (1,))
        world.fake.state.omit_size = True
        before = len(world.fake.requests())
        with mock.patch.object(managed_ingest.time, "sleep", clock.pause):
            world.finish(export)
        reads = Counter(path for method, path in world.fake.requests()[before:] if method == "GET" and path.startswith("/api/assets/"))
        self.assertEqual(world.status(export), ("downloading", "placed"))
        self.assertEqual(Counter(state for state, _, _ in world.receipts().values()), Counter(returned=PHOTOS + 1, prepared=1))
        self.assertEqual(sorted(reads.values()), [managed_upload.POLLS] * (PHOTOS + 1))
        self.assertEqual(clock.paused, [managed_upload.POLL_SECONDS] * (managed_upload.POLLS - 1))

    def test_metadata_that_never_matches_is_held_as_a_mismatch_after_five_looks_with_one_wait_per_round(self):
        clock = Clock()
        world = ManagedWorld(self)
        export = world.create(chunk, parts=1)
        world.ingest_all(export, (1,))
        with mock.patch.object(managed_ingest.time, "sleep", clock.pause), mock.patch("tests.fakes.immich.extract", return_value={"dateTimeOriginal": None}):
            world.finish(export)
        singles = {name: found for name, found in world.receipts().items() if name.endswith(".JPG")}
        self.assertEqual(singles, {f"IMG_{4001 + number}.JPG": ("bytes_verified", "created", "mismatch") for number in range(PHOTOS)})
        self.assertEqual(world.status(export), ("downloading", "placed"))
        self.assertEqual(clock.paused, [managed_upload.POLL_SECONDS] * (managed_upload.POLLS - 1))

    def test_a_crash_between_the_upload_pass_and_the_checks_resumes_from_the_receipts(self):
        clock = Clock()
        world, export, _ = self.finished(clock, crash_after=0)
        self.assertEqual(world.status(export), ("downloading", "placed"))
        self.assertEqual(Counter(state for state, _, _ in world.receipts().values()), Counter(returned=PHOTOS + 1, prepared=1))
        uploads = world.fake.requests().count(("POST", "/api/assets"))
        clock.at += EXTRACTION_SECONDS
        with mock.patch.object(fake_immich, "time", types.SimpleNamespace(monotonic=clock.monotonic, sleep=lambda seconds: None)), \
                mock.patch.object(managed_ingest.time, "sleep", clock.pause), ReceiptReads() as reads:
            world.finish(export)
        self.assertEqual(reads.rows, PHOTOS)
        self.assertEqual(world.status(export), ("imported", "done"))
        self.assertEqual(Counter(state for state, _, _ in world.receipts().values()), Counter(committed=PHOTOS + 2))
        self.assertEqual(world.fake.requests().count(("POST", "/api/assets")), uploads + 1)


def one(builder):
    builder.photo("IMG_4101.JPG", gps=(45.4, 12.3), description="A made-up quay", part=0)


NEVER = None
LOOKS = (1, 2, managed_upload.POLLS - 1, managed_upload.POLLS, NEVER)


class Scripted:
    def __init__(self, size_on, metadata_on, mismatched):
        self.size_on, self.metadata_on, self.mismatched = size_on, metadata_on, mismatched
        self.reads, self.looks, self.paused = Counter(), Counter(), []
        self.real_stored, self.real_extracted = immich.ManagedReader.verify_stored, immich.ManagedReader.extracted

    def verify_stored(self, reader, asset_id, sha1, size):
        self.reads[asset_id] += 1
        if self.size_on is NEVER or self.reads[asset_id] < self.size_on:
            raise immich.SizeNotReported("Immich has not reported the stored file's size")
        return self.real_stored(reader, asset_id, sha1, size)

    def extracted(self, reader, asset_id):
        asset, seen = self.real_extracted(reader, asset_id)
        self.looks[asset_id] += 1
        if self.metadata_on is NEVER or self.looks[asset_id] < self.metadata_on:
            return asset, dataclasses.replace(seen, taken=None) if self.mismatched and seen is not None else None
        return asset, seen

    def patches(self):
        return (mock.patch.object(immich.ManagedReader, "verify_stored", lambda reader, *args: self.verify_stored(reader, *args)),
                mock.patch.object(immich.ManagedReader, "extracted", lambda reader, asset_id: self.extracted(reader, asset_id)),
                mock.patch.object(managed_ingest.time, "sleep", self.paused.append))


def per_photo(script):
    def receipt_steps(opened, reader, resource, now, live_video_id=None):
        return managed_metadata.complete_receipt(opened, reader, resource, now, script.paused.append, live_video_id)
        yield

    def live_photo_steps(opened, reader, video, still, now):
        return managed_metadata.complete_live_photo(opened, reader, video, still, now, script.paused.append)
        yield
    return (mock.patch.object(managed_metadata, "receipt_steps", receipt_steps), mock.patch.object(managed_metadata, "live_photo_steps", live_photo_steps))


class SamePerPhotoOutcomeTests(unittest.TestCase):
    def outcome(self, world_class, build, size_on, metadata_on, mismatched, reference):
        case = shared.Scaffold()
        try:
            world, export = world_class.prepared(case, "ingested", build, 1)
            script = Scripted(size_on, metadata_on, mismatched)
            with contextlib.ExitStack() as patched:
                for each in (*script.patches(), *(per_photo(script) if reference else ())):
                    patched.enter_context(each)
                world.finish(export)
            return world.status(export), world.receipts(), len(script.paused), world.fake.requests().count(("POST", "/api/assets"))
        finally:
            case.doCleanups()

    def compare(self, world_class, build):
        for size_on, metadata_on, mismatched in itertools.product(LOOKS, LOOKS, (False, True)):
            with self.subTest(size_on=size_on, metadata_on=metadata_on, mismatched=mismatched):
                expected = self.outcome(world_class, build, size_on, metadata_on, mismatched, reference=True)
                self.assertEqual(self.outcome(world_class, build, size_on, metadata_on, mismatched, reference=False), expected)

    def test_a_photo_ends_as_it_does_when_sent_alone_for_every_read_and_look_its_size_and_metadata_appear_on(self):
        self.compare(ManagedWorld, one)

    def test_a_live_photo_ends_as_it_does_when_sent_alone_for_every_read_and_look_its_size_and_metadata_appear_on(self):
        self.compare(LiveWorld, live)


if __name__ == "__main__":
    unittest.main()
