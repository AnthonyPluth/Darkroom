from __future__ import annotations

import threading
from pathlib import Path

from darkroom_browser.context import JobContext, LeftBecause


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class Reporter:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []
        self.opens: list[int] = []
        self.handed: list[dict[str, object]] = []
        self.posts: list[tuple[str, dict[str, object]]] = []
        self.left_because: list[str] = []

    def post(self, path: str, body: dict[str, object]) -> dict[str, object]:
        self.posts.append((path.rpartition("/")[2], body))
        if path.endswith("/password") and self.handed:
            return self.handed.pop(0)
        return {"password": None, "saved": None}

    def progress(self, job_id: int, message: str) -> None:
        self.events.append(("progress", message))

    def waiting(self, job_id: int, reason: str, left_because: str = "") -> None:
        self.events.append(("waiting", reason))
        self.left_because.append(left_because)

    def on_screen(self, job_id: int) -> None:
        self.events.append(("on_screen", str(job_id)))

    def opened(self, job_id: int, folders_seconds: float, start_seconds: float) -> None:
        self.opens.append(job_id)

    def kinds(self, kind: str) -> list[str]:
        return [message for name, message in self.events if name == kind]


class NoPrompt:
    not_ready: LeftBecause = "no_field"

    def prompt_ready(self, email: str, own_tab: bool) -> bool:
        return False

    def answer_prompt(self, email: str, own_tab: bool, text: str) -> bool:
        raise AssertionError("there is no prompt to answer here")

    def prompt_there(self) -> bool | None:
        raise AssertionError("there is no prompt to watch here")

    def take_back(self) -> None:
        raise AssertionError("nothing was typed here")


class ScriptedBrowser(NoPrompt):
    folders_seconds = 0.0
    start_seconds = 0.0

    def __init__(self, pages: list[str | tuple[str, str] | Exception], after_click: dict[str, list[str]] | None = None) -> None:
        self.pages = list(pages)
        self.reads = 0
        self.visited: list[str] = []
        self.clicks: list[str] = []
        self.waited: list[str] = []
        self.typed: list[str] = []
        self.missing: set[str] = set()
        self.after_click = after_click or {}
        self.closed = False
        self.address = "about:blank"
        self.fronted = 0

    def goto(self, url: str) -> None:
        self.visited.append(url)
        self.address = url

    def current_url(self) -> str:
        return self.address

    def content(self) -> str:
        page = self.pages[min(self.reads, len(self.pages) - 1)]
        self.reads += 1
        if isinstance(page, Exception):
            raise page
        if isinstance(page, tuple):
            page, self.address = page
        return page

    def click(self, selector: str) -> None:
        self.clicks.append(selector)
        if selector in self.after_click:
            self.pages = list(self.after_click[selector])
            self.reads = 0

    def type_text(self, selector: str, text: str) -> None:
        self.typed.append(selector)

    def wait_for(self, selector: str, timeout_ms: int = 30_000) -> None:
        self.waited.append(selector)
        if selector in self.missing:
            raise TimeoutError(f"no {selector} on this page")

    def start_download(self, selector: str, part: object) -> str:
        raise AssertionError("onboarding jobs download nothing")

    def screenshot(self, path: Path) -> None:
        path.write_bytes(b"\x89PNG")

    def bring_to_front(self) -> None:
        self.fronted += 1

    def close(self) -> None:
        self.closed = True


def context_for(browser: ScriptedBrowser, clock: Clock | None = None, reporter: Reporter | None = None, wall: float = 1_793_750_400.0, email: str | None = "jo@example.test") -> tuple[JobContext, Clock, Reporter]:
    clock = clock or Clock()
    reporter = reporter or Reporter()
    ctx = JobContext(7, "connect", "1", {} if email is None else {"email": email}, Path("/photos-unused"), reporter, lambda profile: browser, threading.Event(), None, clock.sleep, clock.monotonic, lambda: wall)
    return ctx, clock, reporter

