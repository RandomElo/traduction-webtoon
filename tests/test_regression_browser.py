"""Caractérisation de `browser` avant son découpage en paquet : garde réseau, capture, captcha,
choix du navigateur, lecture d'une liste de série. Aucun navigateur ni réseau réel."""

import base64
import contextlib
import subprocess

import pytest

from traduction_webtoon import browser
from traduction_webtoon.fetch import FetchError


def test_public_surface_used_by_the_rest_of_the_app():
    for name in ("render", "launch", "waiting", "BrowserError", "CaptchaError", "image_key",
                 "find_image", "current_capture", "KIND_CHAPTER", "KIND_SERIES", "PageCallback"):
        assert hasattr(browser, name), name
    assert issubclass(browser.CaptchaError, browser.BrowserError)
    assert issubclass(browser.BrowserError, FetchError)


# --- images gardées -----------------------------------------------------------------------


def test_keep_respects_the_three_caps(monkeypatch):
    monkeypatch.setattr(browser.capture, "MAX_IMAGE_BYTES", 10)
    monkeypatch.setattr(browser.capture, "MAX_KEPT_IMAGES", 2)
    monkeypatch.setattr(browser.capture, "MAX_KEPT_BYTES", 15)
    images = {}
    assert not browser._keep(images, "big", b"x" * 11)
    assert browser._keep(images, "a", b"x" * 8)
    assert not browser._keep(images, "b", b"x" * 8)  # total
    assert browser._keep(images, "a", b"x" * 10)  # remplacement : l'ancien ne compte pas
    assert browser._keep(images, "b", b"x" * 5)
    assert not browser._keep(images, "c", b"")  # nombre
    assert set(images) == {"a", "b"}


def test_image_key_and_find_image():
    a, b = "https://1.cdn.test/series/0001.jpg?x=1", "https://2.cdn.test/series/0001.jpg"
    assert browser.image_key(a) == "/series/0001.jpg"
    assert browser.image_key("https://x.test/a.png") == "https://x.test/a.png"  # chemin trop court
    assert browser.image_key("https://x.test/s%C3%A9rie/0001.jpg") == "/série/0001.jpg"
    assert browser.find_image({a: b""}, b) == a
    assert browser.find_image({a: b""}, a) == a
    assert browser.find_image({"https://y.test/a.png": b""}, "https://x.test/a.png") is None


class Response:
    def __init__(self, url, body=b"i", kind="image", status=200, fail=0):
        self.url, self._body, self.status, self.fail = url, body, status, fail
        self.request = type("R", (), {"resource_type": kind})()

    def body(self):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("pas prêt")
        return self._body


def test_capture_reads_images_now_or_later():
    images = {}
    capture = browser._Capture(images)
    for response in (Response("u/1"), Response("u/2", fail=1), Response("u/css", kind="stylesheet"),
                     Response("u/404", status=404)):
        capture.on_response(response)
    assert set(images) == {"u/1"} and capture.seen == {"u/1", "u/2"} and len(capture) == 2
    capture.drain()
    assert set(images) == {"u/1", "u/2"} and capture.late == []
    capture.see(["u/1", "u/3", "", "data:x"])
    assert capture.missing() == ["u/3"]
    assert capture.covers(["u/1", "u/2", "data:x", ""]) and not capture.covers(["u/3"])


def test_keep_images_final_pass():
    images = {"a": b"old"}
    browser._keep_images([Response("a", b"new"), Response("b"), Response("c", fail=1),
                          Response("d", kind="script"), Response("e", status=302)], images)
    assert images == {"a": b"old", "b": b"i"}


class Cdp:
    def __init__(self):
        self.detached = False

    def send(self, method, params=None):
        if method == "Page.getResourceTree":
            return {"frameTree": {"frame": {"id": "f1"}, "resources": [
                {"type": "Image", "url": "https://a.test/pages/0001.jpg"},
                {"type": "Script", "url": "https://a.test/x.js"},
            ], "childFrames": [{"frame": {"id": "f2"}, "resources": [
                {"type": "Image", "url": "https://b.test/pages/0002.jpg"}]}]}}
        if method == "Page.getResourceContent":
            if "0001" in params["url"]:
                return {"content": base64.b64encode(b"un").decode(), "base64Encoded": True}
            return {"content": "deux"}
        return {}

    def detach(self):
        self.detached = True


def test_fill_from_chrome_uses_the_cache_of_chrome():
    cdp, images = Cdp(), {}
    capture = browser._Capture(images)
    capture.see(["https://a.test/pages/0001.jpg", "https://c.test/pages/0002.jpg",
                 "https://a.test/pages/0003.jpg"])
    context = type("C", (), {"new_cdp_session": lambda self, page: cdp})()
    assert browser._fill_from_chrome(context, None, capture) == 2
    assert images == {"https://a.test/pages/0001.jpg": b"un",
                      "https://c.test/pages/0002.jpg": b"deux"}
    assert cdp.detached
    assert browser._fill_from_chrome(context, None, None) == 0
    broken = type("C", (), {"new_cdp_session": lambda self, page: 1 / 0})()
    assert browser._fill_from_chrome(broken, None, capture) == 0


# --- garde réseau -------------------------------------------------------------------------


class Fetched:
    def __init__(self, status=200, location=None, body=b"ok"):
        self.status, self._body = status, body
        self.headers = {"location": location} if location else {}

    def body(self):
        return self._body


class Route:
    def __init__(self, url, kind="document", responses=()):
        self.request = type("R", (), {"url": url, "resource_type": kind})()
        self.responses = list(responses)
        self.fetched, self.outcome = [], None

    def fetch(self, url, max_redirects, timeout):
        assert max_redirects == 0 and timeout == browser.FETCH_TIMEOUT_MS
        self.fetched.append(url)
        return self.responses.pop(0)

    def abort(self):
        self.outcome = "abort"

    def fulfill(self, response):
        self.outcome = response

    def continue_(self):
        self.outcome = "continue"


@pytest.fixture
def checked(monkeypatch):
    seen = []

    def check(url, allow_private):
        seen.append(url)
        if "interdit" in url:
            raise FetchError("adresse refusée")

    monkeypatch.setattr(browser.guard, "check_url", check)
    return seen


@pytest.mark.parametrize("kind", ["media", "font"])
def test_guard_drops_media_and_fonts(kind, checked):
    route = Route("https://a.test/x", kind)
    browser._guard(route, False, {})
    assert route.outcome == "abort" and checked == []


def test_guard_checks_every_redirect(checked):
    route = Route("https://a.test/x", "image",
                  [Fetched(302, "/y"), Fetched(301, "https://b.test/z"), Fetched()])
    images = {}
    browser._guard(route, False, images)
    assert checked == ["https://a.test/x", "https://a.test/y", "https://b.test/z"] == route.fetched
    assert isinstance(route.outcome, Fetched)
    assert images == {"https://a.test/x": b"ok"}  # gardée sous l'adresse demandée


def test_guard_refuses_a_redirect_to_a_forbidden_address(checked):
    route = Route("https://a.test/x", responses=[Fetched(302, "http://interdit/")])
    browser._guard(route, False, {})
    assert route.outcome == "abort" and len(route.fetched) == 1


def test_guard_limits_redirects_and_size(checked, monkeypatch):
    loop = Route("https://a.test/x", responses=[Fetched(302, "/x")] * browser.MAX_REDIRECTS)
    browser._guard(loop, False, {})
    assert loop.outcome == "abort" and len(loop.fetched) == browser.MAX_REDIRECTS
    monkeypatch.setattr(browser.guard, "MAX_RELAY_BYTES", 1)
    big = Route("https://a.test/x", responses=[Fetched(body=b"xx")])
    browser._guard(big, False, {})
    assert big.outcome == "abort"


class Context:
    def __init__(self):
        self.routes, self.sockets = [], []

    def route(self, pattern, handler):
        self.routes.append((pattern, handler))

    def route_web_socket(self, pattern, handler):
        self.sockets.append(handler)


def test_watch_visible_lets_chrome_fetch_but_checks_the_address(checked):
    context = Context()
    browser._watch(context, False, {}, True)
    pattern, check = context.routes[0]
    assert pattern == "**/*"
    good, bad = Route("https://a.test/"), Route("http://interdit/")
    check(good)
    check(bad)
    assert (good.outcome, bad.outcome) == ("continue", "abort")
    closed = []
    context.sockets[0](type("S", (), {"close": lambda self: closed.append(1)})())
    assert closed == [1]


def test_watch_headless_goes_through_the_guard(checked):
    context = Context()
    browser._watch(context, False, {}, False)
    route = Route("https://a.test/", responses=[Fetched()])
    context.routes[0][1](route)
    assert route.fetched == ["https://a.test/"]


def test_guard_proxy_stays_in_front_of_the_user_proxy(monkeypatch):
    started = []

    @contextlib.contextmanager
    def running(upstream=None):
        started.append(upstream)
        yield "http://127.0.0.1:1"

    monkeypatch.setattr(browser.guard_proxy, "running", running)
    monkeypatch.setattr(browser.config, "https_proxy", lambda: None)
    with browser._guard_proxy(True) as guard:
        assert guard is None
    with browser._guard_proxy(False) as guard:
        assert guard == "http://127.0.0.1:1"
    monkeypatch.setattr(browser.config, "https_proxy", lambda: "proxy:3128")
    with browser._guard_proxy(False) as guard:
        assert guard == "http://127.0.0.1:1"
    assert started == [None, "http://proxy:3128"]


# --- lancement ----------------------------------------------------------------------------


def test_options_and_command(monkeypatch):
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    plain = browser._options()
    assert "proxy" not in plain and plain["ignore_default_args"] == ["--enable-automation"]
    guarded = browser._options("http://127.0.0.1:9")
    assert guarded["proxy"] == {"server": "http://127.0.0.1:9", "bypass": "<-loopback>"}
    command = browser._chrome_command("/bin/chrome", 4000, "/p", None, "https://a.test/")
    assert command == ["/bin/chrome", "--remote-debugging-port=4000",
                       "--remote-debugging-address=127.0.0.1", "--user-data-dir=/p",
                       "--no-first-run", "--no-default-browser-check", "--window-size=1280,1000",
                       "https://a.test/"]
    assert "--proxy-bypass-list=<-loopback>" in browser._chrome_command("c", 1, "p", "g", "u")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
    assert browser._options()["proxy"]["server"] == "http://proxy:3128"
    assert "--proxy-server=http://proxy:3128" in browser._chrome_command("c", 1, "p", None, "u")


def test_first_browser_tries_the_next_candidate(monkeypatch):
    monkeypatch.setattr(browser.chrome, "_candidates", lambda: [{"channel": "a"}, {"channel": "b"}])
    tried = []

    def start(**options):
        tried.append(options["channel"])
        if options["channel"] == "a":
            raise RuntimeError("absent")
        return "ok"

    assert browser._first_browser(start) == "ok" and tried == ["a", "b"]
    with pytest.raises(browser.BrowserError, match="navigateur"):
        browser._first_browser(lambda **o: 1 / 0)


def test_custom_browser_is_the_only_candidate(monkeypatch):
    monkeypatch.setenv("TRADUCTION_WEBTOON_BROWSER", "/opt/nav")
    assert browser._candidates() == [{"executable_path": "/opt/nav"}]


def test_real_chrome_absent_or_failing_to_start(monkeypatch):
    monkeypatch.setattr(browser.chrome, "_real_chrome_path", lambda: None)
    assert browser._launch_real_chrome(None, "u", "p", None) is None
    monkeypatch.setattr(browser.chrome, "_real_chrome_path", lambda: "/nope")

    def refuse(*a, **k):
        raise OSError("introuvable")

    monkeypatch.setattr(browser.chrome.subprocess, "Popen", refuse)
    assert browser._launch_real_chrome(None, "u", "p", None) is None


class Process:
    def __init__(self, running=True, stubborn=False):
        self.running, self.stubborn, self.calls = running, stubborn, []

    def poll(self):
        return None if self.running else 0

    def terminate(self):
        self.calls.append("terminate")

    def wait(self, timeout):
        if self.stubborn and "kill" not in self.calls:
            raise subprocess.TimeoutExpired("c", timeout)

    def kill(self):
        self.calls.append("kill")


def test_stop_process_and_close():
    done = Process(running=False)
    browser._stop_process(done)
    assert done.calls == []
    stubborn = Process(stubborn=True)
    broken = type("B", (), {"close": lambda self: 1 / 0})()
    real = browser._RealChrome(type("C", (), {"pages": ["p"]})(), broken, stubborn)
    assert real.pages == ["p"]
    real.close()
    assert stubborn.calls == ["terminate", "kill"]


def test_window_hosts_expire(monkeypatch):
    monkeypatch.setattr(browser.session, "_window_hosts", {})
    now = [0.0]
    monkeypatch.setattr(browser.scroll.time, "monotonic", lambda: now[0])
    assert not browser._needs_window("a")
    browser.session._window_hosts["a"] = 0.0
    assert browser._needs_window("a")
    now[0] = browser.WINDOW_MEMORY_SECONDS + 1
    assert not browser._needs_window("a") and "a" not in browser.session._window_hosts


# --- captcha ------------------------------------------------------------------------------


def navigating(message):
    """Erreur de Playwright pendant une navigation (aussi RuntimeError, attendu par les tests)."""
    from playwright.sync_api import Error

    return type("Navigating", (Error, RuntimeError), {})(message)


class Challenge:
    def __init__(self, title="Page", element=False, closed=False, error=False):
        self._title, self.element, self.closed, self.error = title, element, closed, error

    def title(self):
        if self.error:
            raise navigating("navigation")
        return self._title

    def evaluate(self, js):
        return self.element

    def is_closed(self):
        return self.closed

    def wait_for_timeout(self, ms):
        pass


@pytest.mark.parametrize(("page", "expected"), [
    (Challenge("Just a moment..."), True),
    (Challenge("Vérification de sécurité"), True),
    (Challenge("Chapitre 1"), False),
    (Challenge(element=True), True),
    (Challenge(error=True), True),
])
def test_is_challenge(page, expected):
    assert browser._is_challenge(page) is expected


def test_is_challenge_on_a_closed_page_raises():
    with pytest.raises(RuntimeError):
        browser._is_challenge(Challenge(error=True, closed=True))


def test_passes_gives_up_after_the_delay():
    assert browser._passes(Challenge("Chapitre"), 0)
    assert not browser._passes(Challenge("captcha"), 0)


def test_is_closed_distinguishes_navigation_from_closure():
    open_page = Challenge()
    assert not browser._is_closed(open_page, RuntimeError("navigation interrupted"))
    assert browser._is_closed(open_page, RuntimeError("Target page has been closed"))
    assert browser._is_closed(Challenge(closed=True), RuntimeError("x"))
    assert browser._is_closed(open_page, RuntimeError("x"), Process(running=False))


def test_waiting_state():
    state = browser.WaitingState()
    with pytest.raises(ValueError), state.waiting_for("u"):
        assert state.url == "u"
        raise ValueError
    assert state.url is None


# --- aiguillage de render -----------------------------------------------------------------


@pytest.fixture
def rendering(monkeypatch):
    """`render` sans navigateur : on observe quel chemin est pris."""
    pytest.importorskip("playwright")
    import playwright.sync_api

    calls = []
    monkeypatch.setattr(playwright.sync_api, "sync_playwright",
                        lambda: contextlib.nullcontext(object()))
    monkeypatch.setattr(browser.session, "_guard_proxy", lambda allow: contextlib.nullcontext("g"))
    monkeypatch.setattr(browser.session, "check_url", lambda *a: None)
    monkeypatch.setattr(browser.session, "_window_hosts", {})
    monkeypatch.setattr(browser.config, "has_display", lambda: True)
    headless = {"result": ["html"]}

    def try_headless(*args):
        calls.append("headless")
        return headless["result"]

    def solve(*args):
        calls.append(("visible", args[6]))
        return ["vu"]

    monkeypatch.setattr(browser.session, "_try_headless", try_headless)
    monkeypatch.setattr(browser.session, "_solve_visible", solve)
    return calls, headless


def test_render_headless_success(rendering):
    calls, _ = rendering
    assert browser.render("https://a.test/1") == (["html"], {})
    assert calls == ["headless"]


def test_render_falls_back_to_a_window_and_remembers_the_host(rendering):
    calls, headless = rendering
    headless["result"] = None
    assert browser.render("https://a.test/1")[0] == ["vu"]
    assert browser.render("https://a.test/2")[0] == ["vu"]
    assert calls == ["headless", ("visible", True), ("visible", True)]


def test_render_blocked_goes_straight_to_the_window(rendering):
    calls, _ = rendering
    browser.render("https://a.test/1", blocked=True)
    assert calls == [("visible", True)]


def test_render_without_window_or_display(rendering, monkeypatch):
    calls, headless = rendering
    headless["result"] = None
    browser.render("https://a.test/1", show=False)
    assert calls[-1] == ("visible", False)
    monkeypatch.setattr(browser.config, "has_display", lambda: False)
    with pytest.raises(browser.CaptchaError, match="écran"):
        browser.render("https://a.test/1")


# --- liste d'une série --------------------------------------------------------------------


class Listing:
    """Liste paginée : chaque page a ses liens, « suivante » par PAGER_JS."""

    def __init__(self, pages, current=1, pager=True):
        self.pages, self.current, self.pager, self.log = pages, current, pager, []

    def wait_for_timeout(self, ms):
        pass

    def is_closed(self):
        return False

    def content(self):
        return f"<p>{self.current}</p>"

    def evaluate(self, js, arg=None):
        if js == browser.LIST_STATE_JS:
            return {"sig": str(self.current), "count": 1, "labelled": 1}
        if js == browser.LIST_LINKS_JS:
            return self.pages[self.current - 1]
        if js == browser.PAGER_JS:
            if not self.pager:
                return None
            if arg == "next":
                self.log.append("next")
                self.current += 1
                return {"clicked": True}
            if arg == "first":
                self.log.append("first")
                self.current = 1
                return {"clicked": True}
            return {"current": self.current, "total": len(self.pages),
                    "hasNext": self.current < len(self.pages), "hasFirst": self.current > 1}
        if js == browser.MORE_JS:
            return False
        assert js == browser.BOTTOM_JS
        self.log.append("bottom")
        return True


def test_series_reads_every_numbered_page_from_the_first():
    page = Listing([["a"], ["b"], ["c"]], current=2)
    seen = []
    snapshots = browser._read(page, browser.KIND_SERIES, lambda n, total, html: seen.append((n, total)))
    assert snapshots == ["<p>1</p>", "<p>2</p>", "<p>3</p>"]
    assert seen == [(1, 3), (2, 3), (3, 3)] and page.log == ["first", "next", "next"]


def test_series_stops_after_two_pages_without_new_links():
    page = Listing([["a"], ["a"], ["a"], ["b"]])
    assert len(browser._read_series(page)) == 3


def test_series_is_bounded_by_max_scrolls(monkeypatch):
    monkeypatch.setattr(browser.series, "MAX_SCROLLS", 2)
    assert len(browser._read_series(Listing([["a"], ["b"], ["c"]]))) == 2


def test_series_without_pager_scrolls_to_the_bottom(monkeypatch):
    monkeypatch.setattr(browser.series, "PAGER_GRACE_S", 0)
    monkeypatch.setattr(browser.series, "FALLBACK_WAIT_MS", 0)
    page = Listing([["a"]], pager=False)
    page.wait_for_timeout = lambda ms: None
    monkeypatch.setattr(browser.series, "LIST_BARE_STABLE_S", 0)
    assert browser._read_series(page) == ["<p>1</p>"]
    assert page.log == ["bottom"] * browser.FALLBACK_NO_NEWS


def test_wait_change():
    class Changing(Listing):
        def evaluate(self, js, arg=None):
            self.current += 1
            return {"sig": "nouveau"}

    assert browser._wait_change(Changing([[]]), "ancien", 5) is True
    assert browser._wait_change(Listing([[]]), "1", 0) is False
    assert browser._wait_page(Listing([[]]), "1", None, 0) is None
