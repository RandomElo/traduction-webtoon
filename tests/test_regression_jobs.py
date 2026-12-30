"""Caractérisation de la file de traduction : choix de la tâche, pauses, échecs, statuts."""

import threading

import pytest
from PIL import Image

from traduction_webtoon import jobs
from traduction_webtoon.browser import CaptchaError
from traduction_webtoon.library import Library, write_json
from traduction_webtoon.translate import PermanentTranslateError, TranslateError


class NoFetch:
    closed = 0

    def close(self):
        NoFetch.closed += 1


@pytest.fixture(autouse=True)
def no_llm(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "127.0.0.1:9")


@pytest.fixture
def library(tmp_path):
    return Library(tmp_path)


def add(library, title="S", chapters=3):
    return library.add(f"https://example.org/{title}", title, "en", "google", [
        {"url": f"https://example.org/{title}/chapter-{i}", "title": str(i)}
        for i in range(1, chapters + 1)])


def chapters_with(*statuses, essai=()):
    return {"chapters": [{"id": f"{i:04d}", "status": s, "essai": i in essai}
                         for i, s in enumerate(statuses, 1)]}


@pytest.mark.parametrize(("series", "rank", "expected"), [
    (chapters_with("pending", "pending"), 0, "0001"),
    (chapters_with("done", "pending"), 1, "0002"),
    (chapters_with("removed", "failed"), 0, "0002"),
    (chapters_with("done", "pending", essai=(1,)), 0, None),
    (chapters_with("done", "pending", "pending", essai=(1,)), 3, "0003"),
    (chapters_with("pending", "done"), 2, None),
    (chapters_with("pending", "removed"), 2, None),
    (chapters_with("pending"), 7, "0001"),
])
def test_trial_chapter(series, rank, expected):
    found = jobs.Worker.trial_chapter(series, rank)
    assert (found and found["id"]) == expected


def test_next_task_order(library):
    a, b = add(library, "a"), add(library, "b")
    trial = [True]
    worker = jobs.Worker(library, NoFetch, trial=lambda: (trial[0], 0))
    assert worker.next_task()[0]["id"] == a
    library.update(b, "0002", redo=4)
    series, chapter = worker.next_task()
    assert (series["id"], chapter["id"]) == (b, "0002")  # la page à refaire passe devant
    library.set_paused(b, True)
    assert worker.next_task()[0]["id"] == a
    library.update(a, "0001", status="failed")
    assert worker.next_task() is None  # essai : un chapitre en échec bloque sa série
    trial[0] = False
    assert worker.next_task()[1]["id"] == "0002"
    library.set_paused(a, True)
    assert worker.next_task() is None


@pytest.mark.parametrize("status", ["pending", "running", "trial"])
def test_next_task_resumes_these_statuses(library, status):
    sid = add(library, chapters=1)
    library.update(sid, "0001", status=status)
    assert jobs.Worker(library, NoFetch).next_task()[1]["status"] == status


def test_wake_reaches_private_waiters():
    wake = jobs._Wake()
    with wake.waiter() as one, wake.waiter() as two:
        wake.set()
        assert one.is_set() and two.is_set() and wake.is_set()
        wake.clear()
        assert one.is_set()
    assert not wake._waiters


@pytest.mark.parametrize(("translator", "limit"), [
    ("google", jobs.MAX_REMOTE_CALLS),
    ("ollama", 1), ("local", 1),
])
def test_gate_size(library, translator, limit):
    gate = jobs.Worker(library, NoFetch)._gate({"translator": translator}, 8)
    taken = 0
    while gate.acquire(blocking=False):
        taken += 1
    assert taken == limit


@pytest.fixture
def chapter(library, tmp_path, monkeypatch):
    """Série d'un chapitre de 3 pages ; les pages sont « traduites » en écrivant final.png."""
    sid = add(library, chapters=1)
    pages = [(f"u{i}", lambda: Image.new("RGB", (8, 8), "white")) for i in range(1, 4)]
    monkeypatch.setattr(jobs, "chapter_images", lambda *a: pages)
    monkeypatch.setattr(jobs, "stored_images", lambda *a: pages)
    monkeypatch.setenv("TRADUCTION_WEBTOON_PARALLEL", "1")
    done = []

    class Page:
        blocks = ()

    def translate(self, series, url, image, folder, *a):
        done.append(url)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "final.png").write_bytes(b"x")
        return Page()

    monkeypatch.setattr(jobs.Worker, "_translate_page", translate)
    worker = jobs.Worker(library, NoFetch)
    return worker, sid, done


def current(library, sid):
    series = library.get(sid)
    return series, series["chapters"][0]


def test_chapter_done_and_page_list_remembered(library, chapter):
    worker, sid, done = chapter
    speeds = []
    worker.on_speed = speeds.append
    worker.run_chapter(*worker.next_task())
    _, c = current(library, sid)
    assert (c["status"], c["pages"], c["done"], c["redo"]) == ("done", 3, 3, 0)
    assert "essai" not in c and done == ["u1", "u2", "u3"] and worker.active is None
    assert worker._page_links(library.chapter_dir(sid, "0001") / "pages.json") == ["u1", "u2", "u3"]


def test_trial_chapter_is_marked(library, chapter):
    worker, sid, _ = chapter
    worker.trial = lambda: (True, 0)
    worker.run_chapter(*worker.next_task())
    _, c = current(library, sid)
    assert (c["status"], c["essai"]) == ("done", True)


def test_redo_only_translates_that_page(library, chapter):
    worker, sid, done = chapter
    worker.run_chapter(*worker.next_task())
    (library.page_dir(sid, "0001", 2) / "final.png").unlink()
    library.update(sid, "0001", redo=2)
    done.clear()
    worker.run_chapter(*worker.next_task())
    _, c = current(library, sid)
    assert done == ["u2"] and (c["status"], c["redo"], c["done"]) == ("done", 0, 3)


@pytest.mark.parametrize(("error", "status", "paused", "message"), [
    (CaptchaError("captcha"), "pending", True, "captcha. Cliquez sur Reprendre."),
    (TranslateError("muet"), "pending", True, "muet"),
    (PermanentTranslateError("clé"), "pending", True, "clé"),
    (RuntimeError("boum"), "failed", False, ""),
])
def test_failures(library, chapter, monkeypatch, error, status, paused, message):
    worker, sid, _ = chapter

    def fail(*a):
        raise error

    monkeypatch.setattr(jobs.Worker, "_translate_page", fail)
    worker.run_chapter(*worker.next_task())
    series, c = current(library, sid)
    assert (c["status"], series["paused"], series.get("error", "")) == (status, paused, message)
    assert c["error"] == ("boum" if status == "failed" else "")
    assert worker.active is None


def test_pause_stops_before_the_next_page(library, chapter):
    worker, sid, done = chapter
    original = jobs.Worker._translate_page

    def pausing(*a):
        library.set_paused(sid, True)
        return original(*a)

    jobs.Worker._translate_page = pausing
    try:
        worker.run_chapter(*worker.next_task())
    finally:
        jobs.Worker._translate_page = original
    _, c = current(library, sid)
    assert done == ["u1"] and (c["status"], c["done"]) == ("pending", 1)


def test_series_deleted_midway_leaves_nothing(library, chapter, monkeypatch):
    worker, sid, _ = chapter
    original = jobs.Worker._translate_page

    def deleting(*a):
        result = original(*a)
        library.delete(sid)
        return result

    monkeypatch.setattr(jobs.Worker, "_translate_page", deleting)
    worker.run_chapter(*worker.next_task())
    assert library.list() == [] and not (library.root / "library" / sid).exists()


@pytest.mark.parametrize("content", ["", "{", '{"pages": []}', '{"pages": [1]}', '{"x": 1}', "[1]"])
def test_bad_page_list_is_ignored(library, tmp_path, content):
    path = tmp_path / "pages.json"
    path.write_text(content, "utf-8")
    assert jobs.Worker(library, NoFetch)._page_links(path) is None


def test_stopping_worker_loop_ends(library):
    worker = jobs.Worker(library, NoFetch)
    worker.stopping.set()
    thread = threading.Thread(target=worker.run, daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive()


@pytest.mark.xfail(strict=True, reason="audit M3 : « refaire la page » demandé pendant le traitement est perdu")
def test_redo_requested_during_processing_is_kept(library, chapter, monkeypatch):
    worker, sid, _ = chapter
    original = jobs.Worker._translate_page

    def asking(self, series, url, *a):
        if url == "u3":
            library.update(sid, "0001", redo=1)
        return original(self, series, url, *a)

    monkeypatch.setattr(jobs.Worker, "_translate_page", asking)
    worker.run_chapter(*worker.next_task())
    assert current(library, sid)[1]["redo"] == 1


def test_write_json_leaves_no_temporary(tmp_path):
    write_json(tmp_path / "a" / "b.json", {"é": 1})
    assert [p.name for p in (tmp_path / "a").iterdir()] == ["b.json"]
    assert "é" in (tmp_path / "a" / "b.json").read_text("utf-8")
