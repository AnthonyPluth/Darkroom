import json
import tempfile
import unittest
from pathlib import Path
from typing import get_args
from unittest import mock

from sqlalchemy import select

from darkroom.storage import db
from darkroom.storage.models import Alert
from darkroom_browser import capture, launch, live, runner, saved_answer
from darkroom_browser.context import Cancelled, LeaseLost, LeftBecause, Look, NotTyped, Refused, Unreachable
from darkroom_browser.jobs import session
from darkroom_browser.jobs.connect import connect
from darkroom_browser.pages import takeout
from tests.browser.scripted import NoPrompt, Reporter, ScriptedBrowser, context_for
from tests.browser.test_classify import SIGNED_IN
from tests.browser.test_download import DomainReporter
from tests.browser.test_stagger import StaggerBrowser, StaggerWorld
from tests.privacy import no_leaks

CANARY = "made-up-google-canary-0123"
WRONG = "made-up-wrong-canary-0123"
EMAIL = "jo@example.test"
TO_TAKEOUT = "continue=https%3A%2F%2Ftakeout.google.com%2F"
SIGN_IN = f"https://accounts.google.com/v3/signin/challenge/pwd?TL=x&{TO_TAKEOUT}"
PROMPT = f'<html><head><title>Google Accounts</title></head><body><h1>Welcome</h1><div data-identifier="{EMAIL}">{EMAIL}</div><p>Enter your password</p><input type="password" name="Passwd"></body></html>'
CODE = "<html><head><title>Google Accounts</title></head><body><h1>2-Step Verification</h1><p>Check your phone</p></body></html>"
PASSWORD, CODES, IN = "password", "code", "in"
PAGES = {PASSWORD: (SIGN_IN, PROMPT), CODES: ("https://accounts.google.com/v3/signin/challenge/dp", CODE), IN: ("https://takeout.google.com/", SIGNED_IN)}


def handed(password=CANARY, saved=5.0):
    return {"password": password, "saved": saved}


class GoogleAsking(NoPrompt):
    def google(self, *stages, right=CANARY, typing=None):
        self.stages = list(stages)
        self.right = right
        self.typing = typing
        self.answers = []
        self.taken_back = 0
        self.own_tabs = []

    @property
    def stage(self):
        return self.stages[0]

    def prompt_ready(self, email, own_tab):
        self.own_tabs.append(own_tab)
        return bool(self.stages) and self.stage == PASSWORD and email == EMAIL

    def answer_prompt(self, email, own_tab, text):
        self.answers.append(text)
        if self.typing is not None:
            raise self.typing
        if text == self.right:
            self.stages.pop(0)
        return True

    def prompt_there(self):
        return bool(self.stages) and self.stage == PASSWORD

    def take_back(self):
        self.taken_back += 1


class SignInBrowser(GoogleAsking, ScriptedBrowser):
    def __init__(self, *stages, **google):
        super().__init__([])
        self.google(*stages, **google)

    def current_url(self):
        return PAGES[self.stage][0]

    def content(self):
        return PAGES[self.stage][1]

    def tabs(self):
        return [Look(self.current_url(), self.content(), True)]


def signing_in(browser, *replies):
    ctx, clock, reporter = context_for(browser)
    reporter.handed = list(replies)
    return ctx, clock, reporter


def moves_on_after(ctx, browser, sleeps):
    original, count = ctx.sleep, []

    def sleep(seconds):
        original(seconds)
        count.append(seconds)
        if len(count) == sleeps:
            browser.stages.pop(0)

    ctx.sleep = sleep


class SignInTests(unittest.TestCase):
    def test_the_right_password_signs_in_without_waiting_for_anyone(self):
        browser = SignInBrowser(PASSWORD, IN)
        ctx, _, reporter = signing_in(browser, handed())
        with no_leaks(self, CANARY):
            self.assertTrue(session.ensure_signed_in(ctx, browser))
        self.assertEqual((browser.answers, browser.taken_back, reporter.events), ([CANARY], 1, []))
        self.assertEqual(reporter.posts, [("password", {}), ("password-outcome", {"saved": 5.0, "outcome": "accepted"})])
        self.assertEqual(set(browser.own_tabs), {True})

    def test_a_prompt_left_to_the_person_is_reported_with_a_fixed_word_for_why(self):
        asked_again, others = SignInBrowser(PASSWORD, IN, right="something else"), SignInBrowser(PASSWORD, IN)
        asked_again.prompt_there = lambda: False
        others.prompt_ready, others.not_ready = lambda email, own_tab: False, "other_account"
        for word, browser, replies in (
            ("other_account", others, [handed()]), ("nothing_handed", SignInBrowser(PASSWORD, IN), []), ("refused", SignInBrowser(PASSWORD, IN, right="something else"), [handed(WRONG)]),
            ("outcome_unknown", SignInBrowser(PASSWORD, IN, typing=NotTyped("fixed words")), [handed()]), ("asked_again", asked_again, [handed(), handed()]),
        ):
            with self.subTest(word), no_leaks(self, CANARY, WRONG, EMAIL):
                ctx, _, reporter = signing_in(browser, *replies)
                moves_on_after(ctx, browser, 60)
                self.assertEqual(connect(ctx), {"session_state": "ok"})
                self.assertEqual((reporter.kinds("waiting"), reporter.left_because), (["verify"], [word]))
                self.assertIn(word, get_args(LeftBecause))

    def test_a_prompt_that_changed_before_it_was_typed_into_is_reported_with_what_changed(self):
        browser = SignInBrowser(PASSWORD, IN)
        ctx, _, reporter = signing_in(browser, handed())
        browser.not_ready = "field_not_ready"
        browser.answer_prompt = lambda email, own_tab, text: False
        moves_on_after(ctx, browser, 4)
        connect(ctx)
        self.assertEqual(reporter.left_because, ["field_not_ready"])

    def test_the_wrong_account_is_reported_without_a_word_about_a_prompt(self):
        browser = SignInBrowser(PASSWORD, IN)
        ctx, _, reporter = signing_in(browser)
        states = iter([takeout.SIGN_IN_NEEDED, session.WRONG_ACCOUNT, takeout.SIGNED_IN])
        with mock.patch.object(session, "read_state", lambda *seen: next(states)):
            session.ensure_signed_in(ctx, browser)
        self.assertEqual((reporter.kinds("waiting"), reporter.left_because), (["sign_in", "wrong_account"], ["nothing_handed", ""]))

    def test_a_code_after_the_password_goes_to_the_person(self):
        browser = SignInBrowser(PASSWORD, CODES, IN)
        ctx, _, reporter = signing_in(browser, handed())
        moves_on_after(ctx, browser, 20)
        self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual((browser.answers, reporter.events), ([CANARY], [("waiting", "verify"), ("on_screen", "7"), ("progress", "signed in")]))

    def test_a_person_who_gets_as_far_as_the_password_prompt_finds_it_answered(self):
        browser = SignInBrowser(CODES, PASSWORD, IN)
        ctx, _, reporter = signing_in(browser, handed())
        moves_on_after(ctx, browser, 3)
        self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual((browser.answers, reporter.kinds("waiting")), ([CANARY], ["verify"]))

    def test_a_refused_password_is_taken_back_never_typed_again_and_goes_to_the_person(self):
        browser = SignInBrowser(PASSWORD, IN, right="something else")
        ctx, _, reporter = signing_in(browser, handed(WRONG), handed(WRONG), handed(WRONG))
        moves_on_after(ctx, browser, 60)
        with no_leaks(self, WRONG):
            self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual((browser.answers, browser.taken_back), ([WRONG], 1))
        self.assertEqual(reporter.posts, [("password", {}), ("password-outcome", {"saved": 5.0, "outcome": "refused"})])
        self.assertEqual(reporter.kinds("waiting"), ["verify"])

    def test_with_nothing_saved_it_asks_once_for_each_prompt_and_waits_as_before(self):
        browser = SignInBrowser(PASSWORD, CODES, PASSWORD, IN)
        ctx, _, reporter = signing_in(browser)
        steps = iter((4, 8, 12))
        count, due = [], [next(steps)]
        original = ctx.sleep

        def sleep(seconds):
            original(seconds)
            count.append(seconds)
            if len(count) == due[0]:
                browser.stages.pop(0)
                due[0] = next(steps, None)

        ctx.sleep = sleep
        self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual((browser.answers, reporter.posts, reporter.kinds("waiting")), ([], [("password", {})] * 2, ["verify"]))
        self.assertEqual(set(count[1:]), {session.POLL_SECONDS}, "once it has reported, it looks every 5 seconds")

    def test_a_prompt_that_comes_back_within_two_minutes_is_left_to_the_person_for_good(self):
        browser = SignInBrowser(PASSWORD, IN)
        ctx, clock, reporter = signing_in(browser, handed(), handed())
        self.assertTrue(saved_answer.answer(ctx, browser))
        browser.stages = [PASSWORD, IN]
        clock.now += saved_answer.TOO_SOON_SECONDS - 60
        self.assertFalse(saved_answer.answer(ctx, browser))
        clock.now += 100 * saved_answer.TOO_SOON_SECONDS
        self.assertFalse(saved_answer.answer(ctx, browser))
        self.assertEqual((browser.answers, len(reporter.handed)), ([CANARY], 1))

    def test_a_later_prompt_in_the_same_job_is_answered_again(self):
        browser = SignInBrowser(PASSWORD, IN)
        ctx, clock, _ = signing_in(browser, handed(), handed())
        self.assertTrue(saved_answer.answer(ctx, browser))
        browser.stages = [PASSWORD, IN]
        clock.now += saved_answer.TOO_SOON_SECONDS
        self.assertTrue(saved_answer.answer(ctx, browser))
        self.assertEqual(browser.answers, [CANARY, CANARY])

    def test_a_job_without_an_address_types_nothing(self):
        browser = SignInBrowser(PASSWORD, IN)
        ctx, _, reporter = context_for(browser, email=None)
        self.assertFalse(saved_answer.answer(ctx, browser))
        self.assertEqual((browser.own_tabs, reporter.posts), ([], []))

    def test_a_page_that_changed_since_it_was_read_gets_nothing_typed(self):
        browser = SignInBrowser(PASSWORD, IN)
        ctx, _, reporter = signing_in(browser, handed())
        with mock.patch.object(browser, "answer_prompt", return_value=False):
            self.assertFalse(saved_answer.answer(ctx, browser))
        self.assertEqual(reporter.posts, [("password", {})])
        self.assertFalse(ctx.prompts.left_to_the_person)

    def test_typing_that_fails_or_a_page_that_cannot_be_read_leaves_the_outcome_open_and_the_rest_to_the_person(self):
        for label, change in (("typing failed", {"typing": NotTyped("fixed words")}), ("unreadable", {})):
            with self.subTest(label), no_leaks(self, CANARY):
                browser = SignInBrowser(PASSWORD, IN, **change)
                ctx, _, reporter = signing_in(browser, handed(), handed())
                with mock.patch.object(browser, "prompt_there", return_value=None):
                    self.assertFalse(saved_answer.answer(ctx, browser))
                self.assertFalse(saved_answer.answer(ctx, browser))
                self.assertEqual((browser.answers, browser.taken_back, reporter.posts), ([CANARY], 1, [("password", {})]))

    def test_darkroom_out_of_reach_leaves_it_to_the_person_and_a_lost_lease_ends_the_job(self):
        for error in (Unreachable("TimeoutError"), Refused(500, CANARY), json.JSONDecodeError("bad", CANARY, 0)):
            with self.subTest(type(error).__name__), no_leaks(self, CANARY):
                browser = SignInBrowser(PASSWORD, IN)
                ctx, _, reporter = signing_in(browser)
                with mock.patch.object(reporter, "post", side_effect=error):
                    self.assertFalse(saved_answer.answer(ctx, browser))
                    saved_answer.tell_darkroom(ctx, 5.0, "refused")
                self.assertEqual(browser.answers, [])
        ctx, _, reporter = signing_in(SignInBrowser(PASSWORD, IN))
        with mock.patch.object(reporter, "post", side_effect=LeaseLost(409, "gone")):
            with self.assertRaises(LeaseLost):
                saved_answer.answer(ctx, SignInBrowser(PASSWORD, IN))
            with self.assertRaises(LeaseLost):
                saved_answer.tell_darkroom(ctx, 5.0, "refused")

    def test_a_reply_that_is_not_a_password_types_nothing(self):
        for reply in ({}, {"password": "", "saved": 5.0}, {"password": 5, "saved": 5.0}, {"password": CANARY}, {"password": CANARY, "saved": "x"}):
            with self.subTest(reply=sorted(reply)):
                browser = SignInBrowser(PASSWORD, IN)
                ctx, _, _ = signing_in(browser, reply)
                self.assertFalse(saved_answer.answer(ctx, browser))
                self.assertEqual(browser.answers, [])

    def test_a_job_stopped_while_it_watches_takes_the_password_back(self):
        browser = SignInBrowser(PASSWORD, IN, right="something else")
        ctx, _, _ = signing_in(browser, handed())
        original = ctx.sleep

        def sleep(seconds):
            original(seconds)
            ctx.cancelled.set()

        ctx.sleep = sleep
        with self.assertRaises(Cancelled):
            saved_answer.answer(ctx, browser)
        self.assertEqual(browser.taken_back, 1)

    def test_what_holds_the_password_never_prints_it(self):
        self.assertNotIn(CANARY, repr(saved_answer.Handed(CANARY, 5.0)) + str(saved_answer.Handed(CANARY, 5.0)))
        self.assertNotIn(CANARY, repr(signing_in(SignInBrowser(PASSWORD, IN), handed())[0].prompts))


class HandingReporter(DomainReporter):
    def __init__(self, engine, settings):
        super().__init__(engine, settings)
        self.handed = []
        self.posts = []

    post = Reporter.post


class DownloadAsking(GoogleAsking, StaggerBrowser):
    def __init__(self, script, clock, *stages, own=False, **google):
        super().__init__(script, clock)
        self.google(*stages, **google)
        self.own = own

    def start_download(self, selector, part):
        try:
            return super().start_download(selector, part)
        except TimeoutError:
            self.asking = True
            raise

    asking = False

    def tabs(self):
        if self.asking and self.stages:
            address, page = PAGES[self.stage]
            return [Look(address, page, True)] if self.own else [Look(self.current_url(), self.content(), True), Look(address, page, False)]
        self.asking = False
        return super().tabs()

    def prompt_ready(self, email, own_tab):
        return self.asking and super().prompt_ready(email, own_tab) and (self.own or not own_tab)


class DownloadTests(StaggerWorld):
    def setUp(self):
        super().setUp()
        self.reporter = HandingReporter(self.engine, self.settings)

    def alerts(self):
        with db.session(self.engine) as opened:
            return [alert.kind for alert in opened.execute(select(Alert)).scalars()]

    def waits(self):
        return [reason for kind, reason in self.reporter.events if kind == "waiting"]

    def prompts_and_clicks(self):
        return [(number, body["event"], "since_answer" in body and body["since_answer"] is not None) for number, body in self.reporter.telemetry]

    def answered_quietly(self, own):
        self.reporter.handed = [handed()]
        browser = DownloadAsking(["popup", "ok", "ok", "ok"], self.clock, PASSWORD, own=own)
        with no_leaks(self, CANARY, database=self.engine):
            self.run_job(browser)
        self.assertEqual((browser.answers, self.waits(), self.alerts()), ([CANARY], [], []))
        self.assertEqual(sorted(browser.kept), [1, 2, 3])

    def test_a_prompt_in_another_tab_is_answered_and_nobody_is_told(self):
        self.answered_quietly(own=False)

    def test_a_prompt_in_the_jobs_own_tab_is_answered_and_nobody_is_told(self):
        self.answered_quietly(own=True)

    def test_the_answer_is_counted_once_as_a_persons_would_be(self):
        self.reporter.handed = [handed()]
        self.run_job(DownloadAsking(["popup", "ok", "ok", "ok"], self.clock, PASSWORD))
        answered = self.prompts_and_clicks()
        self.assertEqual([entry[:2] for entry in answered if entry[1] == "prompted"], [(1, "prompted")])
        self.assertTrue(any(since for _, event, since in answered if event == "clicked"), answered)

    def test_a_code_after_the_password_asks_the_person_once(self):
        self.reporter.handed = [handed()]
        browser = DownloadAsking(["popup", "ok", "ok", "ok"], self.clock, PASSWORD, CODES)
        original, count = browser.tabs, []

        def tabs():
            count.append(1)
            if len(count) == 30:
                browser.stages.clear()
            return original()

        browser.tabs = tabs
        self.run_job(browser)
        self.assertEqual((browser.answers, self.waits(), self.alerts()), ([CANARY], ["verify"], ["sign_in_needed"]))
        self.assertEqual(sorted(browser.kept), [1, 2, 3])

    def test_a_refused_password_asks_the_person_and_is_never_typed_again_in_that_job(self):
        self.reporter.handed = [handed(WRONG)] * 5
        browser = DownloadAsking(["popup", "ok", "ok", "ok"], self.clock, PASSWORD, right="something else")
        original, count = browser.tabs, []

        def tabs():
            count.append(1)
            if len(count) == 30:
                browser.stages.clear()
            return original()

        browser.tabs = tabs
        with no_leaks(self, WRONG, database=self.engine):
            self.run_job(browser)
        self.assertEqual((browser.answers, browser.taken_back, self.waits()), ([WRONG], 1, ["verify"]))
        self.assertEqual([path for path, _ in self.reporter.posts], ["password", "password-outcome"])

    def test_each_new_prompt_is_answered_when_google_asks_for_every_part(self):
        self.reporter.handed = [handed()] * 3
        browser = DownloadAsking(["popup", "ok", "popup", "ok", "ok"], self.clock, PASSWORD, PASSWORD)
        ready = browser.prompt_there
        browser.prompt_there = lambda: False if len(browser.answers) == 2 else ready() and len(browser.answers) == 0
        browser.stages = [PASSWORD]
        original = browser.start_download

        def start_download(selector, part):
            if browser.script[0] == "popup" and browser.answers:
                browser.stages = [PASSWORD]
            return original(selector, part)

        browser.start_download = start_download
        self.run_job(browser)
        self.assertEqual((browser.answers, self.waits()), ([CANARY, CANARY], []))
        self.assertEqual(sorted(browser.kept), [1, 2, 3])


class Field:
    def __init__(self, page, visible=True, enabled=True, value="", kind="password", name="Passwd"):
        self.page = page
        self.visible, self.enabled, self.value, self.kind, self.name = visible, enabled, value, kind, name
        self.pressed = []

    def is_visible(self):
        return self.visible

    def is_enabled(self):
        return self.enabled

    def evaluate(self, script, selector=None):
        self.page.asked.append(script)
        if script == live.EMPTY_ONE:
            self.value = ""
            return None
        if script == live.KEEP_IT_HIDDEN:
            assert selector == live.PASSWORD_FIELD_SHOWN_OR_NOT
            self.page.url = self.page.moves_to or self.page.url
            self.value = self.page.a_person_types
            return None
        assert (script, selector) == (live.WHERE_AN_EMPTY_FIELD_IS, live.PASSWORD_FIELD)
        return self.page.url if self.page.top and self.value == "" and self.kind == "password" and self.name == "Passwd" else ""

    def fill(self, text, timeout):
        if self.page.breaks:
            raise RuntimeError(f'Locator.fill: Timeout\n  - fill("{text}")')
        self.value = text

    def press(self, key, timeout):
        self.pressed.append(key)


class PromptPage:
    def __init__(self, address=SIGN_IN, html=PROMPT, fields=None, top=True, breaks=False, moves_to=None, a_person_types=""):
        self.url, self.html, self.top, self.breaks, self.moves_to = address, html, top, breaks, moves_to
        self.a_person_types = a_person_types
        self.asked = []
        self.let_go = False
        self.opened_by = None
        self.fields = [Field(self, **each) for each in ([{}] if fields is None else fields)]
        self.closed = False
        self.loading = False
        self.masked = None

    def query_selector_all(self, selector):
        return [field for field in self.fields if (selector == live.PASSWORD_FIELD_SHOWN_OR_NOT and field.name == "Passwd") or (selector == live.ANY_PASSWORD_FIELD and field.kind == "password")]

    def content(self):
        return self.html

    def evaluate(self, script, selector=None):
        if script == live.EMPTY_ALL:
            for field in self.query_selector_all(selector):
                field.value = ""
            return None
        if script == live.LET_GO:
            self.let_go = True
            return None
        assert script == live.STILL_LOADING
        return self.loading

    def opener(self):
        return self.opened_by

    def on(self, event, handler):
        return None

    def is_closed(self):
        return self.closed

    def locator(self, selector):
        return selector

    def screenshot(self, path, full_page, mask):
        self.masked = mask


class Tabs:
    def __init__(self, *pages):
        self.pages = list(pages)


def typing(page, *tabs):
    browser = live.Live(page, Tabs(page, *tabs))
    browser.may_type = True
    return browser


class TypingTests(unittest.TestCase):
    def typed(self, page, email=EMAIL):
        browser = typing(page)
        ready = browser.prompt_ready(email, True)
        self.assertEqual(browser.answer_prompt(email, True, CANARY), ready)
        return ready, [field.value for field in page.fields if field.value == CANARY]

    def test_it_types_into_the_one_field_and_presses_enter(self):
        page = PromptPage()
        self.assertEqual(self.typed(page), (True, [CANARY]))
        self.assertEqual(page.fields[0].pressed, ["Enter"])

    def test_it_types_nowhere_else(self):
        other = PROMPT.replace(EMAIL, "sam@example.test")
        cases = {
            "http": {"address": SIGN_IN.replace("https", "http")}, "a port": {"address": SIGN_IN.replace(".com/", ".com:8443/")},
            "a look-alike host": {"address": SIGN_IN.replace("google.com", "google.com.example.test")}, "another Google host": {"address": SIGN_IN.replace("accounts", "myaccount")},
            "a name before the host": {"address": SIGN_IN.replace("//accounts", "//x@accounts")}, "takeout": {"address": "https://takeout.google.com/"},
            "a blank address": {"address": "about:blank"}, "the prompt inside a frame": {"top": False}, "another account": {"html": other},
            "two accounts": {"html": PROMPT.replace("</body>", "<p>sam@example.test</p></body>")}, "no account": {"html": PROMPT.replace(EMAIL, "")},
            "no field": {"fields": []}, "two fields": {"fields": [{}, {}]}, "a new password beside it": {"fields": [{}, {"name": "ConfirmPasswd"}]},
            "another field": {"fields": [{"name": "pin"}]}, "a hidden field": {"fields": [{"visible": False}]}, "a disabled field": {"fields": [{"enabled": False}]},
            "someone is typing": {"fields": [{"value": "x"}]}, "shown as text": {"fields": [{"kind": "text"}]},
        }
        for label, change in cases.items():
            with self.subTest(label):
                self.assertEqual(self.typed(PromptPage(**change)), (False, []))
        self.assertEqual(self.typed(PromptPage(), "sam@example.test"), (False, []))

    def test_a_prompt_it_may_not_answer_is_named_with_a_fixed_word(self):
        class Unreadable(PromptPage):
            def query_selector_all(self, selector):
                raise RuntimeError("navigating")

        two = PROMPT.replace("</body>", "<p>sam@example.test</p></body>")
        cases = (
            ("other_address", PromptPage(address=SIGN_IN.replace("takeout", "myaccount"))), ("other_address", PromptPage(address="https://takeout.google.com/")), ("no_field", PromptPage(fields=[])),
            ("no_field", PromptPage(fields=[{"visible": False}])), ("field_not_ready", PromptPage(fields=[{"value": "x"}])), ("field_not_ready", PromptPage(fields=[{}, {}])),
            ("field_not_ready", PromptPage(fields=[{"enabled": False}])), ("field_not_ready", PromptPage(top=False)), ("no_account", PromptPage(html=PROMPT.replace(EMAIL, ""))),
            ("other_account", PromptPage(html=two)), ("other_account", PromptPage(html=PROMPT.replace(EMAIL, "sam@example.test"))), ("unreadable", Unreadable()),
        )
        for word, page in cases:
            with self.subTest(word):
                browser = typing(page)
                self.assertFalse(browser.prompt_ready(EMAIL, True))
                self.assertEqual(browser.not_ready, word)
        browser = live.Live(PromptPage())
        self.assertFalse(browser.prompt_ready(EMAIL, True))
        self.assertEqual(browser.not_ready, "not_locked_down")

    def test_of_two_tabs_it_names_what_stopped_the_one_that_came_closest(self):
        browser = self.after_a_click((PromptPage(html=PROMPT.replace(EMAIL, "sam@example.test")), None))
        self.assertFalse(browser.prompt_ready(EMAIL, False))
        self.assertEqual(browser.not_ready, "other_account")

    def test_a_prompt_in_a_tab_it_may_not_answer_is_named_as_one(self):
        browser = self.after_a_click((PromptPage(), False))
        self.assertFalse(browser.prompt_ready(EMAIL, False))
        self.assertEqual(browser.not_ready, "other_tab")
        self.assertEqual(browser.context.pages[1].fields[0].value, "")

    def test_it_types_only_where_the_address_says_the_sign_in_is_for_takeout(self):
        base = "https://accounts.google.com/v3/signin/challenge/pwd"
        for query in (TO_TAKEOUT, f"{TO_TAKEOUT}&hl=en", "TL=x&continue=https://takeout.google.com/settings/takeout?pli=1", "continue=https%3a%2f%2ftakeout%2egoogle%2ecom", f"{TO_TAKEOUT}#frag"):
            with self.subTest(allowed=query):
                self.assertEqual(self.typed(PromptPage(address=f"{base}?{query}")), (True, [CANARY]))
        elsewhere = {
            "missing": "TL=x", "empty": "continue=", "no value": "continue", "twice": f"{TO_TAKEOUT}&{TO_TAKEOUT}", "twice with another": f"{TO_TAKEOUT}&continue=https%3A%2F%2Fmyaccount.google.com%2F",
            "an escaped second name": f"{TO_TAKEOUT}&%63ontinue=https%3A%2F%2Fmyaccount.google.com%2F", "only an escaped name": "%63ontinue=https%3A%2F%2Ftakeout.google.com%2F",
            "another case": "Continue=https%3A%2F%2Ftakeout.google.com%2F", "both cases": f"{TO_TAKEOUT}&CONTINUE=https%3A%2F%2Fmyaccount.google.com%2F",
            "only after the hash": f"TL=x#{TO_TAKEOUT}", "another name": "followup=https%3A%2F%2Ftakeout.google.com%2F", "settings": "continue=https%3A%2F%2Fmyaccount.google.com%2Fsecurity",
            "mail": "continue=https%3A%2F%2Fmail.google.com%2F", "http": "continue=http%3A%2F%2Ftakeout.google.com%2F", "no scheme": "continue=%2F%2Ftakeout.google.com%2F", "a path": "continue=%2Fsettings",
            "a port": "continue=https%3A%2F%2Ftakeout.google.com%3A444%2F", "its usual port": "continue=https%3A%2F%2Ftakeout.google.com%3A443%2F", "a name before the host": "continue=https%3A%2F%2Ftakeout.google.com%40example.test%2F",
            "a name before the right host": "continue=https%3A%2F%2Fx%40takeout.google.com%2F", "a longer host": "continue=https%3A%2F%2Ftakeout.google.com.example.test%2F", "a host before it": "continue=https%3A%2F%2Fx.takeout.google.com%2F",
            "a trailing dot": "continue=https%3A%2F%2Ftakeout.google.com.%2F", "a backslash": "continue=https%3A%2F%2Fexample.test%5C%40takeout.google.com%2F", "a backslash after": "continue=https%3A%2F%2Ftakeout.google.com%5C.example.test%2F",
            "escaped twice": "continue=https%253A%252F%252Ftakeout.google.com%252F", "a tab inside": "continue=https%3A%2F%2Ftakeout.google.com%09.example.test%2F", "a space first": "continue=%20https%3A%2F%2Ftakeout.google.com%2F",
            "a line first": "continue=https%3A%2F%2Fexample.test%0Ahttps%3A%2F%2Ftakeout.google.com%2F", "a semicolon": f"TL=x;{TO_TAKEOUT}", "javascript": "continue=javascript%3A%2F%2Ftakeout.google.com%2F",
        }
        for label, query in elsewhere.items():
            with self.subTest(label):
                page = PromptPage(address=f"{base}?{query}")
                self.assertEqual(self.typed(page), (False, []))
                self.assertEqual(page.asked, [])

    def test_the_address_is_read_again_right_before_it_types(self):
        for label, address in (("for another service", SIGN_IN.replace("takeout", "myaccount")), ("no longer Google's", "https://example.test/")):
            with self.subTest(label):
                page = PromptPage(moves_to=address)
                browser = typing(page)
                self.assertTrue(browser.prompt_ready(EMAIL, True))
                self.assertFalse(browser.answer_prompt(EMAIL, True, CANARY))
                self.assertEqual((page.fields[0].value, page.fields[0].pressed), ("", []))
                self.assertEqual(browser.not_ready, "field_not_ready")
        page = PromptPage()
        typing(page).answer_prompt(EMAIL, True, CANARY)
        self.assertEqual(page.asked[-2:], [live.KEEP_IT_HIDDEN, live.WHERE_AN_EMPTY_FIELD_IS])

    def test_what_a_person_starts_typing_right_before_it_types_is_theirs(self):
        page = PromptPage(a_person_types="a person's own")
        browser = typing(page)
        self.assertFalse(browser.answer_prompt(EMAIL, True, CANARY))
        browser.take_back()
        self.assertEqual((page.fields[0].value, page.fields[0].pressed, page.let_go), ("a person's own", [], True))

    def test_it_types_nothing_in_a_browser_that_is_not_locked_down(self):
        page = PromptPage()
        browser = live.Live(page)
        self.assertFalse(browser.prompt_ready(EMAIL, True))
        self.assertFalse(browser.answer_prompt(EMAIL, True, CANARY))
        self.assertEqual((page.fields[0].value, page.asked), ("", []))

    def after_a_click(self, *opened, before=(), after=()):
        own = PromptPage(address="https://takeout.google.com/", html=SIGNED_IN, fields=[])
        for page, opener in opened:
            page.opened_by = own if opener is None else opener
        browser = typing(own, *before, *(page for page, _ in opened), *after)
        browser.clicking = True
        for page, _ in opened:
            browser.watch_page(page)
        browser.clicking = False
        for page in after:
            page.opened_by = own
            browser.watch_page(page)
        return browser

    def test_it_finds_the_prompt_in_the_tab_its_own_click_opened_only_when_it_may_look_there(self):
        second = PromptPage()
        browser = self.after_a_click((second, None))
        self.assertFalse(browser.prompt_ready(EMAIL, True))
        self.assertTrue(browser.answer_prompt(EMAIL, False, CANARY))
        self.assertEqual(second.fields[0].value, CANARY)
        self.assertTrue(browser.prompt_there())
        browser.take_back()
        self.assertEqual(second.fields[0].value, "")
        second.closed = True
        self.assertFalse(browser.prompt_there())

    def test_a_tab_a_person_opened_is_never_answered(self):
        class Unreadable(PromptPage):
            def opener(self):
                raise RuntimeError("closed")

        prompt = PromptPage()
        cases = {
            "it was already there": self.after_a_click(before=[prompt]), "it opened after the click": self.after_a_click(after=[prompt]),
            "it opened while the click was waiting, from no tab": self.after_a_click((prompt, False)), "it opened from another tab": self.after_a_click((prompt, PromptPage())),
            "two opened, and one is a person's": self.after_a_click((prompt, None), (PromptPage(address="about:blank"), None)), "its opener cannot be read": self.after_a_click((Unreadable(), None)),
        }
        for label, browser in cases.items():
            with self.subTest(label):
                self.assertFalse(browser.prompt_ready(EMAIL, False))
                self.assertFalse(browser.answer_prompt(EMAIL, False, CANARY))
        closed = PromptPage()
        browser = self.after_a_click((closed, None))
        closed.closed = True
        self.assertFalse(browser.prompt_ready(EMAIL, False))

    def test_a_playwright_error_that_quotes_the_password_never_gets_out(self):
        browser = typing(PromptPage(breaks=True))
        with self.assertRaises(NotTyped) as raised:
            browser.answer_prompt(EMAIL, True, CANARY)
        error = raised.exception
        self.assertEqual((str(error), error.__cause__, error.__context__), (live.NOT_TYPED, None, None))
        self.assertNotIn(CANARY, runner.failure_message(error))

    def test_nothing_is_left_in_the_field_however_it_went(self):
        page = PromptPage()
        browser = typing(page)
        page.fields[0].value = "a person's own"
        browser.take_back()
        self.assertEqual(page.fields[0].value, "a person's own", "a page it never typed into is not touched")
        page.fields[0].value = ""
        browser.answer_prompt(EMAIL, True, CANARY)
        page.fields[0].kind = "text"
        browser.take_back()
        self.assertEqual(page.fields[0].value, "")

    def test_an_answer_that_was_not_typed_forgets_the_page_of_the_one_before(self):
        page = PromptPage()
        browser = typing(page)
        browser.answer_prompt(EMAIL, True, CANARY)
        page.url = "https://takeout.google.com/"
        self.assertFalse(browser.answer_prompt(EMAIL, True, CANARY))
        self.assertIsNone(browser.answered)

    def test_a_page_between_two_addresses_is_neither_there_nor_gone(self):
        page = PromptPage()
        browser = typing(page)
        self.assertFalse(browser.prompt_there())
        browser.answer_prompt(EMAIL, True, CANARY)
        with mock.patch.object(page, "query_selector_all", side_effect=RuntimeError("navigating")):
            self.assertIsNone(browser.prompt_there())
            self.assertFalse(browser.prompt_ready(EMAIL, True))
        page.fields, page.loading = [], True
        self.assertIsNone(browser.prompt_there(), "a page still loading may turn out to be the same prompt again")
        page.loading = False
        self.assertIs(browser.prompt_there(), False)
        page.url, page.loading = "https://takeout.google.com/", True
        self.assertIs(browser.prompt_there(), False)

    def test_screenshots_cover_every_field_a_person_types_in(self):
        page = PromptPage()
        with mock.patch("pathlib.Path.mkdir"):
            live.Live(page).screenshot(mock.MagicMock())
        self.assertEqual(page.masked, [live.TYPED_BY_HAND])


class ReadingTheAccountTests(unittest.TestCase):
    def test_every_place_google_may_name_the_account_is_read(self):
        for label, body in (("text", f"<div>{EMAIL}</div>"), ("text in capitals", f"<div>{EMAIL.upper()}</div>"), ("an attribute", f'<div data-email="{EMAIL}"></div>'),
                            ("the hidden address field", f'<input type="email" name="identifier" value="{EMAIL}">'), ("a label", f'<button aria-label="{EMAIL} selected. Switch account"></button>')):
            with self.subTest(label):
                self.assertEqual(takeout.accounts_named(f"<html><body>{body}</body></html>"), {EMAIL})
        self.assertEqual(takeout.accounts_named(f"<html><body><script>var x = '{EMAIL}'</script></body></html>"), set())


class CaptureTests(unittest.TestCase):
    def test_a_failure_capture_keeps_nothing_typed_into_any_field(self):
        for label, field in (("value", f'<input type="password" name="Passwd" value="{CANARY}">'), ("mirrored", f'<input type="password" value="x" data-initial-value="{CANARY}" name="Passwd">'),
                             ("mirrored first", f'<input data-initial-value="{CANARY}" value="{CANARY}">'), ("a sign in the way", f'<input aria-label="a > b" value="{CANARY}">'),
                             ("unquoted", f"<input data-initial-value={CANARY} value={CANARY}>"), ("single quotes", f"<input data-x='a\"' value='{CANARY}'/>"), ("capitals", f'<INPUT VALUE="{CANARY}">'),
                             ("no space", f'<input type="text"value="{CANARY}">')):
            with self.subTest(label):
                kept = capture.scrub_html(f"<html><body><p>Welcome</p>{field}<p>After</p></body></html>")
                self.assertNotIn(CANARY, kept)
                self.assertIn("<p>After</p>", kept)
        self.assertIn('type="password" name="Passwd"', capture.scrub_html(f'<input type="password" name="Passwd" value="{CANARY}">'))


class SavingOfferTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.profile = Path(folder.name) / "profile"
        self.preferences = self.profile / launch.PREFERENCES

    def test_a_new_profile_and_an_old_one_never_offer_to_save(self):
        self.assertTrue(launch.never_offer_to_save(self.profile))
        self.assertEqual(json.loads(self.preferences.read_text()), {**launch.SAVING_OFF, "profile": launch.PROFILE_SAVING_OFF})
        self.preferences.write_text(json.dumps({"kept": 1, "credentials_enable_service": True, "profile": {"name": "Jo", "password_manager_enabled": True}}))
        self.assertTrue(launch.never_offer_to_save(self.profile))
        self.assertEqual(json.loads(self.preferences.read_text()), {"kept": 1, **launch.SAVING_OFF, "profile": {"name": "Jo", **launch.PROFILE_SAVING_OFF}})
        before = self.preferences.stat().st_ino
        self.assertTrue(launch.never_offer_to_save(self.profile))
        self.assertEqual(self.preferences.stat().st_ino, before, "nothing is written when nothing changes")
        self.assertEqual([path.name for path in self.preferences.parent.iterdir()], ["Preferences"])

    def test_preferences_that_cannot_be_read_or_written_are_left_alone(self):
        self.preferences.parent.mkdir(parents=True)
        for text in ("not json", "[]"):
            self.preferences.write_text(text)
            self.assertFalse(launch.never_offer_to_save(self.profile))
            self.assertEqual(self.preferences.read_text(), text)
        self.preferences.write_text("{}")
        with mock.patch("os.replace", side_effect=PermissionError(13, "no")):
            self.assertFalse(launch.never_offer_to_save(self.profile))
        self.assertEqual([path.name for path in self.preferences.parent.iterdir()], ["Preferences"])


if __name__ == "__main__":
    unittest.main()
