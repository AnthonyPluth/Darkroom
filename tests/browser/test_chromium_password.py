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
from urllib.parse import parse_qs, quote

from darkroom_browser import capture, launch, live, policy, saved_answer
from darkroom_browser.context import JobContext, NotTyped, PartClick
from darkroom_browser.jobs import REGISTRY, session
from tests.browser.scripted import Reporter
from tests.browser.takeout_pages import COMPLETED_ID, archive, download_href
from tests.browser.test_chromium_downloads import GOOGLES_DOWNLOAD_HOST, NAMES, PART_1, REQUIRED, TAKEOUT, ZIP, ChromiumWorld
from tests.browser.test_classify import SIGNED_IN

ACCOUNTS = "accounts.google.com"
OTHER_HOST = "accounts.example.test"
EMAIL = "jo@example.test"
RIGHT = 'made-up "canary" <right> &é'
WRONG = "made-up-canary-wrong"
PROMPT = "/v3/signin/challenge/pwd"
TO_TAKEOUT = "continue=https%3A%2F%2Ftakeout.google.com%2F"
PROMPT_URL = f"https://{ACCOUNTS}{PROMPT}?{TO_TAKEOUT}"
FORM = """<form method="post" action="/v3/signin/challenge/pwd?continue=https%3A%2F%2Ftakeout.google.com%2F"><input type="email" name="identifier" value="{email}" style="display:none">
<input type="password" name="Passwd" id="secret" {extra}><input type="checkbox" id="show"><button type="button">Try another way</button></form>
<script>
const secret = document.getElementById("secret");
secret.addEventListener("input", () => secret.setAttribute("data-initial-value", secret.value));
secret.addEventListener("keydown", (event) => {{ if (event.key === "Enter") {{ event.preventDefault(); secret.form.submit(); }} }});
document.getElementById("show").addEventListener("change", (event) => {{ secret.type = event.target.checked ? "text" : "password"; }});
</script>"""
STAYS = FORM.replace("secret.form.submit();", "")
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
        self.locked = self.browser.may_type
        if REQUIRED:
            self.assertTrue(self.locked, "the image's own policy has to be in force, or nothing is ever typed there")
        self.browser.may_type = True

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

    def click_a_link_to(self, address, attributes=""):
        self.browser.page.evaluate("link => { document.body.innerHTML = link; }", f'<a id="part" target="_blank" {attributes} href="{address}">a part</a>')
        with self.assertRaises(live.AskedInstead):
            self.browser.start_download("#part", PartClick("#part", PART_1, 1))
        self.browser.open_pages()[-1].wait_for_load_state()

    def test_a_prompt_in_the_tab_its_own_click_opened_is_found(self):
        for attributes in ("", 'rel="opener"', 'rel="noopener noreferrer"'):
            with self.subTest(attributes=attributes):
                SignInStandIn.typed = []
                self.browser.goto(f"https://{TAKEOUT}/")
                self.click_a_link_to(PROMPT_URL, attributes)
                ctx, _ = self.job(RIGHT)
                self.assertFalse(saved_answer.answer(ctx, self.browser, own_tab=True))
                self.assertTrue(saved_answer.answer(ctx, self.browser))
                self.assertEqual(SignInStandIn.typed, [RIGHT])

    def test_a_prompt_in_a_tab_a_person_opened_is_left_to_them(self):
        def by_hand():
            self.browser.context.new_page().goto(PROMPT_URL)

        def from_the_jobs_own_page():
            with self.browser.context.expect_page():
                self.browser.page.evaluate("address => { window.open(address); }", PROMPT_URL)

        for opens in (by_hand, from_the_jobs_own_page):
            with self.subTest(opens.__name__):
                opens()
                self.browser.open_pages()[-1].wait_for_load_state()
                ctx, reporter = self.job(RIGHT)
                self.assertFalse(saved_answer.answer(ctx, self.browser))
                self.assertEqual((SignInStandIn.typed, reporter.posts), ([], []))
                self.assertEqual(ctx.prompts.left_because, "other_tab")

    def test_a_sign_in_for_another_google_service_is_left_to_the_person(self):
        base = f"https://{ACCOUNTS}{PROMPT}"
        for query in ("", "?continue=https%3A%2F%2Fmyaccount.google.com%2Fsecurity", f"?{TO_TAKEOUT}&continue=https%3A%2F%2Fmyaccount.google.com%2F", f"#{TO_TAKEOUT}"):
            with self.subTest(query=query):
                self.browser.goto("about:blank")
                self.browser.goto(base + query)
                ctx, reporter = self.job(RIGHT)
                self.assertFalse(saved_answer.answer(ctx, self.browser, own_tab=True))
                self.assertEqual((SignInStandIn.typed, reporter.posts), ([], []))
        self.browser.goto(PROMPT_URL)
        found = self.browser.empty_prompt(EMAIL, True)
        self.browser.page.evaluate("() => history.replaceState(null, '', '?continue=https%3A%2F%2Fmyaccount.google.com%2F')")
        with mock.patch.object(self.browser, "empty_prompt", return_value=found):
            self.assertFalse(self.browser.answer_prompt(EMAIL, True, RIGHT), "the address is read again right before it types")
        self.assertEqual((SignInStandIn.typed, self.held()), ([], ""))

    def shown_as(self):
        return self.browser.page.evaluate("() => document.querySelector('[name=Passwd]').type")

    def test_show_password_shows_nothing_while_it_is_there_and_an_empty_field_after(self):
        SignInStandIn.page = prompt(form=STAYS)
        self.browser.goto(PROMPT_URL)
        ctx, _ = self.job(WRONG)
        original, seen = ctx.sleep, []

        def sleep(seconds):
            self.browser.page.click("#show")
            original(seconds)
            seen.append((self.held(), self.shown_as()))

        ctx.sleep = sleep
        with mock.patch.object(saved_answer, "GONE_SECONDS", 3.0):
            self.assertFalse(saved_answer.answer(ctx, self.browser, own_tab=True))
        self.assertGreater(len(seen), 1)
        self.assertEqual(set(seen), {(WRONG, "password")})
        self.assertEqual(self.held(), "")
        self.assertNotIn(WRONG, self.browser.content())
        self.browser.page.uncheck("#show")
        self.browser.page.check("#show")
        self.assertEqual((self.held(), self.shown_as()), ("", "text"), "the control is the person's again once the field is empty")
        self.assertEqual(self.undone_and_redone(), {""})

    def undone_and_redone(self):
        self.browser.page.click("#secret")
        found = set()
        for keys in ("Control+z", "Control+z", "Control+y", "Control+Shift+z", "Control+Shift+z", "Control+z"):
            self.browser.page.keyboard.press(keys)
            found.add(self.held())
        return found

    def test_a_field_google_takes_off_the_page_and_puts_back_is_empty(self):
        SignInStandIn.page = prompt(form=STAYS)
        self.browser.goto(PROMPT_URL)
        self.assertTrue(self.browser.answer_prompt(EMAIL, True, WRONG))
        self.browser.page.evaluate("() => { window.kept = document.querySelector('[name=Passwd]'); window.form = kept.parentElement; kept.remove(); }")
        self.assertFalse(self.browser.prompt_there())
        self.browser.take_back()
        self.browser.page.evaluate("() => { form.append(kept); }")
        self.assertEqual((self.held(), self.undone_and_redone()), ("", {""}))

    def test_leaving_the_page_empties_the_field(self):
        SignInStandIn.page = prompt(form=STAYS)
        self.browser.goto(PROMPT_URL)
        self.assertTrue(self.browser.answer_prompt(EMAIL, True, WRONG))
        self.assertEqual(self.held(), WRONG)
        self.browser.page.evaluate("() => { window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true })); }")
        self.assertEqual((self.held(), self.undone_and_redone()), ("", {""}))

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

    def test_the_browser_keeps_its_offer_to_save_passwords_off(self):
        if self.locked:
            with self.assertRaisesRegex(Exception, policy.REFUSED):
                self.browser.goto("chrome://settings/")
        else:
            self.browser.goto("chrome://settings/")
        for name in () if self.locked else ("credentials_enable_service", "credentials_enable_autosignin"):
            with self.subTest(name):
                self.assertIs(self.browser.page.evaluate("name => new Promise((done) => chrome.settingsPrivate.getPref(name, (found) => done(found.value)))", name), False)
        kept = json.loads((self.root / "_browser" / "3" / "profile" / launch.PREFERENCES).read_text())
        self.assertFalse(kept["profile"]["password_manager_enabled"])


PART_LINK = download_href(COMPLETED_ID, 0).replace("&amp;", "&")
ARCHIVE_PAGE = archive(sizes=(len(ZIP),)).replace("</head>", "<style>a[jsname] { display: block; width: 80px; height: 20px; }</style></head>")
ASKS_FIRST = f"https://{ACCOUNTS}{PROMPT}?continue={quote(PART_LINK, safe='')}"
PASSES_THROUGH = f"<html><body><p>One moment</p><script>setTimeout(() => {{ location.href = {json.dumps(PART_LINK)}; }}, 2500);</script></body></html>"


class AsksBeforeAPart(SignInStandIn):
    clicks: ClassVar[int] = 0
    open_to_all: ClassVar[bool] = False

    def do_GET(self):
        host, path = self.headers.get("Host", ""), self.path.partition("?")[0]
        if host == TAKEOUT and path == f"/manage/archive/{COMPLETED_ID}":
            self.answer(200, ARCHIVE_PAGE)
        elif host == TAKEOUT and path == "/takeout/download":
            AsksBeforeAPart.clicks += 1
            self.send_away(f"https://{GOOGLES_DOWNLOAD_HOST}/download/{NAMES[1]}?{self.path.partition('?')[2]}" if self.open_to_all or RIGHT in self.typed else ASKS_FIRST)
        elif host == GOOGLES_DOWNLOAD_HOST:
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{NAMES[1]}"')
            self.send_header("Content-Length", str(len(ZIP)))
            self.end_headers()
            self.wfile.write(ZIP)
        else:
            super().do_GET()

    def send_away(self, address):
        super().send_away(PART_LINK if address == f"https://{TAKEOUT}/" else address)


class PartReporter(Reporter):
    def __init__(self):
        super().__init__()
        self.told = []

    def download_plan(self, job_id):
        return {"export_id": 1, "google_id": COMPLETED_ID, "person": "jo", "folder": "export-1", "part_count": 1, "parts": [{"number": 1, "status": "pending", "bytes": len(ZIP), "filename": None}]}

    def part(self, job_id, number, body):
        self.told.append(body.get("reason", body["event"]))
        return {"allowed": True, "gave_up": False, "part": {"attempts": 1, "downloads_used": 1}}


class ChromiumPartPromptTests(ChromiumWorld):
    handler = AsksBeforeAPart
    hosts = (TAKEOUT, ACCOUNTS, GOOGLES_DOWNLOAD_HOST)

    def setUp(self):
        AsksBeforeAPart.page, AsksBeforeAPart.typed = prompt(), []
        AsksBeforeAPart.signed_out, AsksBeforeAPart.slow_seconds = False, 0.0
        AsksBeforeAPart.clicks, AsksBeforeAPart.open_to_all = 0, False
        super().setUp()
        self.short_wait.stop()
        self.addCleanup(self.short_wait.start)
        self.browser.may_type = True
        (self.root / "_inbox" / "jo" / "export-1").mkdir(parents=True)
        self.reporter = PartReporter()

    def download(self, sleep=None):
        def pause(seconds):
            self.browser.page.wait_for_timeout(min(seconds, 0.5) * 1000)
            if sleep is not None:
                sleep()

        ctx = JobContext(7, "download", "3", {"email": EMAIL, "export_id": 1}, self.root, self.reporter, lambda profile: self.browser, threading.Event(), None, pause, time.monotonic, time.time)
        began = time.monotonic()
        with mock.patch.object(saved_answer, "GONE_SECONDS", 5.0), mock.patch.object(saved_answer, "MOVED_ON_SECONDS", 2.0):
            REGISTRY["download"](ctx)
        self.assertEqual([path.name for path in (self.root / "_inbox" / "jo" / "export-1").iterdir()], [NAMES[1]])
        return time.monotonic() - began

    def test_a_prompt_that_comes_instead_of_the_part_is_answered_at_once_and_the_part_it_lets_through_is_kept(self):
        self.reporter.handed = [{"password": RIGHT, "saved": 5.0}]
        took = self.download()
        self.assertEqual((AsksBeforeAPart.typed, self.reporter.kinds("waiting")), ([RIGHT], []))
        self.assertEqual(self.reporter.posts, [("password", {}), ("password-outcome", {"saved": 5.0, "outcome": "accepted"})])
        self.assertEqual((self.reporter.told.count("clicked"), self.reporter.told[-1]), (1, "done"))
        self.assertLess(took, 25, "it does not wait 30 seconds for a download before it looks")

    def test_a_person_who_answers_the_prompt_is_asked_soon_and_the_part_is_not_clicked_again(self):
        def by_hand():
            if self.reporter.kinds("waiting") and not AsksBeforeAPart.typed:
                self.browser.page.fill("#secret", RIGHT)
                self.browser.page.press("#secret", "Enter")

        took = self.download(by_hand)
        self.assertEqual((AsksBeforeAPart.typed, self.reporter.kinds("waiting")), ([RIGHT], ["verify"]))
        self.assertEqual((self.reporter.told.count("clicked"), self.reporter.told[-1]), (1, "done"))
        self.assertLess(took, 25)

    def test_a_page_of_googles_that_only_passes_through_does_not_end_the_wait(self):
        AsksBeforeAPart.page = PASSES_THROUGH
        original = AsksBeforeAPart.send_away

        def opens_after(stand_in, address):
            original(stand_in, address)
            AsksBeforeAPart.open_to_all = True

        with mock.patch.object(AsksBeforeAPart, "send_away", opens_after):
            self.download()
        self.assertEqual((self.reporter.kinds("waiting"), self.reporter.told.count("clicked"), self.reporter.told.count("prompted")), ([], 1, 0))


if __name__ == "__main__":
    unittest.main()
