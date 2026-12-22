import contextlib
import io
import json
import pathlib
import tempfile
import threading
import time
import unittest
from unittest import mock

from sqlalchemy import select

from darkroom.dates import utc_now
from darkroom.domain import alert_push, browser_jobs, claim_signal, exports, lost_jobs, renewal
from darkroom.server import handler, jobs
from darkroom.server.api import browser_internal
from darkroom.storage import db
from darkroom.storage.models import Alert, BrowserJob, Event, Export, GoogleAccount
from darkroom_browser import client as worker_client
from darkroom_browser import runner
from tests.api_world import ApiCase
from tests.browser import one_container
from tests.shared import OnSocket, another_writer_holds_the_lock, own_database, worker_fetch, worker_socket_of, writers_during
from tests.test_browser_jobs import add_account

TOKEN = "sign-in-now-worker-token-canary-0123456789abcdef"
CLAIM = "/internal/browser/jobs/claim"
SIGN_IN = "/api/accounts/{id}/sign-in"
STARTED = "/internal/browser/started"
DAY = 86400.0
SOON = 5.0


class SignInCase(ApiCase):
    extra_env = {"browser_token": TOKEN}

    def setUp(self):
        super().setUp()
        self.person_id = self.person()["id"]
        self.account_id = self.account(self.person_id)["id"]
        self.now = utc_now().timestamp()
        self.set_account(session_state="needs_sign_in")

    def set_account(self, account_id=None, **values):
        with db.session(self.engine) as opened:
            account = opened.get(GoogleAccount, account_id or self.account_id)
            for name, value in values.items():
                setattr(account, name, value)

    def worker(self, path, body=None):
        headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
        status, _, reply = worker_fetch(self.base, "POST", path, headers, json.dumps(body or {}).encode())
        return status, json.loads(reply)

    def claim(self, **body):
        status, reply = self.worker(CLAIM, body)
        self.assertEqual(status, 200, reply)
        return reply["job"]

    def report(self, job_id, action, body=None):
        status, reply = self.worker(f"/internal/browser/jobs/{job_id}/{action}", body)
        self.assertEqual(status, 200, reply)

    def sign_in(self, account_id=None):
        return self.call("POST", SIGN_IN.format(id=account_id or self.account_id))

    def queue(self, kind, payload=None, account_id=None):
        with db.session(self.engine) as opened:
            return browser_jobs.queue(opened, account_id or self.account_id, kind, payload, self.now).id

    def jobs(self, **wanted):
        with db.session(self.engine) as opened:
            found = opened.execute(select(BrowserJob).order_by(BrowserJob.id)).scalars().all()
        return [(job.id, job.kind, job.status) for job in found if all(getattr(job, name) == value for name, value in wanted.items())]


class StartSignInTests(SignInCase):
    def test_an_account_that_needs_a_sign_in_gets_one_connect_job_however_often_it_is_pressed(self):
        status, first = self.sign_in()
        self.assertEqual((status, first["job"]["kind"], first["job"]["status"], first["job"]["account_id"]), (201, "connect", "queued", self.account_id))
        status, second = self.sign_in()
        self.assertEqual((status, second["job"]["id"]), (200, first["job"]["id"]))
        self.assertEqual(self.claim()["payload"], {"email": "jo.photos@example.test"})
        status, third = self.sign_in()
        self.assertEqual((status, third["job"]["id"], third["job"]["status"]), (200, first["job"]["id"], "running"))
        self.assertEqual(len(self.jobs()), 1)

    def test_two_presses_at_the_same_time_give_one_job(self):
        together = threading.Barrier(2)
        replies = []

        def press():
            together.wait(5)
            replies.append(self.sign_in())

        presses = [threading.Thread(target=press) for _ in range(2)]
        for each in presses:
            each.start()
        for each in presses:
            each.join(10)
        self.assertEqual(sorted(status for status, _ in replies), [200, 201])
        self.assertEqual(len({reply["job"]["id"] for _, reply in replies}), 1)
        self.assertEqual(len(self.jobs()), 1)

    def test_a_job_already_waiting_for_the_person_is_the_sign_in_whatever_its_kind(self):
        download = self.queue("download")
        self.assertEqual(self.claim()["id"], download)
        self.report(download, "waiting", {"reason": "verify"})
        status, reply = self.sign_in()
        self.assertEqual((status, reply["job"]["id"], reply["job"]["kind"], reply["job"]["status"]), (200, download, "download", "waiting_for_user"))
        self.assertEqual(len(self.jobs()), 1)

    def test_an_account_that_needs_no_sign_in_starts_nothing_and_is_no_error(self):
        for state in ("ok", "unknown"):
            with self.subTest(state=state):
                self.set_account(session_state=state)
                self.assertEqual(self.sign_in(), (200, {"job": None}))
        self.assertEqual(self.jobs(), [])

    def test_an_unknown_account_is_not_found_and_a_busy_database_asks_to_try_again(self):
        self.assertEqual(self.sign_in(self.account_id + 50), (404, {"error": "no such Google account"}))
        self.assertEqual(self.call("POST", "/api/accounts/x/sign-in")[0], 404)
        with mock.patch.object(browser_jobs, "lock_account", side_effect=browser_jobs.Busy("Darkroom is busy with another change; try again in a moment")):
            self.assertEqual(self.sign_in(), (503, {"error": "Darkroom is busy with another change; try again in a moment"}))
        self.assertEqual(self.jobs(), [])

    def test_the_sign_in_alert_and_its_message_link_to_the_page_that_opens_the_sign_in(self):
        job = self.queue("download")
        for reason, kind in (("verify", "sign_in_needed"), ("wrong_account", "wrong_account")):
            with self.subTest(reason=reason):
                if self.jobs(status="queued"):
                    self.claim()
                self.report(job, "waiting", {"reason": reason})
                with db.session(self.engine) as opened:
                    alert = opened.execute(select(Alert).where(Alert.kind == kind)).scalar_one()
                    self.assertEqual(alert.link, f"http://127.0.0.1/browser?sign_in={self.account_id}")
                    self.assertEqual(alert_push.note_for(self.settings, alert).click, f"http://127.0.0.1/browser?sign_in={self.account_id}")


class ClaimSignalTests(unittest.TestCase):
    def setUp(self):
        self.engine = own_database(self)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name)
        with db.session(self.engine) as opened:
            self.account = add_account(opened)

    def fired(self, work):
        before = claim_signal.SIGNAL.seen()
        with contextlib.suppress(RuntimeError):
            work()
        return claim_signal.SIGNAL.seen() - before

    def test_a_queued_job_is_told_only_once_it_is_committed(self):
        inside = []

        def queues():
            with db.session(self.engine) as opened:
                before = claim_signal.SIGNAL.seen()
                with opened.begin_nested():
                    browser_jobs.queue(opened, self.account, "connect", None, 1.0)
                inside.append(claim_signal.SIGNAL.seen() - before)

        self.assertEqual((self.fired(queues), inside), (1, [0]))

    def test_the_job_can_be_read_by_anyone_when_the_signal_fires(self):
        seen = []

        def look():
            with db.session(self.engine) as opened:
                seen.append(len(browser_jobs.list_jobs(opened, None)))

        with mock.patch.object(claim_signal.SIGNAL, "fire", side_effect=look), db.session(self.engine) as opened:
            browser_jobs.queue(opened, self.account, "connect", None, 1.0)
        self.assertEqual(seen, [1])

    def test_a_job_that_is_rolled_back_is_never_told(self):
        def fails():
            with db.session(self.engine) as opened:
                browser_jobs.queue(opened, self.account, "connect", None, 1.0)
                raise RuntimeError("the change does not hold")

        def reads():
            with db.session(self.engine) as opened:
                browser_jobs.list_jobs(opened, None)

        self.assertEqual((self.fired(fails), self.fired(reads)), (0, 0))

    def test_a_session_rolled_back_and_used_again_tells_nothing_left_over(self):
        def reuses():
            with db.session(self.engine) as opened:
                browser_jobs.queue(opened, self.account, "connect", None, 1.0)
                opened.rollback()
                browser_jobs.worker_seen(opened, 1.0)

        self.assertEqual(self.fired(reuses), 0)

    def test_a_job_that_ends_frees_its_account_so_it_is_told_too(self):
        settings = mock.Mock(public_url="", photos_root=self.root, browser_root=None)

        def queued_and_claimed():
            with db.session(self.engine) as opened:
                browser_jobs.queue(opened, self.account, "noop", None, 1.0)
            with db.session(self.engine) as opened:
                return browser_jobs.claim(opened, 2.0).id

        for name, end in (("done", lambda opened, job: browser_jobs.done(opened, job, {}, 3.0)),
                          ("failed", lambda opened, job: browser_jobs.fail(opened, settings, browser_jobs.open_job(opened, job), "TimeoutError", [], 3.0))):
            with self.subTest(name=name):
                job = queued_and_claimed()

                def ends(end=end, job=job):
                    with db.session(self.engine) as opened:
                        end(opened, job)

                with mock.patch.object(browser_jobs.alerts, "open_alert"):
                    self.assertEqual(self.fired(ends), 1)


class HeldClaimTests(SignInCase):
    def held(self, **body):
        answers = []

        def ask():
            began = time.monotonic()
            answers.append((self.claim(**body), time.monotonic() - began))

        asking = threading.Thread(target=ask)
        waits = threading.Event()
        original = claim_signal.SIGNAL.wait

        def watched(seen, seconds):
            waits.set()
            return original(seen, seconds)

        with mock.patch.object(claim_signal.SIGNAL, "wait", watched):
            asking.start()
            self.assertTrue(waits.wait(SOON), "the claim waits for a job instead of answering at once")
        self.addCleanup(asking.join, SOON)
        return asking, answers

    def test_a_held_claim_answers_as_soon_as_a_sign_in_is_queued(self):
        asking, answers = self.held(wait=9)
        _, reply = self.sign_in()
        asking.join(SOON)
        self.assertEqual([job["id"] for job, _ in answers], [reply["job"]["id"]])
        self.assertLess(answers[0][1], SOON)

    def test_the_jobs_lease_starts_when_it_is_claimed_not_when_the_worker_asked(self):
        asking, _ = self.held(wait=9)
        time.sleep(0.2)
        with db.session(self.engine) as opened:
            queued = browser_jobs.queue(opened, self.account_id, "connect", None, utc_now().timestamp()).id
            created = opened.get(BrowserJob, queued).created
        asking.join(SOON)
        with db.session(self.engine) as opened:
            self.assertGreaterEqual(opened.get(BrowserJob, queued).heartbeat, created)

    def test_a_lane_keeps_waiting_through_a_job_it_may_not_take(self):
        asking, answers = self.held(wait=9, lane="interactive")
        download = self.queue("download", account_id=self.account(self.person_id, "sam.photos@example.test")["id"])
        asking.join(0.3)
        self.assertTrue(asking.is_alive())
        _, reply = self.sign_in()
        asking.join(SOON)
        self.assertEqual([job["id"] for job, _ in answers], [reply["job"]["id"]])
        self.assertEqual(self.jobs(id=download), [(download, "download", "queued")])

    def test_a_job_held_back_by_its_accounts_open_job_is_claimed_when_that_one_ends(self):
        first = self.queue("noop")
        self.assertEqual(self.claim()["id"], first)
        second = self.queue("noop")
        asking, answers = self.held(wait=9)
        self.assertTrue(asking.is_alive())
        self.report(first, "done", {"result": {}})
        asking.join(SOON)
        self.assertEqual([job["id"] for job, _ in answers], [second])

    def test_another_writer_gets_through_while_a_claim_waits(self):
        with writers_during(self, self.engine, claim_signal.SIGNAL, "wait") as seen:
            self.assertIsNone(self.claim(wait=1))
        self.assertEqual(seen, ["committed"])

    def test_a_job_claimed_after_a_held_wait_and_a_busy_write_lock_still_reaches_its_worker(self):
        patience, before_the_job, lock_held = 1.0, 0.6, 0.8
        self.assertLess(lock_held, patience)
        self.assertGreater(before_the_job + lock_held, patience)
        original = claim_signal.SIGNAL.wait
        waits, held = threading.Event(), threading.Event()

        def hold():
            with another_writer_holds_the_lock(self.engine):
                held.set()
                time.sleep(lock_held)

        holder = threading.Thread(target=hold)

        def told_while_another_writer_is_at_work(seen, seconds):
            waits.set()
            told = original(seen, seconds)
            holder.start()
            self.assertTrue(held.wait(SOON))
            return told

        socket_path = worker_socket_of(self.base)
        worker = worker_client.Client(socket_path, TOKEN, timeout=patience, folder=socket_path.parent)
        answers = []

        def ask():
            try:
                answers.append(worker.claim("w", wait=2)["id"])
            except worker_client.Unreachable as error:
                answers.append(str(error))

        asking = threading.Thread(target=ask)
        with mock.patch.object(claim_signal.SIGNAL, "wait", told_while_another_writer_is_at_work):
            asking.start()
            self.assertTrue(waits.wait(SOON))
            time.sleep(before_the_job)
            _, reply = self.sign_in()
            asking.join(SOON)
        holder.join(SOON)
        self.assertEqual(answers, [reply["job"]["id"]], "the worker gave up on a claim that Darkroom then answered with a job")

    def test_the_worker_waits_for_a_claim_longer_than_darkroom_can_take_to_answer_and_can_still_beat_in_time(self):
        lock_wait = db.LOCK_WAIT_MS / 1000
        if self.engine.dialect.name == "sqlite":
            with db.connect(self.engine) as connection:
                self.assertEqual(connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one(), db.LOCK_WAIT_MS)
        asked = []

        def refuse(socket_path, timeout):
            asked.append(timeout)
            raise OSError

        socket_path = worker_socket_of(self.base)
        worker = worker_client.Client(socket_path, TOKEN, folder=socket_path.parent)
        with mock.patch.object(worker_client, "OnSocket", refuse):
            for wait in (0, runner.CLAIM_WAIT_SECONDS, browser_internal.MAX_CLAIM_WAIT):
                with self.subTest(wait=wait), self.assertRaises(worker_client.Unreachable):
                    worker.claim("w", wait=wait)
                self.assertGreaterEqual(asked[-1], wait + lock_wait + 5)
            with self.assertRaises(worker_client.Unreachable):
                worker.heartbeat(1)
        self.assertEqual(asked[-1], worker_client.TIMEOUT)
        self.assertLess(asked[1] + runner.TAKE_SECONDS + runner.HEARTBEAT_SECONDS + worker_client.TIMEOUT, runner.GIVE_UP_SECONDS)

    def test_an_idle_claim_is_not_logged_as_slow_but_a_slow_claim_is(self):
        with contextlib.redirect_stderr(io.StringIO()) as logged:
            began = time.monotonic()
            self.assertIsNone(self.claim(wait=2))
            self.assertGreaterEqual(time.monotonic() - began, 2)
        self.assertNotIn("slow request", logged.getvalue())
        original = browser_jobs.claim

        def slow(*given):
            time.sleep(handler.SLOW_REQUEST_SECONDS + 0.1)
            return original(*given)

        with contextlib.redirect_stderr(io.StringIO()) as logged, mock.patch.object(browser_jobs, "claim", slow):
            self.assertIsNone(self.claim(wait=2))
        self.assertIn("slow request", logged.getvalue())

    def test_a_claim_that_does_not_ask_to_wait_is_answered_at_once_and_too_long_a_wait_is_refused(self):
        with mock.patch.object(claim_signal.SIGNAL, "wait", side_effect=AssertionError("it must not wait")):
            self.assertIsNone(self.claim())
        for wait in (browser_internal.MAX_CLAIM_WAIT + 1, -1, "10", 1.5):
            with self.subTest(wait=wait):
                self.assertEqual(self.worker(CLAIM, {"wait": wait})[0], 400)

    def test_a_job_queued_by_another_process_is_picked_up_at_the_next_claim(self):
        with mock.patch.object(claim_signal.SIGNAL, "fire"):
            queued = self.queue("connect")
        self.assertEqual(self.claim(wait=9)["id"], queued)

    def test_a_worker_that_went_away_while_its_claim_waited_gets_no_job(self):
        connection = OnSocket(worker_socket_of(self.base))
        waits = threading.Event()
        answered = threading.Event()
        original, whole = claim_signal.SIGNAL.wait, browser_internal.answer

        def watched(seen, seconds):
            waits.set()
            try:
                return original(seen, seconds)
            finally:
                answered.set()

        with mock.patch.object(claim_signal.SIGNAL, "wait", watched), mock.patch.object(browser_internal, "answer", side_effect=whole) as asked:
            connection.request("POST", CLAIM, body=b'{"wait": 9}', headers={"Authorization": f"Bearer {TOKEN}"})
            self.assertTrue(waits.wait(SOON))
            connection.close()
            _, reply = self.sign_in()
            self.assertTrue(answered.wait(SOON))
            time.sleep(0.2)
            self.assertEqual(asked.call_count, 1, "nothing is claimed for a worker that is gone")
        self.assertEqual(self.jobs(), [(reply["job"]["id"], "connect", "queued")])


class ResumeAfterSignInTests(SignInCase):
    def ready_export(self):
        return {"google_id": "g-1", "created_at": self.now - 3600, "state": "ready", "expires_at": self.now + 6 * DAY, "parts": [{"number": 1, "bytes": 1000}]}

    def listed(self):
        check = self.claim()
        self.assertEqual(check["kind"], exports.STATUS_KIND)
        self.report(check["id"], "done", {"result": {"exports": [self.ready_export()]}})

    def test_a_finished_sign_in_checks_only_its_own_account(self):
        other = self.account(self.person_id, "sam.photos@example.test")["id"]
        self.set_account(other, session_state="ok")
        _, reply = self.sign_in()
        self.claim()
        self.report(reply["job"]["id"], "waiting", {"reason": "sign_in"})
        self.report(reply["job"]["id"], "done", {"result": {"session_state": "ok"}})
        self.assertEqual([kind for _, kind, _ in self.jobs(account_id=self.account_id)], ["connect", exports.STATUS_KIND])
        self.assertEqual(self.jobs(account_id=other), [])

    def test_a_check_that_is_already_open_is_no_error(self):
        _, reply = self.sign_in()
        self.claim()
        self.queue(exports.STATUS_KIND)
        self.report(reply["job"]["id"], "done", {"result": {"session_state": "ok"}})
        self.assertEqual(len(self.jobs(kind=exports.STATUS_KIND)), 1)

    def test_other_finished_jobs_ask_for_no_check(self):
        noop = self.queue("noop")
        self.claim()
        self.report(noop, "done", {"result": {}})
        self.assertEqual(self.jobs(kind=exports.STATUS_KIND), [])

    def test_a_download_a_redeploy_cut_off_is_queued_again_after_the_sign_in(self):
        self.set_account(session_state="ok")
        self.queue(exports.STATUS_KIND)
        self.listed()
        download = self.claim()
        self.assertEqual(download["kind"], exports.DOWNLOAD_KIND)
        self.report(download["id"], "waiting", {"reason": "verify"})
        self.assertEqual(self.worker(STARTED), (200, {"job": None}))
        self.assertEqual(self.jobs(id=download["id"]), [(download["id"], "download", "failed")])
        _, reply = self.sign_in()
        connect = self.claim()
        self.assertEqual((connect["id"], connect["kind"]), (reply["job"]["id"], "connect"))
        self.report(connect["id"], "waiting", {"reason": "sign_in"})
        self.report(connect["id"], "done", {"result": {"session_state": "ok"}})
        self.listed()
        again = self.claim()
        self.assertEqual((again["kind"], again["payload"]["export_id"]), ("download", download["payload"]["export_id"]))


class WorkerStartedTests(SignInCase):
    def test_a_new_worker_ends_the_last_ones_jobs_as_an_expired_lease_does_and_frees_the_profile_at_once(self):
        _, reply = self.sign_in()
        dead = reply["job"]["id"]
        self.claim()
        self.report(dead, "waiting", {"reason": "sign_in"})
        queued = self.queue("noop", account_id=self.account(self.person_id, "sam.photos@example.test")["id"])
        self.assertEqual(self.worker(STARTED, {"worker": "w"}), (200, {"job": None}))
        with db.session(self.engine) as opened:
            job = opened.get(BrowserJob, dead)
            self.assertEqual((job.status, job.message), ("failed", browser_jobs.EXPIRED_MESSAGE))
            alerts = {alert.kind for alert in opened.execute(select(Alert)).scalars()}
            still_open = {alert.kind for alert in opened.execute(select(Alert).where(Alert.closed.is_(None))).scalars()}
            self.assertIsNone(browser_jobs.holds_profile(opened, self.account_id, utc_now().timestamp()))
            self.assertEqual((one_container.lease_lost(opened, dead), one_container.ended_at_start(opened, dead), one_container.ended_at_start(opened, queued)), (1, 1, 0))
        self.assertEqual((alerts, still_open), ({"sign_in_needed", "failure"}, set()))
        self.assertEqual(self.jobs(id=queued), [(queued, "noop", "queued")], "a job no worker had taken stays queued")
        _, again = self.sign_in()
        self.assertNotEqual(again["job"]["id"], dead)
        self.assertEqual({self.claim()["id"], self.claim()["id"]}, {queued, again["job"]["id"]})

    def test_a_new_worker_also_frees_a_profile_whose_lease_ran_out_just_before_it_started(self):
        lost = self.queue("noop")
        with db.session(self.engine) as opened:
            browser_jobs.claim(opened, 1000.0)
        with db.session(self.engine, writing=True) as opened:
            self.assertEqual([job.id for job in lost_jobs.leases_expired(opened, self.settings, 1000.0 + browser_jobs.LEASE_SECONDS + 1)], [lost])
            self.assertEqual(one_container.ended_at_start(opened, lost), 0, "no worker has said it started")
        started = 1000.0 + browser_jobs.LEASE_SECONDS + 30
        with db.session(self.engine) as opened:
            self.assertEqual(browser_jobs.holds_profile(opened, self.account_id, started), "lease_expired")
        with db.session(self.engine, writing=True) as opened:
            self.assertEqual(lost_jobs.worker_started(opened, self.settings, started), [])
            self.assertIsNone(browser_jobs.holds_profile(opened, self.account_id, started + 1))

    def test_a_lease_that_runs_out_under_the_new_worker_still_holds_the_profile(self):
        with db.session(self.engine, writing=True) as opened:
            lost_jobs.worker_started(opened, self.settings, 1000.0)
        self.queue("noop")
        with db.session(self.engine) as opened:
            browser_jobs.claim(opened, 1010.0)
        ended = 1010.0 + browser_jobs.LEASE_SECONDS + 1
        with db.session(self.engine, writing=True) as opened:
            [lost] = lost_jobs.leases_expired(opened, self.settings, ended)
            self.assertEqual((one_container.lease_lost(opened, lost.id), one_container.ended_at_start(opened, lost.id)), (1, 0), "image CI tells a lease that ran out from a job a new worker ended")
            self.assertEqual(browser_jobs.holds_profile(opened, self.account_id, ended + 1), "lease_expired")
            self.assertIsNone(browser_jobs.claim(opened, ended + 1))

    def test_a_schedule_or_renewal_cut_off_by_a_restart_is_left_uncertain(self):
        end = self.now + 20 * DAY
        self.set_account(session_state="ok", schedule_created=end - 365 * DAY, schedule_end=end)
        with db.session(self.engine) as opened:
            renewal.watch_schedules(opened, self.settings, self.now)
        renew = self.claim()
        self.assertEqual(renew["kind"], "renew")
        self.worker(STARTED)
        with db.session(self.engine) as opened:
            self.assertEqual(browser_jobs.unchecked_schedule(opened, self.account_id).id, renew["id"])
            self.assertIn("schedule_renewal_unconfirmed", {alert.kind for alert in opened.execute(select(Alert).where(Alert.closed.is_(None))).scalars()})

    def test_a_download_cut_off_by_a_restart_counts_as_an_interruption_like_a_lost_lease(self):
        endings = {"lease": lambda job: jobs.build(self.settings, self.engine, self.now).run_one("browser.leases", utc_now().timestamp() + browser_jobs.LEASE_SECONDS + 1),
                   "restart": lambda job: self.worker(STARTED)}
        found = {}
        for number, (name, end) in enumerate(endings.items(), start=1):
            account = self.account(self.person_id, f"{name}.photos@example.test")["id"]
            with db.session(self.engine) as opened:
                export = Export(account_id=account, kind="initial", google_id=f"g-{number}", created_at=self.now, ready_at=self.now, status="downloading", part_count=1,
                                owner_person_id=self.person_id)
                opened.add(export)
                opened.flush()
                export_id = export.id
            job = self.queue("download", {"export_id": export_id}, account)
            self.assertEqual(self.claim()["id"], job)
            with db.session(self.engine) as opened:
                opened.get(BrowserJob, job).result = "attempted"
            with mock.patch("darkroom.domain.downloads.ATTEMPTED", "attempted"):
                end(job)
            with db.session(self.engine) as opened:
                row = opened.get(Export, export_id)
                events = opened.execute(select(Event.type).where(Event.subject == str(export_id), Event.type.like("export_%"))).scalars().all()
                found[name] = (row.status, row.download_tries, row.download_interruptions, events, opened.get(BrowserJob, job).message)
        self.assertEqual(found["restart"], found["lease"])
        self.assertEqual(found["restart"][:3], ("downloading", 0, 1))


if __name__ == "__main__":
    unittest.main()
