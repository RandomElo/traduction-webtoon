"""Série, file de traduction et serveur, sur un faux site web."""

import json

import httpx
import pytest
from test_mangafr import make_page, png

from mangafr import browser, jobs, pipeline
from mangafr.crawler import Fetcher, chapter_images, find_series
from mangafr.fetch import FetchError
from mangafr.server import App

SERIES = """<html><title>Ma série</title>
<a href="/s/chapter-2">Chapitre 2</a><a href="/s/chapter-1">Chapitre 1</a>
<a href="/about">À propos</a></html>"""
CHAPTER = """<img src="/logo.png"><img src="/p1.png"><img data-src="/p2.png" src="data:x">"""


def site(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    html = {"content-type": "text/html"}
    if path == "/robots.txt":
        return httpx.Response(200, text="User-agent: *\nDisallow: /secret")
    if path == "/s":
        return httpx.Response(200, text=SERIES, headers=html)
    if path.startswith("/s/chapter-"):
        return httpx.Response(200, text=CHAPTER, headers=html)
    if path.endswith(".png"):
        return httpx.Response(200, content=png(make_page()))
    return httpx.Response(404)


def no_browser(url, allow_private):
    raise browser.BrowserError("pas de navigateur")


def fetcher():
    return Fetcher(
        allow_private=True, delay=0, transport=httpx.MockTransport(site), render=no_browser
    )


def test_series_chapters_and_images():
    title, chapters = find_series(fetcher(), "https://example.org/s")
    assert title == "Ma série"
    assert [c.number for c in chapters] == [1, 2]
    assert len(chapter_images(fetcher(), chapters[0].url)) == 2


def test_robots_is_respected():
    with pytest.raises(FetchError, match="robots"):
        fetcher().get("https://example.org/secret/page")


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline.ocr, "read_text", lambda *a: "HELLO")

    def fake_google(blocks, lang):
        for b in blocks:
            b.translation = "Bonjour"

    monkeypatch.setattr(pipeline.translate, "translate_google", fake_google)
    app = App(tmp_path, port=0, make_fetcher=fetcher, detector="classical")
    yield app
    app.close()


def client(app, **kwargs):
    base = f"http://127.0.0.1:{app.port}"
    return httpx.Client(base_url=base, trust_env=False, **kwargs)


def test_server_requires_token_and_known_host(app):
    with client(app) as c:
        assert c.get("/api/state").status_code == 401
        assert c.get("/?token=faux").status_code == 401
        assert c.get(f"/?token={app.config['token']}").status_code == 303
        assert c.get("/api/state").status_code == 200
        assert c.get("/api/state", headers={"Host": "evil.example"}).status_code == 403
        assert c.post("/api/series/x/delete", json={}).status_code == 403
        assert c.get("/img/..%2f..%2fconfig/0001/1").status_code == 404


def test_add_series_translate_read_and_correct(app):
    headers = {"X-Mangafr": "1"}
    with client(app, headers=headers) as c:
        c.get(f"/?token={app.config['token']}")
        found = c.post("/api/preview", json={"url": "https://example.org/s"}).json()
        body = {"url": "https://example.org/s", "title": found["title"], "lang": "en",
                "translator": "google", "chapters": found["chapters"]}
        assert c.post("/api/series", json=body).status_code == 400  # licence non confirmée
        sid = c.post("/api/series", json=body | {"confirm": True}).json()["id"]
        while task := app.worker.next_task():
            app.worker.run_chapter(*task)
        chapters = c.get("/api/state").json()["series"][0]["chapters"]
        assert [(ch["status"], ch["done"]) for ch in chapters] == [("done", 2)] * 2
        pages = c.get(f"/api/chapter/{sid}/0001").json()["pages"]
        assert pages[0]["blocks"][0]["text"] == "Bonjour"
        assert c.get(f"/cover/{sid}").content[:2] == b"\xff\xd8"
        for path in ("/app.css", "/app.js", "/archivo.ttf"):
            assert c.get(path).status_code == 200
        before = c.get(f"/img/{sid}/0001/1").content
        assert c.post(f"/api/page/{sid}/0001/1", json={"texts": {"1": "Salut"}}).status_code == 200
        assert c.get(f"/img/{sid}/0001/1").content != before
        assert c.get(f"/cbz/{sid}/0001").content[:2] == b"PK"
        assert c.post(f"/api/series/{sid}/delete", json={}).status_code == 200
        assert c.get("/api/state").json()["series"] == []


def test_blocked_translator_pauses_series(app, monkeypatch):
    def blocked(blocks, lang):
        raise jobs.TranslateError("bloqué")

    monkeypatch.setattr(pipeline.translate, "translate_google", blocked)
    monkeypatch.setattr(jobs, "RETRY_DELAYS", ())
    app.library.add("https://example.org/s", "S", "en", "google",
                    [{"url": "https://example.org/s/chapter-1", "title": "1"}])
    app.worker.run_chapter(*app.worker.next_task())
    series = json.loads(json.dumps(app.library.list()[0]))
    assert series["paused"] and series["chapters"][0]["status"] == "pending"
