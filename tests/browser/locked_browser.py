from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from darkroom_browser import launch, live, policy

EXECUTABLE = os.environ.get("DARKROOM_CHROMIUM_EXECUTABLE")
CHANNELS = ("chromium",) if EXECUTABLE else ("chrome", "chromium")
SETTLE_MS = 700
OPENS_MS = 2500
MIDDLE = (640, 500)
SHIFT = 0xFFE1
WORDS = "a page to look into"
PAGE = f"<title>before</title><body><p>{WORDS}</p></body>".encode()
LOCKED = {"may type": True, "inspector": False, "typed script": False, "typed source": False, "typed settings": False, "typed file": False, "policy writable": False}
OPEN = {"may type": False, "inspector": True, "typed script": True, "typed source": True, "typed settings": True, "typed file": True, "policy writable": False,
        "saving off": True, "signing in by itself off": True, "saving enforced": False}
SAVING = {"may type": False, "saving off": True, "signing in by itself off": True, "saving enforced": True}
SETTINGS = "chrome://settings/"
EXPECTED = {"locked": LOCKED, "open": OPEN, "saving": SAVING}
READ_SETTING = "name => new Promise((done) => chrome.settingsPrivate.getPref(name, done))"


class Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(PAGE)))
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *args: Any) -> None:
        return None


class Hands:
    def __init__(self) -> None:
        self.x = ctypes.CDLL("libX11.so.6")
        self.test = ctypes.CDLL("libXtst.so.6")
        self.x.XOpenDisplay.restype = ctypes.c_void_p
        self.x.XStringToKeysym.restype = ctypes.c_ulong
        self.x.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self.x.XKeysymToKeycode.restype = ctypes.c_ubyte
        self.x.XkbKeycodeToKeysym.argtypes = [ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_int, ctypes.c_int]
        self.x.XkbKeycodeToKeysym.restype = ctypes.c_ulong
        self.x.XFlush.argtypes = [ctypes.c_void_p]
        self.test.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        self.test.XTestFakeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
        self.test.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        self.display = self.x.XOpenDisplay(None)
        assert self.display, "there is no X display"

    def key(self, code: int, down: bool) -> None:
        self.test.XTestFakeKeyEvent(self.display, code, down, 0)
        self.x.XFlush(self.display)
        time.sleep(0.01)

    def press(self, *names: str) -> None:
        codes = [self.x.XKeysymToKeycode(self.display, self.x.XStringToKeysym(name.encode())) for name in names]
        for code in codes:
            self.key(code, True)
        for code in reversed(codes):
            self.key(code, False)
        time.sleep(0.05)

    def write(self, text: str) -> None:
        shift = self.x.XKeysymToKeycode(self.display, SHIFT)
        for letter in text:
            code = self.x.XKeysymToKeycode(self.display, ord(letter))
            shifted = self.x.XkbKeycodeToKeysym(self.display, code, 0, 0) != ord(letter)
            if shifted:
                self.key(shift, True)
            self.key(code, True)
            self.key(code, False)
            if shifted:
                self.key(shift, False)

    def click(self, place: tuple[int, int]) -> None:
        self.test.XTestFakeMotionEvent(self.display, -1, *place, 0)
        for down in (True, False):
            self.test.XTestFakeButtonEvent(self.display, 1, down, 0)
            self.x.XFlush(self.display)
            time.sleep(0.05)


def addresses(browser: live.Live) -> list[str]:
    asked = browser.context.new_cdp_session(browser.page)
    found = [str(target["url"]) for target in asked.send("Target.getTargets")["targetInfos"]]
    asked.detach()
    return found


def worker_may_write() -> bool:
    return os.geteuid() != 0 and any(os.access(path, os.W_OK) for folder in policy.FOLDERS for path in (folder, folder / policy.FILE))


def look(browser: live.Live, hands: Hands, home: str) -> dict[str, bool]:
    def typed(address: str) -> str:
        browser.goto(home)
        browser.page.wait_for_timeout(SETTLE_MS)
        hands.click(MIDDLE)
        hands.press("Control_L", "l")
        hands.write(address)
        browser.page.wait_for_timeout(SETTLE_MS)
        hands.press("Return")
        browser.page.wait_for_timeout(OPENS_MS)
        return str(browser.page.url)

    seen = {"may type": browser.may_type, "policy writable": worker_may_write()}
    typed("javascript:void(document.title='hooked')")
    seen["typed script"] = browser.page.title() == "hooked"
    typed(f"view-source:{home}")
    seen["typed source"] = any(address.startswith("view-source:") for address in addresses(browser)) and WORDS in live.read_page(browser.page)
    seen["typed settings"] = "chrome://" in typed("chrome://version")
    seen["typed file"] = "root:" in (typed("file:///etc/passwd") and live.read_page(browser.page))
    browser.goto(home)
    browser.page.wait_for_timeout(SETTLE_MS)
    hands.click(MIDDLE)
    hands.press("F12")
    browser.page.wait_for_timeout(OPENS_MS)
    seen["inspector"] = any(address.startswith("devtools://") for address in addresses(browser))
    return seen


def saving(browser: live.Live) -> dict[str, bool]:
    browser.goto(SETTINGS)
    offer, by_itself = (browser.page.evaluate(READ_SETTING, name) for name in launch.SAVING_OFF)
    return {"saving off": offer["value"] is False, "signing in by itself off": by_itself["value"] is False, "saving enforced": offer.get("enforcement") == "ENFORCED"}


def looked(mode: str, browser: live.Live, hands: Hands, home: str) -> dict[str, bool]:
    if mode == "saving":
        return {"may type": browser.may_type, **saving(browser)}
    seen = look(browser, hands, home)
    return seen if mode == "locked" else {**seen, **saving(browser)}


def opened(channel: str, root: Path) -> live.Live:
    original = live.launch_options

    def options(profile_dir: Path, downloads: Path, chosen: str | None) -> dict[str, Any]:
        return {**original(profile_dir, downloads, None), "executable_path": EXECUTABLE, "chromium_sandbox": False}

    profile = root / "_browser" / "1" / "profile"
    if EXECUTABLE is None:
        return live.open_context(profile, root, channel)
    with mock.patch.object(live, "launch_options", options):
        return live.open_context(profile, root, channel)


def main(mode: str) -> int:
    expected = EXPECTED[mode]
    server = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True).start()
    hands, right = Hands(), True
    for channel in CHANNELS:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            browser = opened(channel, Path(folder))
            try:
                seen = looked(mode, browser, hands, f"http://127.0.0.1:{server.server_address[1]}/")
            finally:
                browser.close()
        print(json.dumps({"browser": channel, "as expected": seen == expected, **seen}), flush=True)
        right = right and seen == expected
    return 0 if right else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
