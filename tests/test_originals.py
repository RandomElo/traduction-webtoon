"""Images d'origine gardées sur disque : reprise, « refaire » et refus 403 sans nouvelle panne."""

import io
import json

import pytest
from PIL import Image

from traduction_webtoon import crawler, jobs
from traduction_webtoon.crawler import (
    LazyImage,
    _download,
    find_original,
    save_original,
    stored_images,
)
from traduction_webtoon.fetch import FetchError
from traduction_webtoon.library import Library


def png(size=(500, 800), color="white"):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


class Fetcher:
    """get() simule le site : les adresses de `refused` répondent 403 ; render() simule le
    navigateur, qui reçoit les octets de `browser`."""

    def __init__(self, bodies=None, refused=(), browser=None):
        self.bodies, self.refused = bodies or {}, set(refused)
        self.browser, self._captured = browser or {}, {}
        self.gets, self.renders = [], 0

    def get(self, url, referer=None):
        self.gets.append(url)
        if url in self.refused or url not in self.bodies:
            raise FetchError(f"Erreur HTTP 403 pour {url}", 403)
        return self.bodies[url], "image", url

    def render(self, url):
        self.renders += 1
        self._captured = dict(self.browser)
        return []

    take_captured = crawler.Fetcher.take_captured  # même recherche que le vrai

    def drop_captured(self):
        self._captured = {}

    def close(self):
        pass


def test_download_persists_bytes_and_keeps_none_in_memory(tmp_path):
    fetcher = Fetcher({"http://x/a.png": png()})
    pages = _download(fetcher, ["http://x/a.png"], "http://x", "http://x", None, tmp_path / "o")
    (url, image), = pages
    assert image._data is None and image.path.is_file()
    assert find_original(tmp_path / "o", url) == image.path
    assert image().size == (500, 800)
    assert image.path.is_file()  # décoder ne supprime plus le fichier


def test_download_removes_files_of_filtered_images(tmp_path):
    bodies = {"http://x/a.png": png(), "http://x/small.png": png((100, 30))}
    store = tmp_path / "o"
    pages = _download(Fetcher(bodies), list(bodies), "http://x", "http://x", None, store)
    assert [u for u, _ in pages] == ["http://x/a.png"]
    assert len(list(store.iterdir())) == 1


def test_one_refused_image_does_not_sink_the_chapter(tmp_path):
    fetcher = Fetcher({"http://x/a.png": png()}, refused=["http://x/mirror.png"])
    pages = _download(fetcher, ["http://x/mirror.png", "http://x/a.png"], "http://x", "http://x",
                      None, tmp_path)
    assert [u for u, _ in pages] == ["http://x/a.png"]


def test_all_images_refused_is_a_clear_error(tmp_path):
    fetcher = Fetcher(refused=["http://x/a.png"])
    with pytest.raises(FetchError, match="non accessible") as err:
        _download(fetcher, ["http://x/a.png"], "http://x", "http://x", None, tmp_path)
    assert err.value.status == 403


def test_stored_images_prefers_disk_copy(tmp_path):
    save_original(tmp_path, "http://x/a.png", png(color="red"))
    fetcher = Fetcher({"http://x/a.png": png(color="blue")})
    (_, image), = stored_images(fetcher, "http://x/c", ["http://x/a.png"], tmp_path)
    assert image().getpixel((0, 0)) == (255, 0, 0)
    assert fetcher.gets == []


def test_stored_images_403_rereads_chapter_once_then_uses_cache(tmp_path):
    links = ["http://x/a.png", "http://x/b.png", "http://x/c.png"]
    fetcher = Fetcher(refused=links, browser={u: png() for u in links})
    pages = stored_images(fetcher, "http://x/c", links, tmp_path)
    for _, image in pages:
        assert image().size == (500, 800)
    assert fetcher.renders == 1  # une relecture par chapitre, pas par page
    assert fetcher.gets == ["http://x/a.png"]  # seule la première a tenté le téléchargement simple
    assert all(find_original(tmp_path, u) for u in links)


def test_stored_images_still_refused_after_rereading_fails_clearly(tmp_path):
    fetcher = Fetcher(refused=["http://x/a.png"])  # le navigateur n'a rien capturé non plus
    (_, image), = stored_images(fetcher, "http://x/c", ["http://x/a.png"], tmp_path)
    with pytest.raises(FetchError, match="même après relecture"):
        image()
    assert fetcher.renders == 1


def test_lazy_image_discard(tmp_path):
    path = save_original(tmp_path, "http://x/a.png", png())
    image = LazyImage(size=(500, 800), path=path)
    image.discard()
    assert not path.exists() and image.path is None
    assert crawler.find_original(tmp_path, "http://x/a.png") is None


def test_redo_uses_original_png_and_page_done_discards_raw_file(tmp_path, monkeypatch):
    lib = Library(tmp_path)
    monkeypatch.setenv("TRADUCTION_WEBTOON_PARALLEL", "1")
    sid = lib.add("https://example.org/s", "S", "en", "google",
                  [{"url": "https://example.org/s/c1", "title": "1"}])
    cid = lib.get(sid)["chapters"][0]["id"]
    chapter = lib.chapter_dir(sid, cid)
    store = chapter / "originals"
    link = "http://x/a.png"
    raw = save_original(store, link, png())
    chapter.mkdir(parents=True, exist_ok=True)
    (chapter / "pages.json").write_text(json.dumps({"pages": [link]}))
    seen = []

    def fake_process(image, url, folder, **kwargs):
        seen.append(image.getpixel((0, 0)))
        folder.mkdir(parents=True, exist_ok=True)
        image.save(folder / "original.png")
        (folder / "final.png").write_bytes(b"x")

    monkeypatch.setattr(jobs, "process_image", fake_process)

    class Gone:  # le site refuse tout : seul le disque peut servir
        def get(self, *a, **k):
            raise FetchError("403", 403)

        def close(self):
            pass

    worker = jobs.Worker(lib, make_fetcher=Gone, detector="classical")
    worker.run_chapter(*worker.next_task())
    assert seen == [(255, 255, 255)]
    assert not raw.exists()  # original.png + final.png existent : l'image brute est retirée
    lib.request_redo(sid, cid, 1)
    worker.run_chapter(*worker.next_task())
    assert len(seen) == 2  # refaite à partir d'original.png, sans 403
    assert lib.get(sid)["chapters"][0]["status"] != "failed"


def test_image_captured_by_browser_ignores_robots_txt_but_plain_download_does_not():
    import httpx

    def site(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /")
        return httpx.Response(200, content=png(), headers={"content-type": "image/png"})

    f = crawler.Fetcher(allow_private=True, delay=0, transport=httpx.MockTransport(site),
                        render=lambda *a: ([], {}), sleep=lambda s: None)
    f._captured = {"http://img.test/hi/a": png()}
    assert f.get("http://img.test/hi/a")[0] == png()  # le navigateur l'a déjà reçue
    with pytest.raises(FetchError, match="robots.txt"):
        f.get("http://img.test/hi/b")


def test_refill_finds_images_whose_subdomain_changed_between_loads(tmp_path):
    old = "https://8pl.old-host.site/hi/bEqPbYfoMT0GmynlLgqfoD5s0oEpfuKi3R0VvpLI6y4AjV8haGDNl"
    new = "https://8pl.new-host.site/hi/bEqPbYfoMT0GmynlLgqfoD5s0oEpfuKi3R0VvpLI6y4AjV8haGDNl"
    fetcher = Fetcher(refused=[old], browser={new: png()})
    f = crawler.Fetcher(allow_private=True, render=lambda *a: ([], {}))
    f._captured = {new: png()}
    assert f.take_captured(old) == png() and f.take_captured(old) is None
    f._captured = {"https://a.test/logo.png": png()}
    assert f.take_captured("https://b.test/logo.png") is None  # chemin trop banal
    (_, image), = stored_images(fetcher, "http://x/c", [old], tmp_path)
    assert image().size == (500, 800)
