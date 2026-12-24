"""The demo in a real browser: drawn charts, keyboard, playing, a phone-sized window, downloads.

Needs the demo's requirements, Playwright and an installed Chrome or Chromium. Skipped, and
reported as skipped, where one of them is missing.
"""

from __future__ import annotations

import itertools
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("streamlit", reason="needs the demo dependency group")
sync_api = pytest.importorskip("playwright.sync_api", reason="needs Playwright")

ROOT = Path(__file__).resolve().parents[2]
INDEX = json.loads((ROOT / "demo" / "data" / "index.json").read_text(encoding="utf-8"))
CHROME = next((p for n in ("google-chrome", "chromium", "chromium-browser") if (p := shutil.which(n))), None)
NARROW = {"width": 390, "height": 844}
pytestmark = pytest.mark.skipif(CHROME is None, reason="no Chrome or Chromium is installed")


@pytest.fixture(scope="module")
def address() -> Iterator[str]:
    """The app as a visitor meets it: its own process, no secrets, nothing in the environment."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    command = [sys.executable, "-m", "streamlit", "run", "demo/streamlit_app.py", "--server.port", str(port)]
    command += ["--server.headless", "true", "--server.address", "127.0.0.1"]
    clean = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG")}
    process = subprocess.Popen(command, cwd=ROOT, env=clean, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        for _ in range(150):
            try:
                direct.open(f"http://127.0.0.1:{port}/_stcore/health", timeout=1).read()
                break
            except OSError:
                time.sleep(0.2)
        else:
            pytest.fail("the demo did not start")
        yield f"http://127.0.0.1:{port}"
    finally:
        process.terminate()
        process.wait(timeout=20)


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    with sync_api.sync_playwright() as playwright:
        # No name but the app's own resolves, so whatever is drawn came from the app alone.
        offline = ["--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"]
        chrome = playwright.chromium.launch(executable_path=CHROME, args=["--no-sandbox", *offline])
        yield chrome
        chrome.close()


class Visitor:
    """One browser session, with everything it complained about and every host it asked."""

    def __init__(self, browser: Any, address: str, **options: Any) -> None:
        self.page = browser.new_context(accept_downloads=True, **options).new_page()
        self.errors: list[str] = []
        self.hosts: set[str] = set()
        self.page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" else None)
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.on("request", lambda r: self.hosts.add(r.url.split("/")[2]))
        self.page.goto(address)
        self.drawn()

    def drawn(self) -> None:
        self.page.locator("canvas, svg.marks").first.wait_for(state="visible", timeout=30_000)

    def go(self, name: str) -> None:
        self.page.get_by_role("radio", name=name).or_(self.page.get_by_role("button", name=name, exact=True)).click()

    def choose(self, label: str, value: str) -> None:
        """Pick from a menu. A menu that closes because the page was still loading is opened again."""
        option = self.page.get_by_role("option", name=value, exact=True)
        for _ in range(8):
            self.page.get_by_role("combobox", name=label).click()
            self.page.wait_for_timeout(400)
            if option.count():
                option.click()
                self.page.wait_for_timeout(800)
                return
            self.page.keyboard.press("Escape")
        raise AssertionError(f"the menu {label!r} never offered {value!r}")

    def time(self) -> float:
        """Where the cursor is, read from the slider as a screen reader would."""
        return float(self.page.get_by_role("slider", name="Time, in milliseconds").input_value())

    def until(self, value: float) -> None:
        for _ in range(60):
            if abs(self.time() - value) < 0.01:
                return
            self.page.wait_for_timeout(100)
        raise AssertionError(f"the cursor is at {self.time()}, not at {value}")


@pytest.fixture
def visitor(browser: Any, address: str) -> Iterator[Visitor]:
    guest = Visitor(browser, address, viewport={"width": 1280, "height": 900})
    yield guest
    assert guest.errors == []
    assert guest.hosts == {address.removeprefix("http://")}, "the app talks to nobody else"
    guest.page.context.close()


def test_the_answer_is_visible_without_scrolling(visitor: Visitor) -> None:
    page = visitor.page
    chart = page.locator("canvas, svg.marks").first.bounding_box()
    assert chart["y"] + chart["height"] < 900 and chart["height"] > 250
    for text in ("The old reply went on for 100 ms", "Real bridge, unmodified", "bridge is told, clear sent, 80 ms"):
        assert page.get_by_text(text).first.is_visible()
    assert page.locator("input[type=password], input[type=file], textarea").count() == 0


def test_every_page_draws_its_chart(visitor: Visitor) -> None:
    for name, proof in (
        ("What went wrong", "No participant is heard again"),
        ("A planted fault", "Planted fault M04, not the real bridge"),
        ("Which search finds more", "Random search did better"),
        ("Cutting in", "The old reply went on for 100 ms"),
    ):
        visitor.go(name)
        visitor.page.get_by_text(proof).first.wait_for(timeout=15_000)
        visitor.drawn()


def test_keyboard_alone_moves_through_the_recording(visitor: Visitor) -> None:
    page = visitor.page
    page.get_by_role("button", name="Next mark").focus()
    page.keyboard.press("Enter")
    visitor.until(80)
    page.get_by_role("slider", name="Time, in milliseconds").focus()
    page.keyboard.press("ArrowRight")
    visitor.until(80.5)
    page.get_by_role("button", name="Reset").focus()
    page.keyboard.press("Space")
    visitor.until(0)


def test_playing_is_even_and_stops_at_the_end(visitor: Visitor) -> None:
    page = visitor.page
    page.get_by_role("button", name="Play").click()
    page.get_by_role("button", name="Pause").wait_for(timeout=5_000)
    places = []
    for _ in range(10):
        page.wait_for_timeout(300)
        places.append(visitor.time())
    steps = [b - a for a, b in itertools.pairwise(places)]
    assert 200 < places[-1] < 500, f"one tenth of real time, so about 300 ms after 3 s: {places}"
    assert max(steps) < 100, f"no jumps: {places}"
    page.get_by_role("button", name="Pause").click()
    page.get_by_role("button", name="Play").wait_for(timeout=5_000)
    page.wait_for_timeout(500)
    reached = visitor.time()
    page.wait_for_timeout(700)
    assert visitor.time() == reached, "a paused recording stays where it is"
    visitor.choose("Speed", "2×")
    page.get_by_role("button", name="Play").click()
    page.get_by_role("button", name="Pause").wait_for(state="detached", timeout=15_000)
    page.get_by_role("button", name="Play").wait_for(timeout=5_000)
    visitor.until(float(page.get_by_role("slider", name="Time, in milliseconds").get_attribute("max")))


def test_no_control_disappears_while_playing_and_pausing(visitor: Visitor) -> None:
    """Pausing once left the page without its buttons, because a click interrupted the drawing."""
    page = visitor.page
    names = ("Back 10 ms", "On 10 ms", "Previous mark", "Next mark", "Reset")
    for k in range(12):
        page.get_by_role("button", name="Play").click(timeout=5_000)
        page.get_by_role("button", name="Pause").wait_for(timeout=5_000)
        page.wait_for_timeout(150 + 40 * k)
        page.get_by_role("button", name="Pause").click(timeout=5_000)
        page.get_by_role("button", name="Play").wait_for(timeout=5_000)
        for name in names:
            page.get_by_role("button", name=name).wait_for(timeout=2_000)


def test_settings_choose_another_recording(visitor: Visitor) -> None:
    page = visitor.page
    visitor.choose("Block size in the bridge", "40 ms")
    visitor.choose("Pause after each block", "50 ms")
    page.get_by_text("The old reply was still heard 1115 ms after the cut-in.").first.wait_for(timeout=10_000)
    assert page.get_by_text("over the 250 ms limit").first.is_visible()


def test_a_download_is_the_shipped_file(visitor: Visitor) -> None:
    with visitor.page.expect_download() as waiting:
        visitor.page.get_by_role("button", name="Download this recording").click()
    got = Path(waiting.value.path()).read_bytes()
    assert waiting.value.suggested_filename == "agent-first.zip"
    assert got == (ROOT / "demo" / "data" / "cases" / "agent-first.zip").read_bytes()


def test_a_phone_sized_window(browser: Any, address: str) -> None:
    guest = Visitor(browser, address, viewport=NARROW, is_mobile=True, has_touch=True)
    page = guest.page
    assert page.evaluate("document.documentElement.scrollWidth") <= NARROW["width"]
    chart = page.locator("canvas, svg.marks").first.bounding_box()
    settings = page.get_by_role("combobox", name="Block size in the bridge").bounding_box()
    assert chart["x"] >= 0 and chart["x"] + chart["width"] <= NARROW["width"]
    assert chart["y"] < settings["y"], "the picture comes before the settings"
    for button in page.get_by_role("button", name="mark").all():
        assert button.bounding_box()["height"] >= 38
    assert guest.errors == []
    page.context.close()


def test_two_visitors_do_not_disturb_each_other(browser: Any, address: str) -> None:
    first, second = Visitor(browser, address), Visitor(browser, address)
    first.page.get_by_role("button", name="Next mark").click()
    first.until(80)
    second.go("A planted fault")
    second.page.get_by_text("not the real bridge").first.wait_for(timeout=15_000)
    assert first.time() == 80 and first.page.get_by_text("The old reply went on for 100 ms").first.is_visible()
    for guest in (first, second):
        guest.page.context.close()
