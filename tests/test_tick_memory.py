import unittest
from unittest import mock

from sqlalchemy import select

from darkroom import monitoring
from darkroom.domain import exceptions, hold_resolutions
from darkroom.domain.ingest import hold_apply, offset_release, tick_steps
from darkroom.providers import immich
from darkroom.storage.models import TickAttempt
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_finish_tick import TickWorld, logged_lines, three_photos
from tests.test_managed_ingest import KEY, SECRET
from tests.test_offset_release import NAME, OLD_RULE


def attempts(world, kind):
    world.world.opened.expire_all()
    found = world.world.opened.scalars(select(TickAttempt).where(TickAttempt.kind == kind).order_by(TickAttempt.number)).all()
    world.world.opened.rollback()
    return found


def story(row):
    return (row.number, row.step, row.outcome, row.tries, row.last_try_at, row.next_try_at, row.tick_started_at, row.step_started_at)


class AttemptTests(unittest.TestCase):
    def test_an_unchanged_receipt_records_its_step_outcome_tries_last_and_next_try_and_when_its_step_started(self):
        world = TickWorld(self)
        with OLD_RULE:
            world.tick(NOW + 100, rest=tick_steps.Rest(wall=lambda: NOW + 130))
        receipt = world.receipts[0]
        rows = attempts(world, offset_release.HELD_REST)
        self.assertEqual([story(row) for row in rows],
                         [(receipt, "offset releases", "unchanged", 1, NOW + 100, NOW + 100 + 2 * tick_steps.FIRST_WAIT, NOW + 100, NOW + 130)])
        self.assertRegex(rows[0].signature, r"^[0-9a-f]{64}$")

    def test_a_second_unchanged_try_doubles_the_next_try_and_a_release_records_done(self):
        world = TickWorld(self)
        with OLD_RULE:
            world.tick(NOW + 100, rest=tick_steps.Rest(wall=lambda: NOW + 101))
            world.tick(NOW + 100 + 2 * tick_steps.FIRST_WAIT + 1, rest=tick_steps.Rest(wall=lambda: NOW + 300))
        row = attempts(world, offset_release.HELD_REST)[0]
        self.assertEqual((row.outcome, row.tries, row.last_try_at, row.next_try_at),
                         ("unchanged", 2, NOW + 221, NOW + 221 + 4 * tick_steps.FIRST_WAIT))
        world.tick(NOW + 100 + 6 * tick_steps.FIRST_WAIT + 2, rest=tick_steps.Rest(wall=lambda: NOW + 500))
        self.assertEqual(world.receipt(world.receipts[0]).state, "committed")
        row = attempts(world, offset_release.HELD_REST)[0]
        self.assertEqual((row.step, row.outcome, row.step_started_at), ("offset releases", "done", NOW + 500))

    def test_receipts_a_step_had_no_time_left_for_are_not_reached_and_the_later_steps_still_run(self):
        world = TickWorld(self, three_photos)
        seen = []
        world.tick(NOW + 100, rest=tick_steps.Rest(wall=lambda: NOW + 140), seconds=0.0, beat=seen.append)
        self.assertEqual(seen[-3:], ["unfinished exports", "kept photos", "release alerts"])
        rows = attempts(world, offset_release.HELD_REST)
        self.assertEqual([story(row) for row in rows],
                         [(receipt, "offset releases", "not_reached", 0, None, None, NOW + 100, NOW + 140) for receipt in world.receipts])
        self.assertEqual([world.receipt(each).state for each in world.receipts], ["prepared"] * 3)
        world.tick(NOW + 200, rest=tick_steps.Rest())
        self.assertEqual([world.receipt(each).state for each in world.receipts], ["committed"] * 3)
        self.assertEqual([row.outcome for row in attempts(world, offset_release.HELD_REST)], ["done"] * 3)

    def test_a_not_reached_receipt_keeps_its_tries_and_wait(self):
        world = TickWorld(self)
        with OLD_RULE:
            world.tick(NOW + 100, rest=tick_steps.Rest())
            world.tick(NOW + 100 + 2 * tick_steps.FIRST_WAIT + 1, rest=tick_steps.Rest(), seconds=0.0)
        row = attempts(world, offset_release.HELD_REST)[0]
        self.assertEqual((row.outcome, row.tries, row.last_try_at, row.next_try_at),
                         ("not_reached", 1, NOW + 100, NOW + 100 + 2 * tick_steps.FIRST_WAIT))

    def test_a_resolution_that_raised_is_recorded_as_failed(self):
        world = TickWorld(self)
        hold_resolutions.resolve(world.world.opened, world.receipts[0], "offset", -300, None, None, NOW + 50)
        world.world.opened.commit()
        with mock.patch.object(hold_apply, "apply_one", side_effect=ZeroDivisionError("boom")):
            world.tick(NOW + 100, rest=tick_steps.Rest())
        row = attempts(world, hold_apply.REST)[0]
        self.assertEqual((row.step, row.outcome, row.tries, row.last_try_at), ("hold resolutions", "failed", 1, NOW + 100))

    def held_then_failed(self):
        world = TickWorld(self)
        receipt = world.receipts[0]
        with OLD_RULE:
            world.tick(NOW + 100, rest=tick_steps.Rest())
        with mock.patch.object(offset_release, "release_one", side_effect=immich.ImmichFailed("canary")):
            world.tick(NOW + 221, rest=tick_steps.Rest(wall=lambda: NOW + 230))
        return world, receipt

    def test_a_later_failed_try_is_the_last_try_shown_while_the_wait_still_runs_from_the_unchanged_one(self):
        world, receipt = self.held_then_failed()
        found = exceptions.detail(world.world.opened, "hold", receipt, NOW + 240)["step"]
        world.world.opened.rollback()
        self.assertEqual((found["outcome"], found["last_try_at"], found["next_try_at"]), ("failed", NOW + 221, NOW + 100 + 2 * tick_steps.FIRST_WAIT))
        row = attempts(world, offset_release.HELD_REST)[0]
        self.assertEqual((row.outcome, row.tries, row.last_try_at, row.waited_from, row.next_try_at, row.step_started_at),
                         ("failed", 1, NOW + 221, NOW + 100, NOW + 100 + 2 * tick_steps.FIRST_WAIT, NOW + 230))

    def test_after_a_restart_the_wait_runs_from_the_unchanged_try_not_from_a_later_failed_one(self):
        world, _ = self.held_then_failed()
        with OLD_RULE, mock.patch.object(hold_apply, "tags_of", wraps=hold_apply.tags_of) as read:
            world.tick(NOW + 222, rest=tick_steps.Rest())
        self.assertEqual(read.call_count, 1)
        row = attempts(world, offset_release.HELD_REST)[0]
        self.assertEqual((row.outcome, row.tries, row.last_try_at, row.waited_from), ("unchanged", 2, NOW + 222, NOW + 222))

    def test_a_rest_that_does_not_remember_writes_nothing(self):
        world = TickWorld(self)
        with OLD_RULE:
            world.tick(NOW + 100)
        self.assertEqual(attempts(world, offset_release.HELD_REST), [])


class FailureTests(unittest.TestCase):
    def test_a_memory_that_cannot_be_saved_is_logged_as_a_count_and_the_tick_goes_on(self):
        world = TickWorld(self)
        with mock.patch.object(tick_steps.Rest, "write", side_effect=RuntimeError("canary")), mock.patch.object(monitoring, "log", wraps=monitoring.log) as logged:
            world.tick(NOW + 100, rest=tick_steps.Rest())
        self.assertEqual(world.receipt(world.receipts[0]).state, "committed")
        lines = logged_lines(logged, "tick memory not saved")
        self.assertTrue(lines)
        self.assertTrue(all(set(line) == {"step", "rows", "error"} and line["error"] == "RuntimeError" for line in lines), lines)
        self.assertEqual(attempts(world, offset_release.HELD_REST), [])

    def test_a_memory_that_cannot_be_read_is_logged_by_error_type_and_read_again_at_the_next_step(self):
        world = TickWorld(self)
        rest = tick_steps.Rest()
        with mock.patch.object(tick_steps.Rest, "read", side_effect=RuntimeError("canary")), mock.patch.object(monitoring, "log", wraps=monitoring.log) as logged:
            world.tick(NOW + 100, rest=rest)
        self.assertEqual(world.receipt(world.receipts[0]).state, "committed")
        self.assertEqual(logged_lines(logged, "tick memory not read"), [{"error": "RuntimeError"}] * 10)
        self.assertFalse(rest.loaded)
        world.tick(NOW + 200, rest=rest)
        self.assertTrue(rest.loaded)

    def test_the_memory_logs_nothing_about_a_photo(self):
        world = TickWorld(self)
        with no_leaks(self, NAME, KEY, SECRET, world.world.fake.url), mock.patch.object(monitoring, "log", wraps=monitoring.log) as logged, OLD_RULE:
            world.tick(NOW + 100, rest=tick_steps.Rest())
            world.tick(NOW + 160, rest=tick_steps.Rest())
        for line in logged.call_args_list:
            self.assertNotIn("tick memory", line.args[0])


if __name__ == "__main__":
    unittest.main()
