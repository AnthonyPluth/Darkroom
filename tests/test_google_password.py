import ast
import dataclasses
import json
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import select

from darkroom.domain import browser_jobs, google_password, share_check
from darkroom.server import mcp
from darkroom.server.api import accounts as accounts_api
from darkroom.server.common import Request
from darkroom.storage import db, secret_key, secretbox, share, share_key
from darkroom.storage.models import BrowserJob, Event, GoogleAccount, GooglePassword
from tests.api_world import SECRET_KEY, ApiCase
from tests.privacy import no_leaks
from tests.shared import VIEWER_SECRET, bound_share, worker_fetch

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "google-password-worker-token-canary-0123456789abcdef"
PASSWORD = "  made-up \"pass<word>&-canary é  "
CANARY = "pass<word>&-canary"
OTHER = "made-up-other-canary-0123"
EMAIL = "jo.photos@example.test"
NOTHING = {"password": None, "saved": None}


class PasswordWorld(ApiCase):
    extra_env = {"browser_token": TOKEN, "viewer_secret": VIEWER_SECRET}

    def setUp(self):
        super().setUp()
        bound_share(self.engine, self.photos)
        self.person_id = self.person()["id"]
        self.account_id = self.account(self.person_id, EMAIL)["id"]
        self.key_file = self.photos / share_key.SHARE_KEY_FILE

    def patch(self, body, account_id=None):
        return self.call("PATCH", f"/api/accounts/{account_id or self.account_id}", body)

    def save(self, password=PASSWORD, account_id=None):
        status, reply = self.patch({"google_password": password}, account_id)
        self.assertEqual(status, 200, reply)
        return reply["account"]

    def state(self, account_id=None):
        listed = self.call("GET", "/api/accounts")[1]["accounts"]
        return next(account["google_password"] for account in listed if account["id"] == (account_id or self.account_id))

    def rows(self):
        with db.session(self.engine) as opened:
            return list(opened.execute(select(GooglePassword).order_by(GooglePassword.account_id)).scalars())

    def kinds(self):
        with db.session(self.engine) as opened:
            return [(event.type, event.subject, event.detail) for event in opened.execute(select(Event).where(Event.type.like("google_password%")).order_by(Event.id)).scalars()]

    def worker(self, path, body=None, token=TOKEN):
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        status, _, reply = worker_fetch(self.base, "POST", path, headers, json.dumps(body or {}).encode())
        return status, json.loads(reply)

    def job(self, kind="connect", account_id=None):
        self.assertEqual(self.call("POST", f"/api/accounts/{account_id or self.account_id}/{kind}")[0], 201)
        return self.worker("/internal/browser/jobs/claim")[1]["job"]["id"]

    def ask(self, job_id):
        return self.worker(f"/internal/browser/jobs/{job_id}/password")

    def settle(self, job_id, saved, outcome):
        return self.worker(f"/internal/browser/jobs/{job_id}/password-outcome", {"saved": saved, "outcome": outcome})


class SavingTests(PasswordWorld):
    def test_a_saved_password_shows_only_as_a_state_and_nothing_private_escapes(self):
        with no_leaks(self, CANARY, OTHER, database=self.engine, replies=self.replies):
            self.assertEqual(self.state(), "none")
            self.assertEqual(self.save()["google_password"], "saved")
            self.assertEqual(self.save(OTHER)["google_password"], "saved")
            status, reply = self.call("POST", "/api/accounts", {"email": "sam@example.test", "default_person_id": self.person_id, "google_password": PASSWORD})
            self.assertEqual((status, reply["account"]["google_password"]), (201, "saved"))
            for path in ("/api/status", "/api/people", "/api/logs", "/api/settings", "/api/browser/jobs"):
                self.call("GET", path)
            for tool in mcp.listed_tools():
                request = Request("POST", "/mcp", {}, {}, b"", self.settings, self.engine)
                self.replies.append(json.dumps(mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool["name"], "arguments": {}}}, request)).encode())
            self.assertEqual([kind for kind, _, _ in self.kinds()], ["google_password_saved"] * 3)
            self.assertEqual({detail for _, _, detail in self.kinds()}, {None})

    def test_the_password_is_kept_exactly_and_sealed_with_both_halves(self):
        self.save()
        (row,) = self.rows()
        half = share_key.read(self.photos)
        self.assertEqual(google_password.unsealed(self.settings, half, row), PASSWORD)
        self.assertNotIn(CANARY, repr(row) + str(vars(row)))
        for label, settings, other, account_id in (("another secret key", dataclasses.replace(self.settings, secret_key="another-secret-key-0123456789"), half, row.account_id),
                                                   ("another share key", self.settings, b"x" * 32, row.account_id), ("another account", self.settings, half, row.account_id + 1),
                                                   ("no share key", self.settings, None, row.account_id)):
            with self.subTest(label):
                moved = GooglePassword(account_id=account_id, password_sealed=row.password_sealed, saved_at=1.0, unconfirmed=0)
                self.assertIsNone(google_password.unsealed(settings, other, moved))
        with self.assertRaises(secretbox.Unreadable):
            secretbox.unseal(row.password_sealed, SECRET_KEY)

    def test_null_removes_it_and_leaving_it_out_keeps_it(self):
        self.save()
        self.assertEqual(self.patch({"default_person_id": self.person_id})[1]["account"]["google_password"], "saved")
        self.assertEqual(self.patch({"google_password": None})[1]["account"]["google_password"], "none")
        self.assertEqual(self.patch({"google_password": None})[1]["account"]["google_password"], "none")
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.kinds(), [("google_password_saved", str(self.account_id), None), ("google_password_removed", str(self.account_id), None)])

    def test_it_goes_when_the_email_changes_or_the_account_is_deleted_and_a_new_one_in_the_same_change_is_kept(self):
        self.save()
        self.assertEqual(self.patch({"email": EMAIL})[1]["account"]["google_password"], "saved")
        self.assertEqual(self.patch({"email": "jo.new@example.test"})[1]["account"]["google_password"], "none")
        self.assertEqual(self.patch({"email": EMAIL, "google_password": OTHER})[1]["account"]["google_password"], "saved")
        self.assertEqual(self.call("DELETE", f"/api/accounts/{self.account_id}")[0], 200)
        self.assertEqual(self.rows(), [])

    def test_a_password_that_is_not_one_is_refused_without_repeating_it(self):
        with no_leaks(self, CANARY, database=self.engine, replies=self.replies):
            for label, value in (("empty", ""), ("too long", CANARY * 20), ("a line break", f"{CANARY}\n"), ("a number", 5), ("half a character", f"{CANARY}\ud800")):
                with self.subTest(label):
                    self.assertEqual(self.patch({"google_password": value})[0], 400)
        self.assertEqual((self.rows(), self.key_file.exists()), ([], False))
        self.assertEqual(self.save("x" * accounts_api.MAX_PASSWORD)["google_password"], "saved")

    def test_no_account_and_no_change_saves_nothing(self):
        self.assertEqual(self.patch({"google_password": PASSWORD}, 999)[0], 404)
        self.assertEqual(self.call("POST", "/api/accounts", {"email": EMAIL, "default_person_id": self.person_id, "google_password": PASSWORD})[0], 409)
        self.assertEqual(self.rows(), [])


class ShareKeyTests(PasswordWorld):
    def test_the_key_file_is_made_once_for_its_owner_only_and_never_replaced(self):
        self.assertFalse(self.key_file.exists())
        self.save()
        made = self.key_file.read_bytes()
        found = os.lstat(self.key_file)
        self.assertEqual((stat.S_IMODE(found.st_mode), stat.S_ISREG(found.st_mode)), (0o600, True))
        self.save(OTHER)
        self.assertEqual(self.key_file.read_bytes(), made)

    def test_no_key_is_made_on_a_share_that_does_not_pass_its_check(self):
        (self.photos / share.SHARE_SENTINEL_FILE).unlink()
        status, reply = self.patch({"google_password": PASSWORD, "email": "jo.new@example.test"})
        self.assertEqual((status, reply["error"]), (409, google_password.NO_SHARE))
        self.assertFalse(self.key_file.exists())
        self.assertEqual(self.rows(), [])
        with db.session(self.engine) as opened:
            self.assertEqual(opened.get(GoogleAccount, self.account_id).email, EMAIL)

    def test_a_key_file_that_is_not_one_is_left_alone_and_nothing_is_saved(self):
        elsewhere = self.photos / "elsewhere"
        elsewhere.write_bytes(b"A" * 43)

        def link():
            self.key_file.symlink_to(elsewhere)

        def hard_link():
            os.link(elsewhere, self.key_file)

        for label, make in (("a link", link), ("a second name", hard_link), ("a folder", self.key_file.mkdir), ("empty", self.key_file.touch), ("too long", lambda: self.key_file.write_bytes(b"A" * 90)),
                            ("a pipe", lambda: os.mkfifo(self.key_file))):
            with self.subTest(label):
                make()
                before = os.lstat(self.key_file)
                status, reply = self.patch({"google_password": PASSWORD})
                self.assertEqual((status, reply["error"]), (409, google_password.NO_SHARE_KEY))
                after = os.lstat(self.key_file)
                self.assertEqual((after.st_ino, after.st_mode, after.st_size), (before.st_ino, before.st_mode, before.st_size))
                if stat.S_ISDIR(before.st_mode):
                    self.key_file.rmdir()
                else:
                    self.key_file.unlink()
        self.assertEqual((elsewhere.read_bytes(), self.rows()), (b"A" * 43, []))

    def test_a_missing_or_replaced_key_reads_as_unreadable_until_it_is_saved_again(self):
        self.save()
        made = self.key_file.read_bytes()
        self.key_file.unlink()
        self.assertEqual(self.state(), "unreadable")
        self.assertEqual(self.ask(self.job()), (200, NOTHING))
        self.assertFalse(self.key_file.exists(), "reading never makes a key")
        self.key_file.write_bytes(b"A" * 43)
        self.assertEqual(self.state(), "unreadable")
        self.key_file.write_bytes(made)
        self.assertEqual(self.state(), "saved")
        self.key_file.unlink()
        self.assertEqual(self.save()["google_password"], "saved")

    def test_a_write_that_fails_saves_nothing(self):
        with mock.patch.object(share_key, "write_new_key", side_effect=PermissionError(13, "no")):
            self.assertEqual(self.patch({"google_password": PASSWORD}), (409, {"error": google_password.NO_SHARE_KEY}))
        with mock.patch.object(share_key, "write_new_key"):
            self.assertEqual(self.patch({"google_password": PASSWORD}), (409, {"error": google_password.NO_SHARE_KEY}))
        self.assertEqual(self.rows(), [])

    def test_the_share_check_and_another_share_s_marker_are_untouched_by_the_key_file(self):
        self.save()
        self.assertIsNone(share_check.sentinel_problem(self.photos, "a" * 32))
        self.assertEqual(sorted(path.name for path in self.photos.iterdir() if path.name.startswith(".darkroom")), [share_key.SHARE_KEY_FILE, share.SHARE_SENTINEL_FILE])

    def test_the_secret_key_may_not_go_missing_while_a_password_is_sealed_with_it(self):
        self.assertIn((GooglePassword, GooglePassword.password_sealed), secret_key.SEALED_COLUMNS)


class NoSecretTests(PasswordWorld):
    extra_env = {"browser_token": TOKEN, "viewer_secret": VIEWER_SECRET, "DARKROOM_SECRET_KEY": ""}

    def test_without_a_secret_key_nothing_is_saved(self):
        self.assertEqual(self.patch({"google_password": PASSWORD}), (503, {"error": accounts_api.NO_SECRET}))
        self.assertEqual(self.call("POST", "/api/accounts", {"email": "sam@example.test", "default_person_id": self.person_id, "google_password": PASSWORD})[0], 503)
        self.assertEqual((self.rows(), self.key_file.exists()), ([], False))
        with self.assertRaises(secretbox.Unreadable):
            google_password.sealing_key(self.settings, b"x" * 32, 1)


class HandingOutTests(PasswordWorld):
    def test_the_worker_gets_the_password_of_its_own_jobs_account_only(self):
        other = self.account(self.person_id, "sam@example.test")["id"]
        self.save()
        self.save(OTHER, other)
        with no_leaks(self, CANARY, OTHER, database=self.engine, replies=self.replies):
            mine, theirs = self.job(), self.job(account_id=other)
            first, second = self.ask(mine), self.ask(theirs)
        self.assertEqual((first[1]["password"], second[1]["password"]), (PASSWORD, OTHER))
        self.assertEqual([row.unconfirmed for row in self.rows()], [1, 1])

    def test_nothing_saved_answers_nothing(self):
        self.assertEqual(self.ask(self.job()), (200, NOTHING))

    def test_only_the_worker_may_ask_and_only_for_an_open_job_with_a_live_lease(self):
        self.save()
        job_id = self.job()
        for path in ("password", "password-outcome"):
            with self.subTest(path):
                self.assertEqual(self.worker(f"/internal/browser/jobs/{job_id}/{path}", token="x" * 40)[0], 401)
                self.assertIn(self.call("POST", f"/internal/browser/jobs/{job_id}/{path}")[0], (401, 404))
                self.assertEqual(self.worker(f"/internal/browser/jobs/999/{path}", {"saved": 1.0, "outcome": "accepted"})[0], 404)
        with db.session(self.engine) as opened:
            job = opened.get(BrowserJob, job_id)
            beat = job.heartbeat
            job.heartbeat = beat - browser_jobs.LEASE_SECONDS - 60
        self.assertEqual(self.ask(job_id)[0], 409)
        self.assertEqual(self.settle(job_id, 1.0, "refused")[0], 409)
        with db.session(self.engine) as opened:
            opened.get(BrowserJob, job_id).heartbeat = beat
        self.assertEqual(self.ask(job_id)[1]["password"], PASSWORD)
        self.worker(f"/internal/browser/jobs/{job_id}/done", {"result": {"session_state": "ok"}})
        self.assertEqual(self.ask(job_id)[0], 409)
        self.assertEqual(self.rows()[0].unconfirmed, 1)

    def test_a_job_queued_for_another_address_gets_nothing(self):
        self.save()
        job_id = self.job()
        with db.session(self.engine) as opened:
            job = opened.get(BrowserJob, job_id)
            job.payload = json.dumps(json.loads(job.payload) | {"email": "sam@example.test"})
        self.assertEqual(self.ask(job_id), (200, NOTHING))
        self.assertEqual(self.rows()[0].unconfirmed, 0)

    def test_three_hand_outs_nobody_confirmed_stop_it_until_it_is_saved_again(self):
        self.save()
        job_id = self.job()
        for _ in range(google_password.MOST_UNCONFIRMED):
            self.assertEqual(self.ask(job_id)[1]["password"], PASSWORD)
        self.assertEqual(self.ask(job_id), (200, NOTHING))
        self.assertEqual(self.state(), "refused")
        self.save()
        self.assertEqual((self.state(), self.ask(job_id)[1]["password"]), ("saved", PASSWORD))

    def test_accepted_starts_the_count_again_and_refused_stops_it(self):
        self.save()
        job_id = self.job()
        for _ in range(google_password.MOST_UNCONFIRMED * 2):
            saved = self.ask(job_id)[1]["saved"]
            self.assertEqual(self.settle(job_id, saved, "accepted"), (200, {"job": None}))
        self.assertEqual(self.rows()[0].unconfirmed, 0)
        saved = self.ask(job_id)[1]["saved"]
        self.settle(job_id, saved, "refused")
        self.settle(job_id, saved, "refused")
        self.assertEqual((self.state(), self.ask(job_id)), ("refused", (200, NOTHING)))
        self.settle(job_id, saved, "accepted")
        self.assertEqual(self.state(), "refused", "a late answer never un-refuses it")
        self.assertEqual([kind for kind, _, _ in self.kinds()], ["google_password_saved", "google_password_refused"])

    def test_an_outcome_for_a_password_replaced_since_changes_nothing(self):
        self.save()
        job_id = self.job()
        saved = self.ask(job_id)[1]["saved"]
        self.save(OTHER)
        self.settle(job_id, saved, "refused")
        self.assertEqual((self.state(), self.ask(job_id)[1]["password"]), ("saved", OTHER))
        self.patch({"google_password": None})
        self.assertEqual(self.settle(job_id, saved, "accepted")[0], 200)

    def test_an_outcome_that_is_not_one_is_refused(self):
        self.save()
        job_id = self.job()
        for body in ({}, {"saved": 1.0}, {"saved": 1.0, "outcome": "maybe"}, {"saved": True, "outcome": "refused"}, {"saved": "1", "outcome": "refused"}, {"outcome": "refused"}):
            with self.subTest(body=body):
                self.assertEqual(self.worker(f"/internal/browser/jobs/{job_id}/password-outcome", body)[0], 400)
        self.assertEqual(self.state(), "saved")


class OneModuleUnsealsTests(unittest.TestCase):
    def test_only_the_password_module_reaches_the_sealed_password(self):
        reads, calls, keys = set(), set(), set()
        for path in [*(ROOT / "darkroom").rglob("*.py"), ROOT / "run.py", *(ROOT / "tools").rglob("*.py")]:
            name = path.relative_to(ROOT).as_posix()
            for node in ast.walk(ast.parse(path.read_text())):
                if ((isinstance(node, ast.Name | ast.Attribute) and (getattr(node, "id", None) or getattr(node, "attr", None)) in ("GooglePassword", "password_sealed"))
                        or (isinstance(node, ast.ImportFrom) and any(alias.name in ("GooglePassword", "*") for alias in node.names))
                        or (isinstance(node, ast.Constant) and node.value in ("google_passwords", "password_sealed"))):
                    reads.add(name)
                if isinstance(node, ast.Attribute) and node.attr in ("hand_out", "unsealed", "sealing_key"):
                    calls.add(name)
                if isinstance(node, ast.ImportFrom) and any(alias.name == "share_key" for alias in node.names):
                    keys.add(name)
        self.assertEqual(reads, {"darkroom/domain/google_password.py", "darkroom/storage/models.py", "darkroom/storage/secret_key.py", "darkroom/storage/migrations/versions/0097_google_passwords.py"})
        self.assertEqual(calls, {"darkroom/server/api/browser_internal.py"})
        self.assertEqual(keys, {"darkroom/domain/google_password.py"})


if __name__ == "__main__":
    unittest.main()
