import threading
import unittest
from unittest import mock

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from darkroom.domain import backfill, backfill_decisions, exceptions, managed_backfill_command, retention_gate, run_requests, third_copies
from darkroom.domain.ingest import run_now, tick_steps
from darkroom.storage.models import (DedupeDecision, Event, ManagedAssetVersion, ManagedBackfillDecision, ManagedBackfillItem, ManagedImportIntent, ManagedImportReceipt,
                                     MediaItem, Person, PixelCopy, RunRequest)
from tests.standing_rules import asking
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_backfill import MOTION_STILL, MOTION_VIDEO, NO_PAUSE, PHONE, BackfillWorld, live_only, motion_same, sha1, single_photo
from tests.test_run_now import asked, request_of, result_of, runner

PHOTO = "IMG_5001.JPG"
CANARY = "generated-left-out-canary"
WRITES = ("POST", "PUT", "PATCH", "DELETE")


def row_of(world, item_id):
    world.opened.expire_all()
    return world.opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item_id)).one()


def fields(row):
    return {name: getattr(row, name) for name in ("id", "person_id", "item_id", "outcome", "reason", "version_id", "receipt_id", "checked_at", "since",
                                                    "covered_by_item_id", "motion")}


def aside(world, item):
    path = world.root / item.path
    saved = path.read_bytes()
    path.unlink()
    return lambda: path.write_bytes(saved)


def check_again(world, row_id, at=NOW + 300):
    request_id = asked(world.opened, run_requests.BACKFILL, row_id, at=at - 10)
    runner(world, at=at, backfill_tools=NO_PAUSE).drain(world.opened)
    return request_id


def immich_writes(world):
    return [request for request in world.fake.requests() if request[0] in WRITES and request[1] != "/api/libraries/lib-managed/scan"]


def missing_photo(test):
    world = BackfillWorld.ran(test, single_photo, 1)[0]
    item = world.google_only_item(PHOTO)
    put_back = aside(world, item)
    world.backfill()
    test.assertEqual(world.report(), {"missing": [PHOTO]})
    return world, item, put_back


class CheckAgainTests(unittest.TestCase):
    def test_a_photo_no_run_retries_is_checked_again_alone_once_it_is_back_and_mapped(self):
        world, item, put_back = missing_photo(self)
        put_back()
        world.backfill(at=NOW + 200)
        self.assertEqual((world.report(), world.uploads()), ({"missing": [PHOTO]}, []))
        request_id = check_again(world, row_of(world, item.id).id)
        self.assertEqual((row_of(world, item.id).outcome, row_of(world, item.id).reason), ("mapped", None))
        self.assertEqual(request_of(world.opened, request_id), ("done", "backfill", "done"))
        self.assertEqual(result_of(world.opened, request_id), "Backfill: Immich holds it now.")
        self.assertEqual(len(world.uploads()), 1)

    def test_a_photo_still_missing_is_tried_once_says_so_and_nothing_is_sent_or_touched(self):
        world, item, _put_back = missing_photo(self)
        before = (world.library(), fields(row_of(world, item.id)))
        request_id = check_again(world, row_of(world, item.id).id)
        after = row_of(world, item.id)
        self.assertEqual((after.outcome, after.reason, after.since, after.checked_at), ("exception", "missing", before[1]["since"], NOW + 300))
        self.assertEqual(request_of(world.opened, request_id), ("done", "backfill", "unchanged"))
        self.assertEqual(result_of(world.opened, request_id), f"Backfill: {run_now.PHRASES['exception']}.")
        self.assertEqual((world.library(), world.uploads()), (before[0], []))

    def test_a_check_again_asked_during_the_persons_batch_stays_queued_refuses_leave_out_meanwhile_then_runs(self):
        world, item, put_back = missing_photo(self)
        put_back()
        row_id = row_of(world, item.id).id
        held, done = threading.Event(), threading.Event()

        def batch():
            with tick_steps.ITEMS.one_at_a_time(backfill.PERSON, world.ids["jo"]):
                held.set()
                done.wait(60)
        holder = threading.Thread(target=batch)
        holder.start()
        self.addCleanup(lambda: (done.set(), holder.join(30)))
        self.assertTrue(held.wait(30))

        def drained():
            def ran():
                with Session(world.engine, expire_on_commit=False) as opened:
                    runner(world, at=NOW + 300, backfill_tools=NO_PAUSE).drain(opened)
            running = threading.Thread(target=ran)
            running.start()
            running.join(30)
            return not running.is_alive()
        request_id = asked(world.opened, run_requests.BACKFILL, row_id, at=NOW + 290)
        self.assertTrue(drained())
        self.assertEqual((request_of(world.opened, request_id), result_of(world.opened, request_id)), (("queued", None, None), run_now.WAITING_BATCH))
        with self.assertRaisesRegex(backfill_decisions.Conflict, "checking this photo again"):
            backfill_decisions.leave_out(world.opened, row_id, None, NOW + 300)
        world.opened.rollback()
        self.assertEqual((row_of(world, item.id).outcome, row_of(world, item.id).reason), ("exception", "missing"))
        done.set()
        holder.join(30)
        self.assertTrue(drained())
        self.assertEqual(request_of(world.opened, request_id), ("done", "backfill", "done"))
        self.assertEqual((row_of(world, item.id).outcome, row_of(world, item.id).reason), ("mapped", None))
        self.assertEqual(world.opened.scalar(select(func.count()).select_from(ManagedBackfillDecision)), 0)

    def test_asking_twice_queues_one_run_and_a_left_out_photo_asked_again_is_not_run(self):
        world, item, _put_back = missing_photo(self)
        row_id = row_of(world, item.id).id
        first = asked(world.opened, run_requests.BACKFILL, row_id, at=NOW + 290)
        self.assertEqual(asked(world.opened, run_requests.BACKFILL, row_id, at=NOW + 291), first)
        runner(world, at=NOW + 300, backfill_tools=NO_PAUSE).drain(world.opened)
        backfill_decisions.leave_out(world.opened, row_id, None, NOW + 310)
        world.opened.commit()
        left = fields(row_of(world, item.id))
        request_id = check_again(world, row_id, at=NOW + 400)
        self.assertEqual(request_of(world.opened, request_id), ("done", None, "nothing"))
        self.assertEqual((fields(row_of(world, item.id)), world.uploads()), (left, []))

    def test_a_one_item_run_that_maps_a_photo_but_leaves_it_a_reason_says_it_still_needs_a_look_not_that_immich_holds_it(self):
        world = BackfillWorld.seeded_world(self)
        item = world.google_only_item("IMG_5003.JPG")
        backfill.note(world.opened, world.jo(), item.id, "pending", NOW + 50)
        world.jo().managed_backfill = backfill.ON
        world.opened.commit()
        with asking():
            request_id = check_again(world, row_of(world, item.id).id)
        after = row_of(world, item.id)
        self.assertEqual((after.outcome, after.reason, after.version_id is not None), ("mapped", "no_source_account", True))
        self.assertEqual(request_of(world.opened, request_id), ("done", "backfill", "done"))
        self.assertEqual(result_of(world.opened, request_id), f"Backfill: {run_now.PHRASES['exception']}.")
        again = check_again(world, after.id, at=NOW + 400)
        self.assertEqual(request_of(world.opened, again), ("done", None, "nothing"))

    def test_only_the_reasons_the_design_lists_are_checked_again_and_a_mapped_photo_is_never_run_again(self):
        self.assertEqual(set(backfill.CHECK_AGAIN) & set(backfill.REVISIT), set())
        self.assertTrue(set(backfill.CHECK_AGAIN) <= set(backfill.REASONS))
        self.assertTrue(set(backfill.LEAVE_OUT) <= set(backfill.REASONS))
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        world.backfill()
        item = world.google_only_item(PHOTO)
        mapped = fields(row_of(world, item.id))
        request_id = check_again(world, mapped["id"])
        self.assertEqual((fields(row_of(world, item.id)), len(world.uploads())), (mapped, 1))
        self.assertEqual(request_of(world.opened, request_id), ("done", None, "nothing"))
        for reason in ("name_refused", "no_source_account", "pixel_refused"):
            with self.subTest(reason=reason):
                world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == mapped["id"])
                                     .values(outcome="exception", reason=reason, version_id=None))
                world.opened.commit()
                self.assertEqual(world.opened.scalar(select(func.count()).select_from(MediaItem).where(*backfill.left_to_do(world.jo(), item.id), MediaItem.id == item.id)), 0)


class LeaveOutTests(unittest.TestCase):
    def test_a_left_out_photo_is_never_sent_counted_or_retried_deletes_nothing_and_undo_puts_back_exactly_what_was_there(self):
        world, item, put_back = missing_photo(self)
        row = row_of(world, item.id)
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row.id).values(since=NOW + 0.1 + 1e-9, checked_at=NOW + 7.25))
        world.opened.commit()
        before, library, requests = fields(row_of(world, item.id)), world.library(), len(world.fake.requests())
        decision = backfill_decisions.leave_out(world.opened, before["id"], world.ids["jo"], NOW + 400)
        world.opened.commit()
        left = fields(row_of(world, item.id))
        self.assertEqual(left, before | {"outcome": backfill.OWNER_DECLINED, "reason": None, "since": NOW + 400})
        self.assertEqual((decision.prior_reason, decision.prior_since, decision.decided_by_person_id), ("missing", NOW + 0.1 + 1e-9, world.ids["jo"]))
        self.assertEqual((world.library(), len(world.fake.requests())), (library, requests))
        put_back()
        summary = world.backfill(at=NOW + 500)
        check_again(world, before["id"], at=NOW + 600)
        self.assertEqual(fields(row_of(world, item.id)), left)
        self.assertEqual((world.report(), world.uploads(), immich_writes(world), summary.handled, sum(summary.exceptions.values())), ({}, [], [], 0, 0))
        progress = managed_backfill_command.progress(world.opened, world.jo())
        self.assertEqual((progress.left, progress.exceptions, progress.left_out), (0, (), 1))
        self.assertIn("Left out of Immich by you: 1", managed_backfill_command.status_lines(world.opened, world.jo(), NOW + 600))
        backfill_decisions.undo(world.opened, before["id"], None, NOW + 700)
        world.opened.commit()
        self.assertEqual(fields(row_of(world, item.id)), before)
        undone = world.opened.scalars(select(ManagedBackfillDecision)).one()
        self.assertEqual((undone.undone_at, undone.undone_by_person_id), (NOW + 700, None))
        events = world.opened.execute(select(Event.type, Event.subject, Event.detail).where(Event.subject == backfill_decisions.subject_of(before["id"]))
                                      .order_by(Event.id)).all()
        self.assertEqual([(kind, subject) for kind, subject, _ in events],
                         [(backfill_decisions.LEFT_OUT_EVENT, f"backfill {before['id']}"), (backfill_decisions.UNDONE_EVENT, f"backfill {before['id']}")])
        self.assertTrue(all(PHOTO not in detail for _, _, detail in events))
        check_again(world, before["id"], at=NOW + 800)
        self.assertEqual((row_of(world, item.id).outcome, len(world.uploads())), ("mapped", 1))

    def test_a_live_photo_with_a_half_left_out_sends_neither_half_and_its_other_half_needs_you(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        still, video = world.google_only_item("IMG_3001.HEIC"), world.google_only_item("IMG_3001.MOV")
        restores = [aside(world, still), aside(world, video)]
        world.backfill()
        self.assertEqual(world.report(), {"missing": ["IMG_3001.HEIC", "IMG_3001.MOV"]})
        backfill_decisions.leave_out(world.opened, row_of(world, still.id).id, None, NOW + 150)
        world.opened.commit()
        for restore in restores:
            restore()
        check_again(world, row_of(world, video.id).id)
        world.backfill(at=NOW + 400)
        self.assertEqual((row_of(world, still.id).outcome, row_of(world, video.id).reason), (backfill.OWNER_DECLINED, "live_partial"))
        self.assertEqual((world.report(), world.uploads(), immich_writes(world)), ({"live_partial": ["IMG_3001.MOV"]}, [], []))

    def test_a_phone_live_photo_with_a_half_left_out_maps_neither_half_and_its_other_half_needs_you(self):
        world = BackfillWorld(self)
        still, video = world.phone_live()
        still_item = world.item(f"jo/originals/immich/2024/{still.name}")
        video_item = world.item(f"jo/originals/immich/2024/{video.name}")
        world.opened.add(ManagedBackfillItem(person_id=world.ids["jo"], item_id=video_item.id, outcome=backfill.OWNER_DECLINED, checked_at=NOW, since=NOW))
        world.opened.commit()
        world.fake.state.requests.clear()
        world.backfill()
        self.assertEqual((row_of(world, video_item.id).outcome, row_of(world, video_item.id).reason), (backfill.OWNER_DECLINED, None))
        self.assertEqual((row_of(world, still_item.id).outcome, row_of(world, still_item.id).reason), ("exception", "live_partial"))
        self.assertEqual((world.report(), world.count(ManagedAssetVersion), world.uploads(), immich_writes(world)), ({"live_partial": [still.name]}, 0, [], []))

    def test_a_motion_video_left_out_while_its_still_is_sent_stays_left_out_and_is_not_covered(self):
        world = BackfillWorld.ran(self, motion_same, 1)[0]
        still, video = world.google_only_item(MOTION_STILL), world.google_only_item(MOTION_VIDEO)
        cover = backfill.Backfill.cover

        def left_out_meanwhile(runner, still_id, video_id, probed):
            runner.opened.commit()
            with Session(world.engine) as other:
                row = other.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == video_id)).one_or_none()
                if row is None:
                    other.add(ManagedBackfillItem(person_id=world.ids["jo"], item_id=video_id, outcome=backfill.OWNER_DECLINED, checked_at=NOW, since=NOW))
                else:
                    row.outcome, row.reason, row.version_id = backfill.OWNER_DECLINED, None, None
                other.commit()
            return cover(runner, still_id, video_id, probed)
        with mock.patch.object(backfill.Backfill, "cover", left_out_meanwhile):
            world.backfill()
        left = row_of(world, video.id)
        self.assertEqual((left.outcome, left.reason, left.version_id, left.covered_by_item_id), (backfill.OWNER_DECLINED, None, None, None))
        self.assertEqual((row_of(world, still.id).outcome, row_of(world, still.id).reason), ("mapped", None))
        self.assertEqual(world.report(), {})

    def test_a_photo_left_out_while_a_run_reads_it_is_neither_sent_nor_mapped(self):
        world = BackfillWorld.ran(self, single_photo, 1)[0]
        item = world.google_only_item(PHOTO)
        backfill.note(world.opened, world.jo(), item.id, "pending", NOW + 50)
        original = backfill.Backfill.receipt

        def left_out_meanwhile(self, intent, found, handle):
            self.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == found.id).values(outcome=backfill.OWNER_DECLINED, reason=None))
            self.opened.commit()
            return original(self, intent, found, handle)

        with mock.patch.object(backfill.Backfill, "receipt", left_out_meanwhile):
            world.backfill()
        self.assertEqual((row_of(world, item.id).outcome, world.uploads(), world.count(ManagedImportReceipt)), (backfill.OWNER_DECLINED, [], 0))
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item.id).values(outcome="exception", reason="pending"))
        world.opened.commit()
        self.assertEqual(world.backfill(at=NOW + 300).mapped, 1)

    def test_a_phone_original_left_out_while_it_is_read_is_not_mapped_and_gets_no_pixel_copy(self):
        world = BackfillWorld.seeded_world(self)
        phone = world.item(f"jo/originals/{PHONE}")
        backfill.note(world.opened, world.jo(), phone.id, "not_in_immich", NOW + 50)
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id == phone.id).values(outcome=backfill.OWNER_DECLINED, reason=None))
        world.opened.commit()
        copies = world.count(PixelCopy)
        found = backfill.Backfill(world.opened, world.settings, world.photos, world.jo(), mock.Mock(), NOW + 100, NO_PAUSE)
        version = mock.Mock(id=1)
        found.mapped(phone, version, None, None, True)
        self.assertEqual((row_of(world, phone.id).outcome, row_of(world, phone.id).version_id, world.count(PixelCopy), found.report.mapped),
                         (backfill.OWNER_DECLINED, None, copies, 0))
        self.assertFalse(backfill.record(world.opened, world.jo(), phone.id, None, NOW + 200, None, None))

    def test_leaving_out_is_refused_unless_the_design_offers_it_and_nothing_may_already_be_in_immich(self):
        world, item, _put_back = missing_photo(self)
        row_id = row_of(world, item.id).id
        with self.assertRaises(backfill_decisions.NoSuchItem):
            backfill_decisions.leave_out(world.opened, 999, None, NOW)
        with self.assertRaisesRegex(backfill_decisions.Conflict, "nothing to undo"):
            backfill_decisions.undo(world.opened, row_id, None, NOW)
        world.opened.rollback()
        for reason in ("pending", "not_in_immich", "compound_conflict", "pixel_refused"):
            with self.subTest(reason=reason):
                world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id).values(reason=reason))
                world.opened.commit()
                with self.assertRaisesRegex(backfill_decisions.Conflict, "offered only"):
                    backfill_decisions.leave_out(world.opened, row_id, None, NOW)
                world.opened.rollback()
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id).values(reason="missing"))
        world.opened.commit()
        request_id = asked(world.opened, run_requests.BACKFILL, row_id)
        with self.assertRaisesRegex(backfill_decisions.Conflict, "checking this photo again"):
            backfill_decisions.leave_out(world.opened, row_id, None, NOW)
        world.opened.rollback()
        run_requests.start(world.opened, request_id, NOW)
        run_requests.finish(world.opened, request_id, "done", None, "nothing", "", NOW)
        intent = world.opened.scalars(select(ManagedImportIntent).where(ManagedImportIntent.person_id == world.ids["jo"])).first()
        world.opened.add(ManagedImportReceipt(intent_id=intent.id, resource_key=f"{backfill.KEY}{item.id}", compound_key=f"{backfill.KEY}{item.id}", source_sha1=item.sha1,
                                              expected_bytes=item.bytes, expected_metadata="{}", updated_at=NOW))
        world.opened.execute(update(ManagedImportIntent).where(ManagedImportIntent.id == intent.id).values(kind=backfill.KIND))
        world.opened.commit()
        with self.assertRaisesRegex(backfill_decisions.Conflict, "may already be in Immich"):
            backfill_decisions.leave_out(world.opened, row_id, None, NOW)
        world.opened.rollback()
        self.assertEqual((row_of(world, item.id).outcome, world.count(ManagedBackfillDecision)), ("exception", 0))


class NotSafelyInImmichTests(unittest.TestCase):
    def test_a_left_out_photo_is_never_a_third_copy_or_a_kept_photos_verified_immich_keeper(self):
        world, item, put_back = missing_photo(self)
        put_back()
        backfill_decisions.leave_out(world.opened, row_of(world, item.id).id, None, NOW + 150)
        world.opened.commit()
        with self.assertRaises(third_copies.Refused) as refused:
            third_copies.mapped_version(world.opened, world.jo(), item)
        self.assertEqual(refused.exception.reason, "not_mapped")
        self.assertEqual(third_copies.versions_of(world.opened, world.jo(), item), [])
        intent = world.opened.scalars(select(ManagedImportIntent).where(ManagedImportIntent.person_id == world.ids["jo"])).first()
        need = retention_gate.keeper_need(world.opened, intent, DedupeDecision(matched_item_id=item.id), None)
        self.assertEqual(need.reason, retention_gate.KEEPER_NOT_MANAGED)
        self.assertFalse(backfill.copied(world.opened, item.id))

    def test_the_decision_logs_and_events_name_no_file(self):
        world, item, _put_back = missing_photo(self)
        with no_leaks(self, PHOTO, CANARY):
            backfill_decisions.leave_out(world.opened, row_of(world, item.id).id, None, NOW + 150)
            backfill_decisions.undo(world.opened, row_of(world, item.id).id, None, NOW + 160)
            world.opened.commit()
        details = world.opened.scalars(select(Event.detail).where(Event.type.in_((backfill_decisions.LEFT_OUT_EVENT, backfill_decisions.UNDONE_EVENT)))).all()
        self.assertEqual(len(details), 2)
        self.assertTrue(all(PHOTO not in detail for detail in details))


UNREADABLE = backfill.Tools(read=lambda found: {key: {"Error": "File format error"} for key in found}, pause=lambda seconds: None)
REFUSED_NAME = "IMG\\5001.JPG"


def asked_for(world, row_id):
    world.opened.expire_all()
    return world.opened.scalars(select(RunRequest).where(RunRequest.kind == run_requests.BACKFILL, RunRequest.item_id == row_id)).all()


def drained(world, at=NOW + 300, tools=NO_PAUSE):
    runner(world, at=at, backfill_tools=tools).drain(world.opened)


def changed_photo(test):
    world = BackfillWorld.ran(test, single_photo, 1)[0]
    item = world.google_only_item(PHOTO)
    path = world.root / item.path
    old = path.read_bytes()
    path.write_bytes(old + b"edited")
    world.backfill()
    test.assertEqual((world.report(), world.uploads()), ({"changed": [PHOTO]}, []))
    return world, item, path, old


def unreadable_photo(test):
    world = BackfillWorld.ran(test, single_photo, 1)[0]
    item = world.google_only_item(PHOTO)
    world.backfill(tools=UNREADABLE)
    test.assertEqual((world.report(), world.uploads()), ({"unreadable": [PHOTO]}, []))
    return world, item


def refused_name_photo(test):
    world = BackfillWorld.ran(test, single_photo, 1)[0]
    item = world.google_only_item(PHOTO)
    path = world.root / item.path
    renamed = path.with_name(REFUSED_NAME)
    path.rename(renamed)
    world.opened.execute(update(MediaItem).where(MediaItem.id == item.id).values(path=str(renamed.relative_to(world.root))))
    world.opened.commit()
    with asking():
        world.backfill()
    test.assertEqual((world.report(), world.uploads()), ({"name_refused": [REFUSED_NAME]}, []))
    return world, world.opened.get(MediaItem, item.id), renamed


class SendAsItIsNowTests(unittest.TestCase):
    def test_the_file_as_it_is_now_gets_a_new_checksum_and_is_sent_while_the_file_is_untouched(self):
        world, item, path, old = changed_photo(self)
        row_id, recorded = row_of(world, item.id).id, item.sha1
        now_bytes = path.read_bytes()
        seen = backfill_decisions.file_now(world.opened, world.photos, row_id)
        world.opened.rollback()
        with no_leaks(self, PHOTO, CANARY):
            decision, run = backfill_decisions.send_as_is(world.opened, row_id, seen, world.ids["jo"], NOW + 200)
            world.opened.commit()
        self.assertEqual((decision.action, decision.prior_reason, decision.prior_sha1, decision.prior_bytes), ("send_as_is", "changed", recorded, len(old)))
        self.assertEqual((decision.sha1, decision.bytes, run.state, run.item_id), (sha1(now_bytes), len(now_bytes), "queued", row_id))
        fresh = world.opened.get(MediaItem, item.id, populate_existing=True)
        self.assertEqual((fresh.sha1, fresh.bytes, fresh.indexed_at), (sha1(now_bytes), len(now_bytes), NOW + 200))
        self.assertEqual(world.opened.scalar(select(func.count()).select_from(DedupeDecision).where(DedupeDecision.matched_item_id == item.id)), 0)
        self.assertEqual((row_of(world, item.id).outcome, row_of(world, item.id).reason, path.read_bytes()), ("exception", "changed", now_bytes))
        events = world.opened.execute(select(Event.type, Event.detail).where(Event.subject == backfill_decisions.subject_of(row_id))).all()
        self.assertEqual([kind for kind, _ in events], [backfill_decisions.SENT_EVENT])
        world.backfill(at=NOW + 250)
        self.assertEqual(world.uploads(), [])
        drained(world)
        self.assertEqual((row_of(world, item.id).outcome, path.read_bytes(), len(world.uploads())), ("mapped", now_bytes, 1))
        self.assertIn(now_bytes, [asset.data for asset in world.fake.state.assets])
        self.assertNotIn(old, [asset.data for asset in world.fake.state.assets])

    def test_it_is_refused_when_the_file_is_gone_empty_back_as_recorded_or_changed_meanwhile_and_nothing_is_recorded(self):
        world, item, path, old = changed_photo(self)
        row_id, recorded, size = row_of(world, item.id).id, item.sha1, item.bytes
        edited = path.read_bytes()
        for change, message in ((path.unlink, "not in the folder"), (lambda: path.write_bytes(b""), "empty"), (lambda: path.write_bytes(old), "bytes Darkroom recorded")):
            with self.subTest(message=message):
                change()
                with self.assertRaisesRegex(backfill_decisions.Conflict, message):
                    backfill_decisions.file_now(world.opened, world.photos, row_id)
                world.opened.rollback()
        path.write_bytes(edited)
        seen = backfill_decisions.file_now(world.opened, world.photos, row_id)
        world.opened.rollback()
        world.opened.execute(update(MediaItem).where(MediaItem.id == item.id).values(bytes=size + 1))
        world.opened.commit()
        with self.assertRaisesRegex(backfill_decisions.Conflict, "changed while Darkroom read it"):
            backfill_decisions.send_as_is(world.opened, row_id, seen, None, NOW + 200)
        world.opened.rollback()
        world.opened.execute(update(MediaItem).where(MediaItem.id == item.id).values(bytes=size))
        world.opened.commit()
        with mock.patch.object(backfill_decisions.takeout_copies, "removing", return_value={item.id}):
            with self.assertRaisesRegex(backfill_decisions.Conflict, "removing a copy"):
                backfill_decisions.send_as_is(world.opened, row_id, seen, None, NOW + 200)
        world.opened.rollback()
        self.assertEqual((world.opened.get(MediaItem, item.id, populate_existing=True).sha1, world.count(ManagedBackfillDecision), asked_for(world, row_id)),
                         (recorded, 0, []))
        self.assertEqual(path.read_bytes(), edited)

    def test_asking_twice_records_one_decision_and_one_run(self):
        world, item, _path, _old = changed_photo(self)
        row_id = row_of(world, item.id).id
        seen = backfill_decisions.file_now(world.opened, world.photos, row_id)
        world.opened.rollback()
        backfill_decisions.send_as_is(world.opened, row_id, seen, None, NOW + 200)
        world.opened.commit()
        for again in (lambda: backfill_decisions.send_as_is(world.opened, row_id, seen, None, NOW + 210),
                      lambda: backfill_decisions.file_now(world.opened, world.photos, row_id)):
            with self.assertRaises(backfill_decisions.Conflict):
                again()
            world.opened.rollback()
        self.assertEqual((world.count(ManagedBackfillDecision), len(asked_for(world, row_id))), (1, 1))


class SupplyTheCaptureTimeTests(unittest.TestCase):
    def test_the_owners_time_is_sent_as_xmp_and_the_file_is_untouched(self):
        world, item = unreadable_photo(self)
        row_id = row_of(world, item.id).id
        library = world.library()
        with no_leaks(self, PHOTO, CANARY):
            decision, run = backfill_decisions.capture_time(world.opened, row_id, 120, "2019-09-04T08:30:15", world.ids["jo"], NOW + 200)
            world.opened.commit()
        self.assertEqual((decision.action, decision.offset_minutes, decision.taken_local, decision.prior_reason, run.state),
                         ("capture_time", 120, "2019-09-04T08:30:15", "unreadable", "queued"))
        detail = world.opened.scalars(select(Event.detail).where(Event.type == backfill_decisions.TIME_EVENT)).one()
        self.assertIn("+02:00", detail)
        drained(world, tools=UNREADABLE)
        self.assertEqual((row_of(world, item.id).outcome, len(world.uploads())), ("mapped", 1))
        sidecars = [asset.sidecar for asset in world.fake.state.assets if asset.sidecar is not None]
        self.assertTrue(any(b"2019-09-04T08:30:15+02:00" in sidecar for sidecar in sidecars), sidecars)
        self.assertEqual(world.library(), library)

    def test_a_time_the_place_or_the_calendar_cannot_hold_is_refused_and_nothing_is_recorded(self):
        world, item = unreadable_photo(self)
        row_id = row_of(world, item.id).id
        for offset, local, message in ((None, "2019-09-04T08:30:15", "offset is required"), (7, "2019-09-04T08:30:15", "multiple of 15"),
                                       (120, None, "capture time is required"), (120, "2019-09-04 08:30", "YYYY-MM-DD"), (120, "2999-01-01T00:00:00", "to tomorrow"),
                                       (0, "2019-09-04T08:30:15", "different time zone")):
            with self.subTest(message=message):
                with self.assertRaisesRegex(backfill_decisions.hold_resolutions.Refused, message):
                    backfill_decisions.capture_time(world.opened, row_id, offset, local, None, NOW + 200)
                world.opened.rollback()
        self.assertEqual((world.count(ManagedBackfillDecision), asked_for(world, row_id)), (0, []))

    def test_it_is_offered_only_for_an_unreadable_single_takeout_photo_and_not_twice_while_its_run_is_open(self):
        world, item = unreadable_photo(self)
        row_id = row_of(world, item.id).id
        for action in (lambda: backfill_decisions.safe_name_for(world.opened, row_id, None, NOW + 200),
                       lambda: backfill_decisions.file_now(world.opened, world.photos, row_id)):
            with self.assertRaisesRegex(backfill_decisions.Conflict, "offered only"):
                action()
            world.opened.rollback()
        with mock.patch.object(backfill, "live_half", return_value=True):
            with self.assertRaisesRegex(backfill_decisions.Conflict, "Live Photo"):
                backfill_decisions.capture_time(world.opened, row_id, 120, "2019-09-04T08:30:15", None, NOW + 200)
        world.opened.rollback()
        backfill_decisions.capture_time(world.opened, row_id, 120, "2019-09-04T08:30:15", None, NOW + 200)
        world.opened.commit()
        with self.assertRaisesRegex(backfill_decisions.Conflict, "checking this photo again"):
            backfill_decisions.capture_time(world.opened, row_id, 120, "2019-09-04T08:30:16", None, NOW + 210)
        world.opened.rollback()
        self.assertEqual((world.count(ManagedBackfillDecision), len(asked_for(world, row_id))), (1, 1))


class SendUnderASafeNameTests(unittest.TestCase):
    def test_the_upload_carries_a_safe_name_and_the_file_keeps_its_own(self):
        world, item, renamed = refused_name_photo(self)
        row_id = row_of(world, item.id).id
        with no_leaks(self, PHOTO, REFUSED_NAME, CANARY):
            decision, run = backfill_decisions.safe_name_for(world.opened, row_id, world.ids["jo"], NOW + 200)
            world.opened.commit()
        self.assertEqual((decision.action, decision.upload_name, decision.prior_reason, run.state), ("safe_name", "IMG_5001.JPG", "name_refused", "queued"))
        world.backfill(at=NOW + 250)
        self.assertEqual(world.uploads(), [])
        drained(world)
        self.assertEqual((row_of(world, item.id).outcome, len(world.uploads()), renamed.exists()), ("mapped", 1, True))
        self.assertIn("IMG_5001.JPG", [asset.name for asset in world.fake.state.assets])
        self.assertEqual(world.opened.get(MediaItem, item.id, populate_existing=True).path, str(renamed.relative_to(world.root)))

    def test_a_name_with_no_suffix_immich_takes_gets_no_safe_name(self):
        self.assertEqual([backfill_decisions.safe_name(name) for name in ("a\\b.JPG", "x\udcff.heic", "\n.png", "noext", "a.jpg~", "a." + "j" * 11)],
                         ["a_b.JPG", "x_.heic", "_.png", None, None, None])
        world, item, _renamed = refused_name_photo(self)
        row_id = row_of(world, item.id).id
        with mock.patch.object(backfill_decisions, "safe_name", return_value=None):
            with self.assertRaisesRegex(backfill_decisions.Conflict, "safe name"):
                backfill_decisions.safe_name_for(world.opened, row_id, None, NOW + 200)
        world.opened.rollback()
        self.assertEqual((world.count(ManagedBackfillDecision), asked_for(world, row_id)), (0, []))


def interrupted(test, world, row_id, tools=NO_PAUSE):
    runner(world, at=NOW + 300, backfill_tools=tools, share_problem=lambda opened: "moved").drain(world.opened)
    world.opened.expire_all()
    test.assertEqual((result_of(world.opened, asked_for(world, row_id)[-1].id), world.uploads()), ("Backfill: the share check failed, so nothing was tried.", []))
    test.assertEqual(world.opened.scalars(select(ManagedBackfillItem.outcome).where(ManagedBackfillItem.id == row_id)).one(), "exception")
    detail = exceptions.backfill_detail(world.opened, row_id, NOW + 310)
    test.assertIn("check_again", detail["actions"])
    test.assertIn("check_again", exceptions.backfill_rows(world.opened, [row_id], NOW + 310)[row_id]["actions"])
    world.opened.rollback()
    exceptions.ask(world.opened, "backfill", row_id, None, NOW + 320)
    world.opened.commit()
    drained(world, at=NOW + 330, tools=tools)


class ASendWhoseRunEndedEarlyTests(unittest.TestCase):
    def test_send_under_a_safe_name_is_checked_again_and_sent_under_that_name_once_the_share_is_back(self):
        world, item, renamed = refused_name_photo(self)
        row_id = row_of(world, item.id).id
        backfill_decisions.safe_name_for(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        interrupted(self, world, row_id)
        self.assertEqual((row_of(world, item.id).outcome, len(world.uploads()), renamed.exists()), ("mapped", 1, True))
        self.assertIn("IMG_5001.JPG", [asset.name for asset in world.fake.state.assets])

    def test_supply_the_capture_time_is_checked_again_and_sent_with_the_owners_time_once_the_share_is_back(self):
        world, item = unreadable_photo(self)
        row_id = row_of(world, item.id).id
        backfill_decisions.capture_time(world.opened, row_id, 120, "2019-09-04T08:30:15", None, NOW + 200)
        world.opened.commit()
        interrupted(self, world, row_id, tools=UNREADABLE)
        self.assertEqual((row_of(world, item.id).outcome, len(world.uploads())), ("mapped", 1))
        sidecars = [asset.sidecar for asset in world.fake.state.assets if asset.sidecar is not None]
        self.assertTrue(any(b"2019-09-04T08:30:15+02:00" in sidecar for sidecar in sidecars), sidecars)

    def test_send_it_as_it_is_now_is_checked_again_and_sends_the_new_bytes_once_the_share_is_back(self):
        world, item, path, old = changed_photo(self)
        row_id = row_of(world, item.id).id
        now_bytes = path.read_bytes()
        seen = backfill_decisions.file_now(world.opened, world.photos, row_id)
        world.opened.rollback()
        backfill_decisions.send_as_is(world.opened, row_id, seen, None, NOW + 200)
        world.opened.commit()
        interrupted(self, world, row_id)
        self.assertEqual((row_of(world, item.id).outcome, path.read_bytes(), len(world.uploads())), ("mapped", now_bytes, 1))
        self.assertIn(now_bytes, [asset.data for asset in world.fake.state.assets])
        self.assertNotIn(old, [asset.data for asset in world.fake.state.assets])


class ASendWhoseFileChangedAgainTests(unittest.TestCase):
    def test_the_newest_bytes_can_be_sent_once_the_run_finds_the_file_changed_again_and_the_same_bytes_only_once(self):
        world, item, path, old = changed_photo(self)
        row_id = row_of(world, item.id).id
        first = path.read_bytes()
        seen = exceptions.file_now(world.opened, world.photos, row_id)
        world.opened.rollback()
        exceptions.send_as_is(world.opened, row_id, seen, None, NOW + 200)
        world.opened.commit()
        self.assertNotIn("send_as_is", exceptions.backfill_detail(world.opened, row_id, NOW + 210)["actions"])
        world.opened.rollback()
        newest = first + b"edited again"
        path.write_bytes(newest)
        drained(world)
        world.opened.expire_all()
        self.assertEqual((row_of(world, item.id).outcome, row_of(world, item.id).reason, world.uploads()), ("exception", "changed", []))
        self.assertEqual(exceptions.backfill_rows(world.opened, [row_id], NOW + 310)[row_id]["actions"], ["send_as_is", "check_again", "leave_out"])
        self.assertEqual(exceptions.backfill_detail(world.opened, row_id, NOW + 310)["actions"], ["send_as_is", "check_again", "leave_out"])
        world.opened.rollback()
        seen = exceptions.file_now(world.opened, world.photos, row_id)
        world.opened.rollback()
        self.assertEqual((seen.recorded_sha1, seen.sha1), (sha1(first), sha1(newest)))
        exceptions.send_as_is(world.opened, row_id, seen, None, NOW + 320)
        world.opened.commit()
        for again in (lambda: exceptions.send_as_is(world.opened, row_id, seen, None, NOW + 330), lambda: exceptions.file_now(world.opened, world.photos, row_id)):
            with self.assertRaisesRegex(backfill_decisions.Conflict, "checking this photo again"):
                again()
            world.opened.rollback()
        sent = world.opened.scalars(select(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row_id).order_by(ManagedBackfillDecision.id)).all()
        self.assertEqual([(decision.action, decision.prior_sha1, decision.sha1) for decision in sent],
                         [("send_as_is", sha1(old), sha1(first)), ("send_as_is", sha1(first), sha1(newest))])
        self.assertEqual(len(asked_for(world, row_id)), 2)
        drained(world, at=NOW + 400)
        self.assertEqual((row_of(world, item.id).outcome, path.read_bytes(), len(world.uploads())), ("mapped", newest, 1))
        self.assertIn(newest, [asset.data for asset in world.fake.state.assets])
        self.assertNotIn(first, [asset.data for asset in world.fake.state.assets])

    def test_a_send_whose_run_has_not_looked_at_the_file_yet_is_not_offered_again(self):
        world, item, path, _old = changed_photo(self)
        row_id = row_of(world, item.id).id
        seen = exceptions.file_now(world.opened, world.photos, row_id)
        world.opened.rollback()
        exceptions.send_as_is(world.opened, row_id, seen, None, NOW + 200)
        world.opened.commit()
        path.write_bytes(path.read_bytes() + b"edited again")
        runner(world, at=NOW + 300, backfill_tools=NO_PAUSE, share_problem=lambda opened: "moved").drain(world.opened)
        world.opened.expire_all()
        self.assertEqual(exceptions.backfill_detail(world.opened, row_id, NOW + 310)["actions"], ["check_again", "leave_out"])
        world.opened.rollback()
        with self.assertRaisesRegex(backfill_decisions.Conflict, "already chose"):
            exceptions.send_as_is(world.opened, row_id, seen, None, NOW + 320)
        world.opened.rollback()
        self.assertEqual(world.count(ManagedBackfillDecision), 1)


class EachDecisionStandsWhenALaterOneSendsTests(unittest.TestCase):
    def test_a_safe_name_then_the_file_as_it_is_now_then_the_owners_time_all_go_with_the_one_upload(self):
        world, item, renamed = refused_name_photo(self)
        row_id = row_of(world, item.id).id
        old = renamed.read_bytes()
        edited = old + b"edited"
        renamed.write_bytes(edited)
        exceptions.safe_name(world.opened, row_id, None, NOW + 200)
        world.opened.commit()
        drained(world)
        self.assertEqual((row_of(world, item.id).outcome, row_of(world, item.id).reason, world.uploads()), ("exception", "changed", []))
        self.assertEqual(exceptions.backfill_rows(world.opened, [row_id], NOW + 310)[row_id]["actions"], ["send_as_is", "check_again", "leave_out"])
        self.assertEqual(exceptions.backfill_detail(world.opened, row_id, NOW + 310)["actions"], ["send_as_is", "check_again", "leave_out"])
        world.opened.rollback()
        seen = exceptions.file_now(world.opened, world.photos, row_id)
        world.opened.rollback()
        exceptions.send_as_is(world.opened, row_id, seen, None, NOW + 320)
        world.opened.commit()
        drained(world, at=NOW + 400, tools=UNREADABLE)
        self.assertEqual((row_of(world, item.id).outcome, row_of(world, item.id).reason, world.uploads()), ("exception", "unreadable", []))
        self.assertEqual(exceptions.backfill_detail(world.opened, row_id, NOW + 410)["actions"], ["capture_time", "check_again", "leave_out"])
        world.opened.rollback()
        exceptions.capture_time(world.opened, row_id, 120, "2019-09-04T08:30:15", None, NOW + 420)
        world.opened.commit()
        drained(world, at=NOW + 500, tools=UNREADABLE)
        self.assertEqual((row_of(world, item.id).outcome, len(world.uploads()), renamed.read_bytes()), ("mapped", 1, edited))
        self.assertEqual([(asset.name, asset.data) for asset in world.fake.state.assets if asset.data in (old, edited)], [("IMG_5001.JPG", edited)])
        sidecars = [asset.sidecar for asset in world.fake.state.assets if asset.sidecar is not None]
        self.assertTrue(any(b"2019-09-04T08:30:15+02:00" in sidecar for sidecar in sidecars), sidecars)
        self.assertEqual([decision.action for decision in world.opened.scalars(select(ManagedBackfillDecision).order_by(ManagedBackfillDecision.id))],
                         ["safe_name", "send_as_is", "capture_time"])


class ALivePhotoHalfIsOfferedNoSendTests(unittest.TestCase):
    def test_a_changed_still_whose_video_waits_for_another_reason_is_offered_no_send_and_the_route_refuses_one(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        still = world.google_only_item("IMG_3001.HEIC")
        path = world.root / still.path
        path.write_bytes(path.read_bytes() + b"edited")
        world.backfill()
        row = row_of(world, still.id)
        self.assertEqual((row.outcome, row.reason, row.motion), ("exception", "changed", None))
        self.assertTrue(backfill.live_half(world.opened, world.opened.get(Person, row.person_id), still))
        video = row_of(world, world.google_only_item("IMG_3001.MOV").id)
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == video.id).values(reason="missing"))
        world.opened.commit()
        self.assertEqual(exceptions.backfill_rows(world.opened, [row.id], NOW + 310)[row.id]["actions"], ["check_again", "leave_out"])
        self.assertEqual(exceptions.backfill_detail(world.opened, row.id, NOW + 310)["actions"], ["check_again", "leave_out"])
        world.opened.rollback()
        seen = exceptions.file_now(world.opened, world.photos, row.id)
        world.opened.rollback()
        with self.assertRaisesRegex(backfill_decisions.Conflict, "half of a Live Photo"):
            exceptions.send_as_is(world.opened, row.id, seen, None, NOW + 320)
        world.opened.rollback()
        for action in (lambda: exceptions.capture_time(world.opened, row.id, 120, "2019-09-04T08:30:15", None, NOW + 320),
                       lambda: exceptions.safe_name(world.opened, row.id, None, NOW + 320)):
            with self.assertRaisesRegex(backfill_decisions.Conflict, "offered only"):
                action()
            world.opened.rollback()
        self.assertEqual(world.count(ManagedBackfillDecision), 0)
        for reason in backfill_decisions.OFFERED_FOR.values():
            world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row.id).values(reason=reason))
            world.opened.commit()
            with self.subTest(reason=reason):
                self.assertEqual([action for action in exceptions.backfill_rows(world.opened, [row.id], NOW + 330)[row.id]["actions"]
                                  if action in backfill_decisions.OFFERED_FOR], [])
                self.assertEqual([action for action in exceptions.backfill_detail(world.opened, row.id, NOW + 330)["actions"] if action in backfill_decisions.OFFERED_FOR], [])
                world.opened.rollback()
