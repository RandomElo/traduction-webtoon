"""File de traduction : robustesse du worker, pauses, reprises et séries supprimées."""

import contextlib
import io
import json
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from traduction_webtoon import jobs
from traduction_webtoon.library import Library
from traduction_webtoon.translate import PermanentTranslateError, TranslateError


class FakeFetcher:
    def close(self):
        pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    lib = Library(tmp_path)
    monkeypatch.setenv("TRADUCTION_WEBTOON_PARALLEL", "1")  # ces tests décrivent le mode une page à la fois
    monkeypatch.setattr(jobs, "RETRY_DELAYS", ())
    monkeypatch.setattr(
        jobs, "chapter_images",
        lambda *a: [(f"u{i}", lambda: Image.new("RGB", (4, 4))) for i in (1, 2)],
    )
    sid = lib.add("https://example.org/s", "S", "en", "google",
                  [{"url": "https://example.org/s/c1", "title": "1"}])
    worker = jobs.Worker(lib, make_fetcher=FakeFetcher, detector="classical")
    return lib, worker, sid


def ok_process(image, url, folder, **kwargs):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "final.png").write_bytes(b"x")


def test_library_list_skips_corrupt_series(env):
    lib, _, sid = env
    bad = lib.root / "library" / "casse-12345678"
    bad.mkdir()
    (bad / "series.json").write_text("{pas du json")
    assert [s["id"] for s in lib.list()] == [sid]


def test_worker_survives_unexpected_error(env, monkeypatch):
    _, worker, _ = env
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise json.JSONDecodeError("x", "", 0)
        worker.stopping.set()

    monkeypatch.setattr(worker, "next_task", flaky)
    monkeypatch.setattr(worker.stopping, "wait", lambda t: False)
    worker.run()  # rend la main au lieu de mourir à la première erreur
    assert len(calls) == 2


def test_pause_does_not_lose_worker_update(env):
    lib, _, sid = env
    cid = lib.get(sid)["chapters"][0]["id"]
    with lib.lock:
        series = lib.get(sid)
        t = threading.Thread(target=lambda: lib.update(sid, cid, done=2))
        t.start()
        time.sleep(0.1)  # le worker attend le verrou : il ne peut pas s'intercaler
        series["paused"] = True
        lib.save(series)
    t.join()
    saved = lib.get(sid)
    assert saved["paused"] and saved["chapters"][0]["done"] == 2


def test_series_deleted_mid_chapter_leaves_no_folder(env, monkeypatch):
    lib, worker, sid = env

    def delete_then_write(image, url, folder, **kwargs):
        lib.delete(sid)
        ok_process(image, url, folder)

    monkeypatch.setattr(jobs, "process_image", delete_then_write)
    worker.run_chapter(*worker.next_task())
    assert not (lib.root / "library" / sid).exists()


def test_permanent_error_pauses_without_sleeping(env, monkeypatch):
    lib, worker, sid = env
    monkeypatch.setattr(jobs, "RETRY_DELAYS", (3600,))
    waits = []

    @contextlib.contextmanager
    def fake_waiter():
        yield SimpleNamespace(wait=lambda t=None: waits.append(t) or False)

    monkeypatch.setattr(worker.wake, "waiter", fake_waiter)

    def refused(*a, **k):
        raise PermanentTranslateError("Clé refusée")

    monkeypatch.setattr(jobs, "process_image", refused)
    worker.run_chapter(*worker.next_task())
    series = lib.get(sid)
    assert waits == [] and series["paused"] and series["error"] == "Clé refusée"
    assert series["chapters"][0]["status"] == "pending"


def test_resume_wakes_the_retry_wait(env, monkeypatch):
    lib, worker, sid = env
    monkeypatch.setattr(jobs, "RETRY_DELAYS", (3600,))
    attempts = []

    def flaky(image, url, folder, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise TranslateError("réseau")
        ok_process(image, url, folder)

    monkeypatch.setattr(jobs, "process_image", flaky)
    def resume():  # clic sur « Reprendre », une fois l'attente commencée (machine chargée comprise)
        deadline = time.monotonic() + 30
        while not worker.wake._waiters and time.monotonic() < deadline:
            time.sleep(0.01)
        worker.wake.set()

    threading.Thread(target=resume, daemon=True).start()
    start = time.monotonic()
    worker.run_chapter(*worker.next_task())
    assert time.monotonic() - start < 30
    assert lib.get(sid)["chapters"][0]["status"] == "done"


def test_retry_then_success(env, monkeypatch):
    lib, worker, sid = env
    monkeypatch.setattr(jobs, "RETRY_DELAYS", (0,))
    attempts = []

    def flaky(image, url, folder, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise TranslateError("réseau")
        ok_process(image, url, folder)

    monkeypatch.setattr(jobs, "process_image", flaky)
    worker.run_chapter(*worker.next_task())
    chapter = lib.get(sid)["chapters"][0]
    assert chapter["status"] == "done" and chapter["done"] == 2 and len(attempts) == 3


def test_unexpected_error_marks_chapter_failed(env, monkeypatch):
    lib, worker, sid = env

    def boom(*a, **k):
        raise RuntimeError("boum")

    monkeypatch.setattr(jobs, "process_image", boom)
    worker.run_chapter(*worker.next_task())
    chapter = lib.get(sid)["chapters"][0]
    assert chapter["status"] == "failed" and "boum" in chapter["error"]


def test_one_update_per_page(env, monkeypatch):
    lib, worker, _ = env
    monkeypatch.setattr(jobs, "process_image", ok_process)
    calls = []
    original = lib.update

    def counting(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(lib, "update", counting)
    worker.run_chapter(*worker.next_task())
    assert sum("done" in kw for kw in calls) == 2
    assert not any(kw == {"error": ""} for kw in calls)


def test_page_update_clears_series_error_only_when_set(env, monkeypatch):
    lib, worker, sid = env
    monkeypatch.setattr(jobs, "process_image", ok_process)
    lib.update(sid, error="vieille erreur")
    worker.run_chapter(*worker.next_task())
    assert lib.get(sid)["error"] == ""


def test_list_cache_is_invalidated_by_update(env):
    lib, _, sid = env
    cid = lib.get(sid)["chapters"][0]["id"]
    assert lib.list()[0]["chapters"][0]["done"] == 0
    assert lib.list() == lib.list()
    lib.update(sid, cid, done=7)
    assert lib.list()[0]["chapters"][0]["done"] == 7
    lib.delete(sid)
    assert lib.list() == []


def test_list_cache_avoids_rereading(env, monkeypatch):
    lib, _, _ = env
    lib.list()
    reads = []
    original = type(lib.root).read_text
    monkeypatch.setattr(type(lib.root), "read_text",
                        lambda self, *a, **k: reads.append(self) or original(self, *a, **k))
    lib.list()
    assert reads == []


class CountingFetcher:
    def __init__(self):
        self.gets = []

    def close(self):
        pass

    def get(self, url, referer=None):
        self.gets.append(url)
        buf = io.BytesIO()
        Image.new("RGB", (4, 4)).save(buf, "PNG")
        return buf.getvalue(), "image", url


def test_resume_skips_done_pages_without_downloading(env, monkeypatch):
    lib, worker, sid = env
    cid = lib.get(sid)["chapters"][0]["id"]
    fetcher = CountingFetcher()
    worker.make_fetcher = lambda: fetcher
    monkeypatch.setattr(jobs, "process_image", ok_process)
    monkeypatch.setattr(jobs, "chapter_images", lambda *a: pytest.fail("liste recalculée"))
    folder = lib.chapter_dir(sid, cid)
    folder.mkdir(parents=True)
    (folder / "pages.json").write_text(json.dumps({"pages": ["http://x/a.png", "http://x/b.png"]}))
    done = lib.page_dir(sid, cid, 1)
    done.mkdir()
    (done / "final.png").write_bytes(b"x")
    worker.run_chapter(*worker.next_task())
    assert fetcher.gets == ["http://x/b.png"]
    assert lib.get(sid)["chapters"][0]["status"] == "done"


def test_page_list_is_stored_then_reused(env, monkeypatch):
    lib, worker, sid = env
    cid = lib.get(sid)["chapters"][0]["id"]
    fetcher = CountingFetcher()
    worker.make_fetcher = lambda: fetcher
    monkeypatch.setattr(jobs, "chapter_images", lambda *a: [
        (u, lambda: Image.new("RGB", (4, 4))) for u in ("http://x/a.png", "http://x/b.png")
    ])

    def stop_after_first(image, url, folder, **kwargs):
        ok_process(image, url, folder)
        worker.stopping.set()

    monkeypatch.setattr(jobs, "process_image", stop_after_first)
    worker.run_chapter(*worker.next_task())
    stored = json.loads((lib.chapter_dir(sid, cid) / "pages.json").read_text())
    assert stored["pages"] == ["http://x/a.png", "http://x/b.png"]
    # Reprise : le site renverrait une autre liste, la liste mémorisée l'emporte.
    monkeypatch.setattr(jobs, "chapter_images", lambda *a: [("http://x/zzz.png", lambda: None)])
    monkeypatch.setattr(jobs, "process_image", ok_process)
    worker.stopping.clear()
    worker.run_chapter(*worker.next_task())
    assert fetcher.gets == ["http://x/b.png"]
    assert lib.get(sid)["chapters"][0]["done"] == 2


def test_model_is_released_once_when_the_queue_is_empty(env, monkeypatch):
    _, worker, _ = env
    calls = []
    monkeypatch.setattr(jobs, "unload_ollama", lambda: calls.append(1) or True)
    worker._release_model()  # rien n'a servi : pas d'appel
    assert calls == []
    worker._used_ollama = True
    worker._release_model()
    worker._release_model()
    assert calls == [1]
