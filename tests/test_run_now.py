import threading
import time
import unittest
from collections import Counter
from unittest import mock

from sqlalchemy import event, insert, select, update
from sqlalchemy.orm import Session

from darkroom import monitoring
from darkroom.domain import backfill, exceptions, hold_resolutions, immich_reconcile, managed_ingest, managed_metadata, managed_upload, run_requests
from darkroom.domain.ingest import finish_export, hold_apply, hold_readback, offset_release, run, run_now, same_shot_apply, tick_steps
from darkroom.providers import immich
from darkroom.server import jobs
from darkroom.storage.models import ManagedBackfillItem, ManagedImportReceipt, ManagedSameShotHold, MediaItem, RunRequest, TickAttempt
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.shared import write_elsewhere, writers_during
from tests.test_backfill import NO_PAUSE, BackfillWorld
from tests import test_finish_tick
from tests.test_finish_tick import TickWorld
from tests.test_hold_automatic import NAME as DUPLICATE_NAME
from tests.test_hold_automatic import Duplicates
from tests.test_managed_ingest import KEY, SECRET, ManagedWorld
from tests.test_offset_release import NAME, OLD_RULE
from tests.test_same_shot import World as SameShotWorld


OTHER_WRITE = "UPDATE users SET last_seen = last_seen WHERE sub = ''"


def runner(world, rest=None, at=NOW + 100, **given):
    given.setdefault("clock", lambda: at)
    return run_now.Runner(world.settings, rest or tick_steps.Rest(), tools=world.tools, **given)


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

    def test_an_ask_that_loses_the_race_for_the_open_request_answers_it_and_keeps_the_rest_of_its_transaction(self):
        world = TickWorld(self)
        receipt_id, other_id = world.receipts[0], 77
        first, _ = run_requests.queue(world.world.opened, run_requests.HOLD, receipt_id, None, NOW + 90)
        world.world.opened.commit()
        real, raced = run_requests.open_one, []

        def missed(opened, kind, item_id):
            if (kind, item_id) == (run_requests.HOLD, receipt_id) and not raced:
                raced.append(1)
                return None
            return real(opened, kind, item_id)
        with Session(world.world.engine, expire_on_commit=False) as opened, mock.patch.object(run_requests, "open_one", missed):
            again, created = run_requests.queue(opened, run_requests.HOLD, receipt_id, None, NOW + 91)
            other, other_created = run_requests.queue(opened, run_requests.BACKFILL, other_id, None, NOW + 91)
            opened.commit()
            self.assertEqual((again.id, created, other_created), (first.id, False, True))
            other_number = other.id
        self.assertEqual(raced, [1])
        world.world.opened.expire_all()
        rows = world.world.opened.execute(select(RunRequest.id, RunRequest.item_id, RunRequest.state).order_by(RunRequest.id)).all()
        self.assertEqual(rows, [(first.id, receipt_id, "queued"), (other_number, other_id, "queued")])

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
        world = test_finish_tick.PollTests.released_unsent(self)
        receipt_id = world.receipts[0]
        rest = tick_steps.Rest()
        self.assertEqual(len(test_finish_tick.PollTests.polls_over(self, world, rest, [NOW + 200, NOW + 400, NOW + 800, NOW + 1600])), 4)
        signature = tick_steps.receipt_signatures(world.world.opened, [receipt_id])[receipt_id]
        self.assertTrue(rest.resting(offset_release.UNSENT_REST, receipt_id, signature, NOW + 1610, tick_steps.HOUR))
        self.assertEqual(test_finish_tick.PollTests.polls_over(self, world, rest, [NOW + 1605]), [])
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
        world = test_finish_tick.PollTests.released_unsent(self)
        receipt_id = world.receipts[0]
        rest = tick_steps.Rest()
        self.assertEqual(len(test_finish_tick.PollTests.polls_over(self, world, rest, [NOW + 200, NOW + 400, NOW + 800])), 3)
        request_id = asked(world.world.opened, run_requests.HOLD, receipt_id, NOW + 1590)
        polled, waiting = [], threading.Event()
        real_unchanged, real_waiting = tick_steps.Rest.unchanged, run_requests.waiting

        def pending(*args, polls=managed_metadata.POLLS, last=True, **kwargs):
            polled.append((threading.current_thread().name, polls, last))
            return managed_upload.Report("pending", managed_upload.NOT_EXTRACTED)

        def told(opened, number, line, *args, **kwargs):
            real_waiting(opened, number, line, *args, **kwargs)
            if line == run_now.WAITING_TICK:
                waiting.set()

        def ran():
            with Session(world.world.engine, expire_on_commit=False) as opened:
                runner(world.world, rest.beside(), NOW + 1605).drain(opened)
        running = threading.Thread(target=ran, name="run")

        def unchanged(memory, kind, number, *args, **kwargs):
            if threading.current_thread().name == "tick" and kind == offset_release.UNSENT_REST and not running.is_alive() and not waiting.is_set():
                running.start()
                for _ in range(600):
                    if waiting.is_set() or not running.is_alive():
                        break
                    time.sleep(0.05)
            return real_unchanged(memory, kind, number, *args, **kwargs)

        def tick():
            with Session(world.world.engine, expire_on_commit=False) as opened:
                finish_export.finish_ready(opened, world.world.settings, NOW + 1600, world.world.tools, rest=rest)
        with (mock.patch.object(managed_metadata, "complete_receipt", pending), mock.patch.object(tick_steps.Rest, "unchanged", unchanged),
              mock.patch.object(run_requests, "waiting", told)):
            ticking = threading.Thread(target=tick, name="tick")
            ticking.start()
            ticking.join(60)
            running.join(60)
        self.assertTrue(waiting.is_set())
        self.assertEqual(request_of(world.world.opened, request_id)[:2], ("done", "offset releases"))
        self.assertEqual(polled, [("tick", 1, False), ("run", 1, True)])
        world.world.opened.expire_all()
        saved = world.world.opened.scalars(select(TickAttempt).where(TickAttempt.kind == offset_release.UNSENT_REST, TickAttempt.number == receipt_id)).one()
        self.assertEqual((saved.tries, saved.step, saved.tick_started_at), (5, "offset releases", None))

    def test_a_busy_account_leaves_its_request_queued_and_the_next_request_runs_at_once(self):
        world = TickWorld(self)
        receipt_id = world.receipts[0]
        hold_resolutions.resolve(world.world.opened, receipt_id, "offset", -300, None, None, NOW + 50)
        world.world.opened.commit()
        request_id = asked(world.world.opened, run_requests.HOLD, receipt_id)
        other_id = asked(world.world.opened, run_requests.HOLD, 424242)
        ticks = iter(range(10000))
        with OLD_RULE, run.account_lock(world.world.settings, world.export.account_id):
            runner(world.world, clock=lambda: NOW + 100 + 1000 * next(ticks)).drain(world.world.opened)
            self.assertEqual(request_of(world.world.opened, request_id), ("queued", None, None))
            self.assertEqual(result_of(world.world.opened, request_id), run_now.WAITING_ACCOUNT)
            self.assertEqual(request_of(world.world.opened, other_id), ("done", None, "nothing"))
            self.assertEqual(world.receipt(receipt_id).state, "prepared")
        with OLD_RULE:
            runner(world.world).drain(world.world.opened)
        self.assertEqual(world.receipt(receipt_id).state, "committed")
        self.assertEqual(request_of(world.world.opened, request_id)[0::2], ("done", "done"))

    def test_a_request_that_waited_for_its_account_drops_the_waiting_line_once_it_starts_and_writes_it_once(self):
        world = TickWorld(self)
        receipt_id = world.receipts[0]
        hold_resolutions.resolve(world.world.opened, receipt_id, "offset", -300, None, None, NOW + 50)
        world.world.opened.commit()
        request_id = asked(world.world.opened, run_requests.HOLD, receipt_id)
        real, written, seen = run_requests.waiting, [], []

        def counted(*args, **kwargs):
            written.append(args[2])
            return real(*args, **kwargs)
        with OLD_RULE, run.account_lock(world.world.settings, world.export.account_id), mock.patch.object(run_requests, "waiting", counted):
            for _ in range(3):
                runner(world.world).drain(world.world.opened)
        self.assertEqual(written, [run_now.WAITING_ACCOUNT])
        real_hold = run_now.Runner.hold

        def hold(runner_self, opened, number):
            seen.append(result_of(opened, request_id))
            return real_hold(runner_self, opened, number)
        with OLD_RULE, mock.patch.object(run_now.Runner, "hold", hold):
            runner(world.world).drain(world.world.opened)
        self.assertEqual(seen, [None])
        self.assertEqual(request_of(world.world.opened, request_id)[0::2], ("done", "done"))

    def test_a_request_whose_account_stays_busy_for_an_hour_did_not_start_and_says_so(self):
        world = TickWorld(self)
        receipt_id = world.receipts[0]
        hold_resolutions.resolve(world.world.opened, receipt_id, "offset", -300, None, None, NOW + 50)
        world.world.opened.commit()
        request_id = asked(world.world.opened, run_requests.HOLD, receipt_id, NOW + 90)
        with OLD_RULE, run.account_lock(world.world.settings, world.export.account_id):
            runner(world.world, at=NOW + 90 + run_now.ACCOUNT_WAIT).drain(world.world.opened)
        self.assertEqual(request_of(world.world.opened, request_id), ("done", None, "nothing"))
        self.assertEqual(result_of(world.world.opened, request_id), run_now.GAVE_UP_ACCOUNT)
        self.assertEqual(world.receipt(receipt_id).state, "prepared")

    def test_a_stopping_scheduler_starts_no_request(self):
        world = TickWorld(self)
        request_id = asked(world.world.opened, run_requests.HOLD, world.receipts[0])
        self.assertEqual(runner(world.world, stopping=lambda: True).drain(world.world.opened), 0)
        self.assertEqual(request_of(world.world.opened, request_id), ("queued", None, None))
        self.assertIsNone(result_of(world.world.opened, request_id))

    def test_a_final_write_that_fails_is_finished_by_the_next_drain(self):
        world = TickWorld(self)
        request_id = asked(world.world.opened, run_requests.HOLD, world.receipts[0])
        real, calls, left = run_requests.finish, [], {}

        def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("database is locked")
            return real(*args, **kwargs)
        with mock.patch.object(offset_release, "held_due", return_value=[]), mock.patch.object(run_requests, "finish", flaky):
            runner(world.world, left=left).drain(world.world.opened)
            self.assertEqual(request_of(world.world.opened, request_id)[0], "running")
            runner(world.world, left=left).drain(world.world.opened)
        self.assertEqual(request_of(world.world.opened, request_id), ("done", None, "nothing"))
        self.assertEqual(result_of(world.world.opened, request_id), run_now.NOTHING)
        self.assertEqual(left, {})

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

    def batch_held(self, world, person_id):
        held, done = threading.Event(), threading.Event()

        def batch():
            with tick_steps.ITEMS.one_at_a_time(backfill.PERSON, person_id):
                held.set()
                done.wait(60)
        holder = threading.Thread(target=batch)
        holder.start()
        self.assertTrue(held.wait(30))

        def free():
            done.set()
            holder.join(30)
        self.addCleanup(free)
        return free

    def drained(self, world, **given):
        def ran():
            with Session(world.engine, expire_on_commit=False) as opened:
                runner(world, backfill_tools=NO_PAUSE, **given).drain(opened)
        running = threading.Thread(target=ran)
        running.start()
        running.join(20)
        return not running.is_alive()

    def test_a_running_batch_leaves_the_backfill_request_queued_and_the_next_request_runs_at_once(self):
        world, row_id, request_id = self.backfilled()
        other_id = asked(world.opened, run_requests.HOLD, 424242)
        free = self.batch_held(world, world.jo().id)
        self.assertTrue(self.drained(world), "the drain waited for the person's batch")
        self.assertEqual(request_of(world.opened, request_id), ("queued", None, None))
        self.assertEqual(result_of(world.opened, request_id), run_now.WAITING_BATCH)
        self.assertEqual(request_of(world.opened, other_id), ("done", None, "nothing"))
        world.opened.expire_all()
        self.assertEqual(world.opened.execute(select(ManagedBackfillItem.reason).where(ManagedBackfillItem.id == row_id)).scalar_one(), "no_gps")
        free()
        self.assertTrue(self.drained(world))
        self.assertEqual(request_of(world.opened, request_id), ("done", "backfill", "done"))

    def test_a_backfill_request_whose_batch_runs_for_an_hour_did_not_start_and_says_so(self):
        world, row_id, request_id = self.backfilled()
        self.batch_held(world, world.jo().id)
        self.assertTrue(self.drained(world, clock=lambda: NOW + 90 + run_now.ACCOUNT_WAIT))
        self.assertEqual(request_of(world.opened, request_id), ("done", None, "nothing"))
        self.assertEqual(result_of(world.opened, request_id), run_now.GAVE_UP_BATCH)
        world.opened.expire_all()
        self.assertEqual(world.opened.execute(select(ManagedBackfillItem.reason).where(ManagedBackfillItem.id == row_id)).scalar_one(), "no_gps")

    def backfilled(self):
        world = BackfillWorld.seeded_world(self)
        without = world.google_only_item("IMG_5001.JPG")
        world.opened.execute(update(MediaItem).where(MediaItem.id == without.id).values(lat=None, lon=None))
        backfill.note(world.opened, world.jo(), without.id, "no_gps", NOW + 50)
        world.jo().managed_backfill = backfill.ON
        world.opened.commit()
        row_id = world.opened.scalar(select(ManagedBackfillItem.id).where(ManagedBackfillItem.item_id == without.id))
        return world, row_id, asked(world.opened, run_requests.BACKFILL, row_id)

    def test_a_failing_share_check_tries_nothing_and_says_so(self):
        world, row_id, request_id = self.backfilled()
        before = world.fake.requests()
        with mock.patch.object(backfill, "run_item", wraps=backfill.run_item) as tried:
            runner(world, backfill_tools=NO_PAUSE, share_problem=lambda opened: "moved").drain(world.opened)
        tried.assert_not_called()
        world.opened.expire_all()
        self.assertEqual(world.opened.execute(select(ManagedBackfillItem.outcome, ManagedBackfillItem.reason).where(ManagedBackfillItem.id == row_id)).one(), ("exception", "no_gps"))
        self.assertEqual(world.fake.requests(), before)
        self.assertEqual(world.opened.scalars(select(ManagedImportReceipt)).all(), [])
        self.assertEqual(request_of(world.opened, request_id), ("done", "backfill", "unchanged"))
        self.assertEqual(result_of(world.opened, request_id), "Backfill: the share check failed, so nothing was tried.")

    def test_a_backfill_run_that_cannot_reach_immich_is_postponed(self):
        for error in (immich.ImmichFailed("down"), immich.NotConfigured("none"), immich_reconcile.NotReady("not yet"), OSError("disk")):
            with self.subTest(error=type(error).__name__):
                world, row_id, request_id = self.backfilled()
                with mock.patch.object(backfill, "run_item", side_effect=error):
                    runner(world, backfill_tools=NO_PAUSE).drain(world.opened)
                world.opened.expire_all()
                self.assertEqual(world.opened.execute(select(ManagedBackfillItem.reason).where(ManagedBackfillItem.id == row_id)).scalar_one(), "no_gps")
                self.assertEqual(request_of(world.opened, request_id), ("failed", "backfill", "failed"))
                self.assertEqual(result_of(world.opened, request_id), "Backfill: Immich could not be reached; Darkroom tries again on the next backfill run.")

    def test_a_request_whose_persons_batch_was_woken_waits_for_that_batch_and_is_not_run_alone(self):
        world, _row_id, request_id = self.backfilled()
        asked_for = []

        def woken(person_id):
            asked_for.append(person_id)
            return True
        with mock.patch.object(backfill, "run_item") as tried:
            runner(world, backfill_tools=NO_PAUSE, batch_asked=woken).drain(world.opened)
        tried.assert_not_called()
        self.assertEqual(asked_for, [world.jo().id])
        self.assertEqual(request_of(world.opened, request_id), ("queued", None, None))
        self.assertEqual(result_of(world.opened, request_id), run_now.WAITING_BATCH)
        with mock.patch.object(backfill, "run_item") as tried:
            runner(world, backfill_tools=NO_PAUSE, batch_asked=woken, clock=lambda: NOW + 90 + run_now.ACCOUNT_WAIT).drain(world.opened)
        tried.assert_not_called()
        self.assertEqual(request_of(world.opened, request_id), ("done", None, "nothing"))
        self.assertEqual(result_of(world.opened, request_id), run_now.GAVE_UP_BATCH)

    def test_a_request_on_a_photo_that_needs_you_runs_at_once_while_its_persons_batch_is_asked(self):
        world, row_id, request_id = self.backfilled()
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id).values(reason="missing"))
        world.opened.commit()
        deferred = set()
        with mock.patch.object(backfill, "run_item", wraps=backfill.run_item) as tried:
            runner(world, backfill_tools=NO_PAUSE, batch_asked=lambda person_id: True, deferred=deferred).drain(world.opened)
        self.assertEqual(tried.call_count, 1)
        self.assertEqual(deferred, set())
        self.assertEqual(request_of(world.opened, request_id)[0], "done")

    def handed_to_batch(self, world):
        deferred = set()
        runner(world, backfill_tools=NO_PAUSE, batch_asked=lambda person_id: True, deferred=deferred).drain(world.opened)
        return deferred

    def test_a_request_the_batch_ran_after_it_was_asked_takes_the_batchs_result_without_running_again(self):
        world, _row_id, request_id = self.backfilled()
        deferred = self.handed_to_batch(world)
        self.assertEqual(deferred, {request_id})
        backfill.run_all(world.opened, world.settings, world.photos, NOW + 95, tools=NO_PAUSE)
        before = world.fake.requests()
        with mock.patch.object(backfill, "run_item") as tried:
            runner(world, backfill_tools=NO_PAUSE, deferred=deferred).drain(world.opened)
        tried.assert_not_called()
        self.assertEqual(deferred, set())
        self.assertEqual(world.fake.requests(), before)
        self.assertEqual(request_of(world.opened, request_id), ("done", "backfill", "done"))
        self.assertEqual(result_of(world.opened, request_id), "Backfill: Immich holds it now.")

    def test_a_request_takes_the_line_a_run_of_its_own_would_have_given_for_what_the_batch_left(self):
        cases = (("pending", NOW + 50, ("done", "backfill", "unchanged"), "Backfill: tried again; Darkroom tries again on the next backfill run."),
                 ("missing", NOW + 95, ("done", "backfill", "done"), "Backfill: tried again; it still needs a look."),
                 ("missing", NOW + 50, ("done", "backfill", "unchanged"), "Backfill: tried again; it still needs a look."))
        for reason, since, expected, line in cases:
            with self.subTest(reason=reason, since=since):
                world, row_id, request_id = self.backfilled()
                deferred = self.handed_to_batch(world)
                world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id).values(reason=reason, since=since, checked_at=NOW + 95))
                world.opened.commit()
                with mock.patch.object(backfill, "run_item") as tried:
                    runner(world, backfill_tools=NO_PAUSE, deferred=deferred).drain(world.opened)
                tried.assert_not_called()
                self.assertEqual(request_of(world.opened, request_id), expected)
                self.assertEqual(result_of(world.opened, request_id), line)

    def test_a_request_the_batch_did_not_reach_is_still_run_on_its_own_afterwards(self):
        world, row_id, request_id = self.backfilled()
        deferred = self.handed_to_batch(world)
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id).values(checked_at=NOW + 89))
        world.opened.commit()
        with mock.patch.object(backfill, "run_item", wraps=backfill.run_item) as tried:
            runner(world, backfill_tools=NO_PAUSE, deferred=deferred).drain(world.opened)
        self.assertEqual(tried.call_count, 1)
        self.assertEqual(request_of(world.opened, request_id), ("done", "backfill", "done"))

    def test_a_request_handed_to_a_batch_that_finished_before_the_run_now_job_reached_it_takes_the_batchs_result(self):
        world, _row_id, request_id = self.backfilled()
        asked_for = jobs.AskedBackfill()
        asked_for.add({world.jo().id}, {request_id})
        taken = asked_for.take()
        backfill.run_all(world.opened, world.settings, world.photos, NOW + 95, tools=NO_PAUSE, people=taken)
        asked_for.done(taken)
        before = world.fake.requests()
        with mock.patch.object(backfill, "run_item") as tried:
            runner(world, backfill_tools=NO_PAUSE, batch_asked=asked_for.covers, deferred=asked_for.requests).drain(world.opened)
        tried.assert_not_called()
        self.assertEqual(world.fake.requests(), before)
        self.assertEqual(asked_for.requests, set())
        self.assertEqual(request_of(world.opened, request_id), ("done", "backfill", "done"))
        self.assertEqual(result_of(world.opened, request_id), "Backfill: Immich holds it now.")

    def test_a_handed_request_that_is_no_longer_queued_is_forgotten(self):
        world, _row_id, request_id = self.backfilled()
        run_requests.start(world.opened, request_id, NOW + 91)
        run_requests.finish(world.opened, request_id, "done", None, "nothing", run_now.NOTHING, NOW + 92)
        deferred = {request_id}
        runner(world, backfill_tools=NO_PAUSE, deferred=deferred).run_one(world.opened, request_id)
        self.assertEqual(deferred, set())

    def test_a_request_never_handed_to_a_batch_runs_its_own_photo_even_after_another_run_checked_its_row(self):
        world, row_id, request_id = self.backfilled()
        world.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == row_id).values(reason="pending", checked_at=NOW + 95))
        world.opened.commit()
        with mock.patch.object(backfill, "run_item", wraps=backfill.run_item) as tried:
            runner(world, backfill_tools=NO_PAUSE).drain(world.opened)
        self.assertEqual(tried.call_count, 1)
        self.assertEqual(request_of(world.opened, request_id), ("done", "backfill", "done"))
        self.assertEqual(result_of(world.opened, request_id), "Backfill: Immich holds it now.")

    def test_one_photos_run_never_holds_the_write_lock_across_an_immich_call_or_a_pause(self):
        world, _row_id, request_id = self.backfilled()
        world.fake.state.omit_size = True
        paused = []
        tools = backfill.Tools(pause=lambda seconds: paused.append(write_elsewhere(self, world.engine, OTHER_WRITE)))
        with writers_during(self, world.engine, immich.Client, "open", OTHER_WRITE) as seen:
            runner(world, backfill_tools=tools).drain(world.opened)
        self.assertEqual(request_of(world.opened, request_id), ("done", "backfill", "unchanged"))
        self.assertGreaterEqual(len(seen), 3)
        self.assertEqual(len(paused), backfill.VERIFY_ROUNDS - 1)
        self.assertEqual(set(seen) | set(paused), {"committed"})

    def test_one_photos_run_asks_the_database_the_same_number_of_times_however_large_the_library(self):
        counts = []
        for extra in (0, 300):
            world, _row_id, request_id = self.backfilled()
            if extra:
                template = world.google_only_item("IMG_5002.JPG")
                world.opened.execute(insert(MediaItem), [{"person_id": template.person_id, "source": "takeout", "path": f"jo/google-only/generated-{number:04d}.jpg",
                                                          "sha1": f"{number:040x}", "bytes": 10 + number, "indexed_at": 1.0, "export_id": template.export_id}
                                                         for number in range(extra)])
                world.opened.commit()
            statements = Counter()

            def counted(*_args, statements=statements):
                statements["sql"] += 1
            event.listen(world.engine, "before_cursor_execute", counted)
            try:
                runner(world, backfill_tools=NO_PAUSE).drain(world.opened)
            finally:
                event.remove(world.engine, "before_cursor_execute", counted)
            self.assertEqual(request_of(world.opened, request_id), ("done", "backfill", "done"))
            counts.append(statements["sql"])
        self.assertEqual(counts[0], counts[1])

    def test_a_backfill_run_that_mapped_its_item_is_read_back_by_its_id(self):
        world, _row_id, request_id = self.backfilled()
        runner(world, backfill_tools=NO_PAUSE).drain(world.opened)
        seen = exceptions.run_view(world.opened, request_id)
        self.assertEqual((seen["state"], seen["outcome"], seen["result"]), ("done", "done", "Backfill: Immich holds it now."))


class ReadAfterSuccessTests(unittest.TestCase):
    def test_an_offset_release_that_worked_is_read_back_by_its_id(self):
        world = TickWorld(self)
        receipt_id = world.receipts[0]
        request_id = asked(world.world.opened, run_requests.HOLD, receipt_id)
        runner(world.world).drain(world.world.opened)
        self.assertEqual(world.receipt(receipt_id).state, "committed")
        seen = exceptions.run_view(world.world.opened, request_id)
        self.assertEqual((seen["state"], seen["outcome"]), ("done", "done"))
        self.assertIn("Offset release", seen["result"])


class SameShotSendTests(unittest.TestCase):
    def test_send_now_answers_none_for_a_photo_that_is_not_due(self):
        world = TickWorld(self)
        self.assertIsNone(same_shot_apply.send_now(world.world.opened, world.world.settings, None, world.receipts[0], NOW, world.world.tools, None, tick_steps.Rest()))


if __name__ == "__main__":
    unittest.main()
