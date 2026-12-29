"""Pipeline par étapes : la page suivante est préparée pendant que la précédente se traduit.

Faux étages pilotés par des événements : aucun modèle, aucun réseau, aucune attente longue."""

import contextlib
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from traduction_webtoon import jobs, work
from traduction_webtoon.library import Library
from traduction_webtoon.translate import PermanentTranslateError, TranslateError

WAIT = 5  # garde-fou : un test bloqué échoue au lieu de rester suspendu


class Fetcher:
    def close(self):
        pass


@pytest.fixture(autouse=True)
def reset_work():
    work.current.idle()
    yield
    work.current.idle()


class Stages:
    """Faux `prepare_image` et `finish_image` : trace les appels, les blocages se règlent par test."""

    def __init__(self, pages):
        self.lock = threading.Lock()
        self.prepared = []  # numéros de page dans l'ordre de préparation
        self.finished = []
        self.prep_started = {n: threading.Event() for n in range(1, pages + 1)}
        self.prep_done = {n: threading.Event() for n in range(1, pages + 1)}
        self.on_finish = {}  # numéro -> fonction(page, kwargs) appelée dans l'étape de fin
        self.prep_calls = {}

    def prepare(self, image, url, folder, options=None, **kw):
        n = int(url[1:])
        self.prep_started[n].set()
        with self.lock:
            self.prepared.append(n)
            self.prep_calls[n] = self.prep_calls.get(n, 0) + 1
        folder.mkdir(parents=True, exist_ok=True)
        options.on_step("detect")
        self.prep_done[n].set()
        return SimpleNamespace(n=n, folder=folder)

    def finish(self, prepared, **kw):
        n = prepared.n
        kw["on_step"]("translate", engine="faux")
        with kw["gate"] if kw.get("gate") is not None else _nothing():
            if hook := self.on_finish.get(n):
                hook(prepared, kw)
        kw["on_step"]("typeset")  # comme render : lève si la série a disparu
        (prepared.folder / "final.png").write_bytes(b"x")
        with self.lock:
            self.finished.append(n)
        return SimpleNamespace(blocks=[])


class _nothing:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def make_env(tmp_path, monkeypatch, pages=6, translator="local", parallel="2"):
    monkeypatch.setenv("TRADUCTION_WEBTOON_PARALLEL", parallel)
    monkeypatch.setattr(jobs, "RETRY_DELAYS", ())
    lib = Library(tmp_path)
    images = lambda *a: [(f"u{i}", lambda: Image.new("RGB", (4, 4))) for i in range(1, pages + 1)]
    monkeypatch.setattr(jobs, "chapter_images", images)
    monkeypatch.setattr(jobs, "stored_images", images)  # reprise : pages.json existe déjà
    sid = lib.add("https://example.org/s", "S", "en", translator,
                  [{"url": "https://example.org/s/c1", "title": "1"}])
    stages = Stages(pages)
    monkeypatch.setattr(jobs, "prepare_image", stages.prepare)
    monkeypatch.setattr(jobs, "finish_image", stages.finish)
    worker = jobs.Worker(lib, make_fetcher=Fetcher, detector="classical")
    return lib, worker, sid, stages


def run(worker):
    worker.run_chapter(*worker.next_task())


def chapter(lib, sid):
    return lib.get(sid)["chapters"][0]


def test_next_page_is_prepared_while_the_previous_one_translates(tmp_path, monkeypatch):
    lib, worker, sid, stages = make_env(tmp_path, monkeypatch)
    seen = {}

    def first(prepared, kw):
        seen["overlap"] = stages.prep_done[3].wait(WAIT)  # la page 3 est prête, la 1 se traduit
        seen["step"] = work.current.snapshot()["step"]

    stages.on_finish[1] = first
    run(worker)
    assert seen["overlap"] is True
    assert seen["step"] == "translate"  # la préparation de la page 3 n'a pas pris l'affichage
    c = chapter(lib, sid)
    assert c["status"] == "done" and c["done"] == 6
    assert sorted(stages.finished) == [1, 2, 3, 4, 5, 6]


def test_preparation_stays_bounded(tmp_path, monkeypatch):
    lib, worker, sid, stages = make_env(tmp_path, monkeypatch, pages=8)
    seen = {}

    def block(prepared, kw):
        if prepared.n == 1:
            stages.prep_done[4].wait(WAIT)
            time.sleep(0.2)  # laisse une éventuelle préparation de trop démarrer
            seen["started"] = sorted(stages.prepared)

    stages.on_finish[1] = block
    run(worker)
    # 2 pages en cours + 2 pages d'avance au plus (jobs.AHEAD)
    assert seen["started"] == [1, 2, 3, 4]
    assert chapter(lib, sid)["done"] == 8


def test_done_counts_the_contiguous_start_with_staging(tmp_path, monkeypatch):
    lib, worker, _sid, stages = make_env(tmp_path, monkeypatch, pages=4, translator="google")
    seen_done = []
    original = lib.update

    def spy(*args, **kwargs):
        if "done" in kwargs:
            seen_done.append(kwargs["done"])
        return original(*args, **kwargs)

    monkeypatch.setattr(lib, "update", spy)
    stages.on_finish[1] = lambda p, kw: stages.prep_done[2].wait(WAIT) and time.sleep(0.3)
    run(worker)
    assert seen_done == sorted(seen_done) and seen_done[0] == 0 and seen_done[-1] == 4


def test_pause_in_the_middle_then_resume(tmp_path, monkeypatch):
    lib, worker, sid, stages = make_env(tmp_path, monkeypatch)
    stages.on_finish[2] = lambda p, kw: lib.set_paused(sid, True)
    run(worker)
    c = chapter(lib, sid)
    assert c["status"] == "pending" and c["done"] < 6
    assert len(lib.pages(sid, c["id"])) < 6
    lib.set_paused(sid, False)
    stages.on_finish.clear()
    run(worker)
    c = chapter(lib, sid)
    assert c["status"] == "done" and c["done"] == 6


def test_series_deleted_in_the_middle(tmp_path, monkeypatch):
    lib, worker, sid, stages = make_env(tmp_path, monkeypatch)
    stages.on_finish[1] = lambda p, kw: lib.delete(sid)
    run(worker)
    assert not (lib.root / "library" / sid).exists()
    assert work.current.snapshot() is None


def test_permanent_error_pauses_the_series(tmp_path, monkeypatch):
    lib, worker, sid, stages = make_env(tmp_path, monkeypatch)

    def refuse(prepared, kw):
        raise PermanentTranslateError("Clé refusée")

    stages.on_finish[2] = refuse
    run(worker)
    series = lib.get(sid)
    assert series["paused"] and series["error"] == "Clé refusée"
    assert series["chapters"][0]["status"] == "pending" and series["chapters"][0]["done"] <= 1


def test_temporary_error_retries_without_repreparing_and_resume_wakes_all(tmp_path, monkeypatch):
    lib, worker, sid, stages = make_env(tmp_path, monkeypatch, pages=3, translator="google")
    monkeypatch.setattr(jobs, "RETRY_DELAYS", (3600,))
    tries = {}
    waiting = threading.Barrier(2, timeout=WAIT)

    def flaky(prepared, kw):
        tries[prepared.n] = tries.get(prepared.n, 0) + 1
        if prepared.n in (1, 2) and tries[prepared.n] == 1:
            raise TranslateError("réseau")

    stages.on_finish[1] = stages.on_finish[2] = flaky
    original = worker.wake.waiter

    @contextlib.contextmanager
    def spy():
        with original() as mine:
            def wait(timeout):
                try:
                    waiting.wait()  # les deux pages attendent en même temps
                except threading.BrokenBarrierError:
                    pass
                return mine.wait(timeout)

            yield SimpleNamespace(wait=wait)

    monkeypatch.setattr(worker.wake, "waiter", spy)
    threading.Timer(0.5, worker.wake.set).start()  # un seul clic sur « Reprendre »
    start = time.monotonic()
    run(worker)
    assert time.monotonic() - start < 30  # aucune des deux n'a attendu 3600 s
    assert chapter(lib, sid)["status"] == "done"
    assert tries[1] == 2 and tries[2] == 2
    assert stages.prep_calls[1] == 1 and stages.prep_calls[2] == 1  # pas de nouvelle préparation


def test_failed_preparation_is_retried_as_a_whole_page(tmp_path, monkeypatch):
    lib, worker, sid, stages = make_env(tmp_path, monkeypatch, pages=2, translator="google")
    monkeypatch.setattr(jobs, "RETRY_DELAYS", (0,))
    real_prepare = stages.prepare
    full = []

    def prepare(image, url, folder, options=None, **kw):
        if url == "u2":
            raise TranslateError("vision indisponible")
        return real_prepare(image, url, folder, options, **kw)

    def whole(image, url, folder, **kw):
        full.append(url)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "final.png").write_bytes(b"x")
        return SimpleNamespace(blocks=[])

    monkeypatch.setattr(jobs, "prepare_image", prepare)
    monkeypatch.setattr(jobs, "process_image", whole)
    run(worker)
    assert full == ["u2"] and chapter(lib, sid)["status"] == "done"


def test_single_page_modes_do_not_stage(tmp_path, monkeypatch):
    lib, worker, sid, stages = make_env(tmp_path, monkeypatch, parallel="1")

    def whole(image, url, folder, **kw):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "final.png").write_bytes(b"x")
        return SimpleNamespace(blocks=[])

    monkeypatch.setattr(jobs, "process_image", whole)
    run(worker)
    assert stages.prepared == [] and chapter(lib, sid)["done"] == 6


def test_deletion_during_preparation_stops_everything(tmp_path, monkeypatch):
    lib, worker, sid, stages = make_env(tmp_path, monkeypatch)
    real = stages.prepare
    started = []

    def prepare(image, url, folder, options=None, **kw):
        n = int(url[1:])
        if n == 3:  # la série disparaît pendant la préparation de la page 3
            lib.delete(sid)
        started.append(n)
        return real(image, url, folder, options, **kw)

    monkeypatch.setattr(jobs, "prepare_image", prepare)
    run(worker)
    assert not (lib.root / "library" / sid).exists()
    assert 6 not in started and max(started) <= 4  # la suite n'est plus préparée
    assert 4 not in stages.finished and 5 not in stages.finished and 6 not in stages.finished
    assert work.current.snapshot() is None


def test_pause_stops_preparing_ahead(tmp_path, monkeypatch):
    lib, worker, sid, stages = make_env(tmp_path, monkeypatch, pages=10)

    def pause(prepared, kw):
        lib.set_paused(sid, True)

    stages.on_finish[1] = pause
    run(worker)
    assert max(stages.prepared) <= 4  # pas de page préparée après la pause
    assert chapter(lib, sid)["status"] == "pending"
