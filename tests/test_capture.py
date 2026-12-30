"""Capture des images : correspondance tolérante, arrêt anticipé du défilement, repli par Chrome."""

import base64

import httpx

from traduction_webtoon import browser, crawler
from traduction_webtoon.browser import _Capture, find_image
from traduction_webtoon.crawler import Fetcher

PATH = "/hi/bEqPbYfoMT0GmynlLgqfoD5s0oEpfuKi3R0V"


def test_find_image_ignores_subdomain_and_query_but_not_banal_paths():
    images = {f"https://8pl.old.site{PATH}.webp?x=1": b"a", "https://a.test/logo.png": b"b"}
    assert find_image(images, f"https://447.new.site{PATH}.webp") == f"https://8pl.old.site{PATH}.webp?x=1"
    assert find_image(images, "https://b.test/logo.png") is None
    assert find_image(images, f"https://447.new.site{PATH}-autre.webp") is None


def test_fetcher_get_uses_the_tolerant_match_without_any_request():
    def refuse(request):
        raise AssertionError("aucune requête attendue")

    f = Fetcher(allow_private=True, delay=0, transport=httpx.MockTransport(refuse),
                render=lambda *a: ([], {}), sleep=lambda s: None)
    f._captured = {f"https://8pl.old.site{PATH}.webp": b"data"}
    assert f.get(f"https://447.new.site{PATH}.webp") == (b"data", "image", f"https://447.new.site{PATH}.webp")
    assert f.stats == {"captured": 1, "downloaded": 0}


class Response:
    def __init__(self, url, body=b"x", status=200, kind="image", fail=0):
        self.url, self.status, self._body, self.fail = url, status, body, fail
        self.request = type("R", (), {"resource_type": kind})()

    def body(self):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("pas prête")
        return self._body


def test_capture_reads_each_body_at_once_and_retries_late_ones():
    images = {}
    capture = _Capture(images)
    capture.on_response(Response("https://x/a.jpg", b"A"))
    capture.on_response(Response("https://x/b.jpg", b"B", fail=1))
    capture.on_response(Response("https://x/c.css", kind="stylesheet"))
    capture.on_response(Response("https://x/d.jpg", status=404))
    assert images == {"https://x/a.jpg": b"A"}
    capture.drain()
    assert images == {"https://x/a.jpg": b"A", "https://x/b.jpg": b"B"}
    assert capture.seen == {"https://x/a.jpg", "https://x/b.jpg"}


class EarlyPage:
    """Liste complète dès le départ (tout est chargé) mais le bas de la page est loin."""

    def __init__(self, count=12):
        self.count, self.steps = count, 0
        self.viewport_size = {"width": 1280, "height": 1000}
        self.mouse = type("M", (), {"move": lambda *a: None, "wheel": lambda *a: None})()

    def wait_for_load_state(self, *a, **k):
        pass

    def wait_for_timeout(self, ms):
        pass

    def content(self):
        return "<html></html>"

    def locator(self, *a, **k):
        return type("L", (), {"count": lambda self: 0})()

    def evaluate(self, js, arg=None):
        if js is browser.SCROLL_INNER_JS:
            self.steps += 1
            return True
        if js is browser.STATE_JS:
            return {"imgs": [[f"https://x/{i:03d}.jpg", "", "", "", ""] for i in range(self.count)],
                    "pending": 0, "loaded": self.count, "end": False, "height": 1000}
        return []  # passe finale : rien de non chargé


def test_scroll_stops_early_when_the_list_is_complete_and_stable(monkeypatch):
    page = EarlyPage()
    snapshots = browser._scroll(page)
    assert page.steps <= 2  # 2 relevés identiques suffisent, pas de course jusqu'en bas
    assert snapshots[-2].count("<img ") == 12


def test_scroll_keeps_going_when_the_list_is_too_short(monkeypatch):
    monkeypatch.setattr(browser.scroll, "END_QUIET_S", 0)
    page = EarlyPage(count=3)
    page.evaluate_state = None
    monkeypatch.setattr(browser.scroll, "MAX_SCROLLS", 8)
    monkeypatch.setattr(browser.scroll, "MAX_SECONDS", 5)
    browser._scroll(page)
    assert page.steps == 8  # secours : défilement actuel


class FakeCdp:
    def __init__(self, resources, contents):
        self.resources, self.contents, self.calls, self.detached = resources, contents, [], False

    def send(self, method, params=None):
        self.calls.append(method)
        if method == "Page.getResourceTree":
            return {"frameTree": {"frame": {"id": "F"}, "resources": self.resources}}
        if method == "Page.getResourceContent":
            return self.contents[params["url"]]
        return {}

    def detach(self):
        self.detached = True


class FakeContext:
    def __init__(self, cdp):
        self.cdp = cdp

    def new_cdp_session(self, page):
        return self.cdp


def test_missing_images_come_from_chrome_cache_even_on_another_subdomain():
    images = {"https://x/have.jpg": b"1"}
    capture = _Capture(images)
    new = f"https://447.new.site{PATH}.webp"
    capture.see(["https://x/have.jpg", new, "https://x/gone.jpg"])
    cdp = FakeCdp(
        [{"type": "Image", "url": f"https://8pl.old.site{PATH}.webp"}, {"type": "Script", "url": "s.js"}],
        {f"https://8pl.old.site{PATH}.webp": {"content": base64.b64encode(b"IMG").decode(),
                                              "base64Encoded": True}},
    )
    assert browser._fill_from_chrome(FakeContext(cdp), object(), capture) == 1
    assert images[new] == b"IMG"
    assert capture.missing() == ["https://x/gone.jpg"]
    assert cdp.detached and "Network.enable" not in cdp.calls  # lecture du cache seulement


def test_chrome_fallback_never_fails_the_read():
    capture = _Capture({})
    capture.see(["https://x/a.jpg"])

    class Broken:
        def new_cdp_session(self, page):
            raise RuntimeError("pas de CDP")

    assert browser._fill_from_chrome(Broken(), object(), capture) == 0
    assert browser._fill_from_chrome(Broken(), object(), None) == 0
    assert crawler.Fetcher  # import utilisé
