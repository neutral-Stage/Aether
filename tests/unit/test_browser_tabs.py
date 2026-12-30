"""Browser tab management + CDP attach mode — mocked Playwright objects."""
from __future__ import annotations

import pytest

import aether.effectors.browser as browser
from aether.tools.registry import AgentContext, DEFAULT_REGISTRY


class FakePage:
    def __init__(self, title="T", url="http://x", closed=False):
        self._title, self._url, self._closed = title, url, closed
        self.brought_front = False

    def is_closed(self):
        return self._closed

    def title(self):
        return self._title

    @property
    def url(self):
        return self._url

    def bring_to_front(self):
        self.brought_front = True

    def goto(self, url, **kw):
        self._url = url


class FakeContext:
    def __init__(self, pages):
        self.pages = pages

    def new_page(self):
        p = FakePage(title="new")
        self.pages.append(p)
        return p


class FakeBrowser:
    def __init__(self, pages):
        self.contexts = [FakeContext(pages)]


def _session_with(pages):
    browser.close_session()
    s = browser.get_session()
    s._browser = FakeBrowser(pages)
    s._page = pages[0] if pages else None
    return s


def teardown_function():
    browser.close_session()


def test_pages_filters_closed():
    p1, p2 = FakePage(), FakePage(closed=True)
    s = _session_with([p1, p2])
    assert s.pages() == [p1]


def test_activate_tab_switches_and_brings_front():
    p0, p1 = FakePage(title="zero"), FakePage(title="one")
    s = _session_with([p0, p1])
    s.activate_tab(1)
    assert s._page is p1
    assert p1.brought_front


def test_activate_tab_out_of_range():
    s = _session_with([FakePage()])
    try:
        s.activate_tab(5)
        assert False, "expected ValueError"
    except ValueError as e:
        assert "out of range" in str(e)


def test_new_tab_appends_and_navigates():
    p0 = FakePage()
    s = _session_with([p0])
    page = s.new_tab("http://new")
    assert page.url == "http://new"
    assert s._page is page


def test_list_tabs_marks_current():
    p0, p1 = FakePage(title="a", url="http://a"), FakePage(title="b", url="http://b")
    s = _session_with([p0, p1])
    s._page = p1
    out = browser.list_tabs()
    assert "[0]" in out and "[1]" in out
    assert "(current)" in out.splitlines()[1]  # p1 is current


def test_cdp_mode_configures_session():
    browser.close_session()
    s = browser.get_session(attach_mode="cdp", cdp_url="http://127.0.0.1:9222")
    assert s.attach_mode == "cdp"
    assert s.cdp_url == "http://127.0.0.1:9222"


# ---- reading in a mode that must not change what the user sees ------------------------------

QUIET = ("dry_run", "guide", "background")


class ReadablePage(FakePage):
    """Notes what would show in the user's browser."""

    def __init__(self, title, changed):
        super().__init__(title=title)
        self.changed = changed

    def bring_to_front(self):
        self.changed.append(("front", self._title))

    def query_selector(self, _selector):
        return self

    def inner_text(self):
        return f"text of {self._title}"

    hidden = False       # Chromium often does not draw a tab that is not in front

    def screenshot(self, **options):
        assert options.pop("path").endswith(".png")
        self.options = options
        self.changed.append(("screenshot", self._title))
        if self.hidden:
            raise browser.PlaywrightTimeout("Page.screenshot: Timeout exceeded")


@pytest.fixture
def tabs(monkeypatch):
    """The user's own Chrome, attached, with two tabs. The first is Aether's current one."""
    monkeypatch.setattr(browser, "_PLAYWRIGHT_OK", True)
    changed = []
    s = _session_with([ReadablePage("zero", changed), ReadablePage("one", changed)])
    s.attach_mode = "cdp"
    real = s.activate_tab

    def activate_tab(tab_id):
        changed.append(("activate_tab", tab_id))
        return real(tab_id)

    monkeypatch.setattr(s, "activate_tab", activate_tab)
    s.changed = changed
    return s


def _call(name, mode, **args):
    return DEFAULT_REGISTRY.dispatch(name, args, AgentContext(mode=mode))


@pytest.mark.parametrize("mode", QUIET)
def test_reading_a_tab_does_not_bring_it_forward(tabs, mode):
    assert _call("browser_get_text", mode, selector="body", tab_id=1) \
        == "Text from body:\ntext of one"
    assert tabs.changed == []
    # As in Drive, that tab is the one Aether goes on with.
    assert _call("browser_get_text", mode, selector="body") == "Text from body:\ntext of one"
    assert "out of range" in _call("browser_get_text", mode, selector="body", tab_id=7)
    assert tabs.changed == []


def test_reading_a_tab_in_drive_brings_it_forward(tabs):
    assert _call("browser_get_text", "drive", selector="body", tab_id=1) \
        == "Text from body:\ntext of one"
    assert tabs.changed == [("activate_tab", 1), ("front", "one")]
    tabs.changed.clear()
    _call("browser_get_text", "drive", selector="body")
    assert tabs.changed == []


@pytest.mark.parametrize("mode", [*QUIET, "drive"])
def test_tabs_and_screenshot_leave_the_tabs_alone(tabs, mode):
    assert "[0] zero" in _call("browser_tabs", mode)
    assert "saved to" in _call("browser_screenshot", mode)
    assert tabs.changed == [("screenshot", "zero")]


READS = [("browser_tabs", {}), ("browser_screenshot", {}), ("browser_get_text", {"selector": "a"})]


@pytest.mark.parametrize("name,args", READS)
def test_reading_opens_no_tab_in_the_users_browser(tabs, name, args):
    pages = tabs._browser.contexts[0].pages
    pages.clear()
    tabs._page = None
    for mode in QUIET:
        out = _call(name, mode, **args)
        assert "No open tabs." in out
        assert pages == []
    _call(name, "drive", **args)
    assert len(pages) == 1      # as before


@pytest.mark.parametrize("name,args", READS)
def test_reading_opens_no_browser_window(tabs, monkeypatch, name, args):
    class Playwright:
        def start(self):
            started.append(True)
            raise RuntimeError("started")

    started = []
    monkeypatch.setattr(browser, "sync_playwright", Playwright, raising=False)
    tabs._browser = tabs._page = None
    tabs.attach_mode, tabs.headless = "headless", False      # its own browser, with a window
    for mode in QUIET:
        assert "No open tabs." in _call(name, mode, **args)
    assert started == []
    _call(name, "drive", **args)
    assert started == [True]
    tabs.headless = True         # nothing to see, so it starts as always
    _call(name, "guide", **args)
    assert started == [True, True]


def test_reading_may_attach_to_chrome(tabs, monkeypatch):
    """Attaching shows nothing, so the first read of a run does it in every mode."""
    chrome = tabs._browser

    class Playwright:
        chromium = property(lambda self: self)

        def start(self):
            return self

        def connect_over_cdp(self, _url):
            return chrome

    monkeypatch.setattr(browser, "sync_playwright", Playwright, raising=False)
    tabs._browser = tabs._page = None
    assert _call("browser_get_text", "guide", selector="body", tab_id=0) \
        == "Text from body:\ntext of zero"
    assert tabs.changed == []


@pytest.mark.parametrize("mode", QUIET)
def test_a_quiet_screenshot_of_a_hidden_tab_fails_fast_and_says_what_to_do(tabs, mode):
    page = tabs.pages()[1]
    page.hidden = True
    _call("browser_get_text", mode, selector="body", tab_id=1)
    out = _call("browser_screenshot", mode)
    assert page.options == {"full_page": False, "timeout": 3000}
    assert out == ("ERROR: that tab is not in front, so it cannot be captured. Read it with "
                   "browser_get_text, or bring it forward with browser_activate_tab first.")


def test_a_screenshot_in_drive_keeps_its_timeout_and_text(tabs):
    page = tabs.pages()[0]
    assert "saved to" in _call("browser_screenshot", "drive")
    assert page.options == {"full_page": False}
    page.hidden = True
    assert _call("browser_screenshot", "drive") \
        == "ERROR running browser_screenshot: Page.screenshot: Timeout exceeded"
