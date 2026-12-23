import unittest

from darkroom_browser import selectors
from darkroom_browser.context import Cancelled, PageMoving
from darkroom_browser.jobs import REGISTRY, session
from darkroom_browser.jobs.connect import connect
from tests.browser.scripted import ScriptedBrowser, context_for
from tests.browser.test_classify import SIGN_IN_NEEDED, SIGNED_IN, UNKNOWN, VERIFY
from tests.snapshots import snapshot_pending


OTHER_ACCOUNT = SIGNED_IN.replace("jo@example.test", "someone.else@example.test")
ACCOUNTS = "https://accounts.google.com/v3/signin/challenge/pk"
PASSKEY = """<html><head><title>Google Accounts</title></head><body><h1>Welcome</h1><p>Use your passkey to confirm it&#8217;s really you</p>
<button>Continue</button><button>Try another way</button></body></html>"""
PASSWORD = '<html><body><h1>Welcome</h1><p>Enter your password</p><input type="password" name="Passwd"><button>Next</button></body></html>'
PHONE_PROMPT = "<html><body><h1>2-Step Verification</h1><p>Check your phone</p><button>Resend it</button></body></html>"
EMPTY = "<html><head></head><body></body></html>"
UNNAMED = SIGNED_IN.replace("Google Account: Jo (jo@example.test)", "Account menu")


class Unopened(ScriptedBrowser):
    def __init__(self, error, pages):
        super().__init__(pages)
        self.error = error

    def goto(self, url):
        super().goto(url)
        self.address = self.pages[0][1]
        raise self.error


@snapshot_pending
class ConnectStateMachineTests(unittest.TestCase):
    def test_sign_in_then_verify_then_signed_in_reports_waiting_once_and_done_ok(self):
        browser = ScriptedBrowser([SIGN_IN_NEEDED, SIGN_IN_NEEDED, VERIFY, VERIFY, SIGNED_IN])
        ctx, clock, reporter = context_for(browser)
        self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual(reporter.kinds("waiting"), ["sign_in"])
        self.assertEqual(reporter.kinds("progress"), ["signed in"])
        self.assertEqual(clock.slept, [session.POLL_SECONDS] * 4, "once it has reported, it looks every 5 seconds")
        self.assertEqual(browser.visited, [selectors.TAKEOUT_URL])
        self.assertEqual(browser.clicks, [])
        self.assertEqual(browser.typed, [])

    def test_the_window_comes_to_the_front_when_the_job_starts_waiting_and_only_then(self):
        browser = ScriptedBrowser([SIGN_IN_NEEDED, SIGN_IN_NEEDED, VERIFY, VERIFY, SIGNED_IN])
        ctx, _, reporter = context_for(browser)
        original = reporter.waiting

        def waiting(job_id, reason, left_because=""):
            original(job_id, reason, left_because)
            self.assertEqual(browser.fronted, 0, "the window comes forward after Darkroom has been told the job waits")

        reporter.waiting = waiting
        connect(ctx)
        self.assertEqual(browser.fronted, 1)
        signed_in = ScriptedBrowser([SIGNED_IN])
        connect(context_for(signed_in)[0])
        self.assertEqual(signed_in.fronted, 0, "a job that never waits never takes the front")

    def test_already_signed_in_reports_nothing_and_never_waits(self):
        ctx, clock, reporter = context_for(ScriptedBrowser([SIGNED_IN]))
        self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual(reporter.events, [])
        self.assertEqual(clock.slept, [])

    def test_connect_finishes_after_sign_in_when_takeout_contains_account_chooser_links(self):
        page = SIGNED_IN.replace("</nav>", '<a href="https://accounts.google.com/AccountChooser?continue=https://takeout.google.com">Switch account</a></nav>')
        ctx, clock, reporter = context_for(ScriptedBrowser([SIGN_IN_NEEDED, page]))
        self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual(reporter.kinds("waiting"), ["sign_in"])
        self.assertEqual(reporter.kinds("progress"), ["signed in"])
        self.assertEqual(clock.slept, [session.POLL_SECONDS])

    def test_account_chooser_links_do_not_bypass_the_wrong_account_check(self):
        page = OTHER_ACCOUNT.replace("</nav>", '<a href="https://accounts.google.com/AccountChooser">Switch account</a></nav>')
        ctx, _, reporter = context_for(ScriptedBrowser([page, SIGNED_IN]))
        self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual(reporter.kinds("waiting"), ["wrong_account"])

    def test_verify_first_is_one_waiting_report_too(self):
        ctx, _, reporter = context_for(ScriptedBrowser([VERIFY, SIGN_IN_NEEDED, SIGNED_IN]))
        connect(ctx)
        self.assertEqual(reporter.kinds("waiting"), ["verify"])

    def test_an_unrecognised_page_for_more_than_five_minutes_fails(self):
        browser = ScriptedBrowser([UNKNOWN])
        ctx, clock, reporter = context_for(browser)
        with self.assertRaises(session.UnexpectedPage):
            session.ensure_signed_in(ctx, browser)
        self.assertEqual(reporter.events, [])
        self.assertEqual(sum(clock.slept), session.UNKNOWN_LIMIT_SECONDS + session.LOOK_SECONDS)

    def test_a_short_unrecognised_page_is_tolerated_and_resets_the_timer(self):
        pages = [UNKNOWN] * 5 + [SIGN_IN_NEEDED] + [UNKNOWN] * 5 + [SIGNED_IN]
        ctx, _, reporter = context_for(ScriptedBrowser(pages))
        self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual(reporter.kinds("waiting"), ["sign_in"])

    def test_waiting_gives_up_after_48_hours(self):
        ctx, clock, reporter = context_for(ScriptedBrowser([SIGN_IN_NEEDED]))
        with self.assertRaises(session.SignInTimedOut):
            connect(ctx)
        self.assertEqual(reporter.kinds("waiting"), ["sign_in"])
        self.assertGreater(sum(clock.slept), 48 * 3600)
        self.assertLess(sum(clock.slept), 48 * 3600 + 60)

    def test_a_lost_lease_stops_the_polling(self):
        ctx, clock, _ = context_for(ScriptedBrowser([SIGN_IN_NEEDED]))
        original = ctx.sleep

        def sleep(seconds):
            original(seconds)
            if len(clock.slept) == 3:
                ctx.cancelled.set()

        ctx.sleep = sleep
        with self.assertRaises(Cancelled):
            connect(ctx)
        self.assertEqual(len(clock.slept), 3)

    def test_a_different_account_waits_for_the_person_to_switch_and_then_succeeds(self):
        ctx, clock, reporter = context_for(ScriptedBrowser([OTHER_ACCOUNT, OTHER_ACCOUNT, SIGNED_IN]))
        self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual(reporter.kinds("waiting"), ["wrong_account"])
        self.assertEqual(reporter.kinds("progress"), ["signed in"])
        self.assertEqual(clock.slept, [session.POLL_SECONDS, session.POLL_SECONDS])

    def test_sign_in_then_the_wrong_account_then_the_right_one_reports_each_change_once(self):
        ctx, _, reporter = context_for(ScriptedBrowser([SIGN_IN_NEEDED, OTHER_ACCOUNT, OTHER_ACCOUNT, SIGN_IN_NEEDED, SIGNED_IN]))
        connect(ctx)
        self.assertEqual(reporter.kinds("waiting"), ["sign_in", "wrong_account", "sign_in"])

    def test_never_the_right_account_gives_up_after_48_hours_with_the_browser_waiting_all_along(self):
        browser = ScriptedBrowser([OTHER_ACCOUNT])
        ctx, clock, reporter = context_for(browser)
        with self.assertRaises(session.SignInTimedOut):
            connect(ctx)
        self.assertEqual(reporter.kinds("waiting"), ["wrong_account"])
        self.assertEqual(reporter.kinds("progress"), [])
        self.assertGreater(sum(clock.slept), 48 * 3600)
        self.assertEqual((browser.clicks, browser.typed, browser.closed), ([], [], False))

    def test_the_account_is_compared_without_regard_to_case(self):
        ctx, _, _ = context_for(ScriptedBrowser([SIGNED_IN]), email="Jo@Example.Test")
        self.assertEqual(connect(ctx), {"session_state": "ok"})

    def test_a_signed_in_page_that_does_not_name_the_account_fails_after_five_minutes(self):
        ctx, clock, reporter = context_for(ScriptedBrowser([UNNAMED]))
        with self.assertRaises(session.WrongAccount) as caught:
            connect(ctx)
        self.assertIn("could not read", str(caught.exception))
        self.assertEqual((reporter.events, sum(clock.slept)), ([], session.UNKNOWN_LIMIT_SECONDS + session.LOOK_SECONDS))

    def test_a_page_that_names_the_account_a_moment_later_is_fine(self):
        ctx, _, reporter = context_for(ScriptedBrowser([UNNAMED, UNNAMED, SIGNED_IN]))
        self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual(reporter.events, [])

    def test_a_job_without_an_expected_account_fails_at_once(self):
        ctx, clock, _ = context_for(ScriptedBrowser([SIGNED_IN]), email=None)
        with self.assertRaises(session.WrongAccount) as caught:
            connect(ctx)
        self.assertIn("does not say", str(caught.exception))
        self.assertEqual(clock.slept, [])

    def test_googles_pages_without_known_words_wait_for_the_person_at_the_second_look(self):
        for page in (PASSKEY, PASSWORD, PHONE_PROMPT):
            with self.subTest(page=page[:60]):
                ctx, clock, reporter = context_for(ScriptedBrowser([(page, ACCOUNTS)] * 4 + [(SIGNED_IN, selectors.TAKEOUT_URL)]))
                reported_after = []
                ctx.reporter.waiting = lambda job_id, reason, left_because="", told=reporter.waiting, clock=clock, after=reported_after: (after.append(sum(clock.slept)), told(job_id, reason, left_because))
                self.assertEqual(connect(ctx), {"session_state": "ok"})
                self.assertEqual(reporter.kinds("waiting"), ["verify"])
                self.assertEqual(reported_after, [session.LOOK_SECONDS])
                self.assertEqual(reporter.kinds("progress"), ["signed in"])

    def test_passing_through_googles_accounts_host_reports_nothing(self):
        passing = "<html><head><title>Google Accounts</title></head><body><p>One moment</p></body></html>"
        for pages in ([(passing, ACCOUNTS)], [(passing, ACCOUNTS), (UNKNOWN, selectors.TAKEOUT_URL), (passing, ACCOUNTS)], [(EMPTY, ACCOUNTS)] * 5):
            with self.subTest(pages=len(pages)):
                ctx, _, reporter = context_for(ScriptedBrowser([*pages, (SIGNED_IN, selectors.TAKEOUT_URL)]))
                self.assertEqual(connect(ctx), {"session_state": "ok"})
                self.assertEqual(reporter.events, [])

    def test_a_signed_in_takeout_page_stays_signed_in_whatever_fields_it_holds(self):
        page = SIGNED_IN.replace("</main>", '<input type="password" hidden></main>')
        ctx, clock, reporter = context_for(ScriptedBrowser([(page, selectors.TAKEOUT_URL)]))
        self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual((reporter.events, clock.slept), ([], []))

    def test_until_it_has_reported_it_looks_every_second_and_every_five_after(self):
        ctx, clock, _ = context_for(ScriptedBrowser([UNKNOWN, UNKNOWN, UNKNOWN, SIGN_IN_NEEDED, SIGN_IN_NEEDED, SIGNED_IN]))
        connect(ctx)
        self.assertEqual(clock.slept, [session.LOOK_SECONDS] * 3 + [session.POLL_SECONDS] * 2)

    def test_a_connect_hands_a_page_it_does_not_know_to_the_person_and_never_closes_it_under_them(self):
        browser = ScriptedBrowser([UNKNOWN] * 200 + [SIGNED_IN])
        ctx, clock, reporter = context_for(browser)
        self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual((reporter.kinds("waiting"), reporter.kinds("progress")), (["sign_in"], ["signed in"]))
        self.assertGreater(sum(clock.slept), 2 * session.UNKNOWN_LIMIT_SECONDS)
        reported = clock.slept.count(session.LOOK_SECONDS) * session.LOOK_SECONDS
        self.assertEqual(reported, session.UNRECOGNISED_SECONDS)

    def test_a_connect_nobody_finishes_on_an_unknown_page_still_ends_after_48_hours(self):
        ctx, _, reporter = context_for(ScriptedBrowser([UNKNOWN]))
        with self.assertRaises(session.SignInTimedOut):
            connect(ctx)
        self.assertEqual(reporter.kinds("waiting"), ["sign_in"])

    def test_a_long_unknown_page_does_not_make_a_takeout_page_that_names_the_account_late_fail(self):
        ctx, _, _ = context_for(ScriptedBrowser([UNKNOWN] * 200 + [UNNAMED, SIGNED_IN]))
        self.assertEqual(connect(ctx), {"session_state": "ok"})

    def test_an_unknown_page_after_the_wrong_account_keeps_the_words_the_person_already_has(self):
        ctx, _, reporter = context_for(ScriptedBrowser([OTHER_ACCOUNT] + [UNKNOWN] * 20 + [SIGNED_IN]))
        connect(ctx)
        self.assertEqual(reporter.kinds("waiting"), ["wrong_account"])

    def test_a_page_that_stays_empty_fails_a_connect_after_five_minutes_and_says_so(self):
        for address in (selectors.TAKEOUT_URL, ACCOUNTS, "about:blank"):
            with self.subTest(address=address):
                ctx, clock, reporter = context_for(ScriptedBrowser([(EMPTY, address)]))
                with self.assertRaises(session.UnexpectedPage) as caught:
                    connect(ctx)
                self.assertIn("stayed empty", str(caught.exception))
                self.assertEqual((reporter.events, sum(clock.slept)), ([], session.UNKNOWN_LIMIT_SECONDS + session.LOOK_SECONDS))

    def test_a_page_still_moving_during_a_sign_in_is_looked_at_again(self):
        ctx, _, reporter = context_for(ScriptedBrowser([PageMoving(), PageMoving(), SIGN_IN_NEEDED, PageMoving(), SIGNED_IN]))
        self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual(reporter.kinds("waiting"), ["sign_in"])

    def test_a_takeout_that_does_not_open_fails_at_once_and_says_so(self):
        for page in ((EMPTY, "about:blank"), ("<html><head><title>takeout.google.com</title></head><body>This site can't be reached</body></html>", "chrome-error://chromewebdata/")):
            with self.subTest(address=page[1]):
                ctx, clock, reporter = context_for(Unopened(TimeoutError("canary https://private.example/"), [page]))
                with self.assertRaises(session.PageNotOpened) as caught:
                    connect(ctx)
                self.assertIn("did not open", str(caught.exception))
                self.assertNotIn("canary", str(caught.exception))
                self.assertEqual((reporter.events, clock.slept), ([], []))

    def test_a_google_page_that_shows_but_never_finishes_loading_is_left_to_the_person(self):
        ctx, _, reporter = context_for(Unopened(TimeoutError("30000ms"), [(PASSKEY, ACCOUNTS)] * 3 + [(SIGNED_IN, selectors.TAKEOUT_URL)]))
        self.assertEqual(connect(ctx), {"session_state": "ok"})
        self.assertEqual(reporter.kinds("waiting"), ["verify"])

    def test_the_job_is_registered(self):
        self.assertIs(REGISTRY["connect"], connect)


if __name__ == "__main__":
    unittest.main()
