"""Page d'une série : liste des chapitres lue par pages numérotées ou « voir plus », sans défilement de chapitre."""

import pytest
from bs4 import BeautifulSoup

from traduction_webtoon import browser, crawler, progress


class FakeListPage:
    """Série à pages numérotées : 20 lignes par page, un même chapitre proposé par plusieurs groupes."""

    def __init__(self, rows=100, per_page=20, paged=True, late_pager=0, slow_change=0):
        self.rows, self.per_page, self.paged = rows, per_page, paged
        self.current = 1
        self.polls = 0
        self.late_pager = late_pager  # contrôles avant que le pager apparaisse
        self.slow_change = slow_change  # contrôles où l'ancienne liste reste affichée après un clic
        self._pending = 0
        self.clicks = 0
        self.timeouts = 0

    @property
    def total(self):
        return -(-self.rows // self.per_page)

    def _links(self):
        shown = self.current - (1 if self._pending > 0 else 0)
        first = (shown - 1) * self.per_page
        return [f"https://x.test/s/{n}-chapter-{n // 3 + 1}" for n in range(first, min(first + self.per_page, self.rows))]

    def is_closed(self):
        return False

    def wait_for_timeout(self, ms):
        self.timeouts += 1
        self._pending = max(0, self._pending - 1)

    def content(self):
        return "<html><body>" + "".join(f'<a href="{u}">Ch.{u.rsplit("-", 1)[1]}</a>' for u in self._links()) + "</body></html>"

    def evaluate(self, js, arg=None):
        if js is browser.LIST_STATE_JS:
            links = self._links()
            self.polls += 1
            return {"sig": f"{len(links)}:{hash(tuple(links))}", "count": len(links), "labelled": len(links)}
        if js is browser.LIST_LINKS_JS:
            return self._links()
        if js is browser.PAGER_JS:
            if not self.paged or self.polls < self.late_pager:
                return None
            if arg == "next":
                self.clicks += 1
                self.current += 1
                self._pending = self.slow_change
                return {"clicked": True}
            return {"current": self.current, "total": self.total, "hasNext": self.current < self.total,
                    "hasFirst": self.current > 1}
        raise AssertionError(js)


def test_pager_reads_every_page_then_stops_at_the_last():
    page = FakeListPage(rows=100)
    seen = []
    snapshots = browser._read_series(page, lambda n, total, html: seen.append((n, total)))
    assert len(snapshots) == 5 and page.clicks == 4  # aucun clic de trop
    assert seen == [(1, 5), (2, 5), (3, 5), (4, 5), (5, 5)]


def test_pager_waits_for_the_new_page_not_the_old_list():
    page = FakeListPage(rows=60, slow_change=3)  # l'ancienne liste reste affichée un instant
    snapshots = browser._read_series(page)
    assert len(snapshots) == 3
    assert len({s for s in snapshots}) == 3  # trois pages différentes, aucune relue


def test_pager_appearing_late_is_still_found():
    page = FakeListPage(rows=40, late_pager=6)
    assert len(browser._read_series(page)) == 2


def test_no_numbered_pages_stops_quickly_without_image_scroll(monkeypatch):
    import time

    monkeypatch.setattr(browser.series, "PAGER_GRACE_S", 0.1)
    monkeypatch.setattr(browser.series, "FALLBACK_WAIT_MS", 50)
    page = FakeListPage(rows=20, paged=False)
    original = page.evaluate

    def evaluate(js, arg=None):
        if js is browser.MORE_JS:
            return False
        if js is browser.BOTTOM_JS:
            return True
        return original(js, arg)

    page.evaluate = evaluate
    page.wait_for_timeout = lambda ms: time.sleep(ms / 1000)
    started = time.monotonic()
    snapshots = browser._read_series(page)
    assert len(snapshots) == 1  # la page elle-même, rien de plus
    # Pas de délai de fin de défilement de chapitre (1,5 s) ni de passe finale.
    assert time.monotonic() - started < browser.FALLBACK_SECONDS


def test_pager_page_budget(monkeypatch):
    monkeypatch.setattr(browser.series, "MAX_SCROLLS", 3)
    assert len(browser._read_series(FakeListPage(rows=400))) == 3


def test_kind_series_does_not_scroll(monkeypatch):
    monkeypatch.setattr(browser.session, "_scroll", lambda page: pytest.fail("défilement de chapitre"))
    monkeypatch.setattr(browser.session, "_read_series", lambda page, on_page=None: ["serie"])
    assert browser._read(object(), browser.KIND_SERIES) == ["serie"]
    monkeypatch.setattr(browser.session, "_scroll", lambda page: ["chapitre"])
    assert browser._read(object(), browser.KIND_CHAPTER) == ["chapitre"]


# --- Un seul lien par numéro, numéros décimaux ----------------------------------------------


def test_one_link_per_number_sorted_first_seen_wins():
    chapters = [
        crawler.Chapter(2, "Ch.2", "u/b2"), crawler.Chapter(1, "Ch.1", "u/a1"),
        crawler.Chapter(2, "Ch.2", "u/a2"), crawler.Chapter(1.5, "Ch.1.5", "u/c"),
    ]
    assert [(c.number, c.url) for c in crawler._one_per_number(chapters)] == [
        (1, "u/a1"), (1.5, "u/c"), (2, "u/b2"),
    ]


def test_decimal_number_comes_from_the_label():
    html = '<a href="/s/12-chapter-33-5">Ch.33.5</a><a href="/s/13-chapter-34">Ch.34</a>'
    chapters = crawler.parse_chapters(BeautifulSoup(html, "html.parser"), "https://x.test/s", None)
    assert sorted(c.number for c in chapters) == [33.5, 34]


def test_groups_and_collections_are_not_chapters():
    links = "".join(f'<a href="/groups/{n}">G{n}</a><a href="/collections/{n}">C{n}</a>'
                    for n in range(100, 106))
    html = links + '<a href="/s/1-chapter-1">Ch.1</a>'
    chapters = crawler.parse_chapters(BeautifulSoup(html, "html.parser"), "https://x.test/s", None)
    assert [c.number for c in chapters] == [1]


# --- find_series : liste complète, progression, mode série ----------------------------------


def _pages(total_chapters, groups=3, per_page=20):
    rows = [(n, g) for n in range(total_chapters, 0, -1) for g in range(groups)]
    out = []
    for i in range(0, len(rows), per_page):
        links = "".join(f'<a href="/s/{n}{g}-chapter-{n}">Ch.{n}</a>' for n, g in rows[i:i + per_page])
        out.append(f"<html><head><title>Serie</title></head><body>{links}</body></html>")
    return out


class FakeFetcher:
    def __init__(self, pages, error=None):
        self.pages, self.error, self.calls = pages, error, []

    def get(self, url, referer=None):
        if self.error:
            raise self.error
        return b"<html><body>coquille</body></html>", "text/html", url

    def render(self, url, kind="chapter", blocked=False, on_page=None):
        self.calls.append((kind, blocked))
        for n, html in enumerate(self.pages, 1):
            if on_page:
                on_page(n, len(self.pages), html)
        return list(self.pages)


def test_find_series_keeps_every_chapter_once_and_reports_progress():
    progress.current.start("https://x.test/s")
    notes = []
    real_note = progress.current.note
    progress.current.note = lambda text: (notes.append(text), real_note(text))[1]
    try:
        fetcher = FakeFetcher(_pages(41))
        _title, chapters = crawler.find_series(fetcher, "https://x.test/s")
    finally:
        progress.current.note = real_note
        progress.current.clear()
    assert fetcher.calls == [("series", False)]
    assert [c.number for c in chapters] == list(range(1, 42))  # 41 chapitres, un lien chacun
    assert "page 7 / 7, 41 chapitre(s)" in notes[-1] and "Lecture de la liste des chapitres" in notes[-1]


def test_find_series_tells_the_browser_when_the_plain_fetch_was_refused():
    fetcher = FakeFetcher(_pages(5), error=crawler.FetchError("403", status=403))
    crawler.find_series(fetcher, "https://x.test/s")
    assert fetcher.calls == [("series", True)]


def test_progress_note_replaces_text_until_the_stage_changes():
    p = progress.Progress()
    p.start("https://x.test/s")
    p.note("page 2 / 7")
    assert p.snapshot()["text"] == "page 2 / 7"
    p.set("human")
    assert p.snapshot()["text"] == progress.STAGES["human"]


# --- render : un site qui exige une fenêtre n'est plus essayé sans -----------------------------


@pytest.fixture
def fake_render(monkeypatch):
    pytest.importorskip("playwright")
    from contextlib import contextmanager

    from playwright import sync_api

    @contextmanager
    def no_guard(allow_private):
        yield None

    class FakePlaywright:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    steps = []
    browser.session._window_hosts.clear()
    monkeypatch.setattr(browser.session, "check_url", lambda *a: None)
    monkeypatch.setattr(browser.session, "_guard_proxy", no_guard)
    monkeypatch.setattr(browser.session, "_try_headless", lambda *a: steps.append("headless"))
    monkeypatch.setattr(browser.session, "_solve_visible", lambda *a: steps.append("visible") or ["<html>"])
    monkeypatch.setattr(browser.config, "has_display", lambda: True)
    monkeypatch.setattr(sync_api, "sync_playwright", FakePlaywright)
    yield steps
    browser.session._window_hosts.clear()


def test_host_needing_a_window_skips_the_headless_attempt(fake_render):
    browser.render("https://a.test/x")
    assert fake_render == ["headless", "visible"]
    fake_render.clear()
    browser.render("https://a.test/y")
    assert fake_render == ["visible"]  # déjà constaté
    fake_render.clear()
    browser.render("https://b.test/y")
    assert fake_render == ["headless", "visible"]  # un autre site garde son essai


def test_refused_plain_fetch_goes_straight_to_the_window(fake_render):
    browser.render("https://c.test/x", blocked=True)
    assert fake_render == ["visible"]


def test_window_memory_expires_and_headless_success_clears_it(fake_render, monkeypatch):
    browser.render("https://a.test/x")
    fake_render.clear()
    monkeypatch.setattr(browser.session, "WINDOW_MEMORY_SECONDS", -1)  # mémoire périmée
    monkeypatch.setattr(browser.session, "_try_headless", lambda *a: fake_render.append("headless") or ["<ok>"])
    assert browser.render("https://a.test/x")[0] == ["<ok>"]
    assert fake_render == ["headless"]
    assert "a.test" not in browser.session._window_hosts  # le site marche de nouveau sans fenêtre


def test_no_screen_never_skips_headless(fake_render, monkeypatch):
    browser.render("https://a.test/x")
    fake_render.clear()
    monkeypatch.setattr(browser.config, "has_display", lambda: False)
    with pytest.raises(browser.CaptchaError):
        browser.render("https://a.test/x")
    assert fake_render == ["headless"]
