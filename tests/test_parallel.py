"""Traitement de plusieurs pages d'un chapitre en même temps (TRADUCTION_WEBTOON_PARALLEL)."""

import threading
import time

import pytest
from PIL import Image
from test_jobs import CountingFetcher, ok_process

from traduction_webtoon import config, jobs, work
from traduction_webtoon.library import Library
from traduction_webtoon.translate import PermanentTranslateError, TranslateError


@pytest.fixture(autouse=True)
def reset_work():
    work.current.idle()
    yield
    work.current.idle()


@pytest.fixture(autouse=True)
def no_prepare(monkeypatch):
    """Ces tests décrivent des pages entières (process_image simulé) : pas de préparation réelle."""
    monkeypatch.setattr(jobs, "prepare_image", lambda *a, **k: None)


def make_env(tmp_path, monkeypatch, pages=6, translator="google", parallel="2"):
    monkeypatch.setenv("TRADUCTION_WEBTOON_PARALLEL", parallel)
    lib = Library(tmp_path)
    monkeypatch.setattr(jobs, "RETRY_DELAYS", ())
    monkeypatch.setattr(
        jobs, "chapter_images",
        lambda *a: [(f"u{i}", lambda: Image.new("RGB", (4, 4))) for i in range(1, pages + 1)],
    )
    sid = lib.add("https://example.org/s", "S", "en", translator,
                  [{"url": "https://example.org/s/c1", "title": "1"}])
    return lib, jobs.Worker(lib, make_fetcher=CountingFetcher, detector="classical"), sid


def chapter(lib, sid):
    return lib.get(sid)["chapters"][0]


def page_number(url):
    return int(url[1:])


def test_parallel_setting(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_PARALLEL", raising=False)
    assert config.parallel() == 2
    for raw, expected in (("1", 1), ("4", 4), ("0", 1), ("abc", 2), ("99", config.MAX_PARALLEL)):
        monkeypatch.setenv("TRADUCTION_WEBTOON_PARALLEL", raw)
        assert config.parallel() == expected


def test_two_pages_overlap_and_numbering_is_kept(tmp_path, monkeypatch):
    lib, worker, sid = make_env(tmp_path, monkeypatch)
    live, peak, order = [], [0], []
    guard = threading.Lock()

    def slow(image, url, folder, **kwargs):
        with guard:
            live.append(url)
            peak[0] = max(peak[0], len(live))
        time.sleep(0.15)
        ok_process(image, url, folder)
        with guard:
            live.remove(url)
            order.append((url, folder.name))

    monkeypatch.setattr(jobs, "process_image", slow)
    start = time.monotonic()
    worker.run_chapter(*worker.next_task())
    elapsed = time.monotonic() - start
    assert peak[0] == 2
    assert elapsed < 6 * 0.15 * 0.8  # nettement moins que six pages l'une après l'autre
    c = chapter(lib, sid)
    assert c["status"] == "done" and c["done"] == 6
    for url, folder in order:  # chaque page reste dans le dossier de son numéro
        assert folder == lib.page_dir(sid, c["id"], page_number(url)).name
    assert all((lib.page_dir(sid, c["id"], n) / "final.png").is_file() for n in range(1, 7))


def test_sequential_mode_never_overlaps(tmp_path, monkeypatch):
    lib, worker, sid = make_env(tmp_path, monkeypatch, parallel="1")
    live, peak, seen = [0], [0], []

    def slow(image, url, folder, **kwargs):
        live[0] += 1
        peak[0] = max(peak[0], live[0])
        seen.append(url)
        time.sleep(0.02)
        ok_process(image, url, folder)
        live[0] -= 1

    monkeypatch.setattr(jobs, "process_image", slow)
    worker.run_chapter(*worker.next_task())
    assert peak[0] == 1 and seen == [f"u{i}" for i in range(1, 7)]
    assert chapter(lib, sid)["done"] == 6


def test_done_counts_the_contiguous_start(tmp_path, monkeypatch):
    lib, worker, _ = make_env(tmp_path, monkeypatch, pages=3)
    seen_done = []
    original = lib.update

    def spy(*args, **kwargs):
        if "done" in kwargs:
            seen_done.append(kwargs["done"])
        return original(*args, **kwargs)

    monkeypatch.setattr(lib, "update", spy)

    def out_of_order(image, url, folder, **kwargs):
        if url == "u1":
            time.sleep(0.3)  # la page 1 finit après la page 2
        ok_process(image, url, folder)

    monkeypatch.setattr(jobs, "process_image", out_of_order)
    worker.run_chapter(*worker.next_task())
    assert seen_done == sorted(seen_done) and seen_done[-1] == 3
    assert seen_done[0] == 0  # la page 2 est finie, mais la 1 manque encore


def test_failing_page_does_not_corrupt_done(tmp_path, monkeypatch):
    lib, worker, sid = make_env(tmp_path, monkeypatch)

    def flaky(image, url, folder, **kwargs):
        if url == "u2":
            raise PermanentTranslateError("Clé refusée")
        time.sleep(0.05)
        ok_process(image, url, folder)

    monkeypatch.setattr(jobs, "process_image", flaky)
    worker.run_chapter(*worker.next_task())
    series, c = lib.get(sid), chapter(lib, sid)
    assert series["paused"] and series["error"] == "Clé refusée" and c["status"] == "pending"
    assert c["done"] <= 1  # la page 2 a échoué : rien après elle n'est compté
    # Reprise : seules les pages sans image finale sont refaites, la numérotation est la même.
    monkeypatch.setattr(jobs, "process_image", ok_process)
    lib.set_paused(sid, False)
    worker.run_chapter(*worker.next_task())
    assert chapter(lib, sid)["status"] == "done" and chapter(lib, sid)["done"] == 6


def test_retry_then_success_in_parallel(tmp_path, monkeypatch):
    lib, worker, sid = make_env(tmp_path, monkeypatch, pages=4)
    monkeypatch.setattr(jobs, "RETRY_DELAYS", (0,))
    tries = {}

    def flaky(image, url, folder, **kwargs):
        tries[url] = tries.get(url, 0) + 1
        if url == "u3" and tries[url] == 1:
            raise TranslateError("réseau")
        ok_process(image, url, folder)

    monkeypatch.setattr(jobs, "process_image", flaky)
    worker.run_chapter(*worker.next_task())
    assert chapter(lib, sid)["status"] == "done" and tries["u3"] == 2


def test_pause_stops_promptly(tmp_path, monkeypatch):
    lib, worker, sid = make_env(tmp_path, monkeypatch, pages=40)
    started = []

    def slow(image, url, folder, **kwargs):
        started.append(url)
        if len(started) == 2:
            lib.set_paused(sid, True)
        time.sleep(0.05)
        ok_process(image, url, folder)

    monkeypatch.setattr(jobs, "process_image", slow)
    worker.run_chapter(*worker.next_task())
    assert len(started) < 8  # on ne lance plus de page, celles en cours se terminent
    assert chapter(lib, sid)["status"] == "pending"
    assert work.current.snapshot() is None


def test_translator_calls_are_limited_by_the_gate(tmp_path, monkeypatch):
    _, worker, _ = make_env(tmp_path, monkeypatch, translator="ollama", parallel="3")
    monkeypatch.setattr(jobs, "resolve_translator", lambda name, key="": name)
    live, peak = [0], [0]
    guard = threading.Lock()

    def via_gate(image, url, folder, options=None, **kwargs):
        with options.gate:
            with guard:
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            time.sleep(0.03)
            with guard:
                live[0] -= 1
        ok_process(image, url, folder)

    monkeypatch.setattr(jobs, "process_image", via_gate)
    worker.run_chapter(*worker.next_task())
    assert peak[0] == 1  # Ollama : un seul appel à la fois


def test_remote_engines_allow_several_calls(tmp_path, monkeypatch):
    _, worker, _ = make_env(tmp_path, monkeypatch, translator="google")
    series = {"translator": "google"}
    gate = worker._gate(series, 3)
    assert [gate.acquire(blocking=False) for _ in range(4)] == [True, True, True, False]
    one = worker._gate({"translator": "local"}, 3)
    assert [one.acquire(blocking=False) for _ in range(2)] == [True, False]


def test_status_shows_a_page_range_and_speed(tmp_path, monkeypatch):
    _, worker, _ = make_env(tmp_path, monkeypatch, pages=4)
    snaps = []
    barrier = threading.Barrier(2, timeout=5)
    after = threading.Barrier(2, timeout=5)

    def meet(image, url, folder, **kwargs):
        if url in ("u1", "u2"):
            barrier.wait()  # les deux pages sont en cours
            if url == "u1":
                snaps.append(work.current.snapshot())
            after.wait()  # aucune ne se termine avant que l'état ait été relevé
        ok_process(image, url, folder)

    monkeypatch.setattr(jobs, "process_image", meet)
    worker.run_chapter(*worker.next_task())
    assert (snaps[0]["page"], snaps[0]["page_to"], snaps[0]["pages"]) == (1, 2, 4)


def test_work_status_speed_and_remaining(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(work.time, "monotonic", lambda: clock[0])
    w = work.WorkStatus()
    w.begin_chapter("s", "S", "C")
    w.set_pages(10)
    w.begin_page(1)
    w.begin_page(2)
    clock[0] += 30
    w.page_done([], number=1)
    w.page_done([], number=2)
    snap = w.snapshot()
    assert snap["per_min"] == 4.0 and snap["done"] == 2
    assert snap["remaining_s"] == 8 * 15  # 8 pages au débit mesuré (4 pages / minute)
    w.begin_page(3)
    w.begin_page(4)
    assert (w.snapshot()["page"], w.snapshot()["page_to"]) == (3, 4)
    w.page_done(number=3)
    assert (w.snapshot()["page"], w.snapshot()["page_to"]) == (4, 4)
