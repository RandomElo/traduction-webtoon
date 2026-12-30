"""Lecture d'un long chapitre : suivi léger des images, peu d'instantanés complets."""

from bs4 import BeautifulSoup

from traduction_webtoon import browser
from traduction_webtoon.crawler import image_links


class FakeLocator:
    def count(self):
        return 0


class FakeMouse:
    def move(self, *a):
        pass

    def wheel(self, *a):
        pass


class FakePage:
    """Lecteur simulé : 3 images de plus à chaque défilement, jusqu'à `total`."""

    def __init__(self, total=100, per_step=3, slow_images=0):
        self.viewport_size = {"width": 1280, "height": 1000}
        self.total, self.per_step = total, per_step
        self.shown = 0
        self.contents = 0
        self.evaluations = 0
        self.slow = slow_images  # nombre de lectures avant que les images soient chargées
        self.steps = []
        self.mouse = FakeMouse()

    def wait_for_load_state(self, *a, **k):
        pass

    def wait_for_timeout(self, ms):
        pass

    def locator(self, *a, **k):
        return FakeLocator()

    def content(self):
        self.contents += 1
        return f"<html><body>{self.shown}</body></html>"

    def evaluate(self, js, arg=None):
        self.evaluations += 1
        if js is browser.SCROLL_INNER_JS:
            self.steps.append(arg)
            if arg > 0:
                self.shown = min(self.shown + self.per_step, self.total)
            self.polls_left = self.slow
            return True
        assert js is browser.STATE_JS
        pending = 0
        if getattr(self, "polls_left", 0) > 0:
            self.polls_left -= 1
            pending = 1
        return {
            "imgs": [[f"https://x/{i:03d}.jpg", "", "", "", ""] for i in range(self.shown)],
            "pending": pending, "loaded": self.shown, "end": self.shown >= self.total,
            "height": 1000,
        }


def run(page, monkeypatch):
    monkeypatch.setattr(browser.scroll, "END_QUIET_S", 0)
    return browser._scroll(page)


def found(snapshots):
    links = {}
    for html in snapshots:
        links.update(dict.fromkeys(image_links(BeautifulSoup(html, "html.parser"), "https://x/", None)))
    return list(links)


def test_few_full_snapshots_but_every_image_found(monkeypatch):
    page = FakePage(total=100)
    snapshots = run(page, monkeypatch)
    assert page.contents < 12  # avant : un instantané par pas
    assert found(snapshots) == [f"https://x/{i:03d}.jpg" for i in range(100)]


def test_synthetic_snapshot_holds_all_urls_in_order(monkeypatch):
    snapshots = run(FakePage(total=40), monkeypatch)
    synthetic = snapshots[-2]
    assert synthetic.startswith("<html><body><img ") and synthetic.endswith("</body></html>")
    assert synthetic.count("<img ") == 40
    assert synthetic.index("000.jpg") < synthetic.index("039.jpg")


def test_step_is_two_viewports(monkeypatch):
    page = FakePage(total=30)
    run(page, monkeypatch)
    assert {s for s in page.steps if s > 0} == {2000}
    assert any(s < 0 for s in page.steps)  # en bas : un aller-retour pour relancer les « scroll »


def test_waits_while_images_are_loading(monkeypatch):
    waits = []
    monkeypatch.setattr(browser.scroll, "SCROLL_PAUSE_MS", 70)
    page = FakePage(total=9, slow_images=3)
    page.wait_for_timeout = waits.append
    run(page, monkeypatch)
    assert waits.count(browser.LOAD_POLL_MS) >= 3  # attente adaptative, pas une pause fixe
    assert waits.count(browser.scroll.SCROLL_PAUSE_MS) == len(page.steps)


def test_stops_at_the_end_only_after_a_quiet_moment(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(browser.scroll.time, "monotonic", lambda: clock[0])
    page = FakePage(total=6)
    page.wait_for_timeout = lambda ms: clock.__setitem__(0, clock[0] + ms / 1000)
    monkeypatch.setattr(browser.scroll, "END_QUIET_S", 1.5)
    browser._scroll(page)
    # 6 images en 2 pas, puis au moins 1,5 s sans rien de neuf avant de conclure.
    assert len(page.steps) > 2 + browser.END_CONFIRMATIONS - 1
    assert clock[0] >= 1.5


def test_cheap_state_script_reads_images_not_html():
    assert "document.images" in browser.STATE_JS and "outerHTML" not in browser.STATE_JS


class RetryPage:
    """Une image reste vide jusqu'à ce qu'on appuie (une fois) sur « Tap to retry »."""

    def __init__(self, retries_needed=1):
        self.loaded = False
        self.retries_needed = retries_needed
        self.retries = 0

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, js, arg=None):
        if js == browser.UNLOADED_JS % browser.SWEEP_MIN_WIDTH:
            return [] if self.loaded else [0]
        if js == browser.VISIT_JS:
            return True
        if js == browser.LOADED_JS % browser.SWEEP_MIN_WIDTH:
            return self.loaded
        if js == browser.RETRY_JS:
            self.retries += 1
            self.loaded = self.retries >= self.retries_needed
            return 1
        if js == browser.STATE_JS:
            return {"imgs": [], "pending": 0, "loaded": 0, "end": True, "height": 1000}
        raise AssertionError(js[:40])


def test_sweep_presses_retry_on_a_failed_image():
    page = RetryPage()
    assert browser._sweep(page, {}) == 0
    assert page.retries == 1


def test_sweep_reports_images_that_still_fail():
    page = RetryPage(retries_needed=99)
    assert browser._sweep(page, {}) == 1
