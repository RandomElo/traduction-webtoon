"""Mise en cache de l'état, lecteur sans ouverture des images, plafonds du navigateur."""

import json

import httpx
from PIL import Image
from test_app import app  # noqa: F401 - fixture

from traduction_webtoon import browser, translate
from traduction_webtoon.models import Block, Page
from traduction_webtoon.pipeline import render
from traduction_webtoon.server import COOKIE


def test_translator_status_is_cached_for_ten_seconds(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(translate.time, "monotonic", lambda: now[0])
    calls = []
    monkeypatch.setattr(translate, "claude_available", lambda key="": calls.append("c") or True)
    monkeypatch.setattr(translate, "ollama_model", lambda: calls.append("o") or "m")
    translate.reset_translator_status()
    assert translate.translator_status() == (True, "m")
    now[0] += 9
    translate.translator_status()
    assert calls == ["c", "o"]
    now[0] += 2
    translate.translator_status()
    assert calls == ["c", "o", "c", "o"]
    translate.reset_translator_status()
    translate.translator_status()
    assert len(calls) == 6
    translate.reset_translator_status()


def test_render_stores_size_and_reader_uses_it(tmp_path):
    work = tmp_path / "p"
    work.mkdir()
    Image.new("RGB", (30, 40), "white").save(work / "original.png")
    Image.new("L", (30, 40), 0).save(work / "mask.png")
    Page("s", "en", blocks=[Block(1, [1, 1, 5, 5])]).save(work / "page.json")
    render(work)
    data = json.loads((work / "page.json").read_text())
    assert (data["width"], data["height"]) == (30, 40)


def test_old_page_json_without_size_loads(tmp_path):
    path = tmp_path / "page.json"
    path.write_text(json.dumps({"source": "s", "source_lang": "en", "blocks": []}))
    page = Page.load(path)
    assert (page.width, page.height) == (0, 0)


def test_reader_endpoint_with_and_without_stored_size(app):  # noqa: F811
    lib = app.library
    sid = lib.add("https://example.org/s", "S", "en", "google",
                  [{"url": "https://example.org/s/c1", "title": "1"}])
    cid = lib.get(sid)["chapters"][0]["id"]
    folder = lib.page_dir(sid, cid, 1)
    folder.mkdir(parents=True)
    Image.new("RGB", (20, 50)).save(folder / "final.png")
    Page("s", "en", width=111, height=222).save(folder / "page.json")  # taille mémorisée

    with httpx.Client(base_url=f"http://127.0.0.1:{app.port}",
                      cookies={COOKIE: app.config["token"]}) as c:
        page = c.get(f"/api/chapter/{sid}/{cid}").json()["pages"][0]
        assert (page["w"], page["h"]) == (111, 222)
        Page("s", "en").save(folder / "page.json")  # ancienne page : on ouvre l'image
        page = c.get(f"/api/chapter/{sid}/{cid}").json()["pages"][0]
        assert (page["w"], page["h"]) == (20, 50)


def test_browser_keeps_images_within_caps(monkeypatch):
    monkeypatch.setattr(browser, "MAX_KEPT_BYTES", 10)
    monkeypatch.setattr(browser, "MAX_KEPT_IMAGES", 3)
    images: dict[str, bytes] = {}
    assert browser._keep(images, "a", b"1234")
    assert browser._keep(images, "b", b"1234")
    assert not browser._keep(images, "c", b"1234")  # dépasserait le total
    assert browser._keep(images, "a", b"12")  # remplacement : l'ancienne taille ne compte plus
    assert browser._keep(images, "c", b"12")
    assert not browser._keep(images, "d", b"")  # plus de place pour le nombre
    assert sorted(images) == ["a", "b", "c"]
