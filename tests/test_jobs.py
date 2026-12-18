import threading
import unittest
from datetime import UTC, datetime
from unittest import mock

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from darkroom import config
from darkroom.domain import alerts, events
from darkroom.server import jobs
from darkroom.domain import renewal
from darkroom.storage import db
from darkroom.storage.models import Alert, GoogleAccount
from tests.shared import add_person, bound_share, own_database, settings_from


def at(day, hour, minute=0):
    return datetime(2026, 1, day, hour, minute, tzinfo=UTC).timestamp()


class SchedulerTests(unittest.TestCase):
    def test_an_every_job_runs_once_per_interval_under_a_fake_clock(self):
        scheduler = jobs.Scheduler()
        runs = []
        scheduler.every("a", 600, runs.append, now=0)
        self.assertEqual(scheduler.run_due(0), ["a"])
        scheduler.wait()
        self.assertEqual(scheduler.run_due(599), [])
        self.assertEqual(scheduler.run_due(600), ["a"])
        scheduler.wait()
        self.assertEqual(runs, [0, 600])

    def test_a_running_job_is_named_as_the_write_lock_holder(self):
        scheduler = jobs.Scheduler()
        seen = []
        scheduler.every("pixels.tend", 600, lambda now: seen.append(db.holder()), now=0)
        scheduler.run_due(0)
        scheduler.wait()
        self.assertEqual(seen, ["job pixels.tend"])

    def test_first_after_delays_the_first_run(self):
        scheduler = jobs.Scheduler()
        scheduler.every("a", 600, lambda now: None, first_after=100, now=0)
        self.assertEqual(scheduler.run_due(99), [])
        self.assertEqual(scheduler.run_due(100), ["a"])

    def test_one_failing_job_never_stops_the_others(self):
        scheduler = jobs.Scheduler()
        ran = []

        def broken(now):
            raise RuntimeError("boom")

        scheduler.every("broken", 10, broken)
        scheduler.every("fine", 10, ran.append)
        self.assertEqual(scheduler.run_due(0), ["broken", "fine"])
        scheduler.wait()
        self.assertEqual(ran, [0])
        self.assertEqual(scheduler.run_due(10), ["broken", "fine"])
        scheduler.wait()
        self.assertEqual(ran, [0, 10])

    def test_a_slow_job_registered_first_does_not_delay_a_later_due_job(self):
        scheduler = jobs.Scheduler()
        release, started, quick_ran = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow(now):
            started.set()
            release.wait(30)

        scheduler.every("slow", 10, slow)
        scheduler.every("quick", 10, lambda now: quick_ran.set())
        self.assertEqual(scheduler.run_due(0), ["slow", "quick"])
        self.assertTrue(started.wait(5))
        self.assertTrue(quick_ran.wait(5))
        self.assertTrue(scheduler.jobs["slow"].worker.is_alive())
        release.set()
        scheduler.wait(5)

    def test_every_job_runs_on_a_daemon_thread_named_for_it(self):
        scheduler = jobs.Scheduler()
        seen = []
        scheduler.every("a", 10, lambda now: seen.append((threading.current_thread().name, threading.current_thread().daemon)))
        scheduler.run_due(0)
        scheduler.wait(5)
        self.assertEqual(seen, [("job-a", True)])

    def test_a_job_still_running_is_skipped_and_retried_on_the_next_poll(self):
        scheduler = jobs.Scheduler()
        release, started, ran = threading.Event(), threading.Event(), []
        self.addCleanup(release.set)

        def slow(now):
            ran.append(now)
            started.set()
            release.wait(30)

        scheduler.every("slow", 100, slow)
        self.assertEqual(scheduler.run_due(0), ["slow"])
        self.assertTrue(started.wait(5))
        self.assertEqual(scheduler.run_due(100), [])
        self.assertEqual(scheduler.jobs["slow"].next_due, 100)
        self.assertEqual(scheduler.run_due(130), [])
        release.set()
        scheduler.wait(5)
        self.assertEqual(scheduler.run_due(160), ["slow"])
        scheduler.wait(5)
        self.assertEqual(ran, [0, 160])
        self.assertEqual(scheduler.jobs["slow"].next_due, 260)

    def test_the_import_tick_says_whether_it_is_running_and_when_its_last_run_finished(self):
        scheduler = jobs.Scheduler()
        self.assertEqual(scheduler.import_tick(), {"running": False, "finished_at": None})
        release, started = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def tick(now):
            started.set()
            release.wait(30)

        def broken(now):
            raise RuntimeError("boom")

        def busy(now):
            raise OperationalError("SELECT", {}, type("LockNotAvailable", (Exception,), {"sqlstate": "55P03"})("lock timeout"))

        scheduler.every(jobs.IMPORT_JOB, 60, tick)
        scheduler.run_due(1000.0)
        self.assertTrue(started.wait(5))
        self.assertEqual(scheduler.import_tick(), {"running": True, "finished_at": None})
        release.set()
        scheduler.wait(5)
        first = scheduler.import_tick()
        self.assertFalse(first["running"])
        self.assertGreaterEqual(first["finished_at"], 1000.0)
        self.assertLess(first["finished_at"], 1030.0)
        scheduler.jobs[jobs.IMPORT_JOB].run = broken
        scheduler.run_due(1060.0)
        scheduler.wait(5)
        self.assertEqual(scheduler.import_tick(), first)
        scheduler.jobs[jobs.IMPORT_JOB].run = busy
        scheduler.run_due(1120.0)
        scheduler.wait(5)
        self.assertEqual(scheduler.import_tick(), first)
        scheduler.jobs[jobs.IMPORT_JOB].run = lambda now: None
        scheduler.run_due(1180.0)
        scheduler.wait(5)
        third = scheduler.import_tick()
        self.assertFalse(third["running"])
        self.assertGreaterEqual(third["finished_at"], 1180.0)
        self.assertLess(third["finished_at"], 1210.0)

    def test_a_job_never_runs_twice_at_once(self):
        scheduler = jobs.Scheduler()
        release, started = threading.Event(), threading.Event()
        lock, running, most = threading.Lock(), [0], [0]
        self.addCleanup(release.set)

        def work(now):
            with lock:
                running[0] += 1
                most[0] = max(most[0], running[0])
            started.set()
            release.wait(30)
            with lock:
                running[0] -= 1

        scheduler.every("work", 1, work)
        scheduler.run_due(0)
        self.assertTrue(started.wait(5))
        for now in range(1, 6):
            self.assertEqual(scheduler.run_due(now), [])
        release.set()
        scheduler.wait(5)
        self.assertEqual(most[0], 1)

    def test_a_failing_job_does_not_stop_a_job_running_beside_it(self):
        from unittest import mock

        scheduler = jobs.Scheduler()
        release, ran = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def broken(now):
            raise RuntimeError("boom")

        scheduler.every("slow", 10, lambda now: release.wait(30))
        scheduler.every("broken", 10, broken)
        scheduler.every("fine", 10, lambda now: ran.set())
        with mock.patch.object(jobs.monitoring, "log") as logged:
            self.assertEqual(scheduler.run_due(0), ["slow", "broken", "fine"])
            self.assertTrue(ran.wait(5))
            scheduler.jobs["broken"].worker.join(5)
        logged.assert_any_call("job failed", job="broken", error="RuntimeError")
        release.set()
        scheduler.wait(5)

    def test_a_job_logs_how_long_it_took_the_first_time_and_after_that_only_when_slow(self):
        from unittest import mock

        scheduler = jobs.Scheduler()
        scheduler.every("a", 10, lambda now: None)
        with mock.patch.object(jobs.monitoring, "log") as logged, mock.patch.object(jobs.time, "monotonic", side_effect=[100.0, 100.4, 200.0, 201.0, 300.0, 307.6]):
            for now in (0, 10, 20):
                scheduler.run_due(now)
                scheduler.wait(5)
        self.assertEqual([call.kwargs for call in logged.call_args_list if call.args == ("job finished",)], [{"job": "a", "seconds": 0}, {"job": "a", "seconds": 8}])

    def test_a_failed_job_still_logs_its_first_run_time(self):
        from unittest import mock

        scheduler = jobs.Scheduler()

        def broken(now):
            raise RuntimeError("boom")

        scheduler.every("broken", 10, broken)
        with mock.patch.object(jobs.monitoring, "log") as logged:
            scheduler.run_due(0)
            scheduler.wait(5)
        logged.assert_called_with("job finished", job="broken", seconds=0)

    def test_a_job_that_cannot_get_the_write_lock_is_postponed_and_runs_again_on_the_next_tick(self):
        from unittest import mock

        from sqlalchemy.exc import OperationalError

        scheduler = jobs.Scheduler()
        calls = []

        def locked_out(now):
            calls.append(now)
            raise OperationalError("SELECT", {}, type("LockNotAvailable", (Exception,), {"sqlstate": "55P03"})("lock timeout"))

        scheduler.every("locked", 10, locked_out)
        with mock.patch.object(jobs.monitoring, "log") as logged:
            self.assertEqual(scheduler.run_due(0), ["locked"])
            scheduler.wait()
            self.assertEqual(scheduler.run_due(10), ["locked"])
            scheduler.wait()
        self.assertEqual(calls, [0, 10])
        logged.assert_any_call("job postponed: the database was busy", job="locked")

    def test_a_job_postponed_because_the_database_was_busy_is_tried_again_within_a_minute_not_an_interval_later(self):
        scheduler = jobs.Scheduler("UTC")
        calls = []
        outcomes = iter(["busy", "ran", "busy"])

        def tend(now):
            calls.append(now)
            if next(outcomes) == "busy":
                raise OperationalError("SELECT", {}, type("LockNotAvailable", (Exception,), {"sqlstate": "55P03"})("lock timeout"))

        scheduler.every("hourly", 3600, tend, own_thread=True)
        scheduler.every("often", 30, tend)
        scheduler.jobs["often"].next_due = float("inf")
        self.assertEqual(scheduler.run_due(0), ["hourly"])
        scheduler.wait(5)
        self.assertAlmostEqual(scheduler.jobs["hourly"].next_due, jobs.BUSY_RETRY_SECONDS, delta=1)
        self.assertEqual(scheduler.run_due(jobs.BUSY_RETRY_SECONDS - 1), [])
        self.assertEqual(scheduler.run_due(jobs.BUSY_RETRY_SECONDS + 1), ["hourly"])
        scheduler.wait(5)
        self.assertEqual(scheduler.jobs["hourly"].next_due, jobs.BUSY_RETRY_SECONDS + 1 + 3600)
        scheduler.jobs["often"].next_due = 100
        self.assertEqual(scheduler.run_due(100), ["often"])
        scheduler.wait(5)
        self.assertEqual(scheduler.jobs["often"].next_due, 130)
        self.assertEqual(calls, [0, jobs.BUSY_RETRY_SECONDS + 1, 100])

    def test_a_job_that_fails_otherwise_keeps_its_interval(self):
        scheduler = jobs.Scheduler()

        def broken(now):
            raise OperationalError("SELECT", {}, Exception("no such table"))

        scheduler.every("hourly", 3600, broken)
        scheduler.run_due(0)
        scheduler.wait(5)
        self.assertEqual(scheduler.jobs["hourly"].next_due, 3600)

    def test_a_daily_job_postponed_because_the_database_was_busy_waits_for_its_next_day(self):
        scheduler = jobs.Scheduler("UTC")

        def locked_out(now):
            raise OperationalError("SELECT", {}, type("LockNotAvailable", (Exception,), {"sqlstate": "55P03"})("lock timeout"))

        scheduler.daily_at("nightly", 3, locked_out, now=at(1, 1))
        self.assertEqual(scheduler.run_due(at(1, 3)), ["nightly"])
        scheduler.wait(5)
        self.assertEqual(scheduler.jobs["nightly"].next_due, at(2, 3))
        self.assertEqual(scheduler.run_due(at(1, 3, 1)), [])

    def test_the_busy_retry_counts_from_when_the_job_gave_up_not_from_its_start(self):
        scheduler = jobs.Scheduler()
        clock = [1000.0]

        def long_then_locked_out(now):
            clock[0] += 500
            raise OperationalError("SELECT", {}, type("LockNotAvailable", (Exception,), {"sqlstate": "55P03"})("lock timeout"))

        scheduler.every("hourly", 3600, long_then_locked_out)
        with mock.patch.object(jobs.time, "monotonic", lambda: clock[0]):
            scheduler.run_due(0)
            scheduler.wait(5)
        self.assertEqual(scheduler.jobs["hourly"].next_due, 500 + jobs.BUSY_RETRY_SECONDS)
        self.assertEqual(scheduler.run_due(502), [])

    def test_a_job_with_its_own_thread_that_fails_is_logged_and_runs_again(self):
        from unittest import mock

        scheduler = jobs.Scheduler()
        calls = []

        def broken(now):
            calls.append(now)
            raise RuntimeError("boom")

        scheduler.every("broken", 10, broken, own_thread=True)
        with mock.patch.object(jobs.monitoring, "log") as logged:
            scheduler.run_due(0)
            scheduler.jobs["broken"].worker.join(5)
            scheduler.run_due(10)
            scheduler.jobs["broken"].worker.join(5)
        self.assertEqual(calls, [0, 10])
        logged.assert_any_call("job failed", job="broken", error="RuntimeError")

    def test_daily_at_runs_at_the_local_hour_each_day(self):
        scheduler = jobs.Scheduler("UTC")
        ran = []
        scheduler.daily_at("nightly", 3, ran.append, now=at(1, 1))
        self.assertEqual(scheduler.run_due(at(1, 2, 59)), [])
        self.assertEqual(scheduler.run_due(at(1, 3)), ["nightly"])
        scheduler.wait()
        self.assertEqual(scheduler.run_due(at(1, 23)), [])
        self.assertEqual(scheduler.run_due(at(2, 3)), ["nightly"])
        scheduler.wait()
        self.assertEqual(len(ran), 2)

    def test_daily_at_after_the_hour_waits_for_tomorrow(self):
        scheduler = jobs.Scheduler("UTC")
        scheduler.daily_at("nightly", 3, lambda now: None, now=at(1, 5))
        self.assertEqual(scheduler.run_due(at(1, 6)), [])
        self.assertEqual(scheduler.run_due(at(2, 3)), ["nightly"])

    def test_daily_at_uses_the_configured_zone(self):
        scheduler = jobs.Scheduler("America/New_York")
        scheduler.daily_at("nightly", 3, lambda now: None, now=at(1, 0))
        self.assertEqual(scheduler.run_due(at(1, 7)), [])
        self.assertEqual(scheduler.run_due(at(1, 8)), ["nightly"])

    def test_run_one_and_the_loop(self):
        scheduler = jobs.Scheduler()
        ran = []
        scheduler.every("a", 10, ran.append)
        scheduler.run_one("a", 5.0)
        self.assertEqual(ran, [5.0])
        thread = scheduler.start(lambda: 0.0, poll=0.01)
        for _ in range(200):
            if len(ran) > 1:
                break
            thread.join(0.01)
        scheduler.stop()
        thread.join(2)
        self.assertGreater(len(ran), 1)


    def test_a_wake_runs_the_woken_job_before_its_interval_and_the_loop_still_stops(self):
        scheduler = jobs.Scheduler()
        ran = []
        scheduler.every("a", 3600, ran.append, first_after=3600)
        scheduler.every("b", 3600, ran.append, first_after=3600)
        thread = scheduler.start(lambda: 5.0, poll=60)
        scheduler.wake("a")
        for _ in range(500):
            if ran:
                break
            thread.join(0.01)
        scheduler.stop()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(ran, [5.0])
        self.assertEqual(scheduler.jobs["a"].next_due, 3600.0)

    def test_a_woken_run_keeps_the_jobs_schedule_and_knows_it_was_woken(self):
        scheduler = jobs.Scheduler()
        seen = []
        scheduler.every("a", 3600, lambda now: seen.append((now, scheduler.ran_woken("a"))), first_after=3600)
        scheduler.wake("a")
        self.assertEqual(scheduler.run_due(5), ["a"])
        scheduler.wait(5)
        self.assertEqual(scheduler.jobs["a"].next_due, 3600)
        self.assertEqual(scheduler.run_due(60), [])
        self.assertEqual(scheduler.run_due(3600), ["a"])
        scheduler.wait(5)
        self.assertEqual(seen, [(5, True), (3600, False)])
        self.assertEqual(scheduler.jobs["a"].next_due, 7200)
        scheduler.wake("a")
        scheduler.jobs["a"].next_due = 7300
        self.assertEqual(scheduler.run_due(7300), ["a"])
        scheduler.wait(5)
        self.assertEqual(seen[-1], (7300, False))
        self.assertFalse(scheduler.ran_woken("missing"))

    def test_a_job_woken_while_it_runs_runs_once_more_after_it_ends_and_never_twice_at_once(self):
        scheduler = jobs.Scheduler()
        release, started = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        ran, running, overlapped = [], [], []

        def slow(now):
            overlapped.append(bool(running))
            running.append(now)
            ran.append(now)
            started.set()
            release.wait(30)
            running.remove(now)

        scheduler.every("a", 100, slow)
        self.assertEqual(scheduler.run_due(0), ["a"])
        self.assertTrue(started.wait(5))
        scheduler.wake("a")
        self.assertEqual(scheduler.run_due(10), [])
        scheduler.wake("a")
        self.assertEqual(scheduler.run_due(20), [])
        release.set()
        scheduler.wait(5)
        self.assertEqual(scheduler.run_due(30), ["a"])
        scheduler.wait(5)
        self.assertEqual(scheduler.run_due(40), [])
        self.assertEqual((ran, overlapped), ([0, 30], [False, False]))
        self.assertEqual(scheduler.jobs["a"].next_due, 100)

    def test_a_daily_job_is_never_brought_forward_by_soon(self):
        scheduler = jobs.Scheduler("UTC")
        scheduler.daily_at("daily", 4, lambda now: None, now=at(1, 3))
        scheduler.soon("daily", at(1, 3, 5))
        self.assertEqual(scheduler.jobs["daily"].next_due, at(1, 4))

    def test_a_job_asked_to_run_again_soon_runs_then_and_never_later_than_its_schedule(self):
        scheduler = jobs.Scheduler()
        ran = []
        scheduler.every("a", 3600, lambda now: ran.append((now, scheduler.ran_woken("a"))))
        self.assertEqual(scheduler.run_due(0), ["a"])
        scheduler.wait(5)
        scheduler.soon("a", 60)
        self.assertEqual(scheduler.jobs["a"].next_due, 60)
        scheduler.soon("a", 5000)
        self.assertEqual(scheduler.jobs["a"].next_due, 60)
        self.assertEqual(scheduler.run_due(59), [])
        self.assertEqual(scheduler.run_due(60), ["a"])
        scheduler.wait(5)
        self.assertEqual(ran, [(0, False), (60, False)])
        self.assertEqual(scheduler.jobs["a"].next_due, 3660)
        scheduler.soon("missing", 1)
        scheduler.wake("missing")
        self.assertFalse(scheduler.running("missing"))


class BuildTests(unittest.TestCase):
    def test_the_alert_tick_is_registered_every_ten_minutes_and_sends_due_repeats(self):
        engine = own_database(self)
        settings = config.load()
        scheduler = jobs.build(settings, engine)
        self.assertEqual(scheduler.jobs["alerts.tick"].interval, 600.0)
        with db.session(engine) as opened:
            alerts.open_alert(opened, settings, "k", "sign_in_needed", "x", alerts.sign_in_needed("x"), None, 0.0, notifier=lambda *a: "sent",
                              about=alerts.NOBODY)
        scheduler.run_one("alerts.tick", 24 * 3600.0)
        with db.session(engine) as opened:
            self.assertEqual([e.type for e in events.recent(opened)], ["alert_disabled", "alert_sent"])

    def test_the_alert_tick_rewords_a_renewal_alert_for_a_schedule_that_has_ended_before_it_repeats(self):
        engine = own_database(self)
        settings = config.load()
        end = 1_900_000_000.0
        with db.session(engine) as opened:
            account = GoogleAccount(email="jo@example.test", default_person_id=add_person(opened, "jo"), created=1.0, schedule_created=end - 365 * 86400, schedule_end=end)
            opened.add(account)
            opened.flush()
            key = renewal.failed_key(account.id)
            wording = alerts.schedule_renewal_failed(account.email, "17 Mar 2030")
            alerts.open_alert(opened, settings, key, renewal.RENEWAL_FAILED, account.email, wording, None, end - 3600, notifier=lambda *a: "sent", about=alerts.account(account.id))
        jobs.build(settings, engine).run_one("alerts.tick", end - 3600 + 86400)
        with db.session(engine) as opened:
            alert = opened.query(Alert).one()
            self.assertEqual(alert.sent_count, 2)
            self.assertIn("and it ended on", alert.message)

    def test_the_session_recheck_runs_hourly_and_records_only_notable_outcomes(self):
        from unittest import mock

        from darkroom import oidc

        engine = own_database(self)
        scheduler = jobs.build(config.load(), engine)
        self.assertEqual(scheduler.jobs["sessions.recheck"].interval, 3600.0)
        with mock.patch.object(oidc, "recheck_due", return_value=oidc.RecheckSummary(checked=2, kept=2)):
            scheduler.run_one("sessions.recheck", 10.0)
        with mock.patch.object(oidc, "recheck_due", return_value=oidc.RecheckSummary(checked=3, kept=1, ended=1, unreachable=1)):
            scheduler.run_one("sessions.recheck", 20.0)
        with db.session(engine) as opened:
            found = events.recent(opened)
            self.assertEqual([(e.type, e.detail) for e in found], [("sessions_rechecked", "checked=3 kept=1 ended=1 capped=0 unreachable=1")])

    def test_a_busy_postponed_third_copy_run_is_tried_again_after_the_busy_wait_not_at_once(self):
        engine = own_database(self)
        scheduler = jobs.build(settings_from(), engine, at(1, 1))
        job = scheduler.jobs["third_copies"]
        ran = []

        def locked_out(now):
            ran.append(now)
            raise OperationalError("SELECT", {}, type("LockNotAvailable", (Exception,), {"sqlstate": "55P03"})("lock timeout"))

        job.run = locked_out
        first = job.next_due
        for name, other in scheduler.jobs.items():
            if name != "third_copies":
                other.next_due = float("inf")
        self.assertEqual(scheduler.run_due(first), ["third_copies"])
        scheduler.wait(5)
        self.assertGreaterEqual(job.next_due, first + jobs.BUSY_RETRY_SECONDS)
        self.assertLess(job.next_due, first + jobs.THIRD_COPY_SECONDS)
        self.assertEqual(scheduler.run_due(first + jobs.BUSY_RETRY_SECONDS - 1), [])
        self.assertEqual(ran, [first])

    def test_sessions_ended_before_the_recheck_fails_still_get_their_event(self):
        from darkroom import oidc

        engine = own_database(self)
        scheduler = jobs.build(config.load(), engine)

        def ends_one_then_breaks(opened, settings, now, summary):
            summary.checked, summary.ended = 1, 1
            raise RuntimeError("boom")

        with mock.patch.object(oidc, "recheck_due", ends_one_then_breaks), self.assertRaises(RuntimeError):
            scheduler.run_one("sessions.recheck", 10.0)
        with db.session(engine) as opened:
            self.assertEqual([(e.type, e.detail) for e in events.recent(opened)], [("sessions_rechecked", "checked=1 kept=0 ended=1 capped=0 unreachable=0")])

    def test_the_index_job_indexes_each_person(self):
        import tempfile
        from pathlib import Path

        from darkroom.storage.models import MediaItem
        from darkroom.storage.paths import Photos
        from tests.fixtures import media as fixtures
        from tests.shared import add_person

        engine = own_database(self)
        with tempfile.TemporaryDirectory() as folder:
            settings = config.Settings(**{**config.load().__dict__, "photos_root": Path(folder)})
            with db.session(engine) as opened:
                add_person(opened, "jo")
            originals = Photos(Path(folder)).ensure_person_tree("jo")[0]
            fixtures.make_jpeg(originals / "a.jpg", taken="2019:07:04 12:30:15")
            scheduler = jobs.build(settings, engine)
            self.assertEqual(scheduler.jobs["index"].interval, 3600.0)
            scheduler.run_one("index", 5.0)
            with db.session(engine) as opened:
                self.assertEqual(opened.query(MediaItem).count(), 1)


    def test_a_long_import_does_not_delay_the_session_recheck(self):
        import threading
        from unittest import mock

        from darkroom import oidc
        from darkroom.domain.ingest import run
        from darkroom.storage.models import Export
        from tests.import_world import NOW, World

        world = World(self, immich_configured=False)
        export_id = world.hand_dropped().id
        run.request_import(world.opened, export_id)
        world.opened.commit()
        scheduler = jobs.build(world.settings, world.engine, NOW)
        scheduler.jobs["imports"].next_due = scheduler.jobs["sessions.recheck"].next_due = NOW
        release, started, rechecked = threading.Event(), threading.Event(), []
        real = run.run_waiting

        def long_import(opened, settings, at, tools=None):
            started.set()
            release.wait(10)
            return real(opened, settings, at, tools)

        def recheck(opened, settings, at, summary=None):
            rechecked.append(at)
            return oidc.RecheckSummary()

        self.addCleanup(release.set)
        with mock.patch.object(run, "run_waiting", long_import), mock.patch.object(oidc, "recheck_due", recheck):
            ran = scheduler.run_due(NOW)
            self.assertTrue(started.wait(5))
            self.assertIn("sessions.recheck", ran)
            self.assertIn("imports", ran)
            scheduler.jobs["sessions.recheck"].worker.join(30)
            self.assertEqual(rechecked, [NOW])
            self.assertTrue(scheduler.jobs["imports"].worker.is_alive())
            self.assertNotEqual(world.reopen().get(Export, export_id).status, "imported")
            release.set()
            scheduler.jobs["imports"].worker.join(30)
        self.assertEqual(world.reopen().get(Export, export_id).status, "imported")

    def test_the_run_now_job_runs_on_its_own_thread_every_two_seconds_marks_left_runs_failed_once_and_drains_the_queue(self):
        from darkroom.domain import hold_resolutions, run_requests
        from darkroom.storage.models import ManagedImportReceipt, RunRequest
        from tests.import_world import NOW
        from tests.test_finish_tick import TickWorld
        from tests.test_offset_release import OLD_RULE

        world = TickWorld(self)
        receipt_id = world.receipts[0]
        opened = world.world.opened
        left, _ = run_requests.queue(opened, run_requests.HOLD, receipt_id + 1000, None, NOW)
        opened.commit()
        run_requests.start(opened, left.id, NOW)
        hold_resolutions.resolve(opened, receipt_id, "offset", -300, None, None, NOW + 50)
        asked, _ = run_requests.queue(opened, run_requests.HOLD, receipt_id, None, NOW + 60)
        opened.commit()
        scheduler = jobs.build(world.world.settings, world.world.engine)
        job = scheduler.jobs["exceptions.run_now"]
        self.assertEqual((job.interval, job.own_thread), (2.0, True))
        with OLD_RULE, mock.patch("darkroom.domain.ingest.run.Tools", return_value=world.world.tools):
            scheduler.run_one("exceptions.run_now", NOW + 100)
        opened.expire_all()
        self.assertEqual([(row.id, row.state) for row in opened.scalars(select(RunRequest).order_by(RunRequest.id))], [(left.id, "failed"), (asked.id, "done")])
        self.assertEqual(opened.get(ManagedImportReceipt, receipt_id).state, "committed")
        again, _ = run_requests.queue(opened, run_requests.HOLD, receipt_id + 1000, None, NOW + 200)
        opened.commit()
        run_requests.start(opened, again.id, NOW + 200)
        scheduler.run_one("exceptions.run_now", NOW + 300)
        opened.expire_all()
        self.assertEqual(opened.get(RunRequest, again.id).state, "running")

    def test_the_import_job_runs_requested_imports_in_its_own_thread(self):
        from darkroom.domain.ingest import run
        from darkroom.storage.models import Export
        from tests.import_world import NOW, World

        world = World(self, immich_configured=False)
        export_id = world.hand_dropped().id
        scheduler = jobs.build(world.settings, world.engine)
        self.assertEqual((scheduler.jobs["imports"].interval, scheduler.jobs["imports"].own_thread), (60.0, True))
        self.assertFalse(any(job.own_thread for name, job in scheduler.jobs.items() if name not in ("imports", "exceptions.run_now", "pixels.tend", "immich.reconcile", "transfers.tick", "transfers.camera_moves", "alerts.push", "third_copies", "enrichment")))
        scheduler.run_one("imports", NOW)
        self.assertEqual(world.reopen().get(Export, export_id).status, "downloaded")
        run.request_import(world.opened, export_id)
        world.opened.commit()
        scheduler.run_one("imports", NOW)
        self.assertEqual(world.reopen().get(Export, export_id).status, "imported")

    def test_the_pixel_job_runs_hourly_in_its_own_thread_and_fills_each_pixel_folder(self):
        import hashlib
        import tempfile
        from pathlib import Path

        from darkroom.domain import pixel_folder
        from darkroom.storage.models import MediaItem, Pixel, PixelCopy, PixelPerson

        engine = own_database(self)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            settings = config.Settings(**{**config.load().__dict__, "photos_root": root, "pixel_folder_cap_gb": 1})
            (root / "jo/originals").mkdir(parents=True)
            (root / "jo/originals/a.jpg").write_bytes(b"photo")
            with db.session(engine) as opened:
                person = add_person(opened, "jo")
                account = GoogleAccount(email="jo@x.test", default_person_id=person, created=1.0)
                opened.add(account)
                opened.flush()
                pixel = Pixel(name="Pixel", google_account_id=account.id, created=1.0)
                opened.add(pixel)
                opened.flush()
                opened.add(PixelPerson(pixel_id=pixel.id, person_id=person))
                item = MediaItem(person_id=person, source="phone", path="jo/originals/a.jpg", sha1=hashlib.sha1(b"photo", usedforsecurity=False).hexdigest(),
                                 bytes=5, indexed_at=1.0)
                opened.add(item)
                opened.flush()
                pixel_folder.queue(opened, item, 2.0)
            bound_share(engine, root)
            scheduler = jobs.build(settings, engine)
            self.assertEqual((scheduler.jobs["pixels.tend"].interval, scheduler.jobs["pixels.tend"].own_thread), (3600.0, True))
            scheduler.run_one("pixels.tend", 5.0)
            self.assertEqual((root / f"_pixels/{pixel.id}/jo/a.jpg").read_bytes(), b"photo")
            with db.session(engine) as opened:
                self.assertEqual([row.state for row in opened.query(PixelCopy)], ["placed"])

    def test_the_placed_copy_check_runs_before_the_first_tend_and_again_only_while_a_pixel_is_held(self):
        import hashlib
        import tempfile
        from pathlib import Path
        from unittest import mock

        from darkroom import monitoring
        from darkroom.domain import pixel_check
        from darkroom.storage.models import MediaItem, Pixel, PixelCopy, PixelPerson

        engine = own_database(self)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            settings = config.Settings(**{**config.load().__dict__, "photos_root": root, "pixel_folder_cap_gb": 1})
            (root / "jo/originals").mkdir(parents=True)
            (root / "jo/originals/a.jpg").write_bytes(b"photo")
            with db.session(engine) as opened:
                person = add_person(opened, "jo")
                account = GoogleAccount(email="jo@x.test", default_person_id=person, created=1.0)
                opened.add(account)
                opened.flush()
                pixel = Pixel(name="Pixel", google_account_id=account.id, created=1.0)
                opened.add(pixel)
                opened.flush()
                opened.add(PixelPerson(pixel_id=pixel.id, person_id=person))
                item = MediaItem(person_id=person, source="phone", path="jo/originals/a.jpg", sha1=hashlib.sha1(b"photo", usedforsecurity=False).hexdigest(),
                                 bytes=5, indexed_at=1.0)
                opened.add(item)
                opened.flush()
                opened.add(PixelCopy(pixel_id=pixel.id, item_id=item.id, person_id=person, state="placed", name="a.jpg", bytes=5, sha1=item.sha1,
                                     queued_at=1.0, placed_at=2.0))
            bound_share(engine, root)
            scheduler = jobs.build(settings, engine)
            with db.session(engine) as opened:
                self.assertTrue(scheduler.placed_copies.held(opened, pixel.id))
            (root / "jo/originals/a.jpg").rename(root / "jo/originals/b.jpg")
            order = []
            real_check, real_tend = pixel_check.check, jobs.pixel_folder.tend
            with mock.patch.object(pixel_check, "check", side_effect=lambda *a: order.append("check") or real_check(*a)), \
                    mock.patch.object(jobs.pixel_folder, "tend", side_effect=lambda *a: order.append("tend") or real_tend(*a)), \
                    mock.patch.object(monitoring, "log") as log:
                scheduler.run_one("pixels.tend", 5.0)
                self.assertEqual(order, ["check", "tend"])
                log.assert_any_call("placed copies checked", checked=1, of=1, hashed=1, intact=0, requeued=1, adopted=0, unaccounted=0, held=1, checking=0, stopped=False)
                scheduler.run_one("pixels.tend", 6.0)
                self.assertEqual(order, ["check", "tend", "check", "tend"])
                (root / "jo/originals/b.jpg").rename(root / "jo/originals/a.jpg")
                scheduler.run_one("pixels.tend", 7.0)
                scheduler.run_one("pixels.tend", 8.0)
                self.assertEqual(order, ["check", "tend", "check", "tend", "check", "tend", "tend"])
            self.assertEqual((root / f"_pixels/{pixel.id}/jo/a.jpg").read_bytes(), b"photo")
            with db.session(engine) as opened:
                self.assertEqual([(row.state, row.placed_at) for row in opened.query(PixelCopy)], [("placed", 2.0)])
                self.assertFalse(scheduler.placed_copies.held(opened, pixel.id))

    def test_a_placed_copy_check_stopped_by_a_busy_lock_lets_the_tend_go_on_and_resumes_a_minute_later(self):
        import tempfile
        from pathlib import Path

        from darkroom import monitoring
        from darkroom.domain import pixel_check

        engine = own_database(self)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            settings = config.Settings(**{**config.load().__dict__, "photos_root": root, "pixel_folder_cap_gb": 1})
            bound_share(engine, root)
            scheduler = jobs.build(settings, engine)
            stopped = pixel_check.Checked(checked=2, stopped=True, total=5, hashed=3)
            scheduler.jobs["pixels.tend"].next_due = 5.0 + jobs.PIXEL_TEND_SECONDS
            clock = iter(range(0, 100000, 500))
            with mock.patch.object(pixel_check.PlacedCopyCheck, "run", return_value=stopped), \
                    mock.patch.object(jobs.pixel_folder, "tend", wraps=jobs.pixel_folder.tend) as tended, \
                    mock.patch.object(monitoring, "log", wraps=monitoring.log) as log, \
                    mock.patch.object(jobs.time, "monotonic", side_effect=lambda: float(next(clock))):
                scheduler.run_one("pixels.tend", 5.0)
            self.assertEqual(tended.call_count, 1)
            log.assert_any_call("placed copies checked", checked=2, of=5, hashed=3, intact=0, requeued=0, adopted=0, unaccounted=0, held=0, checking=0, stopped=True)
            self.assertIn("pixel folders tended", [call.args[0] for call in log.call_args_list])
            self.assertEqual(scheduler.jobs["pixels.tend"].next_due, 5.0 + 500.0 + jobs.BUSY_RETRY_SECONDS)

    def test_the_placed_copy_check_logs_only_counts_for_files_it_cannot_account_for(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        from darkroom import monitoring
        from darkroom.domain import pixel_check
        from darkroom.storage.models import Pixel, PixelPerson
        from tests.privacy import no_leaks

        canary = "canary-unaccounted-3c9f1b.HEIC"
        engine = own_database(self)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            settings = config.Settings(**{**config.load().__dict__, "photos_root": root, "pixel_folder_cap_gb": 1})
            with db.session(engine) as opened:
                person = add_person(opened, "jo")
                account = GoogleAccount(email="jo@x.test", default_person_id=person, created=1.0)
                opened.add(account)
                opened.flush()
                pixel = Pixel(name="Pixel", google_account_id=account.id, created=1.0)
                opened.add(pixel)
                opened.flush()
                opened.add(PixelPerson(pixel_id=pixel.id, person_id=person))
            (root / f"_pixels/{pixel.id}/jo").mkdir(parents=True)
            (root / f"_pixels/{pixel.id}/jo/{canary}").write_bytes(b"made up")
            bound_share(engine, root)
            scheduler = jobs.build(settings, engine)
            with no_leaks(self, canary, database=engine), mock.patch.object(monitoring, "log", wraps=monitoring.log) as log:
                scheduler.run_one("pixels.tend", 5.0)
                scheduler.run_one("pixels.tend", 6.0)
                self.assertEqual([call.args[0] for call in log.call_args_list].count("placed copies checked"), 1)
                scheduler.run_one("pixels.tend", 5.0 + pixel_check.RECHECK_SECONDS)
            log.assert_any_call("placed copies checked", checked=0, of=0, hashed=0, intact=0, requeued=0, adopted=0, unaccounted=1, held=1, checking=0, stopped=False)
            self.assertEqual([call.args[0] for call in log.call_args_list].count("placed copies checked"), 2)
            self.assertEqual((root / f"_pixels/{pixel.id}/jo/{canary}").read_bytes(), b"made up")
            with db.session(engine) as opened:
                self.assertTrue(scheduler.placed_copies.held(opened, pixel.id))

    def test_the_reconcile_job_does_nothing_without_an_immich_address_and_runs_hourly(self):
        import tempfile
        from unittest import mock
        from tests.shared import settings_from

        with tempfile.TemporaryDirectory() as folder:
            settings = settings_from(DARKROOM_PHOTOS_ROOT=folder, DARKROOM_DATA_DIR=folder)
            engine = own_database(self)
            scheduler = jobs.build(settings, engine)
            self.assertEqual((scheduler.jobs["immich.reconcile"].interval, scheduler.jobs["immich.reconcile"].own_thread), (3600.0, True))
            scheduler.run_one("immich.reconcile", 5.0)
            with mock.patch.object(jobs.immich_reconcile, "reconcile_all", return_value={}) as called:
                jobs.build(settings_from(DARKROOM_PHOTOS_ROOT=folder, DARKROOM_DATA_DIR=folder, IMMICH_URL="http://127.0.0.1:9"), engine).run_one("immich.reconcile", 5.0)
            called.assert_called_once()

    def test_the_tend_job_always_hands_the_immich_reader_and_checks_day_old_held_copies(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from tests.shared import settings_from

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            engine = own_database(self)
            settings = settings_from(DARKROOM_PHOTOS_ROOT=folder, DARKROOM_DATA_DIR=folder, DARKROOM_PIXEL_IMMICH_SOURCE="0")
            bound_share(engine, root)
            scheduler = jobs.build(settings, engine)
            with mock.patch.object(jobs.pixel_folder, "alert_held", return_value=0) as checked, \
                    mock.patch.object(jobs.pixel_folder, "tend", wraps=jobs.pixel_folder.tend) as tended:
                scheduler.run_one("pixels.tend", 5.0)
            self.assertEqual([call.args[2] for call in checked.call_args_list], [5.0])
            self.assertEqual(len(tended.call_args_list), 1)
            self.assertTrue(callable(tended.call_args.args[4]))

    def test_the_reconcile_job_runs_the_backfill_only_while_the_share_check_passes(self):
        import tempfile
        from unittest import mock
        from darkroom.domain import backfill
        from tests.shared import settings_from

        with tempfile.TemporaryDirectory() as folder:
            engine = own_database(self)
            scheduler = jobs.build(settings_from(DARKROOM_PHOTOS_ROOT=folder, DARKROOM_DATA_DIR=folder, IMMICH_URL="http://127.0.0.1:9"), engine)
            for problem, runs in (("moved", 0), (None, 1)):
                with self.subTest(problem=problem), mock.patch.object(jobs.immich_reconcile, "reconcile_all", return_value={}), \
                        mock.patch.object(scheduler.share, "problem", return_value=problem), \
                        mock.patch.object(jobs.backfill, "run_all", return_value=backfill.Summary()) as ran:
                    scheduler.run_one("immich.reconcile", 5.0)
                self.assertEqual(ran.call_count, runs)

    def immich_jobs(self, folder, **environment):
        from tests.shared import settings_from

        scheduler = jobs.build(settings_from(DARKROOM_PHOTOS_ROOT=folder, DARKROOM_DATA_DIR=folder, **({"IMMICH_URL": "http://127.0.0.1:9"} | environment)), own_database(self))
        for job in scheduler.jobs.values():
            job.next_due = float("inf")
        return scheduler

    def reconciled(self, scheduler, reports=None, backfilled=None, at=5.0, woken=False):
        from darkroom.domain import backfill, immich_reconcile

        with mock.patch.object(jobs.immich_reconcile, "reconcile_all", return_value=reports or {"jo": immich_reconcile.Report()}) as reconciled, \
                mock.patch.object(scheduler.share, "problem", return_value=None), \
                mock.patch.object(jobs.backfill, "run_all", return_value=backfilled or backfill.Summary()) as ran:
            if woken:
                scheduler.wake(jobs.RECONCILE_JOB)
                self.assertEqual(scheduler.run_due(at), [jobs.RECONCILE_JOB])
                scheduler.wait(5)
            else:
                scheduler.run_one(jobs.RECONCILE_JOB, at)
        return reconciled.call_count, ran.call_count

    def test_the_immich_check_runs_every_minute_and_wakes_the_reconcile_only_when_immich_changed(self):
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            for changed in (set(), {1}):
                with self.subTest(changed=changed):
                    scheduler = self.immich_jobs(folder)
                    self.assertEqual(scheduler.jobs["immich.check"].interval, jobs.IMMICH_CHECK_SECONDS)
                    self.assertEqual(jobs.IMMICH_CHECK_SECONDS, 60.0)
                    with mock.patch.object(jobs.immich_watch.Watch, "look", return_value=changed) as looked:
                        scheduler.run_one("immich.check", 65.0)
                    self.assertEqual(looked.call_args.args[3], 65.0)
                    self.assertEqual(scheduler.jobs[jobs.RECONCILE_JOB].wake_pending, bool(changed))

    def test_the_immich_check_asks_nothing_while_the_reconcile_runs_or_without_an_immich_address(self):
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            unaddressed = self.immich_jobs(folder, IMMICH_URL="")
            busy = self.immich_jobs(folder)
            release = threading.Event()
            self.addCleanup(release.set)
            busy.jobs[jobs.RECONCILE_JOB].worker = threading.Thread(target=release.wait, args=(30,), daemon=True)
            busy.jobs[jobs.RECONCILE_JOB].worker.start()
            with mock.patch.object(jobs.immich_watch.Watch, "look", return_value={1}) as looked:
                unaddressed.run_one("immich.check", 65.0)
                busy.run_one("immich.check", 65.0)
            looked.assert_not_called()
            self.assertFalse(busy.jobs[jobs.RECONCILE_JOB].wake_pending)

    def test_a_reconcile_that_queues_a_pixel_copy_wakes_the_tend_and_one_that_queues_none_does_not(self):
        import tempfile
        from darkroom.domain import backfill, immich_reconcile

        cases = (({"jo": immich_reconcile.Report(), "sam": immich_reconcile.Report()}, backfill.Summary(), False),
                 ({"jo": immich_reconcile.Report(), "sam": immich_reconcile.Report(queued=2)}, backfill.Summary(), True),
                 ({"jo": immich_reconcile.Report()}, backfill.Summary(queued=1), True))
        with tempfile.TemporaryDirectory() as folder:
            for reports, backfilled, woken in cases:
                with self.subTest(reports=reports, backfilled=backfilled):
                    scheduler = self.immich_jobs(folder)
                    self.reconciled(scheduler, reports, backfilled)
                    self.assertEqual(scheduler.jobs["pixels.tend"].wake_pending, woken)

    def test_a_backfill_that_maps_a_photo_wakes_the_third_copies_and_one_that_maps_none_does_not(self):
        import tempfile
        from darkroom.domain import backfill, immich_reconcile

        cases = ((backfill.Summary(), False), (backfill.Summary(queued=1), False), (backfill.Summary(mapped=1), True))
        with tempfile.TemporaryDirectory() as folder:
            for backfilled, woken in cases:
                with self.subTest(backfilled=backfilled):
                    scheduler = self.immich_jobs(folder)
                    self.reconciled(scheduler, {"jo": immich_reconcile.Report()}, backfilled)
                    self.assertEqual(scheduler.jobs[jobs.THIRD_COPIES_JOB].wake_pending, woken)

    def test_a_reconcile_woken_by_the_check_leaves_the_backfill_to_the_scheduled_runs(self):
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            scheduler = self.immich_jobs(folder)
            self.assertEqual(self.reconciled(scheduler, at=5.0, woken=True), (1, 0))
            self.assertEqual(scheduler.jobs[jobs.RECONCILE_JOB].next_due, float("inf"))
            scheduler.jobs[jobs.RECONCILE_JOB].next_due = 10.0
            with mock.patch.object(jobs.immich_reconcile, "reconcile_all", return_value={}), mock.patch.object(scheduler.share, "problem", return_value=None), \
                    mock.patch.object(jobs.backfill, "run_all", return_value=jobs.backfill.Summary()) as ran:
                self.assertEqual(scheduler.run_due(10.0), [jobs.RECONCILE_JOB])
                scheduler.wait(5)
            self.assertEqual(ran.call_count, 1)
            self.assertEqual(scheduler.jobs[jobs.RECONCILE_JOB].next_due, 10.0 + jobs.IMMICH_RECONCILE_SECONDS)

    def test_a_woken_reconcile_handles_only_the_people_the_check_found_and_only_what_is_new_and_does_not_chain(self):
        import tempfile
        from darkroom.domain import immich_reconcile

        with tempfile.TemporaryDirectory() as folder:
            scheduler = self.immich_jobs(folder)
            scheduler.jobs[jobs.RECONCILE_JOB].next_due = 3600.0
            for found in ({3}, {5}):
                with mock.patch.object(jobs.immich_watch.Watch, "look", return_value=found):
                    scheduler.run_one("immich.check", 65.0)
            with mock.patch.object(jobs.immich_reconcile, "reconcile_all", return_value={"jo": immich_reconcile.Report(listed=1)}) as reconciled, \
                    mock.patch.object(scheduler.share, "problem", return_value=None), \
                    mock.patch.object(jobs.backfill, "run_all", return_value=jobs.backfill.Summary()) as ran:
                self.assertEqual(scheduler.run_due(70.0), [jobs.RECONCILE_JOB])
                scheduler.wait(5)
                self.assertEqual((reconciled.call_args.kwargs["people"], reconciled.call_args.kwargs["fresh_only"]), ({3, 5}, True))
                self.assertEqual((ran.call_count, scheduler.jobs[jobs.RECONCILE_JOB].next_due), (0, 3600.0))
                self.assertFalse(scheduler.jobs["pixels.tend"].wake_pending)
                with mock.patch.object(jobs.immich_watch.Watch, "look", return_value={4}):
                    scheduler.run_one("immich.check", 125.0)
                scheduler.jobs[jobs.RECONCILE_JOB].next_due = 130.0
                self.assertEqual(scheduler.run_due(130.0), [jobs.RECONCILE_JOB])
                scheduler.wait(5)
                self.assertEqual((reconciled.call_args.kwargs["people"], reconciled.call_args.kwargs["fresh_only"]), (None, False))
                scheduler.wake(jobs.RECONCILE_JOB)
                self.assertEqual(scheduler.run_due(140.0), [jobs.RECONCILE_JOB])
                scheduler.wait(5)
                self.assertEqual(reconciled.call_args.kwargs["people"], set())

    def test_asking_for_peoples_backfill_wakes_the_reconcile_to_run_their_batches_alone(self):
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            scheduler = self.immich_jobs(folder)
            scheduler.backfill_now(set())
            self.assertFalse(scheduler.jobs[jobs.RECONCILE_JOB].wake_pending)
            scheduler.backfill_now({2, 3})
            self.assertTrue(scheduler.jobs[jobs.RECONCILE_JOB].wake_pending)
            self.assertEqual([scheduler.batch_asked(person) for person in (1, 2, 3)], [False, True, True])
            during = []

            def ran(*args, **kwargs):
                during.append([scheduler.batch_asked(person) for person in (1, 2, 3)])
                return jobs.backfill.Summary()
            with mock.patch.object(jobs.immich_reconcile, "reconcile_all", return_value={}) as reconciled, mock.patch.object(scheduler.share, "problem", return_value=None), \
                    mock.patch.object(jobs.backfill, "run_all", side_effect=ran) as backfilled:
                self.assertEqual(scheduler.run_due(5.0), [jobs.RECONCILE_JOB])
                scheduler.wait(5)
            self.assertEqual((reconciled.call_args.kwargs["people"], reconciled.call_args.kwargs["fresh_only"]), (set(), True))
            self.assertEqual(backfilled.call_args.kwargs["people"], {2, 3})
            self.assertEqual(during, [[False, True, True]])
            self.assertEqual([scheduler.batch_asked(person) for person in (1, 2, 3)], [False, False, False])
            self.assertEqual(scheduler.jobs[jobs.RECONCILE_JOB].next_due, float("inf"))

    def test_people_asked_for_while_the_reconcile_runs_are_kept_for_its_next_woken_run(self):
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            scheduler = self.immich_jobs(folder)
            calls = []

            def ran(*args, **kwargs):
                calls.append(kwargs.get("people"))
                if len(calls) == 1:
                    scheduler.backfill_now({4})
                    self.assertTrue(scheduler.batch_asked(4))
                return jobs.backfill.Summary()
            with mock.patch.object(jobs.immich_reconcile, "reconcile_all", return_value={}), mock.patch.object(scheduler.share, "problem", return_value=None), \
                    mock.patch.object(jobs.backfill, "run_all", side_effect=ran):
                scheduler.backfill_now({2})
                self.assertEqual(scheduler.run_due(5.0), [jobs.RECONCILE_JOB])
                scheduler.wait(5)
                self.assertTrue(scheduler.batch_asked(4))
                self.assertEqual(scheduler.run_due(6.0), [jobs.RECONCILE_JOB])
                scheduler.wait(5)
            self.assertEqual(calls, [{2}, {4}])
            self.assertFalse(scheduler.batch_asked(4))

    def test_a_scheduled_reconcile_backfills_everyone_and_settles_the_people_asked_for(self):
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            scheduler = self.immich_jobs(folder)
            scheduler.backfill_now({2})
            with mock.patch.object(jobs.immich_reconcile, "reconcile_all", return_value={}), mock.patch.object(scheduler.share, "problem", return_value=None), \
                    mock.patch.object(jobs.backfill, "run_all", return_value=jobs.backfill.Summary()) as backfilled:
                scheduler.run_one(jobs.RECONCILE_JOB, 5.0)
            self.assertIsNone(backfilled.call_args.kwargs["people"])
            self.assertFalse(scheduler.batch_asked(2))

    def test_people_asked_for_are_let_go_when_their_batch_cannot_run(self):
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            for name, environment, problem in (("the share check failed", {}, "moved"), ("no Immich address", {"IMMICH_URL": ""}, None)):
                with self.subTest(name):
                    scheduler = self.immich_jobs(folder, **environment)
                    scheduler.backfill_now({2})
                    with mock.patch.object(jobs.immich_reconcile, "reconcile_all", return_value={}), mock.patch.object(scheduler.share, "problem", return_value=problem), \
                            mock.patch.object(jobs.backfill, "run_all", return_value=jobs.backfill.Summary()) as backfilled:
                        self.assertEqual(scheduler.run_due(5.0), [jobs.RECONCILE_JOB])
                        scheduler.wait(5)
                    backfilled.assert_not_called()
                    self.assertFalse(scheduler.batch_asked(2))

    def test_an_idle_run_now_tick_reads_no_settings_and_reaches_no_immich(self):
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            scheduler = self.immich_jobs(folder)
            with mock.patch.object(jobs.run_now, "Runner") as made:
                scheduler.run_one(jobs.RUN_NOW_JOB, 5.0)
                with mock.patch.object(jobs.stored_settings, "effective") as read, mock.patch.object(jobs.immich.Client, "at") as reached:
                    scheduler.run_one(jobs.RUN_NOW_JOB, 7.0)
                self.assertEqual((made.call_count, read.call_count, reached.call_count), (1, 0, 0))
                with mock.patch.object(jobs.run_requests, "next_queued", return_value=3):
                    scheduler.run_one(jobs.RUN_NOW_JOB, 9.0)
            self.assertEqual(made.call_count, 2)

    def test_the_run_now_job_leaves_to_the_batch_the_requests_of_people_it_was_asked_for(self):
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            scheduler = self.immich_jobs(folder)
            scheduler.backfill_now({2}, {5, 6})
            with mock.patch.object(jobs.run_now, "Runner") as made:
                scheduler.run_one("exceptions.run_now", 5.0)
            asked = made.call_args.kwargs["batch_asked"]
            self.assertEqual((asked(1), asked(2)), (False, True))
            self.assertEqual(made.call_args.kwargs["deferred"], {5, 6})
            made.call_args.kwargs["deferred"].add(7)
            with mock.patch.object(jobs.immich_reconcile, "reconcile_all", return_value={}), mock.patch.object(scheduler.share, "problem", return_value=None), \
                    mock.patch.object(jobs.backfill, "run_all", return_value=jobs.backfill.Summary()):
                self.assertEqual(scheduler.run_due(6.0), [jobs.RECONCILE_JOB])
                scheduler.wait(5)
            self.assertFalse(scheduler.batch_asked(2))
            with mock.patch.object(jobs.run_now, "Runner") as again, mock.patch.object(jobs.run_requests, "next_queued", return_value=7):
                scheduler.run_one("exceptions.run_now", 7.0)
            self.assertEqual(again.call_args.kwargs["deferred"], {5, 6, 7})

    def test_a_backfill_or_sweep_cut_short_with_progress_runs_the_reconcile_again_soon_and_otherwise_an_hour_later(self):
        import tempfile
        from darkroom.domain import backfill, immich_reconcile

        cases = (("nothing left", {}, backfill.Summary(mapped=3), 3600.0),
                 ("the backfill was cut short", {}, backfill.Summary(mapped=3, unfinished=True), 5.0 + jobs.RECONCILE_AGAIN_SECONDS),
                 ("a sweep was cut short", {"jo": immich_reconcile.Report(queued=1, sweep_unfinished=True)}, backfill.Summary(), 5.0 + jobs.RECONCILE_AGAIN_SECONDS))
        with tempfile.TemporaryDirectory() as folder:
            for name, reports, backfilled, expected in cases:
                with self.subTest(name):
                    scheduler = self.immich_jobs(folder)
                    scheduler.jobs[jobs.RECONCILE_JOB].next_due = 3600.0
                    self.reconciled(scheduler, reports, backfilled)
                    self.assertEqual(scheduler.jobs[jobs.RECONCILE_JOB].next_due, expected)
        self.assertEqual(jobs.RECONCILE_AGAIN_SECONDS, 60.0)

    def test_the_cleanup_job_runs_daily_and_removes_old_staging(self):
        from darkroom.storage.models import Export
        from tests.import_world import DAY, NOW, World

        world = World(self, immich_configured=False)
        export_id = world.hand_dropped().id
        world.run_import(export_id)
        scheduler = jobs.build(world.settings, world.engine)
        self.assertEqual((scheduler.jobs["cleanup"].interval, scheduler.jobs["cleanup"].hour), (None, 4))
        scheduler.run_one("cleanup", NOW + 15 * DAY)
        self.assertFalse((world.root / "_inbox/jo/export-1").exists())
        self.assertEqual(world.reopen().get(Export, export_id).status, "imported")

    def test_the_cleanup_job_closes_the_old_backup_alerts_before_it_cleans(self):
        from unittest import mock

        from tests.import_world import DAY, NOW, World

        world = World(self, immich_configured=False)
        scheduler = jobs.build(world.settings, world.engine)
        order = []
        with mock.patch.object(jobs.retention_gate, "close_legacy_alerts", side_effect=lambda *args, **kwargs: order.append("close") or 0), \
                mock.patch.object(jobs.cleanup, "clean", side_effect=lambda *args, **kwargs: order.append("clean") or jobs.cleanup.CleanupReport()):
            scheduler.run_one("cleanup", NOW + 15 * DAY)
        self.assertEqual(order, ["close", "clean"])

    def test_closing_the_old_backup_alerts_failing_is_logged_without_its_message_and_the_cleanup_still_runs(self):
        import io
        from unittest import mock

        from tests.import_world import DAY, NOW, World
        from tests.privacy import no_leaks

        world = World(self, immich_configured=False)
        export_id = world.hand_dropped().id
        world.run_import(export_id)
        scheduler = jobs.build(world.settings, world.engine)
        canary = "private-watch-failure-canary"
        logged = io.StringIO()
        with no_leaks(self, canary), mock.patch.object(jobs.retention_gate, "close_legacy_alerts", side_effect=RuntimeError(canary)), \
                mock.patch.object(jobs.monitoring, "log", side_effect=lambda event, **fields: print(event, fields, file=logged)):
            scheduler.run_one("cleanup", NOW + 15 * DAY)
        self.assertIn("backup alerts not closed this tick", logged.getvalue())
        self.assertIn("RuntimeError", logged.getvalue())
        self.assertNotIn(canary, logged.getvalue())
        self.assertFalse((world.root / "_inbox/jo/export-1").exists())
        self.assertIn("inbox cleaned", logged.getvalue())

    def test_the_export_check_runs_every_ten_minutes_and_queues_a_status_job_once_a_day_per_connected_account(self):
        from zoneinfo import ZoneInfo

        from sqlalchemy import select

        from darkroom.domain import exports
        from darkroom.storage.models import BrowserJob, GoogleAccount
        from tests.shared import add_person, settings_from

        engine = own_database(self)
        settings = settings_from()
        with db.session(engine) as opened:
            person = add_person(opened, "jo")
            opened.add(GoogleAccount(email="jo@example.test", default_person_id=person, created=1.0, session_state="ok"))
            opened.add(GoogleAccount(email="signed-out@example.test", default_person_id=person, created=1.0, session_state="needs_sign_in"))
        scheduler = jobs.build(settings, engine, 0)
        self.assertEqual(scheduler.jobs["exports.check"].interval, 600.0)
        morning = exports.check_slot(1, at(5, 12), ZoneInfo("UTC"))
        scheduler.run_one("exports.check", morning - 1)
        scheduler.run_one("exports.check", morning + 1)
        scheduler.run_one("exports.check", morning + 600)
        with db.session(engine) as opened:
            queued = [(job.account_id, job.kind) for job in opened.execute(select(BrowserJob)).scalars()]
        self.assertEqual(queued, [(1, "status")])

    def test_the_daily_check_is_postponed_when_the_database_is_busy_and_runs_on_the_next_tick(self):
        from unittest import mock
        from zoneinfo import ZoneInfo

        from sqlalchemy import select

        from darkroom.domain import browser_jobs, exports
        from darkroom.storage.models import BrowserJob, GoogleAccount
        from tests.shared import add_person, settings_from

        engine = own_database(self)
        with db.session(engine) as opened:
            person = add_person(opened, "jo")
            opened.add(GoogleAccount(email="jo@example.test", default_person_id=person, created=1.0, session_state="ok"))
        scheduler = jobs.build(settings_from(), engine, 0)
        morning = exports.check_slot(1, at(5, 12), ZoneInfo("UTC"))
        with mock.patch.object(browser_jobs, "enqueue_once", side_effect=browser_jobs.Busy("busy")):
            scheduler.run_one("exports.check", morning + 1)
        with db.session(engine) as opened:
            self.assertEqual(opened.execute(select(BrowserJob)).scalars().all(), [])
        scheduler.run_one("exports.check", morning + 601)
        with db.session(engine) as opened:
            self.assertEqual([(job.account_id, job.kind) for job in opened.execute(select(BrowserJob)).scalars()], [(1, "status")])


if __name__ == "__main__":
    unittest.main()
