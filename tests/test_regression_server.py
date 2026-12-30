"""Contrat HTTP du serveur (routes, jeton, réseau local, réglages) avant la couche services.

Le « téléphone » est simulé par un client qui sort par 127.0.0.2. Ollama pointe sur un port fermé."""

import contextlib
import json
import os
import socket
import stat
import threading

import httpx
import pytest
from PIL import Image

from traduction_webtoon import logs, ollama, services
from traduction_webtoon import server as server_module
from traduction_webtoon.fetch import FetchError
from traduction_webtoon.server import COOKIE, App

POST = {"X-Traduction-Webtoon": "1"}
PHONE = "127.0.0.2"


@pytest.fixture(autouse=True)
def no_llm(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "127.0.0.1:9")
    ollama.reset_ollama_cache()
    ollama.reset_translator_status()
    monkeypatch.setattr(server_module, "BAD_TOKEN_DELAY", 0)
    yield
    ollama.reset_ollama_cache()
    ollama.reset_translator_status()


class NoFetch:
    allow_private = False

    def close(self):
        pass


@pytest.fixture
def app(tmp_path):
    app = App(tmp_path, port=0, make_fetcher=NoFetch, detector="classical")
    yield app
    app.close()


@contextlib.contextmanager
def connect(app, host="127.0.0.1", source=None, token=None):
    transport = httpx.HTTPTransport(local_address=source) if source else None
    client = httpx.Client(base_url=f"http://{host}:{app.port}", trust_env=False,
                          transport=transport, headers=POST)
    client.get(f"/?token={token or app.config['token']}")
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def api(app):
    with connect(app) as client:
        yield client


@pytest.fixture
def lan(app, api, monkeypatch):
    monkeypatch.setattr(server_module, "lan_ip", lambda: PHONE)
    assert api.post("/api/settings", json={"lan": True}).status_code == 200
    return app


def add(app, chapters=1):
    return app.library.add("https://example.org/s", "S", "en", "google", [
        {"url": f"https://example.org/s/chapter-{i}", "title": str(i)}
        for i in range(1, chapters + 1)])


# --- accès --------------------------------------------------------------------------------


def test_the_server_listens_on_loopback_only(app):
    assert app.server.server_address[0] == "127.0.0.1" and app.lan_server is None


def test_token_link_sets_a_strict_cookie(app):
    with httpx.Client(base_url=f"http://127.0.0.1:{app.port}", trust_env=False) as c:
        r = c.get(f"/?token={app.config['token']}")
        assert r.status_code == 303 and r.headers["location"] == "/"
        cookie = r.headers["set-cookie"]
        for part in (f"{COOKIE}={app.config['token']}", "HttpOnly", "SameSite=Strict", "Path=/",
                     f"Max-Age={server_module.COOKIE_MAX_AGE}"):
            assert part in cookie
        assert c.get("/api/state").status_code == 200


@pytest.mark.parametrize("path", ["/", "/app.js", "/app.css", "/archivo.ttf", "/api/state",
                                  "/api/logs", "/logs.txt", "/api/hardware", "/cover/x",
                                  "/api/chapter/x/0001", "/img/x/0001/1", "/cbz/x/0001"])
def test_every_get_route_needs_the_token(app, path):
    with httpx.Client(base_url=f"http://127.0.0.1:{app.port}", trust_env=False) as c:
        assert c.get(path).status_code == 401
        assert c.get(path, headers={"Cookie": f"{COOKIE}=faux"}).status_code == 401
        assert c.post(path, headers=POST).status_code == 401


def test_token_only_works_on_the_home_path(app):
    with httpx.Client(base_url=f"http://127.0.0.1:{app.port}", trust_env=False) as c:
        assert c.get(f"/api/state?token={app.config['token']}").status_code == 401


def test_host_header(app, api):
    assert api.get("/api/state", headers={"Host": f"localhost:{app.port}"}).status_code == 200
    for host in ("evil.test", "127.0.0.1", f"{PHONE}:{app.port}"):
        assert api.get("/api/state", headers={"Host": host}).status_code == 403


def test_post_needs_the_custom_header(app, api):
    api.headers.pop("X-Traduction-Webtoon")
    assert api.post("/api/settings", json={"trial": False}).status_code == 403
    assert app.config["trial"] is True


@pytest.mark.parametrize(("body", "status"), [
    (b"{", 400), (b"[1]", 400), (b'"a"', 400), (b"", 200),
])
def test_post_bodies(api, body, status):
    assert api.post("/api/settings", content=body).status_code == status


def test_post_too_large(api, monkeypatch):
    monkeypatch.setattr(server_module, "MAX_BODY", 10)
    assert api.post("/api/settings", content=b"x" * 11).status_code == 413


@pytest.mark.parametrize("path", [
    "/nope", "/app.js.map", "/cover/A", "/api/chapter/x/1", "/img/x/0001/1234", "/../etc/passwd",
])
def test_unknown_paths_are_404(api, path):
    assert api.get(path).status_code == 404
    assert api.post(path, json={}).status_code == 404


def test_security_headers_everywhere(api):
    for r in (api.get("/"), api.get("/nope"), api.post("/api/settings", json={})):
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["content-security-policy"].startswith("default-src 'none'; script-src 'self'")


def test_unexpected_error_is_a_500_without_details(app, api, monkeypatch):
    monkeypatch.setattr(app, "state", lambda *a: 1 / 0)
    r = api.get("/api/state")
    assert r.status_code == 500 and "division" not in r.text
    monkeypatch.setattr(app.library, "request_redo", lambda *a: 1 / 0)
    r = api.post("/api/redo/x/0001/1", json={})
    assert r.status_code == 500 and "division" not in r.text


# --- contrat des réponses -----------------------------------------------------------------


def test_state_shape(app, api):
    state = api.get("/api/state").json()
    assert set(state) == {"series", "work", "eta_queue_s", "settings", "captcha", "progress",
                          "activity"}
    assert state["settings"] == {
        "ollama": None, "lan": False, "trial": True,
        "trial_chapter": 1, "local": True, "page_speed_s": None, "avg_pages": 30,
        "chosen_model": None, "chosen_parallel": None,
    }


@pytest.mark.parametrize("since", ["", "abc", "-1", "9" * 30])
def test_state_ignores_a_bad_since(api, since):
    assert api.get(f"/api/state?since={since}").status_code == 200


def test_queue_eta_counts_only_the_trial_chapter(app):
    add(app, chapters=3)
    series = app.library.list()
    assert app._queue_eta(series, None) == (None, 30.0, None)
    app.config["page_speed_s"] = 2
    assert app._queue_eta(series, None)[0] == 60
    app.config["trial"] = False
    assert app._queue_eta(series, None)[0] == 180
    app.library.set_paused(series[0]["id"], True)
    assert app._queue_eta(app.library.list(), None)[0] == 0


def test_add_series_validation(app, api):
    body = {"url": "https://example.org/s", "title": "T", "lang": "en", "translator": "google",
            "chapters": [{"url": "https://example.org/s/1", "title": "1"}], "confirm": True}
    for bad in ({"confirm": "true"}, {"lang": "fr"}, {"translator": "gpt"}, {"chapters": "x"},
                {"chapters": [1]}, {"chapters": [{"url": 3}]}, {"url": None},
                {"url": "http://127.0.0.1/s"}, {"url": "file:///etc/passwd"},
                {"chapters": [{"url": "http://192.168.0.1/"}]}):
        assert api.post("/api/series", json=body | bad).status_code == 400, bad
    assert app.library.list() == []


def test_preview_errors_reach_the_client(app, api, monkeypatch):
    def refused(*a, **k):
        raise FetchError("Le site refuse")

    monkeypatch.setattr(services, "find_series", refused)
    r = api.post("/api/preview", json={"url": "https://example.org/s"})
    assert (r.status_code, r.json()) == (400, {"error": "Le site refuse"})
    assert services.progress.current.snapshot()["stage"] == "error"
    services.progress.current.finish()
    assert api.post("/api/preview", json={}).status_code == 400


def test_series_actions(app, api):
    sid = add(app)
    assert api.post(f"/api/series/{sid}/pause", json={}).json() == {}
    assert app.library.get(sid)["paused"] is True
    api.post(f"/api/series/{sid}/resume", json={})
    assert app.library.get(sid)["paused"] is False
    api.post(f"/api/series/{sid}/reset", json={})
    api.post(f"/api/series/{sid}/delete", json={})
    assert app.library.list() == []
    for action in ("pause", "resume", "delete", "reset"):
        assert api.post(f"/api/series/{sid}/{action}", json={}).status_code == 404


def test_page_and_redo_on_missing_things(app, api):
    sid = add(app)
    assert api.post(f"/api/page/{sid}/0001/1", json={"texts": {}}).status_code == 404
    assert api.post(f"/api/page/{sid}/0001/1", json={"texts": []}).status_code == 400
    assert api.post(f"/api/redo/{sid}/0001/1", json={}).status_code == 404
    assert api.post(f"/api/chapter/{sid}/0009/retry", json={}).status_code == 404
    assert api.get(f"/img/{sid}/0001/1?k=autre").status_code == 400
    assert api.get(f"/cover/{sid}").status_code == 404


def test_image_caching_headers(app, api):
    sid = add(app)
    folder = app.library.page_dir(sid, "0001", 1)
    folder.mkdir(parents=True)
    (folder / "final.png").write_bytes(b"png")
    r = api.get(f"/img/{sid}/0001/1")
    assert r.headers["cache-control"] == "private, no-cache"
    again = api.get(f"/img/{sid}/0001/1", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304 and again.content == b""
    assert "immutable" in api.get(f"/img/{sid}/0001/1?v=1").headers["cache-control"]
    cbz = api.get(f"/cbz/{sid}/0001")
    assert cbz.headers["content-disposition"] == f'attachment; filename="{sid}-0001.cbz"'


def test_logs(app, api):
    assert set(api.get("/api/logs?errors=1").json()) == {"text", "path"}
    assert api.get("/logs.txt").headers["content-disposition"].startswith("attachment")


# --- réglages -----------------------------------------------------------------------------


def saved(app):
    return json.loads(app.config_path.read_text("utf-8"))


def test_settings_are_persisted(app, api):
    api.post("/api/settings", json={"trial": False, "trial_chapter": 5})
    assert (saved(app)["trial"], saved(app)["trial_chapter"]) == (False, 5)
    api.post("/api/settings", json={"trial_chapter": ""})
    assert saved(app)["trial_chapter"] == 0


@pytest.mark.parametrize("rank", [-1, 10_000, 1.5, True, "3"])
def test_bad_trial_chapter(app, api, rank):
    assert api.post("/api/settings", json={"trial_chapter": rank}).status_code == 400
    assert app.config["trial_chapter"] == 1


def test_hardware_setting(app, api):
    value = {"model": "gemma3:12b", "parallel": 3}
    assert api.post("/api/settings", json={"hardware": value}).status_code == 200
    assert (saved(app)["ollama_model"], saved(app)["parallel"]) == ("gemma3:12b", 3)
    for bad in ("x", {"model": "a b"}, {"model": "a" * 81}, {"parallel": 0}, {"parallel": True},
                {"parallel": 99}):
        assert api.post("/api/settings", json={"hardware": bad}).status_code == 400, bad
    api.post("/api/settings", json={"hardware": None})
    assert "ollama_model" not in saved(app) and "parallel" not in saved(app)


def test_hardware_route_with_ollama_silent(api):
    info = api.get("/api/hardware").json()
    assert set(info) == {"hardware", "text", "recommendation", "model_installed", "applied"}
    assert info["model_installed"] is None


def test_config_file_is_private_and_kept(tmp_path):
    first = App(tmp_path, port=0, make_fetcher=NoFetch)
    token = first.config["token"]
    first.close()
    if os.name != "nt":
        assert stat.S_IMODE((tmp_path / "config.json").stat().st_mode) == 0o600
    second = App(tmp_path, port=0, make_fetcher=NoFetch)
    assert second.config["token"] == token and len(token) >= 40
    second.close()


def test_old_trial_page_setting_is_dropped(tmp_path):
    (tmp_path / "config.json").write_text('{"trial_page": 3}', "utf-8")
    app = App(tmp_path, port=0, make_fetcher=NoFetch)
    assert "trial_page" not in saved(app)
    app.close()


def test_save_speed(app):
    app.save_speed(3.14159)
    assert saved(app)["page_speed_s"] == 3.1


# --- réseau local -------------------------------------------------------------------------


def test_lan_phone_access_and_limits(lan, app):
    assert app.lan_server.server_address == (PHONE, app.port)
    with connect(app, PHONE, PHONE) as phone:
        state = phone.get("/api/state").json()
        assert state["settings"]["local"] is False and "phone_url" not in state["settings"]
        for path in ("/api/logs", "/logs.txt"):
            assert phone.get(path).status_code == 403
        r = phone.post("/api/settings", json={"lan": False})
        assert r.status_code == 400 and app.config["lan"] is True
    with connect(app) as pc:
        url = pc.get("/api/state").json()["settings"]["phone_url"]
        assert url == f"http://{PHONE}:{app.port}/?token={app.config['token']}"


def test_disabling_lan_rotates_the_token_and_keeps_the_pc_in(lan, app):
    old = app.config["token"]
    with connect(app) as pc:
        r = pc.post("/api/settings", json={"lan": False})
        assert app.config["token"] != old and app.config["token"] in r.headers["set-cookie"]
        assert pc.get("/api/state").status_code == 200
        assert app.lan_server is None and app.lan_address is None
        assert pc.get("/api/state", headers={"Cookie": f"{COOKIE}={old}"}).status_code == 401


def test_disabling_an_already_off_lan_keeps_the_token(app, api):
    old = app.config["token"]
    api.post("/api/settings", json={"lan": False})
    assert app.config["token"] == old


def test_lan_never_restarts_alone(tmp_path):
    (tmp_path / "config.json").write_text('{"lan": true, "token": "ancien"}', "utf-8")
    app = App(tmp_path, port=0, make_fetcher=NoFetch)
    assert app.lan_server is None and app.config["lan"] is False and app.config["token"] != "ancien"
    app.close()


def test_release_waits_for_the_worker(app, monkeypatch):
    sid = add(app)
    assert app.release(sid) is False
    app.worker.active = (sid, "0001")
    assert app.release(sid, "0002") is False
    monkeypatch.setattr(server_module, "RELEASE_WAIT", 0)
    with pytest.raises(server_module.BadRequest, match="en cours"):
        app.release(sid)
    assert app.library.get(sid)["paused"] is True
    app.worker.active = None


# --- bugs connus (audit du 2026-12-29) ----------------------------------------------------


def test_corrupt_config_still_starts(tmp_path):
    for broken in ("{", "[1]", '{"token": 3, "trial_chapter": "x"}'):
        (tmp_path / "config.json").write_text(broken, "utf-8")
        app = App(tmp_path, port=0, make_fetcher=NoFetch)
        assert app.config["trial_chapter"] == 1 and len(app.config["token"]) >= 40
        app.close()


def test_concurrent_saves_keep_a_readable_config(app):
    failures = []

    def write(n):
        try:
            for i in range(30):
                app.save_speed(n + i)
        except Exception as exc:  # noqa: BLE001
            failures.append(exc)

    threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not failures and json.loads(app.config_path.read_text("utf-8"))["token"]
    assert [p.name for p in app.root.glob("config.json*")] == ["config.json"]


def test_lan_without_network_is_not_recorded_as_enabled(app, api, monkeypatch):
    monkeypatch.setattr(server_module, "lan_ip", lambda: None)
    api.post("/api/settings", json={"lan": True})
    assert app.config["lan"] is False


def test_settings_are_all_or_nothing(app, api):
    assert api.post("/api/settings", json={"trial": False, "trial_chapter": -1}).status_code == 400
    assert app.config["trial"] is True


# --- durcissement du serveur (audit du 2026-12-29) ---------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="droits Unix")
def test_data_and_log_folders_are_private(tmp_path):
    root = tmp_path / "data"
    logs.setup(root)
    try:
        assert [stat.S_IMODE(p.stat().st_mode) for p in (root, root / "logs")] == [0o700, 0o700]
    finally:
        logs.setup(None)


def test_connections_are_capped(app, monkeypatch):
    monkeypatch.setattr(server_module.BoundedServer, "max_connections", 2)
    server = app._serve("127.0.0.1", 0)
    try:
        address = server.server_address
        silent = [socket.create_connection(address, timeout=5) for _ in range(2)]
        with socket.create_connection(address, timeout=5) as extra:
            assert extra.recv(1) == b""  # refusée tout de suite
        for s in silent:
            s.close()
    finally:
        server.shutdown()
        server.server_close()


def test_text_is_compressed_and_images_are_not(api):
    r = api.get("/app.js", headers={"Accept-Encoding": "gzip"})
    assert r.headers["content-encoding"] == "gzip" and "function" in r.text
    assert int(r.headers["content-length"]) < len(r.content) / 2
    assert "content-encoding" not in api.get("/app.js", headers={"Accept-Encoding": "identity"}).headers
    assert "content-encoding" not in api.get("/archivo.ttf").headers


def test_no_inline_style_is_allowed_or_used(api):
    assert "unsafe-inline" not in api.get("/").headers["content-security-policy"]
    assert 'style:' not in api.get("/app.js").text and "style=" not in api.get("/").text


def test_lan_activation_renews_the_token_and_shortens_the_cookie(app, api, monkeypatch):
    monkeypatch.setattr(server_module, "lan_ip", lambda: PHONE)
    old = app.config["token"]
    assert "Max-Age=2592000" in app.cookie_header(old)
    reply = api.post("/api/settings", json={"lan": True})
    assert app.config["token"] != old and "Max-Age=3600" in reply.headers["set-cookie"]
    assert api.get("/api/state", headers={"Cookie": f"{COOKIE}={old}"}).status_code == 401


def test_erasing_is_reserved_to_the_pc(lan, app):
    sid = add(app)
    with connect(app, PHONE, PHONE) as phone:
        for path in (f"/api/series/{sid}/delete", f"/api/series/{sid}/reset",
                     f"/api/chapter/{sid}/0001/delete", f"/api/chapter/{sid}/0001/reset"):
            assert phone.post(path, json={}).status_code == 403, path
        assert phone.post(f"/api/series/{sid}/pause", json={}).status_code == 200
    assert app.library.get(sid)["chapters"][0]["status"] == "pending"


def test_the_phone_gets_a_lighter_image_and_the_pc_the_original(lan, app):
    sid = add(app)
    folder = app.library.page_dir(sid, "0001", 1)
    folder.mkdir(parents=True)
    Image.effect_noise((200, 300), 40).convert("RGB").save(folder / "final.png")
    url, accept = f"/img/{sid}/0001/1", {"Accept": "image/webp,*/*"}
    with connect(app) as pc:
        assert pc.get(url, headers=accept).headers["content-type"] == "image/png"
    with connect(app, PHONE, PHONE) as phone:
        light = phone.get(url, headers=accept)
        assert light.headers["content-type"] == "image/webp" and light.headers["vary"] == "Accept"
        assert len(light.content) < (folder / "final.png").stat().st_size
        assert phone.get(url).headers["content-type"] == "image/png"
        again = phone.get(url, headers=accept | {"If-None-Match": light.headers["etag"]})
        assert again.status_code == 304
        Image.new("RGB", (10, 20000)).save(folder / "final.png")  # trop haute pour le WebP
        assert phone.get(url, headers=accept).headers["content-type"] == "image/png"


def test_each_accepted_request_renews_the_phone_cookie(lan, app):
    with connect(app, PHONE, PHONE) as phone:
        for path in ("/api/state", "/app.js", "/nope"):
            cookie = phone.get(path).headers["set-cookie"]
            assert f"{COOKIE}={app.config['token']};" in cookie and "Max-Age=3600" in cookie, path
        refused = phone.get("/api/state", headers={"Cookie": f"{COOKIE}=faux"})
        assert refused.status_code == 401 and "set-cookie" not in refused.headers
    with connect(app) as pc:  # fermeture du réseau local : seul le nouveau jeton est posé
        reply = pc.post("/api/settings", json={"lan": False})
        assert reply.headers.get_list("set-cookie") == [app.cookie_header(app.config["token"])]
