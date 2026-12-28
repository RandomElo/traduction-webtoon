"""Série, file de traduction et serveur, sur un faux site web."""

import json
import os
import socket
import stat

import httpx
import pytest
from bs4 import BeautifulSoup
from PIL import Image
from test_mangafr import make_page, png

from mangafr import browser, jobs, pipeline
from mangafr import server as server_module
from mangafr.crawler import Fetcher, _only_pages, chapter_images, find_series, parse_chapters
from mangafr.fetch import FetchError
from mangafr.server import COOKIE, App, Handler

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
        assert c.get("/api/logs").json()["path"].endswith("mangafr.log")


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


def test_chapter_lists_seen_on_real_sites():
    def chapters(html, url="https://example.org/s"):
        found = parse_chapters(BeautifulSoup(html, "html.parser"), url, None)
        return [(c.number, c.title) for c in sorted(found, key=lambda c: c.number)]

    # Pepper&Carrot : vignettes sans texte, et une variante « haute définition ».
    html = ('<a href="/c/ep01_Potion-of-Flight.html"><img alt="Potion de vol"></a>'
            '<a href="/c/ep02_Rainbow.html"><img></a><a href="/c/ep02_Rainbow__hd.html">HD</a>')
    assert chapters(html) == [(1, "Potion de vol"), (2, "ep02 Rainbow")]
    # Mimi & Eunice : « March 2011 » n'est pas un chapitre.
    assert chapters('<a href="/2011/03/">March 2011</a><a href="/2012/03/">March 2012</a>') == []
    # xkcd : liste d'adresses numériques.
    html = "".join(f'<a href="/{n}/">BD {n}</a>' for n in range(1, 8))
    assert [n for n, _ in chapters(html)] == list(range(1, 8))


def test_banners_do_not_evict_the_comic():
    sizes = [(520, 100), (520, 100), (1480, 1100)]
    pages = [(str(i), Image.new("L", size)) for i, size in enumerate(sizes)]
    assert [u for u, _ in _only_pages(pages)] == ["2"]


def test_a_chapter_link_gives_that_chapter_only():
    nav = '<a href="/c/ep01">First</a><a href="/c/ep02">Previous</a><a href="/c/ep04">Next</a>'

    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=nav, headers={"content-type": "text/html"})

    f = Fetcher(allow_private=True, delay=0, transport=httpx.MockTransport(handler),
                render=no_browser)
    _, chapters = find_series(f, "https://example.org/c/ep03")
    assert [c.url for c in chapters] == ["https://example.org/c/ep03"]


def test_lan_off_rotates_token_and_cookie_lasts_30_days(app, monkeypatch):
    monkeypatch.setattr("mangafr.server.lan_ip", lambda: "127.0.0.2")
    headers = {"X-Mangafr": "1"}
    with client(app, headers=headers) as c:
        old = app.config["token"]
        cookie = c.get(f"/?token={old}").headers["set-cookie"]
        assert "Max-Age=2592000" in cookie
        assert c.post("/api/settings", json={"lan": True}).status_code == 200
        assert app.lan_address == "127.0.0.2"
        assert app.config["token"] == old
        reply = c.post("/api/settings", json={"lan": False})
        assert reply.status_code == 200
        new = app.config["token"]
        assert new != old and app.lan_server is None
        assert f"{COOKIE}={new}" in reply.headers["set-cookie"]
        assert "Max-Age=2592000" in reply.headers["set-cookie"]
        assert c.get("/api/state").status_code == 200  # cookie renouvelé par la réponse
    with client(app) as stale:
        stale.cookies.set(COOKIE, old)
        assert stale.get("/api/state").status_code == 401


def test_lan_stays_off_after_restart(tmp_path, monkeypatch):
    monkeypatch.setattr("mangafr.server.lan_ip", lambda: "127.0.0.2")
    (tmp_path / "config.json").write_text(
        json.dumps({"lan": True, "token": "ancien", "api_key": ""}), "utf-8"
    )
    restarted = App(tmp_path, port=0, make_fetcher=fetcher, detector="classical")
    try:
        assert restarted.lan_server is None and restarted.lan_address is None
        assert restarted.config["lan"] is False
        assert restarted.config["token"] != "ancien"
        assert json.loads((tmp_path / "config.json").read_text("utf-8"))["lan"] is False
    finally:
        restarted.close()


def test_config_file_is_private_even_with_open_umask(tmp_path, monkeypatch):
    old = os.umask(0)
    try:
        app = App(tmp_path, port=0, make_fetcher=fetcher, detector="classical")
    finally:
        os.umask(old)
    try:
        if os.name != "nt":
            assert stat.S_IMODE(app.config_path.stat().st_mode) == 0o600
    finally:
        app.close()


def test_security_headers_and_silent_socket_closed(app, monkeypatch):
    with client(app) as c:
        r = c.get("/api/state")
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
        assert r.headers["x-frame-options"] == "DENY"
    monkeypatch.setattr(Handler, "timeout", 1)
    with socket.create_connection(("127.0.0.1", app.port)) as s:
        s.settimeout(5)
        assert s.recv(1) == b""  # le serveur ferme la connexion muette


# Cas d'erreur de l'API : un test par cas.
POST = {"X-Mangafr": "1"}


@pytest.fixture
def api(app):
    """Client connecté (cookie posé) qui envoie l'en-tête des requêtes POST."""
    with client(app, headers=POST) as c:
        c.get(f"/?token={app.config['token']}")
        yield c


@pytest.fixture
def sid(app):
    return app.library.add("https://example.org/s", "S", "en", "google",
                           [{"url": "https://example.org/s/chapter-1", "title": "1"}])


SERIES_BODY = {"url": "https://example.org/s", "title": "t", "lang": "en",
               "translator": "google", "chapters": [], "confirm": True}


def test_api_chapter_without_pages_is_empty_not_an_error(api, sid):
    assert api.get(f"/api/chapter/{sid}/0001").json() == {"pages": []}


def test_api_unknown_chapter_or_series_is_404_on_read_and_export(api, sid):
    for path in (f"/api/chapter/{sid}/0009", "/api/chapter/inconnue-1234/0001",
                 f"/cbz/{sid}/0009", "/cbz/inconnue-1234/0001"):
        assert api.get(path).status_code == 404, path
    assert api.get(f"/cbz/{sid}/0001").content[:2] == b"PK"  # chapitre connu, sans page


def test_api_unknown_route_is_404(api):
    assert api.post("/api/nope", json={}).status_code == 404
    assert api.get("/api/nope").status_code == 404


def test_api_unknown_series_is_404(api):
    assert api.post("/api/series/inconnue-1234/pause", json={}).status_code == 404
    assert api.get("/cover/inconnue-1234").status_code == 404


def test_api_invalid_json_body_is_400(api):
    assert api.post("/api/preview", content=b"{pas du json").status_code == 400


def test_api_json_that_is_not_an_object_is_400(api):
    assert api.post("/api/preview", json=[1, 2]).status_code == 400


def test_api_oversized_body_is_413(api):
    big = b"x" * (server_module.MAX_BODY + 1)
    assert api.post("/api/preview", content=big).status_code == 413


def test_api_invalid_values_are_400(api):
    assert api.post("/api/series", json=SERIES_BODY | {"lang": "xx"}).status_code == 400
    assert api.post("/api/series", json=SERIES_BODY | {"translator": "zz"}).status_code == 400


def test_api_missing_fields_answer_400(api):
    reply = api.post("/api/preview", json={})
    assert reply.status_code == 400 and "url" in reply.json()["error"]
    assert api.post("/api/series", json={"confirm": True}).status_code == 400
    assert api.post("/api/series", json=SERIES_BODY | {"chapters": "x"}).status_code == 400
    assert api.post("/api/series", json=SERIES_BODY | {"chapters": [1]}).status_code == 400
    assert api.post("/api/series", json={}).status_code == 400  # licence non confirmée d'abord


def test_api_preview_refuses_private_address(app):
    def strict():
        return Fetcher(allow_private=False, delay=0, transport=httpx.MockTransport(site),
                       render=no_browser)

    app.make_fetcher = strict
    with client(app, headers=POST) as c:
        c.get(f"/?token={app.config['token']}")
        for url in ("http://127.0.0.1/", "http://192.168.1.5/", "http://[::1]/"):
            reply = c.post("/api/preview", json={"url": url})
            assert reply.status_code == 400 and "privée" in reply.json()["error"]


def test_api_series_with_private_address_is_refused_at_once(app):
    app.make_fetcher = lambda: Fetcher(
        allow_private=False, delay=0, transport=httpx.MockTransport(site), render=no_browser)
    with client(app, headers=POST) as c:
        c.get(f"/?token={app.config['token']}")
        body = SERIES_BODY | {"url": "http://127.0.0.1/s",
                              "chapters": [{"url": "http://127.0.0.1/s/chapter-1", "title": "1"}]}
        reply = c.post("/api/series", json=body)
        assert reply.status_code == 400 and "privée" in reply.json()["error"]
        # Une adresse publique pour la série mais privée pour un chapitre : refusée aussi.
        body = SERIES_BODY | {"url": "http://8.8.8.8/s",
                              "chapters": [{"url": "http://192.168.1.5/c", "title": "1"}]}
        assert c.post("/api/series", json=body).status_code == 400
    assert app.library.list() == []


def test_api_edit_of_unknown_page_is_404(api, sid):
    assert api.post(f"/api/page/{sid}/0001/1", json={"texts": {"1": "x"}}).status_code == 404


def test_api_edit_of_unknown_block_changes_nothing(app, api, sid):
    folder = app.library.page_dir(sid, "0001", 1)
    pipeline.process_image(make_page(), "p1", folder, detector="classical", translator="google")
    texts = [b["text"] for b in api.get(f"/api/chapter/{sid}/0001").json()["pages"][0]["blocks"]]
    before = api.get(f"/img/{sid}/0001/1").content
    assert api.post(f"/api/page/{sid}/0001/1", json={"texts": {"99": "x"}}).status_code == 200
    assert api.get(f"/img/{sid}/0001/1").content == before
    after = api.get(f"/api/chapter/{sid}/0001").json()["pages"][0]["blocks"]
    assert [b["text"] for b in after] == texts


def test_api_edit_without_texts_is_400(api, sid):
    assert api.post(f"/api/page/{sid}/0001/1", json={}).status_code == 400
    assert api.post(f"/api/page/{sid}/0001/1", json={"texts": "x"}).status_code == 400


def test_handler_log_message_survives_a_request_never_received(app):
    handler = Handler.__new__(Handler)
    handler.client_address = ("127.0.0.1", 1)
    handler.log_message("%s", "x")  # ni command ni path : ne doit pas lever


def test_api_wrong_token_is_401(app):
    with client(app, headers=POST) as c:
        assert c.get("/api/state").status_code == 401
        assert c.post("/api/series/x/pause", json={}).status_code == 401
        c.cookies.set(COOKIE, "faux")
        assert c.get("/api/state").status_code == 401
        assert c.post("/api/preview", json={"url": "https://example.org/s"}).status_code == 401


def test_api_post_without_header_is_refused(app):
    with client(app) as c:
        c.get(f"/?token={app.config['token']}")
        assert c.post("/api/preview", json={"url": "https://example.org/s"}).status_code == 403
        assert c.post("/api/preview", json={}, headers={"X-Mangafr": "0"}).status_code == 403


@pytest.mark.parametrize("path", [
    "/api/series/..%2f..%2fx/delete", "/api/series/%2e%2e/pause",
    "/api/page/..%2f../0001/1", "/api/series/UPPER/delete",
])
def test_api_path_traversal_in_post_is_refused(api, path):
    assert api.post(path, json={}).status_code == 404


@pytest.mark.parametrize("path", [
    "/api/chapter/..%2f..%2f/0001", "/img/..%2f../0001/1", "/cbz/..%2f../0001",
    "/cover/..%2f..", "/api/chapter/x/..%2f..%2fconfig",
])
def test_api_path_traversal_in_get_is_404(api, app, path):
    reply = api.get(path)
    assert reply.status_code == 404
    assert app.config["token"] not in reply.text


def test_api_reply_never_leaks_internal_error_detail(api, sid, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("secret interne /home/x")

    monkeypatch.setattr(server_module, "find_series", boom)
    reply = api.post("/api/preview", json={"url": "https://example.org/s"})
    assert reply.status_code == 500 and "secret" not in reply.text


def test_state_reports_the_page_waiting_for_a_captcha(api):
    assert api.get("/api/state").json()["captcha"] is None
    with browser.waiting.waiting_for("https://example.org/c"):
        assert api.get("/api/state").json()["captcha"] == "https://example.org/c"


def test_state_exposes_progress_and_a_failed_preview_keeps_its_error(app):
    from mangafr import progress

    def blocked(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(403)

    app.make_fetcher = lambda: Fetcher(
        allow_private=True, delay=0, transport=httpx.MockTransport(blocked), render=no_browser
    )
    progress.current.clear()
    with client(app, headers={"X-Mangafr": "1"}) as c:
        c.get(f"/?token={app.config['token']}")
        assert c.get("/api/state").json()["progress"] is None
        failed = c.post("/api/preview", json={"url": "https://example.org/s"})
        assert failed.status_code == 400
        state = c.get("/api/state").json()["progress"]
        assert state["stage"] == "error" and "403" in state["error"] and "robots" in state["hint"]
        assert state["host"] == "example.org"
        app.make_fetcher = fetcher
        assert c.post("/api/preview", json={"url": "https://example.org/s"}).status_code == 200
        assert c.get("/api/state").json()["progress"] is None
