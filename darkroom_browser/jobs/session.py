from __future__ import annotations

from collections.abc import Callable

from darkroom_browser import saved_answer, selectors
from darkroom_browser.context import Browser, JobContext, JobFailure, PageMoving
from darkroom_browser.pages import takeout

LOOK_SECONDS = 1.0
POLL_SECONDS = 5.0
UNRECOGNISED_SECONDS = 10.0
UNKNOWN_LIMIT_SECONDS = 5 * 60.0
WAIT_LIMIT_SECONDS = 48 * 3600.0


class UnexpectedPage(JobFailure):
    pass


class PageNotOpened(JobFailure):
    pass


class SignInTimedOut(JobFailure):
    pass


class WrongAccount(JobFailure):
    pass


WRONG_ACCOUNT = "WRONG_ACCOUNT"
UNREADABLE = "UNREADABLE"
SIGN_IN_STATES = (takeout.SIGN_IN_NEEDED, takeout.VERIFY_ITS_YOU)


class Looks:
    def __init__(self) -> None:
        self.hinted = False

    def judge(self, page: str, address: str) -> str:
        said = takeout.classify(page)
        if said in SIGN_IN_STATES or (said == takeout.SIGNED_IN and takeout.host_category(address) == "takeout"):
            self.hinted = False
            return said
        state = takeout.classify_at(page, address)
        if state not in SIGN_IN_STATES:
            self.hinted = False
            return state
        hinted_before, self.hinted = self.hinted, not takeout.is_blank(page)
        return state if hinted_before and self.hinted else takeout.UNKNOWN


def read_state(ctx: JobContext, looks: Looks, page: str, address: str) -> str:
    state = looks.judge(page, address)
    if state != takeout.SIGNED_IN:
        return state
    expected = str(ctx.payload.get("email", "")).strip().lower()
    if not expected:
        raise WrongAccount("the job does not say which Google account it is for")
    actual = takeout.signed_in_email(page)
    if actual is None:
        return UNREADABLE
    return takeout.SIGNED_IN if actual == expected else WRONG_ACCOUNT


def waiting_reason(state: str) -> str:
    if state == WRONG_ACCOUNT:
        return "wrong_account"
    return "verify" if state == takeout.VERIFY_ITS_YOU else "sign_in"


def page_so_far(browser: Browser) -> str:
    try:
        return browser.content()
    except PageMoving:
        return ""


def google_is_there(browser: Browser) -> bool:
    try:
        return takeout.shows_google(browser.content(), browser.current_url())
    except Exception:
        return False


def open_takeout(browser: Browser) -> None:
    try:
        browser.goto(selectors.TAKEOUT_URL)
    except Exception as error:
        if not google_is_there(browser):
            raise PageNotOpened(f"Google Takeout did not open in the browser ({type(error).__name__}); check the server's internet connection and try again") from error


def ensure_signed_in(ctx: JobContext, browser: Browser, say: Callable[[str], None] | None = None, person_is_watching: bool = False) -> bool:
    open_takeout(browser)
    looks = Looks()
    started = ctx.clock()
    unknown_since: float | None = None
    reported: str | None = None
    answered = False
    while True:
        page = page_so_far(browser)
        state = read_state(ctx, looks, page, browser.current_url())
        if state == takeout.SIGNED_IN:
            break
        now = ctx.clock()
        if state in (takeout.UNKNOWN, UNREADABLE):
            unknown_since = now if unknown_since is None else unknown_since
            if person_is_watching and state == takeout.UNKNOWN and not takeout.is_blank(page):
                if now - unknown_since >= UNRECOGNISED_SECONDS:
                    unknown_since = None
                    if reported is None:
                        ctx.wait_for_user("sign_in")
                        reported = "sign_in"
            elif now - unknown_since > UNKNOWN_LIMIT_SECONDS:
                if state == UNREADABLE:
                    raise WrongAccount("could not read which Google account Takeout is signed in to")
                raise UnexpectedPage("the page stayed empty for more than 5 minutes" if takeout.is_blank(page) else "the page stayed unrecognised for more than 5 minutes")
        else:
            unknown_since = None
            if state in SIGN_IN_STATES and saved_answer.answer(ctx, browser, own_tab=True):
                answered = True
                continue
            group = "wrong_account" if state == WRONG_ACCOUNT else "sign_in"
            if reported != group:
                ctx.wait_for_user(waiting_reason(state), ctx.prompts.left_because if group == "sign_in" else "")
                reported = group
        if now - started > WAIT_LIMIT_SECONDS:
            raise SignInTimedOut("nobody signed in to the right Google account within 48 hours")
        ctx.sleep(LOOK_SECONDS if reported is None else POLL_SECONDS)
        ctx.check()
    if reported is not None:
        (say or ctx.progress)("signed in")
    return answered or reported is not None
