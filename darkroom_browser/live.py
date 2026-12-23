from __future__ import annotations

import contextlib
import shutil
import time
from pathlib import Path
from typing import Any

from darkroom_browser import leftover, monitoring, policy, selectors
from darkroom_browser.context import DownloadInterrupted, LeftBecause, Look, NotTyped, PageMoving, PartClick
from darkroom_browser.jobs.download import downloads_folder, remove_download, share_tree, sweep_downloads
from darkroom_browser.launch import CHROME_CHANNEL, BrowserLaunchFailed, choose_channel, launch_failure_reason, launch_options, never_offer_to_save
from darkroom_browser.pages import takeout
from darkroom_browser.stall import IN_PROGRESS_SUFFIX, FolderState, file_state

DEFAULT_TIMEOUT_MS = 30_000
MAX_OPENERS = 8
FILE_WAIT_MS = 10_000
FILE_POLL_MS = 200
MOVING = "the page is navigating"
MOVING_TRIES = 10
MOVING_POLL_MS = 200
PASSWORD_FIELD = 'input[type="password"][name="Passwd"]'
ANY_PASSWORD_FIELD = 'input[type="password"]'
PASSWORD_FIELD_SHOWN_OR_NOT = 'input[name="Passwd"]'
TYPING_TIMEOUT_MS = 5_000
PROMPT_POLL_MS = 500
LOOKS_TO_BE_THERE = 2
NEARER_LAST: tuple[LeftBecause, ...] = ("other_address", "unreadable", "no_field", "field_not_ready", "no_account", "other_account")
TYPED_BY_HAND = 'input:not([type="checkbox"]):not([type="radio"]), textarea'
WHERE_AN_EMPTY_FIELD_IS = '''(field, selector) => {
  const shown = field.ownerDocument.defaultView;
  return shown !== null && shown === shown.top && field.isConnected && field.matches(selector) && field.value === "" ? shown.location.href : "";
}'''
EMPTY_ONE = '''(field) => {
  const kind = field.type;
  field.value = "";
  field.removeAttribute("data-initial-value");
  field.type = "hidden";
  field.type = kind;
}'''
KEEP_IT_HIDDEN = f'''(field, selector) => {{
  const empty = {EMPTY_ONE};
  const page = field.ownerDocument;
  const each = (work) => page.querySelectorAll(selector).forEach(work);
  const hide = () => each((found) => {{ if (found.type !== "password") found.type = "password"; }});
  const watcher = new MutationObserver(hide);
  watcher.observe(page, {{ subtree: true, childList: true, attributes: true, attributeFilter: ["type", "name"] }});
  page.defaultView.addEventListener("pagehide", () => each(empty));
  page.addEventListener("darkroom-emptied", () => watcher.disconnect(), {{ once: true }});
}}'''
EMPTY_ALL = f'''(selector) => {{
  document.dispatchEvent(new Event("darkroom-emptied"));
  document.querySelectorAll(selector).forEach({EMPTY_ONE});
}}'''
LET_GO = '() => document.dispatchEvent(new Event("darkroom-emptied"))'
STILL_LOADING = "() => document.readyState === 'loading' || document.body === null || document.body.innerText.trim() === ''"
NOT_TYPED = "the saved password could not be typed into Google's prompt"


class NotTypeable(ValueError):
    pass


class AskedInstead(Exception):
    pass


class Live:
    folders_seconds = 0.0
    start_seconds = 0.0
    not_ready: LeftBecause = ""
    may_type = False

    def __init__(self, page: Any, context: Any = None, playwright: Any = None, downloads: Path | None = None, profile: Path | None = None) -> None:
        self.page = page
        self.context = context
        self.playwright = playwright
        self.downloads = downloads
        self.profile = profile
        self.arrived: list[Any] = []
        self.arrived_before_typing: list[Any] = []
        self.clicked: str | None = None
        self.flights: dict[str, Any] = {}
        self.before_click: set[str] = set()
        self.last_click: PartClick | None = None
        self.answered: Any = None
        self.typed_into: Any = None
        self.clicking = False
        self.opened_while_clicking: list[Any] = []

    def watch_downloads(self) -> None:
        if self.context is None:
            return
        self.context.on("page", self.watch_page)
        for page in self.context.pages:
            self.watch_page(page)

    def watch_page(self, page: Any) -> None:
        if self.clicking:
            self.opened_while_clicking.append(page)
        page.on("download", self.remember)

    def remember(self, download: Any) -> None:
        self.arrived.append(download)

    def open_pages(self) -> list[Any]:
        others = [] if self.context is None else [page for page in self.context.pages if page is not self.page and not page.is_closed()]
        return [self.page, *others]

    def tabs(self) -> list[Look]:
        return [Look(str(page.url), read_page(page), page is self.page) for page in self.open_pages()]

    def goto(self, url: str) -> None:
        self.page.goto(url, wait_until="domcontentloaded", timeout=DEFAULT_TIMEOUT_MS)

    def content(self) -> str:
        for _ in range(MOVING_TRIES):
            try:
                text = self.page.content()
            except Exception as error:
                if MOVING not in str(error):
                    raise
                self.page.wait_for_timeout(MOVING_POLL_MS)
            else:
                assert isinstance(text, str)
                return text
        raise PageMoving("Google's page was still moving to another one when Darkroom read it; try again")

    def current_url(self) -> str:
        return str(self.page.url)

    def click(self, selector: str) -> None:
        self.page.click(selector, timeout=DEFAULT_TIMEOUT_MS)

    def type_text(self, selector: str, text: str) -> None:
        if selector not in selectors.TYPEABLE:
            raise NotTypeable("the worker types only into selectors listed in selectors.TYPEABLE, never into a sign-in form")
        self.page.fill(selector, text, timeout=DEFAULT_TIMEOUT_MS)

    def tab_the_click_opened(self) -> list[Any]:
        opened = [page for page in self.opened_while_clicking if opened_from(page, self.page)]
        return [page for page in opened if not page.is_closed()] if len(opened) == 1 else []

    def empty_prompt(self, email: str, own_tab: bool) -> tuple[Any, Any] | None:
        if not self.may_type:
            self.not_ready = "not_locked_down"
            return None
        pages = [self.page] if own_tab else [self.page, *self.tab_the_click_opened()]
        found: list[LeftBecause] = []
        for page in pages:
            field, why = empty_password_field(page, email)
            if field is not None:
                self.not_ready = ""
                return page, field
            found.append(why)
        nearest = max(found, key=NEARER_LAST.index)
        elsewhere = nearest == "other_address" and any(asks_for_a_password(page) for page in self.open_pages() if page not in pages)
        self.not_ready = "other_tab" if elsewhere else nearest
        return None

    def prompt_ready(self, email: str, own_tab: bool) -> bool:
        return self.empty_prompt(email, own_tab) is not None

    def answer_prompt(self, email: str, own_tab: bool, text: str) -> bool:
        self.answered = self.typed_into = None
        found = self.empty_prompt(email, own_tab)
        if found is None:
            return False
        self.answered, field = found
        typed = False
        with contextlib.suppress(Exception):
            field.evaluate(KEEP_IT_HIDDEN, PASSWORD_FIELD_SHOWN_OR_NOT)
            if not at_an_empty_prompt(field):
                page, self.answered = self.answered, None
                self.not_ready = "field_not_ready"
                page.evaluate(LET_GO)
                return False
            self.typed_into = field
            field.fill(text, timeout=TYPING_TIMEOUT_MS)
            self.arrived_before_typing = list(self.arrived)
            field.press("Enter", timeout=TYPING_TIMEOUT_MS)
            typed = True
        if not typed:
            raise NotTyped(NOT_TYPED)
        return True

    def prompt_there(self) -> bool | None:
        if self.answered is None or self.answered.is_closed():
            return False
        try:
            if takeout.host_category(self.answered.url) != "accounts":
                return False
            asking = any(field.is_visible() for field in self.answered.query_selector_all(PASSWORD_FIELD_SHOWN_OR_NOT))
            if self.let_the_part_through():
                return False
            if asking:
                return True
            return None if self.answered.evaluate(STILL_LOADING) else False
        except Exception:
            return None

    def let_the_part_through(self) -> bool:
        since = [each for each in self.arrived if not any(each is early for early in self.arrived_before_typing)]
        return self.last_click is not None and any(self.is_from(each, self.last_click) for each in since)

    def take_back(self) -> None:
        if self.answered is None:
            return
        with contextlib.suppress(Exception):
            for field in self.answered.query_selector_all(PASSWORD_FIELD_SHOWN_OR_NOT):
                if field.is_visible() and field.is_enabled():
                    field.fill("", timeout=TYPING_TIMEOUT_MS)
        with contextlib.suppress(Exception):
            self.answered.evaluate(EMPTY_ALL, PASSWORD_FIELD_SHOWN_OR_NOT)
        with contextlib.suppress(Exception):
            self.typed_into.evaluate(EMPTY_ONE)

    def wait_for(self, selector: str, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> None:
        self.page.wait_for_selector(selector, timeout=timeout_ms)

    def link_targets(self, selector: str) -> list[str]:
        found = self.page.eval_on_selector_all(selector, "links => links.map(link => link.href)")
        return [each if isinstance(each, str) else "" for each in found]

    def is_from(self, download: Any, part: PartClick) -> bool:
        if self.clicked != part.selector or not self.started_in_own_tab(download):
            return False
        return takeout.download_of_part(getattr(download, "url", None), part.href)

    def started_in_own_tab(self, download: Any) -> bool:
        page = getattr(download, "page", None)
        for _ in range(MAX_OPENERS):
            if page is None:
                return False
            if page is self.page:
                return True
            try:
                page = page.opener()
            except Exception:
                return False
        return False

    def stems(self) -> set[str]:
        if self.downloads is None:
            return set()
        found = set()
        for each in self.downloads.iterdir():
            if each.is_symlink() or not each.is_file():
                continue
            found.add(each.name.removesuffix(IN_PROGRESS_SUFFIX))
        return found

    def own_file(self, download: Any, before: set[str]) -> str:
        waited = 0
        while True:
            new = self.stems() - before - set(self.flights)
            if len(new) == 1:
                return new.pop()
            if len(new) > 1 or waited >= FILE_WAIT_MS:
                with contextlib.suppress(Exception):
                    download.cancel()
                raise DownloadInterrupted("Darkroom could not tell which file in Chromium's download folder is this part's")
            self.page.wait_for_timeout(FILE_POLL_MS)
            waited += FILE_POLL_MS

    def start_download(self, selector: str, part: PartClick) -> str:
        if self.downloads is None:
            raise DownloadInterrupted("downloading a part needs Chromium's download folder")
        before = self.stems()
        self.clicked, self.before_click, self.last_click = selector, before, part
        self.opened_while_clicking, self.clicking = [], True
        try:
            with self.page.expect_download(timeout=DEFAULT_TIMEOUT_MS) as started:
                self.page.click(selector, timeout=DEFAULT_TIMEOUT_MS)
                self.watch_for_a_prompt(started)
        finally:
            self.clicking = False
        download = started.value
        self.arrived[:] = [each for each in self.arrived if each is not download]
        handle = self.own_file(download, before)
        self.flights[handle] = download
        self.last_click = None
        return handle

    def watch_for_a_prompt(self, started: Any) -> None:
        looks = 0
        while not started.is_done():
            looks = looks + 1 if any(asks_for_a_password(page) for page in (self.page, *self.opened_while_clicking)) else 0
            if looks >= LOOKS_TO_BE_THERE and not started.is_done():
                raise AskedInstead("Google asked for a password before it let the part through")
            self.page.wait_for_timeout(PROMPT_POLL_MS)

    def late_download(self, part: PartClick) -> str | None:
        own = [each for each in self.arrived if self.is_from(each, part)]
        if not own:
            return None
        self.arrived[:] = [each for each in self.arrived if each is not own[0]]
        handle = self.own_file(own[0], self.before_click)
        self.flights[handle] = own[0]
        self.last_click = None
        return handle

    def download_state(self, handle: str) -> FolderState:
        if self.downloads is None:
            return FolderState(0, 0, False)
        return file_state(self.downloads, handle)

    def keep_download(self, handle: str, folder: Path) -> Path:
        download = self.flights.pop(handle)
        folder.mkdir(parents=True, exist_ok=True)
        failure = download.failure()
        if failure is not None:
            self.remove_files(handle)
            raise DownloadInterrupted(str(failure)[:200])
        source = Path(download.path())
        if source.name != handle:
            self.remove_files(handle)
            raise DownloadInterrupted("Chromium saved this part's download under another file")
        target = folder / Path(download.suggested_filename).name
        shutil.move(source, target)
        return target

    def cancel_download(self, handle: str) -> None:
        download = self.flights.pop(handle, None)
        if download is not None:
            with contextlib.suppress(Exception):
                download.cancel()
        self.remove_files(handle)

    def remove_files(self, handle: str) -> None:
        if self.downloads is not None:
            remove_download(self.downloads, handle)

    def drop_strays(self) -> int:
        last = self.last_click
        own = [each for each in self.arrived if last is not None and self.is_from(each, last)]
        strays = [each for each in self.arrived if not any(each is mine for mine in own)]
        self.arrived = own
        for stray in strays:
            with contextlib.suppress(Exception):
                stray.cancel()
        return len(strays)

    def screenshot(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(path), full_page=True, mask=[self.page.locator(TYPED_BY_HAND)])

    def bring_to_front(self) -> None:
        self.page.bring_to_front()

    def close(self) -> None:
        failure: Exception | None = None
        for closable in (self.context, self.playwright):
            if closable is None:
                continue
            try:
                if closable is self.playwright:
                    closable.stop()
                else:
                    closable.close()
            except Exception as error:
                failure = failure or error
        if self.profile is not None:
            with contextlib.suppress(OSError):
                share_tree(self.profile.parent)
        if failure is not None:
            raise failure


def read_page(page: Any) -> str:
    try:
        text = page.content()
    except Exception:
        return ""
    return text if isinstance(text, str) else ""


def opened_from(page: Any, opener: Any) -> bool:
    try:
        return page.opener() is opener
    except Exception:
        return False


def asks_for_a_password(page: Any) -> bool:
    try:
        return takeout.at_googles_sign_in(str(page.url)) and any(field.is_visible() for field in page.query_selector_all(ANY_PASSWORD_FIELD))
    except Exception:
        return False


def at_an_empty_prompt(field: Any) -> bool:
    return takeout.signs_in_to_takeout(str(field.evaluate(WHERE_AN_EMPTY_FIELD_IS, PASSWORD_FIELD)))


def empty_password_field(page: Any, email: str) -> tuple[Any | None, LeftBecause]:
    try:
        if not takeout.signs_in_to_takeout(str(page.url)):
            return None, "other_address"
        shown = [field for field in page.query_selector_all(ANY_PASSWORD_FIELD) if field.is_visible()]
        if not shown:
            return None, "no_field"
        if len(shown) != 1 or not shown[0].is_enabled() or not at_an_empty_prompt(shown[0]):
            return None, "field_not_ready"
        named = takeout.accounts_named(page.content())
        if named != {email}:
            return None, "other_account" if named else "no_account"
        return (shown[0], "") if at_an_empty_prompt(shown[0]) else (None, "field_not_ready")
    except Exception:
        return None, "unreadable"


def launch_context(playwright: Any, profile_dir: Path, downloads: Path, channel: str | None) -> Any:
    channels = (channel, None) if channel is not None else (None,)
    for candidate in channels:
        try:
            return playwright.chromium.launch_persistent_context(**launch_options(profile_dir, downloads, candidate))
        except Exception as error:
            reason = launch_failure_reason(error)
            monitoring.log("chrome_launch_failed" if candidate else "chromium_launch_failed",
                           error=type(error).__name__, channel=candidate or "chromium", reason=reason)
            if candidate is None:
                raise BrowserLaunchFailed(reason) from None
    raise AssertionError("no browser launch attempted")


def open_context(profile_dir: Path, working_root: Path, channel: str = CHROME_CHANNEL) -> Live:
    from playwright.sync_api import sync_playwright

    began = time.monotonic()
    downloads = downloads_folder(profile_dir, working_root)
    sweep_downloads(downloads)
    profile_dir.mkdir(parents=True, exist_ok=True)
    if leftover.clear_stale_lock(profile_dir):
        monitoring.log("cleared the profile lock a stopped browser left behind")
    saving_off = never_offer_to_save(profile_dir)
    ready = time.monotonic()
    playwright = sync_playwright().start()
    try:
        context = launch_context(playwright, profile_dir, downloads, choose_channel(channel))
    except BaseException:
        playwright.stop()
        raise
    page = context.pages[0] if context.pages else context.new_page()
    opened = Live(page, context, playwright, downloads, profile_dir)
    opened.watch_downloads()
    locked = policy.in_force(page)
    opened.may_type = saving_off and locked
    if not opened.may_type:
        monitoring.log("this browser is not locked down, so every prompt is left to a person", saving_off=saving_off, policy=locked)
    opened.folders_seconds, opened.start_seconds = ready - began, time.monotonic() - ready
    return opened
