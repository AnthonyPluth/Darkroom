from __future__ import annotations

from darkroom_browser import monitoring
from darkroom_browser.context import Browser, JobContext, LeaseLost, NotTyped, Refused, Unreachable
from darkroom_browser.pages import takeout

LOOK_SECONDS = 1.0
GONE_SECONDS = 30.0
LOOKS_TO_BE_GONE = 2
MOVED_ON_SECONDS = 10.0
TOO_SOON_SECONDS = 120.0
STILL_ASKING = (takeout.SIGN_IN_NEEDED, takeout.VERIFY_ITS_YOU)


class Handed:
    __slots__ = ("password", "saved")

    def __init__(self, password: str, saved: float) -> None:
        self.password = password
        self.saved = saved

    def __repr__(self) -> str:
        return "Handed()"


def ask_darkroom(ctx: JobContext) -> Handed | None:
    try:
        reply = ctx.reporter.post(f"/internal/browser/jobs/{ctx.job_id}/password", {})
    except LeaseLost:
        raise
    except (Unreachable, Refused, ValueError) as error:
        monitoring.log("could not ask darkroom for the saved answer", job=ctx.job_id, error=type(error).__name__)
        return None
    password, saved = reply.get("password"), reply.get("saved")
    return Handed(password, saved) if isinstance(password, str) and password and isinstance(saved, int | float) else None


def tell_darkroom(ctx: JobContext, saved: float, outcome: str) -> None:
    monitoring.log("google's prompt was answered for the person", job=ctx.job_id, outcome=outcome)
    try:
        ctx.reporter.post(f"/internal/browser/jobs/{ctx.job_id}/password-outcome", {"saved": saved, "outcome": outcome})
    except LeaseLost:
        raise
    except (Unreachable, Refused, ValueError) as error:
        monitoring.log("could not tell darkroom how the saved answer went", job=ctx.job_id, error=type(error).__name__)


def went_away(ctx: JobContext, browser: Browser) -> bool | None:
    until = ctx.clock() + GONE_SECONDS
    gone = 0
    there: bool | None = True
    while ctx.clock() < until:
        ctx.sleep(LOOK_SECONDS)
        ctx.check()
        there = browser.prompt_there()
        gone = gone + 1 if there is False else 0
        if gone >= LOOKS_TO_BE_GONE:
            return True
    return False if there else None


def wait_until_moved_on(ctx: JobContext, browser: Browser, own_tab: bool) -> None:
    until = ctx.clock() + MOVED_ON_SECONDS
    while ctx.clock() < until:
        try:
            looks = [look for look in browser.tabs() if look.primary or not own_tab]
        except Exception:
            looks = []
        if looks and not any(takeout.classify_at(look.page, look.address) in STILL_ASKING for look in looks):
            return
        ctx.sleep(LOOK_SECONDS)
        ctx.check()


def type_and_watch(ctx: JobContext, browser: Browser, email: str, own_tab: bool, handed: Handed) -> bool | None:
    try:
        if not browser.answer_prompt(email, own_tab, handed.password):
            ctx.prompts.nothing_to_type = True
            ctx.prompts.left_to_the_person = False
            ctx.prompts.left_because = browser.not_ready
            return None
        return went_away(ctx, browser)
    except NotTyped:
        return None
    finally:
        browser.take_back()


def answer(ctx: JobContext, browser: Browser, own_tab: bool = False) -> bool:
    prompts = ctx.prompts
    email = str(ctx.payload.get("email", "")).strip().lower()
    if prompts.left_to_the_person or not email:
        return False
    if not browser.prompt_ready(email, own_tab):
        prompts.nothing_to_type = False
        prompts.left_because = browser.not_ready
        return False
    if prompts.accepted_at is not None and ctx.clock() - prompts.accepted_at < TOO_SOON_SECONDS:
        prompts.left_to_the_person = True
        prompts.left_because = "asked_again"
        monitoring.log("google asked again too soon; the rest is left to the person", job=ctx.job_id)
        return False
    if prompts.nothing_to_type:
        return False
    ctx.check()
    handed = ask_darkroom(ctx)
    if handed is None:
        prompts.nothing_to_type = True
        prompts.left_because = "nothing_handed"
        return False
    prompts.left_to_the_person = True
    prompts.left_because = "outcome_unknown"
    accepted = type_and_watch(ctx, browser, email, own_tab, handed)
    if accepted is None:
        monitoring.log("the saved answer's outcome is not known", job=ctx.job_id)
        return False
    tell_darkroom(ctx, handed.saved, "accepted" if accepted else "refused")
    if not accepted:
        prompts.left_because = "refused"
        return False
    prompts.accepted_at = ctx.clock()
    prompts.left_to_the_person = False
    prompts.left_because = ""
    wait_until_moved_on(ctx, browser, own_tab)
    return True
