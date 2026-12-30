"""Caractérisation de `browser._scroll`, `_sweep` et de l'arrêt anticipé, avec une page factice.

Filet posé avant la refonte de `_scroll` : on fige la suite d'appels faits à la page (ordre, pas de
défilement, instantanés), pas la façon dont le code est écrit."""

import time

import pytest

from traduction_webtoon import browser


class Locator:
    def __init__(self, page):
        self.page = page
        self.first = self

    def count(self):
        return 1 if self.page.more_left > 0 else 0

    def is_visible(self):
        return self.page.more_visible

    def click(self):
        self.page.log.append("more")
        self.page.more_left -= 1
        self.page.total += self.page.more_adds


class Mouse:
    def __init__(self, page):
        self.page = page

    def move(self, x, y):
        self.page.log.append(("move", x, y))

    def wheel(self, dx, dy):
        self.page.log.append(("wheel", dy))
        self.page.advance(dy)


class Page:
    """Lecteur scripté : `per_step` images de plus à chaque pas vers le bas, jusqu'à `total`."""

    def __init__(self, total=6, per_step=3, height=1000, inner=True, pending=0, loaded=None,
                 end=None, viewport={"width": 1280, "height": 1000}):  # noqa: B006
        self.total, self.per_step, self.height, self.inner = total, per_step, height, inner
        self.pending, self.loaded, self.end = pending, loaded, end
        self.viewport_size = viewport
        self.shown = 0
        self.log = []
        self.mouse = Mouse(self)
        self.more_left, self.more_adds, self.more_visible = 0, 0, True
        self.html = None

    def advance(self, step):
        if step > 0:
            self.shown = min(self.shown + self.per_step, self.total)

    def wait_for_load_state(self, state, timeout):
        self.log.append(("load", state, timeout))

    def wait_for_timeout(self, ms):
        self.log.append(("wait", ms))

    def locator(self, selector, has_text=None):
        assert selector == "button" and has_text is browser.LOAD_MORE
        return Locator(self)

    def content(self):
        self.log.append("content")
        return self.html if self.html is not None else f"<p>{self.shown}</p>"

    def evaluate(self, js, arg=None):
        if js == browser.SCROLL_INNER_JS:
            self.log.append(("inner", arg))
            if self.inner:
                self.advance(arg)
            return self.inner
        if js == browser.STATE_JS:
            end = self.shown >= self.total if self.end is None else self.end
            return {
                "imgs": [[f"https://x/img/{i:04d}.jpg", "c", "", "", ""] for i in range(self.shown)],
                "pending": self.pending,
                "loaded": self.shown if self.loaded is None else self.loaded,
                "end": end, "height": self.height,
            }
        if js == browser.UNLOADED_JS % browser.SWEEP_MIN_WIDTH:
            self.log.append("unloaded")
            return []
        raise AssertionError(f"script inattendu : {js[:60]}")

    def steps(self):
        return [e[1] for e in self.log if isinstance(e, tuple) and e[0] == "inner"]


@pytest.fixture
def clock(monkeypatch):
    """Horloge factice : n'avance que par les attentes de la page (ou à la main)."""
    now = [1000.0]
    monkeypatch.setattr(browser.scroll.time, "monotonic", lambda: now[0])
    return now


def timed(page, clock):
    plain = page.wait_for_timeout

    def wait(ms):
        clock[0] += ms / 1000
        plain(ms)

    page.wait_for_timeout = wait
    return page


def test_golden_call_sequence(clock):
    page = timed(Page(total=3, per_step=3), clock)
    snapshots = browser._scroll(page)
    head = [("load", "networkidle", browser.FIRST_SETTLE_MS), "content", ("move", 640, 500)]
    assert page.log[: len(head)] == head
    assert page.log[len(head)] == ("inner", 2000)
    assert page.log[len(head) + 1] == ("wait", browser.scroll.SCROLL_PAUSE_MS)
    # Fin : balayage des images, repos réseau court, instantané final.
    assert page.log[-3:] == ["unloaded", ("load", "networkidle", browser.SETTLE_MS), "content"]
    assert snapshots[0] == "<p>0</p>" and snapshots[-1] == "<p>3</p>"
    assert snapshots[-2].startswith('<html><body><img src="https://x/img/0000.jpg" class="c">')


def test_golden_step_pattern_at_the_end(clock):
    page = timed(Page(total=6, per_step=3), clock)
    browser._scroll(page)
    steps = page.steps()
    # Deux pas vers le bas, puis des allers-retours (demi-écran en arrière) jusqu'à la confirmation.
    assert steps[:6] == [2000, 2000, -500, 2000, -500, 2000]
    assert set(steps) == {2000, -500}


def test_minimum_step_and_minimum_step_back(clock):
    page = timed(Page(total=3, height=100), clock)
    browser._scroll(page)
    assert set(page.steps()) == {browser.MIN_STEP, -(browser.MIN_STEP // 2)}


def test_wheel_is_the_fallback_when_there_is_no_inner_scroller(clock):
    page = timed(Page(total=6, inner=False), clock)
    browser._scroll(page)
    wheels = [e[1] for e in page.log if isinstance(e, tuple) and e[0] == "wheel"]
    assert wheels == page.steps() and wheels


def test_default_viewport_when_page_has_none(clock):
    page = timed(Page(total=3, viewport=None), clock)
    browser._scroll(page)
    assert ("move", 640, 500) in page.log


def test_stops_at_max_scrolls(clock, monkeypatch):
    monkeypatch.setattr(browser.scroll, "MAX_SCROLLS", 7)
    page = timed(Page(total=10_000, per_step=1), clock)
    browser._scroll(page)
    assert len(page.steps()) == 7


def test_periodic_snapshots_only_when_html_changes(clock, monkeypatch):
    monkeypatch.setattr(browser.scroll, "MAX_SCROLLS", 9)
    monkeypatch.setattr(browser.scroll, "SNAPSHOT_EVERY", 3)
    page = timed(Page(total=10_000, per_step=1), clock)
    snapshots = browser._scroll(page)
    assert snapshots[:4] == ["<p>0</p>", "<p>3</p>", "<p>6</p>", "<p>9</p>"]
    static = timed(Page(total=10_000, per_step=1), clock)
    static.html = "<p>fixe</p>"
    snapshots = browser._scroll(static)
    assert len(snapshots) == 3  # premier, synthétique, final : aucun doublon périodique


def test_overall_deadline(clock, monkeypatch):
    monkeypatch.setattr(browser.scroll, "MAX_SECONDS", 1)
    page = timed(Page(total=10_000, per_step=1), clock)
    browser._scroll(page)
    # 100 ms par pas (pause + une relecture, une image de plus) : la seconde coupe la boucle.
    assert len(page.steps()) in (10, 11)


def test_pending_images_are_waited_for_at_most_load_wait_ms(clock, monkeypatch):
    monkeypatch.setattr(browser.scroll, "MAX_SCROLLS", 2)
    monkeypatch.setattr(browser.scroll, "SCROLL_PAUSE_MS", 7)
    page = timed(Page(total=6, pending=1), clock)
    browser._scroll(page)
    waits = [e[1] for e in page.log if isinstance(e, tuple) and e[0] == "wait"]
    assert waits.count(browser.LOAD_POLL_MS) == 2 * browser.LOAD_WAIT_MS // browser.LOAD_POLL_MS


def test_does_not_conclude_before_the_quiet_delay(clock):
    page = timed(Page(total=3), clock)
    began = clock[0]
    browser._scroll(page)
    assert clock[0] - began >= browser.END_QUIET_S


def test_load_more_is_clicked_then_scrolling_resumes(clock):
    page = timed(Page(total=3), clock)
    page.more_left, page.more_adds = 2, 3
    browser._scroll(page)
    assert page.log.count("more") == 2
    assert page.shown == 9
    after_click = page.log[page.log.index("more") + 1]
    assert after_click == ("load", "networkidle", browser.SETTLE_MS)


def test_load_more_is_bounded(clock, monkeypatch):
    monkeypatch.setattr(browser.scroll, "MAX_LOAD_MORE", 3)
    page = timed(Page(total=3), clock)
    page.more_left = 100
    browser._scroll(page)
    assert page.log.count("more") == 3


def test_hidden_load_more_is_not_clicked(clock):
    page = timed(Page(total=3), clock)
    page.more_left, page.more_visible = 1, False
    browser._scroll(page)
    assert "more" not in page.log


def test_data_urls_are_not_kept(clock):
    class DataPage(Page):
        def evaluate(self, js, arg=None):
            state = super().evaluate(js, arg)
            if js == browser.STATE_JS:
                state["imgs"].append(["data:image/gif;base64,AAAA", "", "", "", ""])
                state["imgs"].append(["", "", "", "", ""])
            return state

    page = timed(DataPage(total=3), clock)
    synthetic = browser._scroll(page)[-2]
    assert synthetic.count("<img") == 3 and "data:" not in synthetic


def test_no_image_means_no_synthetic_snapshot(clock):
    page = timed(Page(total=0), clock)
    assert browser._scroll(page) == ["<p>0</p>", "<p>0</p>"]


def test_settle_swallows_timeouts(clock):
    page = timed(Page(total=3), clock)

    def never_idle(*a, **k):
        raise TimeoutError("jamais au repos")

    page.wait_for_load_state = never_idle
    assert browser._scroll(page)


# --- arrêt anticipé -----------------------------------------------------------------------


class Seen(browser._Capture):
    def __init__(self, covered):
        super().__init__({})
        self.append("réponse")  # `_Capture` est une liste : vide, elle est « fausse »
        self.covered = covered
        self.drained = 0

    def covers(self, urls):
        list(urls)
        return self.covered

    def drain(self):
        self.drained += 1


def with_capture(capture, function):
    token = browser.current_capture.set(capture)
    try:
        return function()
    finally:
        browser.current_capture.reset(token)


def test_early_stop_skips_the_sweep_when_capture_covers_everything(clock):
    page = timed(Page(total=10, per_step=10, end=False), clock)
    capture = Seen(True)
    with_capture(capture, lambda: browser._scroll(page))
    assert len(page.steps()) == 2  # deux relevés identiques
    assert "unloaded" not in page.log
    assert capture.drained and len(capture.wanted) == 10


def test_early_stop_without_capture_still_sweeps(clock):
    page = timed(Page(total=10, per_step=10, end=False), clock)
    browser._scroll(page)
    assert len(page.steps()) == 2 and "unloaded" in page.log


def test_no_early_stop_with_few_images(clock, monkeypatch):
    monkeypatch.setattr(browser.scroll, "MAX_SCROLLS", 6)
    page = timed(Page(total=browser.EARLY_MIN_IMAGES - 1, per_step=10, end=False), clock)
    browser._scroll(page)
    assert len(page.steps()) == 6


@pytest.mark.parametrize(("count", "pending", "loaded", "covered", "expected"), [
    (4, 0, 4, True, False),
    (5, 0, 5, False, True),
    (5, 1, 5, True, False),
    (5, 0, 4, False, False),
    (5, 0, 0, True, True),
])
def test_list_complete(count, pending, loaded, covered, expected):
    state = {"imgs": [[f"u{i}"] for i in range(count)], "pending": pending, "loaded": loaded}
    assert browser._list_complete(state, Seen(covered)) is expected


def test_capture_without_any_response_does_not_count_as_covering():
    capture = Seen(True)
    capture.clear()
    state = {"imgs": [["u"]] * 5, "pending": 0, "loaded": 0}
    assert browser._list_complete(state, capture) is False


def test_sweep_rounds_stop_after_three_or_when_nothing_is_left(clock, monkeypatch):
    calls = []
    monkeypatch.setattr(browser.scroll, "_sweep", lambda page, images: calls.append(1) or 1)
    browser._scroll(timed(Page(total=3), clock))
    assert len(calls) == browser.SWEEP_ROUNDS
    calls.clear()
    monkeypatch.setattr(browser.scroll, "_sweep", lambda page, images: calls.append(1) or 0)
    browser._scroll(timed(Page(total=3), clock))
    assert len(calls) == 1


# --- _sweep -------------------------------------------------------------------------------


class Sweep:
    """Page dont les images `missing` ne se chargent jamais."""

    def __init__(self, missing, retry=0):
        self.missing, self.retry, self.visited, self.retries = missing, retry, [], 0

    def wait_for_timeout(self, ms):
        time.sleep(0)

    def evaluate(self, js, arg=None):
        if js == browser.UNLOADED_JS % browser.SWEEP_MIN_WIDTH:
            return list(self.missing)
        if js == browser.VISIT_JS:
            self.visited.append(arg)
            return arg != 99
        if js == browser.LOADED_JS % browser.SWEEP_MIN_WIDTH:
            return arg not in self.missing
        if js == browser.RETRY_JS:
            self.retries += 1
            return self.retry
        assert js == browser.STATE_JS
        return {"imgs": [], "pending": 0, "loaded": 0, "end": True, "height": 1}


def test_sweep_visits_each_missing_image_and_reports_what_is_left():
    page = Sweep([1, 2, 99], retry=1)
    assert browser._sweep(page, {}) == 3
    assert page.visited == [1, 2, 99]
    assert page.retries == 2  # pas de nouvel essai pour une image disparue


def test_sweep_is_bounded(monkeypatch):
    monkeypatch.setattr(browser.scroll, "SWEEP_MAX", 2)
    page = Sweep([1, 2, 3, 4])
    browser._sweep(page, {})
    assert page.visited == [1, 2]
    monkeypatch.setattr(browser.scroll, "SWEEP_SECONDS", -1)
    page = Sweep([1, 2])
    browser._sweep(page, {})
    assert page.visited == []


def test_sweep_survives_a_broken_page():
    class Broken(Sweep):
        def evaluate(self, js, arg=None):
            if js == browser.VISIT_JS:
                raise RuntimeError("navigation")
            return super().evaluate(js, arg)

    assert browser._sweep(Broken([1, 2]), {}) == 2

    class Gone(Sweep):
        def evaluate(self, js, arg=None):
            raise RuntimeError("fermée")

    assert browser._sweep(Gone([]), {}) == 0

    class Odd(Sweep):
        def evaluate(self, js, arg=None):
            return None

    assert browser._sweep(Odd([]), {}) == 0


def test_synthetic_snapshot_escapes_and_omits_empty_attributes():
    html = browser._synthetic_snapshot({'u?a=1&b="2"': ("", "<x>", "", "800")})
    assert html == ('<html><body><img src="u?a=1&amp;b=&quot;2&quot;" alt="&lt;x&gt;" '
                    'width="800"></body></html>')
