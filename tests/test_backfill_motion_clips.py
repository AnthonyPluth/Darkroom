import itertools
import unittest
import uuid
from unittest import mock

from sqlalchemy import delete, select, update

from darkroom.domain import backfill, managed_metadata, xmp
from darkroom.providers import exiftool
from darkroom.server import mcp
from darkroom.storage import kept_log
from darkroom.storage.models import (DedupeDecision, DuplicateRemoval, Event, Export, ManagedAssetVersion, ManagedBackfillDecision, ManagedBackfillItem, ManagedImportIntent,
                                     ManagedImportReceipt, MediaItem)
from tests.fakes.immich import FakeAsset, extract
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_backfill import (MOTION_STILL, MOTION_VIDEO, MP4_STILL, MP4_VIDEO, NO_PAUSE, BackfillWorld, motion_differs, motion_mp_differs, motion_same,
                                 motion_same_mp4, sha1)
from tests.test_backfill_actions import row_of
from tests.test_backfill_held_halves import everything, opted
from tests.test_managed_ingest import KEY, OWNER, SECRET

NOT_EXTRACTED_TOOLS = backfill.Tools(motion=lambda path: None, pause=lambda seconds: None)
BUILDS = {backfill.COVERED: (motion_same, MOTION_STILL, MOTION_VIDEO, NO_PAUSE), backfill.DIFFERS: (motion_differs, MP4_STILL, MP4_VIDEO, NO_PAUSE),
          backfill.NOT_EXTRACTED: (motion_same_mp4, MP4_STILL, MP4_VIDEO, NOT_EXTRACTED_TOOLS)}


def lose_the_pair(world, clip):
    world.opened.execute(delete(DedupeDecision))
    world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == clip.id)
                         .values(outcome="exception", reason=backfill.LIVE_DEAD_END, version_id=None, receipt_id=None))
    world.opened.commit()


def held_clip(test, motion, send_clip=False):
    build, still_name, clip_name, tools = BUILDS[motion]
    world = BackfillWorld.ran(test, build, 1)[0]
    still, clip = world.google_only_item(still_name), world.google_only_item(clip_name)
    takeout = backfill.Backfill.takeout

    def still_only(runner, item, track=True):
        if item.id == clip.id and not send_clip:
            runner.exception(item, "pending")
            return
        takeout(runner, item, track)

    with mock.patch.object(backfill.Backfill, "takeout", still_only):
        world.backfill(tools=tools)
    lose_the_pair(world, clip)
    test.assertEqual((row_of(world, still.id).outcome, row_of(world, still.id).motion), ("mapped", motion))
    test.assertEqual((row_of(world, clip.id).reason, row_of(world, clip.id).motion), (backfill.LIVE_DEAD_END, motion))
    if motion == backfill.COVERED:
        test.assertEqual(row_of(world, clip.id).covered_by_item_id, still.id)
    return world, still, clip


def batch(world, at=NOW + 150):
    return backfill.Backfill(world.opened, world.settings, world.photos, opted(world), mock.Mock(spec=[]), at, NO_PAUSE)


def counted(test, world):
    found = batch(world).held_motion()
    counts = {key: value for key, value in found.items() if key != "items"}
    test.assertEqual(sum(counts.values()), found["items"])
    for key in counts:
        motion, still, cause = key.split(backfill.SEPARATOR)
        test.assertIn(motion, backfill.MOTIONS)
        test.assertTrue(still in backfill.MOTION_STILLS, key)
        test.assertIn(cause, backfill.MOTION_CAUSES)
        test.assertIsNotNone(kept_log.FIELD_NAME.fullmatch(key))
    return found


def decisions(world):
    world.opened.expire_all()
    return world.opened.execute(select(ManagedBackfillItem.item_id, ManagedBackfillDecision.action, ManagedBackfillDecision.prior_reason,
                                       ManagedBackfillDecision.decided_by_person_id)
                                .join(ManagedBackfillItem, ManagedBackfillItem.id == ManagedBackfillDecision.backfill_item_id)).all()


def half_alone_events(world):
    world.opened.expire_all()
    return world.opened.execute(select(Event.subject, Event.detail).where(Event.type == backfill.HALF_ALONE_EVENT[0])).all()


class CoveredClipTests(unittest.TestCase):
    def test_a_covered_clip_held_as_a_half_is_covered_by_its_mapped_still_and_nothing_is_uploaded(self):
        world, still, clip = held_clip(self, backfill.COVERED)
        before, uploads, assets = world.library(), len(world.uploads()), len(world.fake.state.assets)
        self.assertEqual(counted(self, world), {"items": 1, "covered__mapped__nothing_refuses": 1})
        with no_leaks(self, KEY, SECRET, "PXL_20190704", world.fake.url):
            summary = world.backfill(at=NOW + 200)
        kept, covered = row_of(world, still.id), row_of(world, clip.id)
        self.assertEqual((covered.outcome, covered.reason, covered.version_id, covered.receipt_id, covered.covered_by_item_id, covered.motion, covered.since),
                         (backfill.COVERED, None, kept.version_id, None, still.id, backfill.COVERED, NOW + 200))
        self.assertEqual((summary.covered, world.report(), len(world.uploads()), len(world.fake.state.assets), world.library()), (1, {}, uploads, assets, before))
        self.assertEqual((decisions(world), half_alone_events(world), counted(self, world)), ([], [], {"items": 0}))
        world.backfill(at=NOW + 300)
        self.assertEqual((row_of(world, clip.id).since, len(world.uploads()), world.library()), (NOW + 200, uploads, before))

    def test_a_covered_clip_stays_held_and_is_never_sent_while_its_still_is_not_mapped_and_is_covered_once_it_is(self):
        world, still, clip = held_clip(self, backfill.COVERED)
        version_id = row_of(world, still.id).version_id
        world.opened.execute(update(ManagedAssetVersion).where(ManagedAssetVersion.id == version_id).values(state="observed"))
        world.opened.commit()
        uploads, before = len(world.uploads()), world.library()
        self.assertEqual(counted(self, world), {"items": 1, "covered__mapped_unverified__still_not_mapped": 1})
        world.backfill(at=NOW + 200)
        self.assertEqual((row_of(world, clip.id).outcome, row_of(world, clip.id).reason, len(world.uploads())), ("exception", backfill.LIVE_DEAD_END, uploads))
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == still.id)
                             .values(outcome="exception", reason="unknown_offset", version_id=None))
        world.opened.commit()
        self.assertEqual(counted(self, world), {"items": 1, "covered__held_unknown_offset__still_not_mapped": 1})
        with mock.patch.object(backfill.Backfill, "takeout", lambda runner, item, track=True: None):
            world.backfill(at=NOW + 250)
        self.assertEqual((row_of(world, clip.id).outcome, row_of(world, clip.id).reason, len(world.uploads())), ("exception", backfill.LIVE_DEAD_END, uploads))
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == still.id).values(outcome="mapped", reason=None, version_id=version_id))
        world.opened.execute(update(ManagedAssetVersion).where(ManagedAssetVersion.id == version_id).values(state="bytes_verified"))
        world.opened.commit()
        summary = world.backfill(at=NOW + 300)
        self.assertEqual((summary.covered, row_of(world, clip.id).outcome, row_of(world, clip.id).version_id, len(world.uploads()), world.library()),
                         (1, backfill.COVERED, version_id, uploads, before))

    def test_a_still_whose_bytes_changed_since_it_was_mapped_covers_nothing(self):
        world, still, clip = held_clip(self, backfill.COVERED)
        world.opened.execute(update(MediaItem).where(MediaItem.id == still.id).values(sha1="e" * 40))
        world.opened.commit()
        world.backfill(at=NOW + 200)
        self.assertEqual((row_of(world, clip.id).outcome, row_of(world, clip.id).reason), ("exception", backfill.LIVE_DEAD_END))

    def test_a_covered_clip_whose_still_is_gone_or_not_a_still_stays_held_and_is_counted(self):
        for change in ("gone", "other", "named"):
            with self.subTest(change=change):
                world, still, clip = held_clip(self, backfill.COVERED)
                row = row_of(world, clip.id)
                if change == "gone":
                    row.covered_by_item_id = None
                elif change == "other":
                    world.opened.get(MediaItem, still.id).person_id = world.ids["sam"]
                else:
                    row.covered_by_item_id = clip.id
                world.opened.commit()
                self.assertEqual(counted(self, world), {"items": 1, "covered__not_found__still_not_found": 1})
                world.backfill(at=NOW + 200)
                self.assertEqual(row_of(world, clip.id).reason, backfill.LIVE_DEAD_END)

    def test_a_clip_whose_contents_change_while_it_is_covered_is_left_held(self):
        world, _still, clip = held_clip(self, backfill.COVERED)
        cover = backfill.Backfill.cover_clip

        def recorded_again(runner, one):
            with world.engine.begin() as connection:
                connection.execute(update(MediaItem).where(MediaItem.id == clip.id).values(sha1="d" * 40))
            cover(runner, one)

        with mock.patch.object(backfill.Backfill, "cover_clip", recorded_again):
            summary = world.backfill(at=NOW + 200)
        self.assertEqual((summary.covered, row_of(world, clip.id).outcome, row_of(world, clip.id).reason), (0, "exception", backfill.LIVE_DEAD_END))


class DifferingClipTests(unittest.TestCase):
    def test_a_differing_or_unextracted_clip_held_as_a_half_goes_to_immich_alone_with_the_lone_half_decision(self):
        for motion in (backfill.DIFFERS, backfill.NOT_EXTRACTED):
            with self.subTest(motion=motion):
                world, still, clip = held_clip(self, motion)
                before, kept = world.library(), row_of(world, still.id).version_id
                self.assertEqual(counted(self, world), {"items": 1, f"{motion}__mapped__nothing_refuses": 1})
                with no_leaks(self, KEY, SECRET, "PXL_20190705", world.fake.url):
                    summary = world.backfill(at=NOW + 200, tools=BUILDS[motion][3])
                row = row_of(world, clip.id)
                self.assertEqual((row.outcome, row.reason, row.motion, row.covered_by_item_id), ("mapped", None, motion, None))
                asset = world.opened.get(ManagedAssetVersion, row.version_id)
                self.assertEqual((asset.sha1, world.by_id(asset.asset_id).kind, sha1(world.by_id(asset.asset_id).data)), (clip.sha1, "VIDEO", clip.sha1))
                self.assertEqual((summary.sent, len(world.uploads()), world.report(), world.library()), (1, 2, {}, before))
                self.assertEqual(decisions(world), [(clip.id, backfill.OWNER_HALF_ALONE, backfill.LIVE_DEAD_END, None)])
                self.assertEqual(half_alone_events(world), [(f"backfill {row.id}", backfill.HALF_ALONE_EVENT[1])])
                self.assertEqual((row_of(world, still.id).outcome, row_of(world, still.id).version_id), ("mapped", kept))
                self.assertEqual(counted(self, world), {"items": 0})
                world.backfill(at=NOW + 300, tools=BUILDS[motion][3])
                self.assertEqual((len(world.uploads()), len(decisions(world)), len(half_alone_events(world))), (2, 1, 1))

    def test_a_clip_named_mp_goes_alone_as_mp4(self):
        world = BackfillWorld.ran(self, motion_mp_differs, 1)[0]
        clip = world.google_only_item(MOTION_VIDEO)
        takeout = backfill.Backfill.takeout

        def still_only(runner, item, track=True):
            if item.id == clip.id:
                runner.exception(item, "pending")
                return
            takeout(runner, item, track)

        with mock.patch.object(backfill.Backfill, "takeout", still_only):
            world.backfill()
        lose_the_pair(world, clip)
        world.backfill(at=NOW + 200)
        self.assertEqual(row_of(world, clip.id).outcome, "mapped")
        self.assertEqual(sorted(asset.name for asset in world.fake.state.assets), sorted([MOTION_STILL, f"{MOTION_VIDEO}.mp4"]))

    def test_a_clip_whose_bytes_changed_on_disk_is_not_sent(self):
        world, _still, clip = held_clip(self, backfill.DIFFERS)
        (world.root / clip.path).write_bytes(b"made-up other video bytes")
        before = world.library()
        world.backfill(at=NOW + 200)
        self.assertEqual((row_of(world, clip.id).reason, len(world.uploads()), world.library()), ("changed", 1, before))

    def test_a_clip_whose_record_changes_while_it_is_decided_is_left_held_with_no_decision(self):
        world, _still, clip = held_clip(self, backfill.DIFFERS)
        alone = backfill.Backfill.clip_alone

        def recorded_again(runner, one):
            with world.engine.begin() as connection:
                connection.execute(update(MediaItem).where(MediaItem.id == clip.id).values(sha1="d" * 40))
            return alone(runner, one)

        with mock.patch.object(backfill.Backfill, "clip_alone", recorded_again):
            world.backfill(at=NOW + 200)
        self.assertEqual((row_of(world, clip.id).reason, decisions(world), len(world.uploads())), (backfill.LIVE_DEAD_END, [], 1))

    def test_a_clip_immich_already_holds_is_matched_and_not_uploaded_again(self):
        world, _still, clip = held_clip(self, backfill.DIFFERS)
        path = world.root / clip.path
        intended = managed_metadata.intend(exiftool.read([path])[path], xmp.GoogleMetadata.of(clip.sidecar_json), "VIDEO", corrects=True)
        packet = managed_metadata.sidecar_source(intended)
        held = world.fake.add_asset(FakeAsset(str(uuid.uuid4()), OWNER, world.data(clip), name=MP4_VIDEO, kind="VIDEO",
                                              exif=extract(world.data(clip), None if packet is None else packet.reader.read())))
        world.backfill(at=NOW + 200)
        receipt = world.opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{clip.id}")).scalar_one()
        self.assertEqual((receipt.asset_id, receipt.upload_outcome, len(world.uploads())), (held.id, "duplicate", 1))
        self.assertEqual(len([asset for asset in world.fake.state.assets if sha1(asset.data) == clip.sha1]), 1)
        row = row_of(world, clip.id)
        self.assertEqual((row.outcome, row.reason, world.opened.get(ManagedAssetVersion, row.version_id).asset_id), ("mapped", None, held.id))

    def test_a_clip_sent_before_resumes_its_own_receipt_and_is_mapped_without_a_second_upload(self):
        world, _still, clip = held_clip(self, backfill.DIFFERS, send_clip=True)
        receipt = world.opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{backfill.KEY}{clip.id}")).scalar_one()
        self.assertEqual((receipt.state, len(world.uploads())), ("committed", 2))
        self.assertEqual(counted(self, world), {"items": 1, "differs__mapped__nothing_refuses": 1})
        world.backfill(at=NOW + 200)
        row = row_of(world, clip.id)
        self.assertEqual((row.outcome, row.receipt_id, len(world.uploads())), ("mapped", receipt.id, 2))
        self.assertEqual(world.opened.get(ManagedAssetVersion, row.version_id).asset_id, receipt.asset_id)

    def test_a_clip_whose_still_the_backfill_has_still_to_try_waits_for_it(self):
        world, still, clip = held_clip(self, backfill.DIFFERS)
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == still.id).values(outcome="exception", reason="pending", version_id=None))
        world.opened.commit()
        self.assertEqual(counted(self, world), {"items": 1, "differs__waiting__still_waiting": 1})
        runner = batch(world)
        runner.motion_backlog(None)
        self.assertEqual((row_of(world, clip.id).reason, decisions(world)), (backfill.LIVE_DEAD_END, []))
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == still.id).values(reason="unknown_offset"))
        world.opened.commit()
        self.assertEqual(counted(self, world), {"items": 1, "differs__held_unknown_offset__nothing_refuses": 1})
        batch(world).motion_backlog(None)
        self.assertEqual((row_of(world, clip.id).reason, len(decisions(world))), ("pending", 1))

    def test_a_clip_whose_still_is_not_found_with_its_motion_result_goes_alone_on_its_recorded_result(self):
        cases = {
            "not_found": (lambda world, still: rename(world, still), "not_found"),
            "unrecorded": (lambda world, still: setattr(row_of(world, still.id), "motion", None), "unrecorded"),
            "other_motion": (lambda world, still: setattr(row_of(world, still.id), "motion", backfill.NOT_EXTRACTED), "unrecorded"),
            "other_export": (lambda world, still: setattr(world.opened.get(MediaItem, still.id), "export_id", None), "other_export"),
            "ambiguous": (lambda world, still: twin(world, still), "ambiguous"),
            "ambiguous_other_exports": (lambda world, still: (setattr(world.opened.get(MediaItem, still.id), "export_id", None), twin(world, still, None)),
                                        "ambiguous"),
            "same_export_first": (lambda world, still: twin(world, still, None), "mapped"),
        }
        for case, (change, found) in cases.items():
            with self.subTest(case=case):
                world, still, clip = held_clip(self, backfill.DIFFERS)
                change(world, still)
                world.opened.commit()
                self.assertEqual(counted(self, world), {"items": 1, f"differs__{found}__nothing_refuses": 1})
                summary = world.backfill(at=NOW + 200)
                row = row_of(world, clip.id)
                self.assertEqual((row.outcome, row.reason, row.motion, summary.sent, len(world.uploads())), ("mapped", None, backfill.DIFFERS, 1, 2))
                self.assertEqual(world.opened.get(ManagedAssetVersion, row.version_id).sha1, clip.sha1)
                self.assertEqual(decisions(world), [(clip.id, backfill.OWNER_HALF_ALONE, backfill.LIVE_DEAD_END, None)])
                self.assertEqual(counted(self, world), {"items": 0})

    def test_a_clip_whose_still_has_no_row_waits_while_the_backfill_has_still_to_try_it(self):
        world, still, clip = held_clip(self, backfill.DIFFERS)
        world.opened.execute(delete(ManagedBackfillItem).where(ManagedBackfillItem.item_id == still.id))
        world.opened.commit()
        self.assertEqual(counted(self, world), {"items": 1, "differs__unrecorded__still_waiting": 1})
        batch(world).motion_backlog(None)
        self.assertEqual((row_of(world, clip.id).reason, decisions(world)), (backfill.LIVE_DEAD_END, []))
        world.backfill(at=NOW + 200)
        self.assertEqual((row_of(world, still.id).outcome, row_of(world, still.id).reason, row_of(world, still.id).motion),
                         ("exception", backfill.LIVE_DEAD_END, None))
        self.assertEqual(row_of(world, clip.id).reason, backfill.LIVE_DEAD_END)
        self.assertEqual(counted(self, world), {"items": 1, "differs__unrecorded__nothing_refuses": 1})
        world.backfill(at=NOW + 300)
        self.assertEqual((row_of(world, clip.id).outcome, len(decisions(world)), len(world.uploads())), ("mapped", 1, 2))

    def test_a_clip_whose_still_of_another_export_the_backfill_has_still_to_try_waits_for_it(self):
        world, still, clip = held_clip(self, backfill.DIFFERS)
        world.opened.get(MediaItem, still.id).export_id = None
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == still.id).values(outcome="exception", reason="pending", version_id=None))
        world.opened.commit()
        self.assertEqual(counted(self, world), {"items": 1, "differs__other_export__still_waiting": 1})
        batch(world).motion_backlog(None)
        self.assertEqual((row_of(world, clip.id).reason, decisions(world)), (backfill.LIVE_DEAD_END, []))
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == still.id).values(reason="unknown_offset"))
        world.opened.commit()
        self.assertEqual(counted(self, world), {"items": 1, "differs__other_export__nothing_refuses": 1})
        batch(world).motion_backlog(None)
        self.assertEqual((row_of(world, clip.id).reason, len(decisions(world))), ("pending", 1))

    def test_a_clip_with_no_still_found_keeps_its_own_refusals(self):
        world, still, clip = held_clip(self, backfill.DIFFERS)
        rename(world, still)
        world.opened.add(DuplicateRemoval(person_id=clip.person_id, kept_item_id=clip.id, removed_item_id=None, kept_path=clip.path, kept_sha1=clip.sha1,
                                          removed_path="jo/originals/immich/gone.mp4", removed_sha1="b" * 40, removed_source="phone",
                                          rule="takeout_better", tier=2, state="pending", created_at=NOW))
        world.opened.commit()
        self.assertEqual(counted(self, world), {"items": 1, "differs__not_found__copy_being_removed": 1})
        world.backfill(at=NOW + 200)
        self.assertEqual((row_of(world, clip.id).reason, decisions(world), len(world.uploads())), (backfill.LIVE_DEAD_END, [], 1))

    def test_a_clip_whose_still_waits_is_not_sent_when_a_still_turns_up_under_the_lock(self):
        world, still, clip = held_clip(self, backfill.DIFFERS)
        named = still.path
        rename(world, still)
        world.opened.commit()
        alone = backfill.Backfill.clip_alone

        def still_back(runner, one):
            with world.engine.begin() as connection:
                connection.execute(update(MediaItem).where(MediaItem.id == still.id).values(path=named))
                connection.execute(delete(ManagedBackfillItem).where(ManagedBackfillItem.item_id == still.id))
            return alone(runner, one)

        with mock.patch.object(backfill.Backfill, "clip_alone", still_back):
            batch(world).motion_backlog(None)
        self.assertEqual((row_of(world, clip.id).reason, decisions(world), len(world.uploads())), (backfill.LIVE_DEAD_END, [], 1))


def rename(world, still):
    item = world.opened.get(MediaItem, still.id)
    item.path = still.path.replace("PXL_20190705", "PXL_20190706")


def twin(world, still, export_id=-1):
    other = MediaItem(person_id=still.person_id, source="takeout", path=still.path.replace(".jpg", ".jpeg"), sha1="c" * 40, bytes=5, indexed_at=NOW,
                      export_id=still.export_id if export_id == -1 else export_id)
    world.opened.add(other)
    world.opened.flush()
    world.opened.add(ManagedBackfillItem(person_id=still.person_id, item_id=other.id, outcome="exception", reason="unknown_offset", checked_at=NOW, since=NOW,
                                         motion=backfill.DIFFERS))


class RefusalTests(unittest.TestCase):
    def test_each_refusal_leaves_the_clip_held_and_is_counted_by_name(self):
        def receipt(world, clip):
            intent = world.opened.scalars(select(ManagedImportIntent).where(ManagedImportIntent.kind == backfill.KIND, ManagedImportIntent.export_id == clip.export_id)).one()
            key = f"{backfill.SOURCE}{clip.id}"
            world.opened.add(ManagedImportReceipt(intent_id=intent.id, resource_key=key, compound_key="backfill-live:1", source_sha1=clip.sha1,
                                                  expected_bytes=clip.bytes, expected_metadata="{}", updated_at=NOW))

        def removal(world, clip):
            world.opened.add(DuplicateRemoval(person_id=clip.person_id, kept_item_id=clip.id, removed_item_id=None, kept_path=clip.path, kept_sha1=clip.sha1,
                                              removed_path="jo/originals/immich/gone.mp4", removed_sha1="b" * 40, removed_source="phone",
                                              rule="takeout_better", tier=2, state="pending", created_at=NOW))

        def choice(world, clip):
            world.opened.add(ManagedBackfillDecision(backfill_item_id=row_of(world, clip.id).id, action="split", prior_reason="live_partial", prior_since=NOW,
                                                     decided_at=NOW))

        for motion, (cause, change) in itertools.product((backfill.COVERED, backfill.DIFFERS), {
                "may_be_in_immich": receipt, "copy_being_removed": removal, "live_choice_recorded": choice}.items()):
            with self.subTest(motion=motion, cause=cause):
                world, _still, clip = held_clip(self, motion)
                change(world, clip)
                world.opened.commit()
                self.assertEqual(counted(self, world), {"items": 1, f"{motion}__mapped__{cause}": 1})
                uploads = len(world.uploads())
                batch(world).motion_backlog(None)
                self.assertEqual((row_of(world, clip.id).outcome, row_of(world, clip.id).reason, len(world.uploads())),
                                 ("exception", backfill.LIVE_DEAD_END, uploads))
                self.assertEqual([action for _item, action, _prior, _by in decisions(world)], ["split"] if cause == "live_choice_recorded" else [])

    def test_the_batchs_own_filters_come_first_in_the_count_and_the_step_skips_them(self):
        cases = {
            "unknown_contents": lambda world, clip: setattr(clip, "sha1", backfill.UNKNOWN_SHA1),
            "outside_folders": lambda world, clip: setattr(clip, "path", clip.path.replace("/google-only/", "/elsewhere/")),
            "export_expired": lambda world, clip: world.opened.execute(update(Export).where(Export.id == clip.export_id).values(status="expired")),
        }
        for cause, change in cases.items():
            with self.subTest(cause=cause):
                world, _still, clip = held_clip(self, backfill.DIFFERS)
                change(world, world.opened.get(MediaItem, clip.id))
                world.opened.commit()
                self.assertEqual(counted(self, world)["items"], 1)
                self.assertEqual([key.rsplit(backfill.SEPARATOR, 1)[1] for key in counted(self, world) if key != "items"], [cause])
                batch(world).motion_backlog(None)
                self.assertEqual((row_of(world, clip.id).reason, decisions(world)), (backfill.LIVE_DEAD_END, []))
        world, _still, clip = held_clip(self, backfill.DIFFERS)
        with mock.patch.object(backfill.transfer_ledger, "transferred", return_value=True):
            self.assertEqual(counted(self, world), {"items": 1, "differs__mapped__transferred": 1})

    def test_counting_changes_nothing(self):
        world, _still, _clip = held_clip(self, backfill.COVERED)
        opted(world)
        before, files, requests = everything(world), world.library(), list(world.fake.requests())
        counted(self, world)
        self.assertEqual((everything(world), world.library(), world.fake.requests()), (before, files, requests))


class LoggedTests(unittest.TestCase):
    def test_every_batch_logs_the_clips_still_held_and_check_again_does_not(self):
        world, still, clip = held_clip(self, backfill.COVERED)
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == still.id).values(outcome="exception", reason="unknown_offset",
                                                                                                             version_id=None))
        world.opened.commit()
        with (mock.patch.object(backfill.Backfill, "takeout", lambda runner, item, track=True: None),
              mock.patch.object(backfill.monitoring, "log", wraps=backfill.monitoring.log) as logged,
              no_leaks(self, "PXL_20190704", "google-only")):
            world.backfill(at=NOW + 200)
        lines = [call.kwargs for call in logged.call_args_list if call.args == (backfill.MOTION_EVENT,)]
        self.assertEqual(lines, [{"person": world.ids["jo"], "items": 1, "covered__held_unknown_offset__still_not_mapped": 1}])
        with mock.patch.object(backfill.monitoring, "log", wraps=backfill.monitoring.log) as logged:
            backfill.run_item(world.opened, world.settings, world.photos, row_of(world, clip.id).id, NOW + 300, tools=NO_PAUSE)
        self.assertNotIn((backfill.MOTION_EVENT,), [call.args for call in logged.call_args_list])


class CodesTests(unittest.TestCase):
    def test_every_count_name_is_one_the_kept_log_keeps_and_the_tool_describes(self):
        described = next(tool["description"] for tool in mcp.listed_tools() if tool["name"] == "immich")
        for motion, still, cause in itertools.product(backfill.MOTIONS, backfill.MOTION_STILLS, backfill.MOTION_CAUSES):
            self.assertIsNotNone(kept_log.FIELD_NAME.fullmatch(backfill.SEPARATOR.join((motion, still, cause))))
        for code in ("held_motion_clips", "<motion>__<still>__<cause>", "held_<reason>", *backfill.MOTION_CAUSES,
                     *(still for still in backfill.MOTION_STILLS if not still.startswith("held_"))):
            self.assertIn(code, described)
        self.assertEqual(mcp.BACKFILL_DIAGNOSTICS[backfill.MOTION_EVENT], "held_motion_clips")


if __name__ == "__main__":
    unittest.main()
