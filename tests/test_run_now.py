import threading
import time
import unittest
from unittest import mock

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from darkroom import monitoring
from darkroom.domain import backfill, hold_resolutions, managed_ingest, managed_metadata, managed_upload, run_requests
from darkroom.domain.ingest import finish_export, hold_apply, hold_readback, offset_release, run, run_now, same_shot_apply, tick_steps
from darkroom.storage.models import ManagedBackfillItem, ManagedImportReceipt, ManagedSameShotHold, MediaItem, RunRequest, TickAttempt
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_backfill import NO_PAUSE, BackfillWorld
from tests.test_finish_tick import PollTests, TickWorld
from tests.test_hold_automatic import NAME as DUPLICATE_NAME
from tests.test_hold_automatic import Duplicates
from tests.test_managed_ingest import KEY, SECRET, ManagedWorld
from tests.test_offset_release import NAME, OLD_RULE
from tests.test_same_shot import World as SameShotWorld


def runner(world, rest=None, at=NOW + 100, **given):
    return run_now.Runner(world.settings, rest or tick_steps.Rest(), tools=world.tools, clock=lambda: at, pause=lambda seconds: None, **given)


def asked(opened, kind, item_id, at=NOW + 90):
    row, _created = run_requests.queue(opened, kind, item_id, None, at)
    opened.commit()
    return row.id


def request_of(opened, request_id):
    opened.expire_all()
    found = opened.get(RunRequest, request_id)
    return found.state, found.step, found.outcome


def result_of(opened, request_id):
    opened.expire_all()
    return opened.get(RunRequest, request_id).result


class QueueTests(unittest.TestCase):
    def test_a_request_only_queues_and_a_second_one_for_the_item_is_the_open_one(self):
        world = TickWorld(self)
        receipt_id = world.receipts[0]
        first, created = run_requests.queue(world.world.opened, run_requests.HOLD, receipt_id, None, NOW + 90)
        world.world.opened.commit()
        again, again_created = run_requests.queue(world.world.opened, run_requests.HOLD, receipt_id, None, NOW + 91)
        world.world.opened.commit()
        self.assertEqual((created, again_created, again.id), (True, False, first.id))
        self.assertEqual(request_of(world.world.opened, first.id), ("queued", None, None))
        self.assertEqual(world.receipt(receipt_id).metadata_hold, "unknown_offset")

    def test_a_finished_request_lets_a_new_one_be_queued(self):
        world = TickWorld(self)
        receipt_id = world.receipts[0]
        first = asked(world.world.opened, run_requests.HOLD, receipt_id)
        with OLD_RULE:
            runner(world.world).drain(world.world.opened)
        second = asked(world.world.opened, run_requests.HOLD, receipt_id)
        self.assertNotEqual(first, second)

    def test_a_restart_marks_a_request_left_running_failed_with_a_plain_line(self):
        world = TickWorld(self)
        request_id = asked(world.world.opened, run_requests.HOLD, world.receipts[0])
        run_requests.start(world.world.opened, request_id, NOW + 95)
        self.assertEqual(run_requests.recover(world.world.opened, NOW + 99), 1)
        self.assertEqual(request_of(world.world.opened, request_id), ("failed", None, "failed"))
        self.assertEqual(result_of(world.world.opened, request_id), run_requests.RESTARTED)


class WakeTests(unittest.TestCase):
    def test_clearing_a_wait_keeps_the_tries_and_a_valid_saved_row_through_a_restart(self):
        world = TickWorld(self)
        opened = world.world.opened
        rest = tick_steps.Rest()
        rest.load(opened)
        for at in (NOW, NOW + 200, NOW + 600):
            rest.unchanged(offset_release.HELD_REST, 7, ("same",), at)
        rest.save(opened)
        self.assertTrue(rest.resting(offset_release.HELD_REST, 7, ("same",), NOW + 700))
        rest.beside().wake(offset_release.HELD_REST, 7, NOW + 700)
        self.assertFalse(rest.resting(offset_release.HELD_REST, 7, ("same",), NOW + 700))
        rest.save(opened)
        opened.expire_all()
        saved = opened.scalars(select(TickAttempt).where(TickAttempt.kind == offset_release.HELD_REST, TickAttempt.number == 7)).one()
        self.assertEqual((saved.tries, saved.waited_from, saved.next_try_at), (3, NOW + 600, NOW + 700))
        again = tick_steps.Rest()
        again.load(opened)
        self.assertEqual(again.tries(offset_release.HELD_REST, 7, ("same",)), 3)
        self.assertFalse(again.resting(offset_release.HELD_REST, 7, ("same",), NOW + 700))
        self.assertEqual(again.polls(offset_release.HELD_REST, 7, ("same",)), (1, False))
        again.unchanged(offset_release.HELD_REST, 7, ("same",), NOW + 700)
        self.assertEqual(again.polls(offset_release.HELD_REST, 7, ("same",)), (1, True))


class HoldRunTests(unittest.TestCase):
    def test_a_saved_resolution_is_applied_and_sent_at_once_with_a_plain_result(self):
        world = TickWorld(self)
        receipt_id = world.receipts[0]
        hold_resolutions.resolve(world.world.opened, receipt_id, "offset", -300, None, None, NOW + 50)
        world.world.opened.commit()
        request_id = asked(world.world.opened, run_requests.HOLD, receipt_id)
        with OLD_RULE, no_leaks(self, NAME, KEY, SECRET, world.world.fake.url):
            self.assertEqual(runner(world.world).drain(world.world.opened), 1)
        self.assertEqual(world.receipt(receipt_id).state, "committed")
        self.assertEqual(request_of(world.world.opened, request_id)[0::2], ("done", "done"))
        self.assertIn("hold resolutions", request_of(world.world.opened, request_id)[1])
        line = result_of(world.world.opened, request_id)
        self.assertNotIn(NAME, line)
        self.assertLessEqual(len(line), 300)

    def test_a_held_photo_resting_after_a_tick_is_released_and_sent_by_a_run(self):
        world = TickWorld(self)
        receipt_id = world.receipts[0]
        rest = tick_steps.Rest()
        with OLD_RULE:
            world.tick(NOW + 100, rest=rest)
        self.assertEqual(world.receipt(receipt_id).state, "prepared")
        self.assertTrue(rest.resting(offset_release.HELD_REST, receipt_id, tick_steps.receipt_signatures(world.world.opened, [receipt_id])[receipt_id], NOW + 160))
        request_id = asked(world.world.opened, run_requests.HOLD, receipt_id, NOW + 155)
        world.tick(NOW + 160, rest=rest)
        self.assertEqual(world.receipt(receipt_id).state, "prepared")
        runner(world.world, rest.beside(), NOW + 160).drain(world.world.opened)
        self.assertEqual(world.receipt(receipt_id).state, "committed")
        self.assertEqual(request_of(world.world.opened, request_id), ("done", "offset releases", "done"))

    def test_a_run_clears_the_wait_but_keeps_the_tries_so_the_fifth_read_is_still_the_last(self):
        world = PollTests.released_unsent(self)
        receipt_id = world.receipts[0]
        rest = tick_steps.Rest()
        self.assertEqual(len(PollTests.polls_over(self, world, rest, [NOW + 200, NOW + 400, NOW + 800, NOW + 1600])), 4)
        signature = tick_steps.receipt_signatures(world.world.opened, [receipt_id])[receipt_id]
        self.assertTrue(rest.resting(offset_release.UNSENT_REST, receipt_id, signature, NOW + 1610, tick_steps.HOUR))
        self.assertEqual(PollTests.polls_over(self, world, rest, [NOW + 1605]), [])
        request_id = asked(world.world.opened, run_requests.HOLD, receipt_id, NOW + 1606)
        polled = []

        def pending(*args, polls=managed_metadata.POLLS, last=True, **kwargs):
            polled.append((polls, last))
            return managed_upload.Report("pending", managed_upload.NOT_EXTRACTED)
        with mock.patch.object(managed_metadata, "complete_receipt", pending):
            runner(world.world, rest.beside(), NOW + 1610).drain(world.world.opened)
        self.assertEqual(polled, [(1, True)])
        self.assertEqual(request_of(world.world.opened, request_id)[1], "offset releases")
        world.world.opened.expire_all()
        saved = world.world.opened.scalars(select(TickAttempt).where(TickAttempt.kind == offset_release.UNSENT_REST, TickAttempt.number == receipt_id)).one()
        self.assertEqual((saved.tries, saved.step, saved.tick_started_at), (5, "offset releases", None))

    def test_a_run_waits_for_the_tick_on_the_same_photo_and_never_overlaps_it(self):
        world = TickWorld(self)
        receipt_id = world.receipts[0]
        hold_resolutions.resolve(world.world.opened, receipt_id, "offset", -300, None, None, NOW + 50)
        world.world.opened.commit()
        request_id = asked(world.world.opened, run_requests.HOLD, receipt_id)
        real = hold_apply.apply_resolution
        entered, release, spans = threading.Event(), threading.Event(), []

        def watched(*args, **kwargs):
            began = time.monotonic()
            if threading.current_thread().name == "tick":
                entered.set()
                release.wait(30)
            try:
                return real(*args, **kwargs)
            finally:
                spans.append((threading.current_thread().name, began, time.monotonic()))

        def tick():
            with Session(world.world.engine, expire_on_commit=False) as opened:
                finish_export.finish_ready(opened, world.world.settings, NOW + 100, world.world.tools)

        def ran():
            with Session(world.world.engine, expire_on_commit=False) as opened:
                runner(world.world).drain(opened)
        with OLD_RULE, mock.patch.object(hold_apply, "apply_resolution", watched):
            ticking = threading.Thread(target=tick, name="tick")
            ticking.start()
            self.assertTrue(entered.wait(30))
            running = threading.Thread(target=ran, name="run")
            running.start()
            for _ in range(300):
                if result_of(world.world.opened, request_id) == run_now.WAITING_TICK:
                    break
                time.sleep(0.05)
            self.assertEqual(result_of(world.world.opened, request_id), run_now.WAITING_TICK)
            self.assertEqual(request_of(world.world.opened, request_id)[0], "running")
            self.assertEqual([name for name, _, _ in spans], [])
            release.set()
            ticking.join(60)
            running.join(60)
        self.assertEqual(world.receipt(receipt_id).state, "committed")
        tick_span = next(span for span in spans if span[0] == "tick")
        self.assertTrue(all(began >= tick_span[2] for name, began, _ in spans if name == "run"), spans)
        self.assertEqual(request_of(world.world.opened, request_id)[0], "done")

    def test_a_run_after_the_ticks_fourth_read_counts_the_fifth_and_the_tick_never_overwrites_it(self):
        world = PollTests.released_unsent(self)
        receipt_id = world.receipts[0]
        rest = tick_steps.Rest()
        self.assertEqual(len(PollTests.polls_over(self, world, rest, [NOW + 200, NOW + 400, NOW + 800])), 3)
        request_id = asked(world.world.opened, run_requests.HOLD, receipt_id, NOW + 1590)
        entered, release, polled = threading.Event(), threading.Event(), []
        real_unchanged = tick_steps.Rest.unchanged
        running = threading.Thread(target=lambda: None)

        def pending(*args, polls=managed_metadata.POLLS, last=True, **kwargs):
            polled.append((threading.current_thread().name, polls, last))
            if threading.current_thread().name == "tick":
                entered.set()
                release.wait(30)
            return managed_upload.Report("pending", managed_upload.NOT_EXTRACTED)

        def unchanged(memory, kind, number, *args, **kwargs):
            held = tick_steps.ITEMS.busy.get((tick_steps.RECEIPT, number))
            if threading.current_thread().name == "tick" and kind == offset_release.UNSENT_REST and (held is None or held[0] != threading.get_ident()):
                running.join(30)
            return real_unchanged(memory, kind, number, *args, **kwargs)

        def tick():
            with Session(world.world.engine, expire_on_commit=False) as opened:
                finish_export.finish_ready(opened, world.world.settings, NOW + 1600, world.world.tools, rest=rest)

        def ran():
            with Session(world.world.engine, expire_on_commit=False) as opened:
                runner(world.world, rest.beside(), NOW + 1605).drain(opened)
        with mock.patch.object(managed_metadata, "complete_receipt", pending), mock.patch.object(tick_steps.Rest, "unchanged", unchanged):
            ticking = threading.Thread(target=tick, name="tick")
            ticking.start()
            self.assertTrue(entered.wait(30))
            running = threading.Thread(target=ran, name="run")
            running.start()
            for _ in range(300):
                if result_of(world.world.opened, request_id) in (run_now.WAITING_ACCOUNT, run_now.WAITING_TICK):
                    break
                time.sleep(0.05)
            self.assertIn(result_of(world.world.opened, request_id), (run_now.WAITING_ACCOUNT, run_now.WAITING_TICK))
            release.set()
            ticking.join(60)
            running.join(60)
        self.assertEqual(polled, [("tick", 1, False), ("run", 1, True)])
        world.world.opened.expire_all()
        saved = world.world.opened.scalars(select(TickAttempt).where(TickAttempt.kind == offset_release.UNSENT_REST, TickAttempt.number == receipt_id)).one()
        self.assertEqual((saved.tries, saved.step, saved.tick_started_at), (5, "offset releases", None))

    def test_a_run_waits_while_an_import_holds_the_photos_account_and_never_skips_that_lock(self):
        world = TickWorld(self)
        receipt_id = world.receipts[0]
        hold_resolutions.resolve(world.world.opened, receipt_id, "offset", -300, None, None, NOW + 50)
        world.world.opened.commit()
        request_id = asked(world.world.opened, run_requests.HOLD, receipt_id)
        account_id = world.export.account_id
        held, released = threading.Event(), threading.Event()

        def importing():
            with run.account_lock(world.world.settings, account_id):
                held.set()
                released.wait(30)
        pauses = []

        def pause(seconds):
            pauses.append(seconds)
            if len(pauses) == 2:
                self.assertEqual(result_of(world.world.opened, request_id), run_now.WAITING_ACCOUNT)
                released.set()
                worker.join(30)
        worker = threading.Thread(target=importing)
        worker.start()
        self.assertTrue(held.wait(30))
        with OLD_RULE:
            run_now.Runner(world.world.settings, tick_steps.Rest(), tools=world.world.tools, clock=lambda: NOW + 100, pause=pause).drain(world.world.opened)
        self.assertEqual(len(pauses), 2)
        self.assertEqual(world.receipt(receipt_id).state, "committed")
        self.assertEqual(request_of(world.world.opened, request_id)[0::2], ("done", "done"))

    def test_a_photo_that_waits_for_its_owner_is_left_as_it_is(self):
        world = TickWorld(self)
        receipt_id = world.receipts[0]
        request_id = asked(world.world.opened, run_requests.HOLD, receipt_id)
        with mock.patch.object(offset_release, "held_due", return_value=[]):
            runner(world.world).drain(world.world.opened)
        self.assertEqual(world.receipt(receipt_id).state, "prepared")
        self.assertEqual(request_of(world.world.opened, request_id), ("done", None, "nothing"))
        self.assertEqual(result_of(world.world.opened, request_id), run_now.NOTHING)

    def test_a_step_that_raises_fails_the_request_with_a_plain_line_and_logs_no_photo(self):
        world = TickWorld(self)
        receipt_id = world.receipts[0]
        hold_resolutions.resolve(world.world.opened, receipt_id, "offset", -300, None, None, NOW + 50)
        world.world.opened.commit()
        request_id = asked(world.world.opened, run_requests.HOLD, receipt_id)
        with mock.patch.object(hold_apply, "apply_one", side_effect=ZeroDivisionError("boom")), mock.patch.object(monitoring, "log") as logged:
            runner(world.world).drain(world.world.opened)
        self.assertEqual(request_of(world.world.opened, request_id)[0::2], ("failed", "failed"))
        self.assertEqual(result_of(world.world.opened, request_id), run_now.FAILED)
        lines = [call for call in logged.call_args_list if call.args[0].startswith("run now")]
        self.assertTrue(lines)
        self.assertTrue(all(set(call.kwargs) <= {"ran", "done", "unchanged", "failed", "nothing", "error", "kind"} for call in lines), lines)


class ReadBackTests(Duplicates, unittest.TestCase):
    def ran(self, world, request_id, at=NOW + 120):
        with mock.patch.object(hold_readback.time, "sleep"), mock.patch.object(managed_ingest.time, "sleep"), no_leaks(self, DUPLICATE_NAME, KEY, SECRET, world.fake.url):
            runner(world, at=at).drain(world.opened)
        return request_of(world.opened, request_id)

    def test_an_automatic_decision_is_recorded_and_read_back_by_one_run(self):
        world, _export, _asset, receipt = self.held()
        request_id = asked(world.opened, run_requests.HOLD, receipt.id)
        self.assertEqual(self.ran(world, request_id)[0::2], ("done", "done"))
        self.assertEqual((self.receipt(world).state, self.rows(world)), ("committed", [("not_enriched", "record_offset", -300, "applied", "cleared", None)]))
        self.assertEqual(self.immich_writes(world), [])

    def test_a_persons_accept_is_read_back_by_a_run(self):
        world, _export, _asset, receipt = self.held()
        hold_resolutions.resolve(world.opened, receipt.id, "accept", None, None, None, NOW + 60)
        world.opened.commit()
        request_id = asked(world.opened, run_requests.HOLD, receipt.id)
        self.assertEqual(self.ran(world, request_id)[0::2], ("done", "done"))
        self.assertEqual(self.receipt(world).state, "committed")

    def test_accept_on_finding_queues_the_read_back_at_once_and_a_run_commits_it_before_any_tick(self):
        world, export, _asset = self.duplicate()
        self.finish(world, export)
        receipt = self.receipt(world)
        queued = world.opened.scalars(select(RunRequest)).all()
        self.assertEqual([(row.kind, row.item_id, row.state, row.asked_by_person_id) for row in queued], [("hold", receipt.id, "queued", None)])
        self.assertNotEqual(receipt.state, "committed")
        self.assertEqual(self.ran(world, queued[0].id)[0::2], ("done", "done"))
        self.assertEqual(self.receipt(world).state, "committed")


class SameShotRunTests(unittest.TestCase, SameShotWorld):
    def test_a_released_same_shot_photo_is_released_and_sent_by_a_run(self):
        world = ManagedWorld(self)
        export = self.photo(world)
        receipt = self.held(world, export)
        with mock.patch.object(finish_export, "finish_ready"):
            world.finish(export)
        world.opened.expire_all()
        self.assertEqual(world.opened.scalars(select(ManagedSameShotHold.status)).one(), "pending")
        request_id = asked(world.opened, run_requests.HOLD, receipt.id)
        runner(world, at=NOW + 5).drain(world.opened)
        world.opened.expire_all()
        self.assertEqual(world.opened.scalars(select(ManagedSameShotHold.status)).one(), "upload")
        self.assertEqual(world.receipts(), {"IMG_5001.JPG": ("committed", "created", None)})
        self.assertEqual(request_of(world.opened, request_id), ("done", "same-shot uploads", "done"))


class BackfillRunTests(unittest.TestCase):
    def test_one_backfill_item_is_tried_again_alone(self):
        world = BackfillWorld.seeded_world(self)
        without = world.google_only_item("IMG_5001.JPG")
        world.opened.execute(update(MediaItem).where(MediaItem.id == without.id).values(lat=None, lon=None))
        backfill.note(world.opened, world.jo(), without.id, "no_gps", NOW + 50)
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        world.opened.commit()
        row_id = world.opened.scalar(select(ManagedBackfillItem.id).where(ManagedBackfillItem.item_id == without.id))
        request_id = asked(world.opened, run_requests.BACKFILL, row_id)
        runner(world, backfill_tools=NO_PAUSE).drain(world.opened)
        world.opened.expire_all()
        rows = world.opened.execute(select(ManagedBackfillItem.item_id, ManagedBackfillItem.outcome, ManagedBackfillItem.reason)).all()
        self.assertEqual(rows, [(without.id, "mapped", None)])
        self.assertEqual(request_of(world.opened, request_id), ("done", "backfill", "done"))
        receipt = world.opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.source_sha1 == without.sha1)).scalar_one()
        self.assertEqual(receipt.state, "committed")

    def test_a_backfill_run_waits_for_the_persons_batch(self):
        world = BackfillWorld.seeded_world(self)
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        world.opened.commit()
        lock = tick_steps.ITEMS.one_at_a_time(backfill.PERSON, jo.id)
        lock.__enter__()
        request_id = None
        try:
            item = world.google_only_item("IMG_5001.JPG")
            backfill.note(world.opened, jo, item.id, "pending", NOW + 50)
            row_id = world.opened.scalar(select(ManagedBackfillItem.id).where(ManagedBackfillItem.item_id == item.id))
            request_id = asked(world.opened, run_requests.BACKFILL, row_id)

            def ran():
                with Session(world.engine, expire_on_commit=False) as opened:
                    runner(world, backfill_tools=NO_PAUSE).drain(opened)
            running = threading.Thread(target=ran)
            running.start()
            for _ in range(300):
                if result_of(world.opened, request_id) == run_now.WAITING_TICK:
                    break
                time.sleep(0.05)
            self.assertEqual(result_of(world.opened, request_id), run_now.WAITING_TICK)
        finally:
            lock.__exit__(None, None, None)
        running.join(60)
        self.assertEqual(request_of(world.opened, request_id)[0], "done")


class SameShotSendTests(unittest.TestCase):
    def test_send_now_answers_none_for_a_photo_that_is_not_due(self):
        world = TickWorld(self)
        self.assertIsNone(same_shot_apply.send_now(world.world.opened, world.world.settings, None, world.receipts[0], NOW, world.world.tools, None, tick_steps.Rest()))


if __name__ == "__main__":
    unittest.main()
