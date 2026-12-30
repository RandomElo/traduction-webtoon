"""Sites en JavaScript (avec un vrai navigateur s'il y en a un), Ollama et modèles Argos."""

import json
import threading
import zipfile
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from test_traduction_webtoon import make_page, png

from traduction_webtoon import browser, offline, translate
from traduction_webtoon.browser import BrowserError, render
from traduction_webtoon.crawler import Fetcher, chapter_images, find_series
from traduction_webtoon.models import Block

SERIES = """<meta charset="utf-8"><title>Série JS</title><div id="l"></div><script>
for (const n of [1, 2]) l.insertAdjacentHTML('beforeend',
  `<a href="/chapter-${n}.html">Chapitre ${n}</a>`)</script>"""
# Les pages n'arrivent qu'au défilement, et une adresse locale interdite est tentée.
CHAPTER = """<div id="c" style="min-height:6000px"></div><script>
let n = 0; const add = () => { if (n < 4) c.insertAdjacentHTML('beforeend',
  `<img src="/p${++n}.png" style="display:block;height:1500px">`) };
add(); addEventListener('scroll', add)</script>"""


@pytest.fixture
def site(tmp_path):
    (tmp_path / "index.html").write_text(SERIES, "utf-8")
    (tmp_path / "chapter-1.html").write_text(CHAPTER, "utf-8")
    for i in range(1, 5):
        (tmp_path / f"p{i}.png").write_bytes(png(make_page()))

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(tmp_path)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.mark.browser
def test_javascript_site(site):
    fetcher = Fetcher(allow_private=True, delay=0)
    try:
        title, chapters = find_series(fetcher, site + "/")
        if len(chapters) < 2:
            try:
                render(site + "/", allow_private=True)
            except BrowserError:
                pytest.skip("aucun navigateur disponible")
        assert title == "Série JS" and [c.number for c in chapters] == [1, 2]
        pages = chapter_images(fetcher, chapters[0].url)
        assert [url.rsplit("/", 1)[1] for url, _ in pages] == [f"p{i}.png" for i in range(1, 5)]
    finally:
        fetcher.close()


def test_browser_cannot_reach_local_network(site):
    with pytest.raises(Exception, match="privée|refusée"):
        render(site + "/")


def test_ollama_translation(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", raising=False)

    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "nomic-embed"},
                                                        {"name": "qwen3:8b"}]})
        body = json.loads(request.content)
        assert body["model"] == "qwen3:8b" and body["stream"] is False
        content = json.dumps({"translations": [{"id": 1, "french": "Salut"}]})
        return httpx.Response(200, json={"message": {"content": content}})

    blocks = [Block(1, [0, 0, 1, 1], source_text="Hi")]
    translate.translate_ollama(blocks, "en", transport=httpx.MockTransport(handler))
    assert blocks[0].translation == "Salut"


def test_argos_extraction_keeps_only_the_model(tmp_path):
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for name in ("p/model/model.bin", "p/sentencepiece.model", "p/stanza/x.pt",
                     "p/model/../../evil"):
            zf.writestr(name, "x")
    offline.extract(archive, tmp_path / "out")
    found = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    assert found == ["a.zip", "out/model/model.bin", "out/sentencepiece.model"]


CAPTCHA = """<meta charset="utf-8"><title>Just a moment...</title>
<button onclick="document.cookie='ok=1'; location.reload()">Je suis humain</button>
<script>if (document.cookie.includes('ok=1')) { document.title = 'Série';
  document.body.innerHTML = '<a href="/chapter-1.html">Chapitre 1</a>' }</script>"""


@pytest.mark.browser
def test_captcha_waits_for_the_human(site, tmp_path, monkeypatch):
    (tmp_path / "captcha.html").write_text(CAPTCHA, "utf-8")
    monkeypatch.setattr(browser.session, "AUTO_WAIT", 1)
    monkeypatch.setattr(browser.session, "HUMAN_WAIT", 2)
    profile = tmp_path / "profile"
    options = {"allow_private": True, "profile": profile, "show": False}
    try:
        with pytest.raises(browser.CaptchaError):  # personne ne clique
            browser.render(site + "/captcha.html", **options)
    except browser.BrowserError as exc:
        pytest.skip(f"aucun navigateur : {exc}")
    html, _ = browser.render(
        site + "/captcha.html", on_challenge=lambda page: page.click("button"), **options
    )
    assert "Chapitre 1" in html[-1]


def navigating(message):
    """Erreur de Playwright pendant une navigation (aussi RuntimeError, attendu par les tests)."""
    from playwright.sync_api import Error

    return type("Navigating", (Error, RuntimeError), {})(message)


class FakePage:
    def __init__(self, title="Série", challenge=False, broken=False, closed=False):
        self._title, self._challenge, self._broken, self._closed = title, challenge, broken, closed

    def title(self):
        if self._broken:
            raise navigating("navigation en cours")
        return self._title

    def evaluate(self, script):
        return self._challenge

    def is_closed(self):
        return self._closed


@pytest.mark.parametrize("title", [
    "Just a moment...", "Attention Required! | Cloudflare", "Verify you are human",
    "Are you a robot?", "Un instant…", "Vérification de sécurité", "CAPTCHA",
])
def test_challenge_detected_from_title(title):
    assert browser._is_challenge(FakePage(title=title))


def test_challenge_detected_from_widget_on_a_nearly_empty_page():
    assert browser._is_challenge(FakePage(challenge=True))


def test_normal_page_is_not_a_challenge():
    assert not browser._is_challenge(FakePage(title="Chapitre 3 - Ma série"))


def test_page_changing_under_us_counts_as_a_challenge_unless_closed():
    assert browser._is_challenge(FakePage(broken=True))
    with pytest.raises(RuntimeError):
        browser._is_challenge(FakePage(broken=True, closed=True))


def test_passes_gives_up_after_the_delay():
    class Page(FakePage):
        def wait_for_timeout(self, ms):
            pass

    assert browser._passes(Page(), 1)
    assert not browser._passes(Page(title="Just a moment"), 0)


def test_capitals_are_normalised_before_offline_translation():
    assert offline.sentence_case("WAIT! I AM HERE.") == "Wait! I am here."
    assert offline.sentence_case("Paris is nice") == "Paris is nice"


def test_waiting_state_is_set_only_while_waiting_and_read_by_the_server():
    assert browser.waiting.url is None
    with pytest.raises(RuntimeError), browser.waiting.waiting_for("https://example.org/c"):
        assert browser.waiting.url == "https://example.org/c"
        raise RuntimeError("fenêtre fermée")
    assert browser.waiting.url is None  # remis à zéro même après une erreur


def test_render_splits_headless_then_visible(monkeypatch):
    pytest.importorskip("playwright")
    from contextlib import contextmanager

    @contextmanager
    def no_guard(allow_private):
        yield None

    steps = []
    monkeypatch.setattr(browser.session, "check_url", lambda *a: None)
    monkeypatch.setattr(browser.session, "_guard_proxy", no_guard)
    monkeypatch.setattr(browser.session, "_try_headless", lambda *a: steps.append("headless"))
    monkeypatch.setattr(
        browser.session, "_solve_visible", lambda *a: steps.append("visible") or ["<html>"]
    )
    monkeypatch.setattr(browser.config, "has_display", lambda: True)

    class FakePlaywright:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    from playwright import sync_api

    monkeypatch.setattr(sync_api, "sync_playwright", FakePlaywright)
    assert browser.render("https://example.org/") == (["<html>"], {})
    assert steps == ["headless", "visible"]
    monkeypatch.setattr(browser.config, "has_display", lambda: False)
    with pytest.raises(browser.CaptchaError, match="aucun écran"):
        browser.render("https://example.org/")
    assert browser.render("https://example.org/", show=False)[0] == ["<html>"]


# --- Navigateur discret, fenêtre de vérification, progression -------------------------------


def test_launch_options_hide_the_automation_marks():
    options = browser._options()
    assert "--enable-automation" in options["ignore_default_args"]
    assert "--disable-blink-features=AutomationControlled" in options["args"]
    assert browser._candidates()[0] == {"channel": "chrome"}


def test_visit_keeps_the_guards_and_adds_no_fingerprint_tricks(monkeypatch, tmp_path):
    calls = {}

    class Context:
        pages = ()

        def add_init_script(self, script):
            calls["init"] = script

        def route(self, pattern, handler):
            calls.setdefault("routes", []).append(pattern)

        def route_web_socket(self, pattern, handler):
            calls["ws"] = pattern

        def on(self, *a):
            pass

        def new_page(self):
            class Page:
                def goto(self, *a, **k):
                    return None

            return Page()

    class Chromium:
        def launch_persistent_context(self, profile, **kwargs):
            calls["kwargs"] = kwargs
            return Context()

    class Playwright:
        chromium = Chromium()

    browser._visit(Playwright(), "https://example.org/", False, {}, str(tmp_path), True, "http://g")
    kwargs = calls["kwargs"]
    assert "locale" not in kwargs and "timezone_id" not in kwargs
    assert kwargs["proxy"]["server"] == "http://g"
    assert "init" not in calls
    assert calls["ws"] == "**/*" and calls["routes"] == ["**/*"]


class NavigatingPage(FakePage):
    """Page dont le titre échoue pendant une redirection puis devient normal."""

    def __init__(self, error, closed_after=False):
        super().__init__(challenge=False, broken=True)
        self.error, self.calls, self.closed_after = error, 0, closed_after

    def title(self):
        self.calls += 1
        if self.calls < 3:
            raise self.error
        return "Série"

    def wait_for_timeout(self, ms):
        if self.calls == 1:
            raise self.error  # le site recharge la page pendant l'attente


def _fake_visit(page):
    class Context:
        def close(self):
            pass

    return lambda *a: (Context(), page, [], 200)


def test_navigation_during_the_visible_wait_is_not_a_closed_window(monkeypatch):
    pytest.importorskip("playwright")
    from playwright.sync_api import Error

    page = NavigatingPage(Error("Execution context was destroyed, most likely because of a navigation"))
    monkeypatch.setattr(browser.session, "_visit", _fake_visit(page))
    monkeypatch.setattr(browser.session, "_scroll", lambda p: ["<html>ok"])
    result = browser._solve_visible(None, "https://e.org/", False, {}, "p", None, True, None)
    assert result == ["<html>ok"]


def test_really_closed_window_is_reported_and_other_errors_keep_their_message(monkeypatch):
    pytest.importorskip("playwright")
    from playwright.sync_api import Error

    closed = FakePage(closed=True)
    monkeypatch.setattr(browser.session, "_visit", _fake_visit(closed))
    monkeypatch.setattr(browser.session, "_passes", lambda p, s: (_ for _ in ()).throw(Error("boom")))
    with pytest.raises(browser.CaptchaError, match="Fenêtre fermée"):
        browser._solve_visible(None, "https://e.org/", False, {}, "p", None, True, None)

    monkeypatch.setattr(browser.session, "_visit", _fake_visit(FakePage()))
    with pytest.raises(browser.BrowserError, match="boom") as info:
        browser._solve_visible(None, "https://e.org/", False, {}, "p", None, True, None)
    assert not isinstance(info.value, browser.CaptchaError)

    monkeypatch.setattr(
        browser.session, "_passes",
        lambda p, s: (_ for _ in ()).throw(Error("Target page, context or browser has been closed")),
    )
    with pytest.raises(browser.CaptchaError, match="Fenêtre fermée"):
        browser._solve_visible(None, "https://e.org/", False, {}, "p", None, True, None)


def test_connection_closed_error_is_not_a_closed_window():
    assert not browser.CLOSED_MESSAGE.search("net::ERR_CONNECTION_CLOSED at https://x")
    assert browser.CLOSED_MESSAGE.search("Target page, context or browser has been closed")


def test_progress_transitions():
    from traduction_webtoon import progress

    p = progress.Progress()
    assert p.snapshot() is None
    p.set("browser")  # sans lecture en cours : ignoré
    assert p.snapshot() is None
    p.start("https://comix.st/title/x")
    snap = p.snapshot()
    assert snap["stage"] == "reading" and snap["host"] == "comix.st" and snap["elapsed"] >= 0
    p.set("blocked")
    assert "bloque les robots" in p.snapshot()["text"]
    p.set("human")
    assert "faites la vérification" in p.snapshot()["text"]
    p.fail("Erreur HTTP 403 pour https://comix.st/", 403)
    snap = p.snapshot()
    assert snap["stage"] == "error" and "403" in snap["error"] and "robots" in snap["hint"]
    p.set("browser")  # après l'échec, rien ne change
    assert p.snapshot()["stage"] == "error"
    p.finish()  # l'erreur reste affichée
    assert p.snapshot()["stage"] == "error"
    p.start("https://comix.st/")
    p.finish()
    assert p.snapshot() is None


def test_progress_hints():
    from traduction_webtoon import progress

    assert progress.hint_for("Fenêtre fermée avant la fin de la vérification")
    assert progress.hint_for("pas faite à temps")
    assert progress.hint_for("autre chose") is None


class FakeProcess:
    def __init__(self, command, **kwargs):
        self.command, self.code, self.terminated, self.killed = command, None, False, False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated, self.code = True, 0

    def kill(self):
        self.killed, self.code = True, -9

    def wait(self, timeout=None):
        return self.code


class FakeCdpPage:
    def is_closed(self):
        return False


class FakeCdpContext:
    def __init__(self):
        self.pages = [FakeCdpPage()]
        self.routes, self.handlers, self.ws = [], {}, []

    def route(self, pattern, handler):
        self.routes.append(pattern)

    def on(self, name, handler):
        self.handlers[name] = handler

    def route_web_socket(self, pattern, handler):
        self.ws.append(pattern)


class FakeCdpBrowser:
    def __init__(self):
        self.contexts, self.closed = [FakeCdpContext()], False

    def close(self):
        self.closed = True


def _cdp_playwright(browser=None, error=None):
    class Chromium:
        def connect_over_cdp(self, endpoint):
            if error:
                raise error
            Chromium.endpoint = endpoint
            return browser

    class Playwright:
        chromium = Chromium()

    return Playwright()


def _patch_chrome(monkeypatch, found="/usr/bin/google-chrome"):
    started = []

    def popen(command, **kwargs):
        started.append(FakeProcess(command))
        return started[-1]

    monkeypatch.setattr(browser.chrome.shutil, "which", lambda name: found if name == "google-chrome" else None)
    monkeypatch.setattr(browser.chrome.subprocess, "Popen", popen)
    monkeypatch.setattr(browser.config, "browser_path", lambda: None)
    monkeypatch.setattr(browser.config, "https_proxy", lambda: None)
    return started


def test_free_port_is_on_loopback_and_usable():
    port = browser._free_port()
    assert 1024 <= port <= 65535
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))


def test_real_chrome_command_has_no_automation_flags():
    command = browser._chrome_command("/c", 9222, "/prof", "http://127.0.0.1:5", "https://e.org/")
    assert command[0] == "/c" and command[-1] == "https://e.org/"
    assert "--remote-debugging-port=9222" in command
    assert "--remote-debugging-address=127.0.0.1" in command
    assert "--user-data-dir=/prof" in command
    assert "--proxy-server=http://127.0.0.1:5" in command
    assert "--proxy-bypass-list=<-loopback>" in command
    assert not [a for a in command if "AutomationControlled" in a or "enable-automation" in a]
    without = browser._chrome_command("/c", 1, "/p", None, "https://e.org/")
    assert not [a for a in without if a.startswith("--proxy-server")]


def test_launch_real_chrome_connects_and_closes_the_process(monkeypatch):
    started = _patch_chrome(monkeypatch)
    fake = FakeCdpBrowser()
    playwright = _cdp_playwright(fake)
    _, page, close = browser._launch_real_chrome(playwright, "https://e.org/", "/p", "http://g")
    assert playwright.chromium.endpoint.startswith("http://127.0.0.1:")
    assert page is fake.contexts[0].pages[0]
    assert started[0].command[0] == "/usr/bin/google-chrome"
    assert not started[0].terminated
    close()
    assert fake.closed and started[0].terminated


def test_launch_real_chrome_falls_back_without_chrome_or_on_connect_error(monkeypatch):
    started = _patch_chrome(monkeypatch, found=None)
    assert browser._launch_real_chrome(_cdp_playwright(FakeCdpBrowser()), "u", "/p", None) is None
    assert not started

    started = _patch_chrome(monkeypatch)
    monkeypatch.setattr(browser.chrome, "CDP_WAIT_SECONDS", 0)
    assert browser._launch_real_chrome(_cdp_playwright(error=RuntimeError("refused")), "u", "/p", None) is None
    assert started[0].terminated


def test_visit_visible_real_chrome_relies_on_the_guard_proxy(monkeypatch):
    started = _patch_chrome(monkeypatch)
    fake = FakeCdpBrowser()
    fake.contexts[0].pages[0].wait_for_load_state = lambda *a, **k: None
    context, *_ = browser._visit(
        _cdp_playwright(fake), "https://e.org/", False, {}, "/p", True, "http://g"
    )
    inner = fake.contexts[0]
    # Avec le proxy de garde, c'est lui qui contrôle le réseau : aucune interception Playwright.
    assert inner.routes == [] and inner.ws == [] and "response" in inner.handlers
    assert any(a == "--proxy-server=http://g" for a in started[0].command)
    context.close()
    assert started[0].terminated and fake.closed


def test_visit_visible_terminates_chrome_when_the_page_fails(monkeypatch):
    started = _patch_chrome(monkeypatch)
    fake = FakeCdpBrowser()

    def boom(*a, **k):
        raise RuntimeError("load failed")

    fake.contexts[0].pages[0].wait_for_load_state = boom
    with pytest.raises(RuntimeError):
        browser._visit(_cdp_playwright(fake), "https://e.org/", False, {}, "/p", True, None)
    assert started[0].terminated


def test_visit_visible_falls_back_to_playwright_launch(monkeypatch):
    _patch_chrome(monkeypatch, found=None)
    calls = {}

    class Context:
        pages = ()
        def new_page(self):
            return type("P", (), {"goto": lambda self, *a, **k: None})()

        def route(self, *a): pass
        def on(self, *a): pass
        def route_web_socket(self, *a): pass

    class Chromium:
        def launch_persistent_context(self, profile, **kwargs):
            calls["args"] = kwargs
            return Context()

    class Playwright:
        chromium = Chromium()

    browser._visit(Playwright(), "https://e.org/", False, {}, "/p", True, None)
    assert "--disable-blink-features=AutomationControlled" in calls["args"]["args"]


def test_exited_chrome_process_counts_as_a_closed_window():
    process = FakeProcess([])
    assert not browser._is_closed(FakeCdpPage(), Exception("x"), process)
    process.code = 0
    assert browser._is_closed(FakeCdpPage(), Exception("x"), process)


def test_visit_visible_real_chrome_without_guard_keeps_the_route_checks(monkeypatch):
    _patch_chrome(monkeypatch)
    fake = FakeCdpBrowser()
    fake.contexts[0].pages[0].wait_for_load_state = lambda *a, **k: None
    browser._visit(_cdp_playwright(fake), "https://e.org/", False, {}, "/p", True, None)
    inner = fake.contexts[0]
    assert inner.routes == ["**/*"] and inner.ws == ["**/*"]
