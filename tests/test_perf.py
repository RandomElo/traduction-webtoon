"""Mise en cache de l'état, lecteur sans ouverture des images, plafonds du navigateur."""

import json
import subprocess
import sys

import httpx
from PIL import Image
from test_app import app  # noqa: F401 - fixture

from traduction_webtoon import browser, ollama
from traduction_webtoon.models import Block, Page
from traduction_webtoon.pipeline import render
from traduction_webtoon.server import COOKIE


def test_translator_status_is_cached_for_ten_seconds(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(ollama.time, "monotonic", lambda: now[0])
    calls = []
    monkeypatch.setattr(ollama, "ollama_model", lambda: calls.append("o") or "m")
    ollama.reset_translator_status()
    assert ollama.translator_status() == "m"
    now[0] += 9
    ollama.translator_status()
    assert calls == ["o"]
    now[0] += 2
    ollama.translator_status()
    assert calls == ["o", "o"]
    ollama.reset_translator_status()
    ollama.translator_status()
    assert len(calls) == 3
    ollama.reset_translator_status()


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
    monkeypatch.setattr(browser.capture, "MAX_KEPT_BYTES", 10)
    monkeypatch.setattr(browser.capture, "MAX_KEPT_IMAGES", 3)
    images: dict[str, bytes] = {}
    assert browser._keep(images, "a", b"1234")
    assert browser._keep(images, "b", b"1234")
    assert not browser._keep(images, "c", b"1234")  # dépasserait le total
    assert browser._keep(images, "a", b"12")  # remplacement : l'ancienne taille ne compte plus
    assert browser._keep(images, "c", b"12")
    assert not browser._keep(images, "d", b"")  # plus de place pour le nombre
    assert sorted(images) == ["a", "b", "c"]


def test_opening_the_application_does_not_load_the_image_libraries():
    code = ("import sys, traduction_webtoon.app, traduction_webtoon.cli; "
            "print(sorted({'cv2', 'numpy', 'onnxruntime', 'playwright', 'ctranslate2'} & set(sys.modules)))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"
