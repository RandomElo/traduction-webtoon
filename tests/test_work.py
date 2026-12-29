"""Affichage en direct du worker : WorkStatus, rappels d'étape, /api/state et pauses."""


import contextlib
from types import SimpleNamespace

import pytest
from PIL import Image
from test_app import (
    POST,
    app,  # noqa: F401  (fixture)
    client,
)
from test_jobs import FakeFetcher, ok_process
from test_traduction_webtoon import make_page

from traduction_webtoon import jobs, pipeline, work
from traduction_webtoon.library import Library
from traduction_webtoon.models import Block
from traduction_webtoon.translate import PermanentTranslateError, TranslateError


@pytest.fixture(autouse=True)
def reset_work():
    work.current.idle()
    yield
    work.current.idle()


def test_idle_snapshot_is_none():
    assert work.WorkStatus().snapshot() is None


def test_transitions_and_snapshot(monkeypatch):
    w = work.WorkStatus()
    w.begin_chapter("sid", "Série", "Ch.1")
    assert w.snapshot()["text"] == "Lecture de la liste des pages…"
    w.set_pages(3)
    w.begin_page(1)
    snap = w.snapshot()
    assert (snap["page"], snap["pages"], snap["step"]) == (1, 3, "download")
    assert snap["text"] == "Téléchargement de la page…" and snap["remaining_s"] is None
    w.step("detect", blocks=14)
    w.step("translate", engine="qwen3:8b")
    snap = w.snapshot()
    assert snap["text"] == "Traduction avec qwen3:8b…" and snap["blocks"] == 14
    w.step("ocr")
    assert w.snapshot()["text"] == "Lecture du texte (OCR)…"  # le moteur ne reste pas
    blocks = [Block(i, (0, 0, 1, 1)) for i in range(1, 6)]
    for b in blocks:
        b.source_text, b.translation = "x" * 100, f"fr{b.id}"
    blocks[4].skip = True
    w.page_done(blocks)
    snap = w.snapshot()
    assert snap["text"] == "Page terminée"
    assert [line["fr"] for line in snap["lines"]] == ["fr2", "fr3", "fr4"]
    assert all(len(line["src"]) <= work.LINE_MAX for line in snap["lines"])
    assert snap["avg_s"] is not None and snap["remaining_s"] is not None
    w.begin_page(2)
    assert w.snapshot()["blocks"] is None and w.snapshot()["lines"]  # lignes gardées


def test_remaining_uses_average_and_skipped_pages_do_not_count(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(work.time, "monotonic", lambda: clock[0])
    w = work.WorkStatus()
    w.begin_chapter("s", "S", "C")
    w.set_pages(4)
    w.begin_page(1)
    w.page_done(skipped=True)
    assert w.snapshot()["avg_s"] is None
    w.begin_page(2)
    clock[0] += 20
    w.page_done([])
    w.begin_page(3)
    clock[0] += 5
    snap = w.snapshot()
    assert snap["avg_s"] == 20 and snap["page_s"] == 5 and snap["step_s"] == 5
    assert snap["remaining_s"] == 20 + 15  # une page après, plus le reste de celle-ci


def test_retry_pause_and_failure_texts(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(work.time, "monotonic", lambda: clock[0])
    w = work.WorkStatus()
    w.pause("ignoré au repos")
    assert w.snapshot() is None
    w.begin_chapter("s", "S", "C")
    w.retry("réseau", 60)
    clock[0] += 10
    snap = w.snapshot()
    assert snap["state"] == "retry" and snap["text"] == "Nouvel essai dans 50 s : réseau"
    w.step("detect")  # l'essai repart : on est de nouveau en route
    assert w.snapshot()["state"] == "running"
    w.pause("Clé refusée")
    assert w.snapshot()["text"] == "En pause : Clé refusée"
    w.pause("boum", failed=True)
    assert w.snapshot()["text"] == "Échec : boum"


def test_process_image_calls_on_step_in_order(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline.ocr, "read_text", lambda *a: "HELLO")
    monkeypatch.setattr(
        pipeline.translate, "translate_google",
        lambda blocks, lang: [setattr(b, "translation", "Bonjour") for b in blocks],
    )
    calls = []
    pipeline.process_image(
        make_page(), "p", tmp_path, detector="classical", translator="google",
        on_step=lambda name, **info: calls.append((name, info)),
    )
    names = [n for n, _ in calls]
    assert names[:2] == ["detect", "detect"] and calls[1][1]["blocks"] >= 1
    assert names[2:] == ["ocr", "translate", "erase", "typeset"]
    assert dict(calls)["translate"] == {"engine": "Google"}


def test_ollama_label_shows_model(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline.translate, "translator_status", lambda key="": (False, "qwen3:8b"))
    assert pipeline.engine_label("ollama") == "qwen3:8b"
    assert pipeline.engine_label("local") == "hors ligne"
    assert pipeline.engine_label("claude") == "Claude"


def test_failing_callback_does_not_break_the_page(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline.ocr, "read_text", lambda *a: "HELLO")
    monkeypatch.setattr(pipeline.translate, "translate_google", lambda b, lang: None)

    def boom(name, **info):
        raise RuntimeError("affichage")

    page = pipeline.process_image(
        make_page(), "p", tmp_path, detector="classical", translator="google", on_step=boom
    )
    assert page.blocks


def test_api_state_exposes_work(app):  # noqa: F811
    with client(app, headers=POST) as c:
        c.get(f"/?token={app.config['token']}")
        assert c.get("/api/state").json()["work"] is None
        work.current.begin_chapter("x", "S", "Ch.1")
        work.current.set_pages(3)
        data = c.get("/api/state").json()["work"]
        assert data["series"] == "S" and data["pages"] == 3 and data["state"] == "running"
        work.current.pause("stop")  # série inconnue ou non en pause : n'est plus montrée
        assert c.get("/api/state").json()["work"] is None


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
                  [{"url": "https://example.org/s/c1", "title": "Ch.1"}])
    return lib, jobs.Worker(lib, make_fetcher=FakeFetcher, detector="classical"), sid


def test_jobs_follow_pages_and_go_idle(env, monkeypatch):
    _, worker, _ = env
    seen = []

    def fake(image, url, folder, **kwargs):
        seen.append(work.current.snapshot())
        ok_process(image, url, folder)

    monkeypatch.setattr(jobs, "process_image", fake)
    worker.run_chapter(*worker.next_task())
    assert [(s["series"], s["chapter"], s["page"], s["pages"]) for s in seen] == [
        ("S", "Ch.1", 1, 2), ("S", "Ch.1", 2, 2)]
    assert work.current.snapshot() is None


def test_jobs_pass_on_step_to_the_pipeline(env, monkeypatch):
    _, worker, _ = env
    options = []
    monkeypatch.setattr(
        jobs, "process_image",
        lambda image, url, folder, options_=None, **k: (
            options.append(k["options"]), ok_process(image, url, folder)),
    )
    worker.run_chapter(*worker.next_task())
    options[0].on_step("detect")  # l'enveloppe relaie vers le suivi en direct
    assert work.current.snapshot()["step"] == "detect"


def test_jobs_set_retry_state_then_failure_pauses(env, monkeypatch):
    lib, worker, sid = env
    monkeypatch.setattr(jobs, "RETRY_DELAYS", (60,))
    states = []

    def wait(delay):
        states.append(work.current.snapshot())
        return False


    @contextlib.contextmanager
    def fake_waiter():
        yield SimpleNamespace(wait=wait)

    monkeypatch.setattr(worker.wake, "waiter", fake_waiter)
    monkeypatch.setattr(
        jobs, "process_image",
        lambda *a, **k: (_ for _ in ()).throw(TranslateError("réseau\ndétail")),
    )
    worker.run_chapter(*worker.next_task())
    assert states[0]["state"] == "retry" and states[0]["text"].endswith("s : réseau")
    snap = work.current.snapshot()
    assert snap["state"] == "paused" and snap["text"] == "En pause : réseau"
    assert lib.get(sid)["paused"]


def test_jobs_permanent_error_pauses_with_message(env, monkeypatch):
    _, worker, _ = env

    def refused(*a, **k):
        raise PermanentTranslateError("Clé refusée")

    monkeypatch.setattr(jobs, "process_image", refused)
    worker.run_chapter(*worker.next_task())
    assert work.current.snapshot()["text"] == "En pause : Clé refusée"




def test_snapshot_reports_trial_flag_for_the_banner():
    w = work.WorkStatus()
    w.begin_chapter("s", "S", "C1")
    w.set_pages(5, trial=True)
    assert (w.snapshot()["trial"], w.snapshot()["pages"]) == (True, 5)
    w.begin_chapter("s", "S", "C2")
    assert w.snapshot()["trial"] is False


def test_format_eta():
    assert work.format_eta(None) == ""
    assert work.format_eta(20) == "moins d'1 min"
    assert work.format_eta(60) == "1 min"
    assert work.format_eta(12 * 60 + 10) == "12 min"
    assert work.format_eta(3600 + 5 * 60) == "1 h 05 min"
    assert work.queue_eta(3, 10, 12) == 360


def test_eta_default_then_measured(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(work.time, "monotonic", lambda: clock[0])
    w = work.WorkStatus()
    w.default_page_s = 30
    w.begin_chapter("s", "S", "C")
    w.set_pages(10)
    snap = w.snapshot()
    assert snap["eta_s"] == 300 and not snap["speed_measured"] and snap["eta_chapter_s"] == 300
    for n in (1, 2, 3):  # une page toutes les 10 s
        w.begin_page(n)
        clock[0] += 10
        w.page_done([], number=n)
    snap = w.snapshot()
    assert snap["speed_measured"] and snap["page_speed_s"] == 10.0
    assert snap["eta_s"] == 70 and snap["eta_chapter_s"] == 100
    assert w.last_speed() == 10.0


def test_eta_counts_parallel_throughput(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(work.time, "monotonic", lambda: clock[0])
    w = work.WorkStatus()
    w.begin_chapter("s", "S", "C")
    w.set_pages(8)
    w.begin_page(1)
    w.begin_page(2)  # deux pages de 20 s en même temps : une page / 10 s
    clock[0] += 20
    w.page_done([], number=1)
    assert w.snapshot()["page_speed_s"] == 10.0  # durée divisée par le parallélisme
    w.page_done([], number=2)
    assert w.snapshot()["speed_measured"]


def test_eta_window_keeps_last_pages(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(work.time, "monotonic", lambda: clock[0])
    w = work.WorkStatus()
    w.begin_chapter("s", "S", "C")
    w.set_pages(50)
    for n in range(1, 21):  # d'abord lent (30 s), puis rapide (5 s)
        w.begin_page(n)
        clock[0] += 30 if n <= 10 else 5
        w.page_done([], number=n)
    assert w.snapshot()["page_speed_s"] == 5.0  # seules les 8 dernières comptent


def test_hardware_route_and_apply(app, monkeypatch):  # noqa: F811

    from traduction_webtoon import config, hardware, server

    hw = hardware.Hardware("nvidia", "NVIDIA GeForce RTX 3060", 12288, 32000, 8, "linux")
    monkeypatch.setattr(hardware, "detect", lambda: hw)
    monkeypatch.setattr(server, "ollama_installed", lambda: ["gemma3:12b"])
    monkeypatch.delenv("TRADUCTION_WEBTOON_PARALLEL", raising=False)
    monkeypatch.delenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", raising=False)
    with client(app, headers=POST) as c:
        assert c.get("/api/hardware").status_code == 401
        c.get(f"/?token={app.config['token']}")
        info = c.get("/api/hardware").json()
        assert info["recommendation"]["model"] == "gemma3:12b" and info["model_installed"] is True
        assert c.post("/api/settings", json={"hardware": {"model": "gemma3:12b", "parallel": 2}}).status_code == 200
        assert config.parallel() == 2 and config.ollama_model_name() == "gemma3:12b"
        assert c.post("/api/settings", json={"hardware": {"model": "a b", "parallel": 2}}).status_code == 400
        c.post("/api/settings", json={"hardware": None})
        assert config.ollama_model_name() is None
        state = c.get("/api/state").json()
        assert state["eta_queue_s"] is None and state["settings"]["page_speed_s"] is None
    app.save_speed(12.5)
    assert app.config["page_speed_s"] == 12.5 and work.current.default_page_s == 12.5
    work.current.default_page_s = work.DEFAULT_PAGE_S
