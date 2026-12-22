import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import ClassVar
from unittest import mock
from urllib.parse import parse_qs

from darkroom_browser import capture, launch, live, saved_answer
from darkroom_browser.context import JobContext, NotTyped
from darkroom_browser.jobs import session
from tests.browser.scripted import Reporter
from tests.browser.test_chromium_downloads import TAKEOUT, ChromiumWorld
from tests.browser.test_classify import SIGNED_IN

ACCOUNTS = "accounts.google.com"
OTHER_HOST = "accounts.example.test"
EMAIL = "jo@example.test"
RIGHT = 'made-up "canary" <right> &é'
WRONG = "made-up-canary-wrong"
PROMPT = "/v3/signin/challenge/pwd"
PROMPT_URL = f"https://{ACCOUNTS}{PROMPT}"
FORM = """<form method="post" action="/v3/signin/challenge/pwd"><input type="email" name="identifier" value="{email}" style="display:none">
<input type="password" name="Passwd" id="secret" {extra}><input type="checkbox" id="show"><button type="button">Try another way</button></form>
<script>
const secret = document.getElementById("secret");
secret.addEventListener("input", () => secret.setAttribute("data-initial-value", secret.value));
secret.addEventListener("keydown", (event) => {{ if (event.key === "Enter") {{ event.preventDefault(); secret.form.submit(); }} }});
document.getElementById("show").addEventListener("change", (event) => {{ secret.type = event.target.checked ? "text" : "password"; }});
</script>"""
WORDS = '<div data-identifier="{email}"><span>{email}</span></div>'


def prompt(email=EMAIL, extra="", after="", form=FORM):
    return f"<html><head><title>Google Accounts</title></head><body><h1>Welcome</h1>{WORDS.format(email=email)}{form.format(email=email, extra=extra)}{after}</body></html>"


class SignInStandIn(BaseHTTPRequestHandler):
    page: ClassVar[str] = ""
    typed: ClassVar[list[str]] = []
    signed_out: ClassVar[bool] = False
    slow_seconds: ClassVar[float] = 0.0

    def do_GET(self):
        host = self.headers.get("Host", "")
        if host == TAKEOUT and self.signed_out and RIGHT not in self.typed:
            self.send_away(PROMPT_URL)
            return
        page = SIGNED_IN if host == TAKEOUT else type(self).page if self.path.startswith(PROMPT) else None
        self.answer(200 if page is not None else 404, page or "")

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        typed = parse_qs(body, keep_blank_values=True)["Passwd"][0]
        type(self).typed.append(typed)
        if typed == RIGHT:
            self.send_away(f"https://{TAKEOUT}/")
        else:
            again = prompt(after="<p>Wrong password. Try again.</p>")
            if type(self).slow_seconds:
                self.answer_slowly(again)
            else:
                self.answer(200, again)

    def answer_slowly(self, page):
        head, body = b"<!doctype html><html><head><title>Google Accounts</title></head>", page.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(head) + 2048 + len(body)))
        self.end_headers()
        self.wfile.write(head + b" " * 2048)
        self.wfile.flush()
        time.sleep(type(self).slow_seconds)
        self.wfile.write(body)

    def send_away(self, address):
        self.send_response(302)
        self.send_header("Location", address)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def answer(self, status, page):
        body = page.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        return None


class ChromiumPasswordTests(ChromiumWorld):
    handler = SignInStandIn
    hosts = (TAKEOUT, ACCOUNTS, OTHER_HOST)

    def setUp(self):
        SignInStandIn.page = prompt()
        SignInStandIn.typed = []
        SignInStandIn.signed_out = False
        SignInStandIn.slow_seconds = 0.0
        super().setUp()

    def job(self, *passwords):
        reporter = Reporter()
        reporter.handed = [{"password": password, "saved": 5.0} for password in passwords]
        return JobContext(7, "connect", "3", {"email": EMAIL}, self.root, reporter, lambda profile: self.browser, threading.Event(), None,
                          lambda seconds: self.browser.page.wait_for_timeout(min(seconds, 0.5) * 1000), time.monotonic, time.time), reporter

    @contextlib.contextmanager
    def quiet_about(self, secret):
        with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()) as out:
            yield
        self.assertNotIn(secret, err.getvalue() + out.getvalue())
        self.assertNotIn(json.dumps(secret)[1:-1], err.getvalue() + out.getvalue())

    def held(self):
        return self.browser.page.evaluate("() => document.querySelector('[name=Passwd]').value")

    def test_the_right_password_is_typed_exactly_once_and_the_person_is_never_asked(self):
        SignInStandIn.signed_out = True
        ctx, reporter = self.job(RIGHT)
        with self.quiet_about(RIGHT):
            self.assertTrue(session.ensure_signed_in(ctx, self.browser))
        self.assertEqual((SignInStandIn.typed, reporter.events), ([RIGHT], []))
        self.assertEqual([path for path, _ in reporter.posts], ["password", "password-outcome"])
        self.assertEqual(reporter.posts[1][1]["outcome"], "accepted")

    def test_a_wrong_password_is_typed_once_reported_and_left_nowhere_on_the_page(self):
        self.browser.goto(PROMPT_URL)
        ctx, reporter = self.job(WRONG, WRONG)
        with self.quiet_about(WRONG), mock.patch.object(saved_answer, "GONE_SECONDS", 4.0):
            self.assertFalse(saved_answer.answer(ctx, self.browser, own_tab=True))
            self.assertFalse(saved_answer.answer(ctx, self.browser, own_tab=True))
        self.assertEqual((SignInStandIn.typed, self.held()), ([WRONG], ""))
        self.assertEqual(reporter.posts[1:], [("password-outcome", {"saved": 5.0, "outcome": "refused"})])

    def test_a_wrong_password_whose_page_comes_back_slowly_is_not_taken_for_accepted(self):
        SignInStandIn.slow_seconds = 4.0
        self.browser.goto(PROMPT_URL)
        ctx, reporter = self.job(WRONG)
        with mock.patch.object(saved_answer, "GONE_SECONDS", 7.0):
            self.assertFalse(saved_answer.answer(ctx, self.browser, own_tab=True))
        self.assertEqual((SignInStandIn.typed, reporter.posts[1][1]["outcome"]), ([WRONG], "refused"))

    def test_a_prompt_in_a_new_tab_is_found(self):
        with self.browser.page.context.expect_page():
            self.browser.page.evaluate("address => { window.open(address); }", PROMPT_URL)
        self.browser.open_pages()[-1].wait_for_load_state()
        ctx, _ = self.job(RIGHT)
        self.assertFalse(saved_answer.answer(ctx, self.browser, own_tab=True))
        self.assertTrue(saved_answer.answer(ctx, self.browser))
        self.assertEqual(SignInStandIn.typed, [RIGHT])

    def test_nothing_is_typed_on_any_other_page(self):
        framed = f'<iframe src="{PROMPT_URL}?framed" width="400" height="300"></iframe>'
        cases = {
            "another host": (f"https://{OTHER_HOST}{PROMPT}", prompt()), "another account": (PROMPT_URL, prompt("sam@example.test")),
            "a second account on the page": (PROMPT_URL, prompt(after="<p>sam@example.test</p>")), "no account": (PROMPT_URL, prompt("")),
            "someone is typing": (PROMPT_URL, prompt(extra='value="x"')), "a disabled field": (PROMPT_URL, prompt(extra="disabled")),
            "a hidden field": (PROMPT_URL, prompt(extra='style="display:none"')), "a new password beside it": (PROMPT_URL, prompt(after='<input type="password" name="ConfirmPasswd">')),
            "a code": (PROMPT_URL, prompt(form='<input type="tel" name="totpPin">')), "a field of another name": (PROMPT_URL, prompt(form='<input type="password" name="pin">')),
            "the prompt inside a frame": (PROMPT_URL, prompt(form=framed)),
        }
        for label, (address, page) in cases.items():
            with self.subTest(label):
                SignInStandIn.page = page
                self.browser.goto(address)
                self.assertFalse(self.browser.prompt_ready(EMAIL, True))
                self.assertFalse(self.browser.answer_prompt(EMAIL, True, RIGHT))
        self.assertEqual(SignInStandIn.typed, [])

    def test_a_field_that_goes_away_while_it_types_raises_only_fixed_words(self):
        self.browser.goto(PROMPT_URL)
        page, field = self.browser.empty_prompt(EMAIL, True)
        page.evaluate("() => { document.querySelector('[name=Passwd]').disabled = true; }")
        with mock.patch.object(self.browser, "empty_prompt", return_value=(page, field)), mock.patch.object(live, "TYPING_TIMEOUT_MS", 300), self.assertRaises(NotTyped) as raised:
            self.browser.answer_prompt(EMAIL, True, WRONG)
        self.assertEqual((str(raised.exception), raised.exception.__context__, raised.exception.__cause__), (live.NOT_TYPED, None, None))

    def test_a_failure_capture_holds_no_password_even_when_it_is_shown_as_text(self):
        self.browser.goto(PROMPT_URL)
        self.browser.page.fill("#secret", WRONG)
        self.browser.page.check("#show")
        self.browser.page.evaluate("() => document.activeElement.blur()")
        self.assertIn(WRONG, self.browser.content(), "the stand-in mirrors the value into the page, as Google does")
        with tempfile.TemporaryDirectory() as folder:
            captured = capture.capture(self.browser, Path(folder) / "failure")
            self.assertNotIn(WRONG, (captured.folder / "page.html").read_text())
            with_text = (captured.folder / "screenshot.png").read_bytes()
            self.browser.page.fill("#secret", "i")
            self.browser.page.evaluate("() => document.activeElement.blur()")
            capture.capture(self.browser, Path(folder) / "failure")
            self.assertEqual((captured.folder / "screenshot.png").read_bytes(), with_text, "the picture is the same whatever the field holds")
        self.browser.take_back(WRONG)

    def test_the_browser_keeps_its_offer_to_save_passwords_off(self):
        self.browser.goto("chrome://settings/")
        for name in ("credentials_enable_service", "credentials_enable_autosignin"):
            with self.subTest(name):
                self.assertIs(self.browser.page.evaluate("name => new Promise((done) => chrome.settingsPrivate.getPref(name, (found) => done(found.value)))", name), False)
        kept = json.loads((self.root / "_browser" / "3" / "profile" / launch.PREFERENCES).read_text())
        self.assertFalse(kept["profile"]["password_manager_enabled"])


if __name__ == "__main__":
    unittest.main()
