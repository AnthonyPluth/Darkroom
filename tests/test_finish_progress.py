import types
import unittest
from unittest import mock

from sqlalchemy import select

from darkroom import monitoring
from darkroom.domain import exports
from darkroom.domain.ingest import finish_export, finish_progress
from darkroom.storage.models import Export, ImportRun
from tests.privacy import no_leaks
from tests.test_finish_export import Crash, FinishWorld, crashing_at, small_scenario


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        self.opened = mock.Mock()
        self.row = types.SimpleNamespace(phase=None, phase_done=None, phase_total=None)
        self.relocked = mock.Mock()
        self.now = [100.0]
        self.progress = finish_progress.FinishProgress(self.opened, self.row, 7, self.relocked, lambda: self.now[0])

    def test_a_phase_change_is_written_and_a_step_inside_it_is_not_until_the_interval_has_passed(self):
        self.progress.begin("decide", 1000)
        self.assertEqual((self.row.phase, self.row.phase_done, self.row.phase_total), ("decide", 0, 1000))
        self.assertEqual(self.opened.commit.call_count, 1)
        for _ in range(500):
            self.progress.step()
        self.assertEqual(self.opened.commit.call_count, 1)
        self.assertEqual(self.row.phase_done, 0)
        self.now[0] += finish_progress.SECONDS_BETWEEN_WRITES
        self.progress.step()
        self.assertEqual((self.opened.commit.call_count, self.row.phase_done), (2, 501))
        self.now[0] += 1
        self.progress.step(10)
        self.assertEqual((self.opened.commit.call_count, self.row.phase_done), (2, 501))
        self.assertEqual(self.relocked.call_count, self.opened.commit.call_count)

    def test_a_count_never_goes_past_its_total_and_a_phase_without_a_total_keeps_none(self):
        self.progress.begin("sidecars", 10)
        self.now[0] += 10
        self.progress.step(25)
        self.assertEqual(self.row.phase_done, 10)
        self.progress.begin("count")
        self.assertEqual((self.row.phase, self.row.phase_done, self.row.phase_total), ("count", None, None))
        self.now[0] += 10
        self.progress.step(3)
        self.assertEqual((self.row.phase_done, self.opened.commit.call_count), (None, 3))
        self.progress.begin("rescan", 0)
        self.assertEqual((self.row.phase_done, self.row.phase_total), (None, None))

    def test_a_phase_change_and_every_minute_log_one_fixed_line_with_counts_only(self):
        with mock.patch.object(monitoring, "log") as log:
            self.progress.begin("canonicalise", 40)
            self.now[0] += 30
            self.progress.step(5)
            self.now[0] += finish_progress.SECONDS_BETWEEN_LOGS
            self.progress.step(5)
            self.progress.begin("report")
        self.assertEqual([call.args[0] for call in log.call_args_list], ["finish phase", "finish progress", "finish phase"])
        self.assertEqual(log.call_args_list[0].kwargs, {"export": 7, "phase": "canonicalise", "total": 40})
        self.assertEqual(log.call_args_list[1].kwargs, {"export": 7, "phase": "canonicalise", "done": 10, "total": 40})
        self.assertEqual(log.call_args_list[2].kwargs, {"export": 7, "phase": "report"})

    def test_clearing_leaves_no_phase(self):
        self.progress.begin("decide", 5)
        self.progress.clear()
        self.assertEqual((self.row.phase, self.row.phase_done, self.row.phase_total), (None, None, None))


class FinishProgressTests(unittest.TestCase):
    def ready(self):
        world = FinishWorld(self)
        export = world.create(small_scenario(world), parts=2)
        world.ingest_all(export, (1, 2))
        return world, export

    def test_a_finish_walks_the_phases_in_order_stores_their_counts_and_ends_with_none(self):
        world, export = self.ready()
        written = []
        real = finish_progress.FinishProgress.write

        def spy(progress):
            real(progress)
            written.append((progress.row.phase, progress.row.phase_done, progress.row.phase_total))

        with mock.patch.object(finish_progress, "SECONDS_BETWEEN_WRITES", 0.0), mock.patch.object(finish_progress.FinishProgress, "write", spy):
            world.finish(export)
        order = [finish_progress.PHASES.index(phase) for phase, _, _ in written]
        self.assertEqual(order, sorted(order))
        self.assertLessEqual({"fill_pending", "measure", "judge", "decide", "canonicalise", "leave_out", "count", "rescan", "report"}, {phase for phase, _, _ in written})
        for phase, done, total in written:
            self.assertTrue((done is None and total is None) or (total is not None and done is not None and 0 <= done <= total), (phase, done, total))
        canonical = [(done, total) for phase, done, total in written if phase == "canonicalise"]
        self.assertEqual(canonical[0][0], 0)
        self.assertEqual(canonical[-1][0], canonical[-1][1])
        row = world.opened.execute(select(ImportRun)).scalar_one()
        self.assertEqual((row.status, row.phase, row.phase_done, row.phase_total), ("done", None, None, None))
        self.assertIsNone(exports.finishing(world.opened, export.id))

    def test_progress_written_before_a_crash_is_what_a_restart_finds_and_the_resumed_finish_clears_it(self):
        world, export = self.ready()
        with mock.patch.object(finish_export, "COMMIT_HOOK", crashing_at(4)):
            with self.assertRaises(Crash):
                world.finish(export)
        world.opened.rollback()
        row = world.opened.execute(select(ImportRun)).scalar_one()
        self.assertEqual(row.status, "running")
        self.assertIn(row.phase, finish_progress.PHASES)
        seen = exports.finishing(world.opened, export.id)
        self.assertEqual(seen and seen["phase"], row.phase)
        world.finish(export)
        world.opened.expire_all()
        self.assertEqual(world.opened.get(Export, export.id).status, "imported")
        row = world.opened.execute(select(ImportRun)).scalar_one()
        self.assertEqual((row.phase, row.phase_done, row.phase_total), (None, None, None))

    def test_a_failed_run_keeps_its_last_phase_for_the_log_but_the_export_reports_no_progress(self):
        world, export = self.ready()
        with mock.patch.object(finish_export.Finish, "leave_out", side_effect=RuntimeError("boom")):
            world.finish(export)
        row = world.opened.execute(select(ImportRun)).scalar_one()
        self.assertEqual((row.status, row.phase), ("failed", "canonicalise"))
        self.assertIsNone(exports.finishing(world.opened, export.id))

    def test_the_progress_lines_name_no_file(self):
        world, export = self.ready()
        with no_leaks(self, "IMG_1001.JPG", "IMG_2002.JPG", "IMG_2003.JPG", "IMG_1004.JPG", "IMG_5001_album.JPG"):
            world.finish(export)


if __name__ == "__main__":
    unittest.main()
