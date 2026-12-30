"""Choix du modèle selon la mémoire vidéo, mesures Ollama, planche de vision, pages de crédits."""

import json

import httpx
from PIL import Image

from traduction_webtoon import config, ocr, ollama, pipeline, translate
from traduction_webtoon.models import Block, Page, PageDir

GB = 1024**3


def tags(*items):
    return [{"name": n, "size": int(sz * GB)} for n, sz in items]


def test_pick_model_takes_the_best_one_that_fits_with_one_gb_margin():
    models = tags(("gemma3:12b", 8.1), ("qwen3:8b", 5.2), ("gemma3:4b", 3.3))
    assert ollama.pick_model(models, 8192) == "qwen3:8b"  # 12b ne tient pas dans 7 Go
    assert ollama.pick_model(models, 12288) == "gemma3:12b"
    assert ollama.pick_model(models, 8192, recommended="gemma3:4b") == "gemma3:4b"


def test_pick_model_falls_back_to_the_default():
    models = tags(("qwen3:8b", 5.2), ("gemma3:12b", 8.1))
    assert ollama.pick_model(models, 0) == "gemma3:12b"  # carte inconnue : ordre habituel
    assert ollama.pick_model(models, 2048) == "gemma3:12b"  # rien ne tient : défaut
    assert ollama.pick_model([{"name": "gemma3:12b"}], 8192) == "gemma3:12b"  # tailles inconnues
    assert ollama.pick_model([{"name": "nomic-embed-text"}], 8192) is None


def test_user_choice_beats_the_vram_choice(monkeypatch):
    monkeypatch.setenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", "mistral:7b")
    t = httpx.MockTransport(lambda r: httpx.Response(200, json={"models": tags(("gemma3:4b", 3))}))
    assert ollama.ollama_model(t) == "mistral:7b"


def test_model_is_picked_from_the_detected_vram(monkeypatch):
    from traduction_webtoon.hardware import Hardware

    monkeypatch.delenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", raising=False)
    config.set_chosen(None, None)
    monkeypatch.setattr(ollama, "_hardware", lambda: Hardware("amd", "RX", 8192, 32768, 8, "linux"))
    body = {"models": tags(("gemma3:12b", 8.1), ("qwen3:8b", 5.2))}
    t = httpx.MockTransport(lambda r: httpx.Response(200, json=body))
    assert ollama.ollama_model(t) == "qwen3:8b"


def test_tags_are_cached_and_shared(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"models": [{"name": "gemma3:12b"}]})

    monkeypatch.setattr(ollama, "_ollama_client",
                        lambda transport=None: httpx.Client(base_url="http://x", transport=httpx.MockTransport(handler)))
    ollama.reset_ollama_cache()
    assert ollama.ollama_installed() == ["gemma3:12b"]
    assert ollama.ollama_model() == "gemma3:12b"
    assert ocr._vision_model() in (None, "gemma3:12b")
    assert calls == ["/api/tags"]
    ollama.reset_ollama_cache()
    ollama._vision_cache.clear()


def test_chat_keeps_stats_and_logs_them(caplog):
    data = {"message": {"content": "1|Salut"}, "load_duration": 2_000_000_000, "prompt_eval_count": 300,
            "prompt_eval_duration": 500_000_000, "eval_count": 40, "eval_duration": 2_000_000_000}
    t = httpx.MockTransport(lambda r: httpx.Response(200, json=data))
    with caplog.at_level("DEBUG", logger="traduction_webtoon.ollama"):
        assert ollama.ollama_chat({"model": "m"}, t) == "1|Salut"
    stats = ollama.last_stats()
    assert stats["load_s"] == 2.0 and stats["prompt_tokens"] == 300 and stats["tokens_per_s"] == 20.0
    assert "20.0 jetons/s" in caplog.text
    stats["load_s"] = 99  # copie : le registre interne ne bouge pas
    assert ollama.last_stats()["load_s"] == 2.0


def test_overflow_is_detected_and_warned_once(caplog, monkeypatch):
    monkeypatch.setattr(ollama, "_overflowing", False)
    ollama._overflow_warned.discard("big")
    t = httpx.MockTransport(lambda r: httpx.Response(200, json={"models": [
        {"name": "big", "size": 9 * GB, "size_vram": 6 * GB}, {"name": "ok", "size": 4, "size_vram": 4}]}))
    with caplog.at_level("WARNING"):
        assert ollama.check_overflow("big", t) is True
        assert ollama.check_overflow("big", t) is True
        assert ollama.check_overflow("ok", t) is False
    assert caplog.text.count("déborde sur le processeur") == 1
    assert ollama.ollama_options()["num_thread"] == config.cpu_budget()
    monkeypatch.setattr(ollama, "_overflowing", False)
    assert "num_thread" not in ollama.ollama_options()


def test_thread_caps(monkeypatch):
    monkeypatch.setattr(config.os, "cpu_count", lambda: 8)
    assert config.cpu_budget() == 6
    monkeypatch.setattr(config.os, "cpu_count", lambda: 1)
    assert config.cpu_budget() == 1


def test_tesseract_languages_listed_once(monkeypatch):
    import pytesseract

    calls = []
    monkeypatch.setattr(pytesseract, "get_languages", lambda config="": calls.append(1) or ["eng"])
    ocr._langs_cache.clear()
    assert ocr.tesseract_languages() == ["eng"] and ocr.tesseract_languages() == ["eng"]
    assert len(calls) == 1
    ocr._langs_cache.clear()


def test_vision_board_is_one_request_and_one_image(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_BOARD", raising=False)
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_MODEL", raising=False)
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_OCR", raising=False)
    monkeypatch.delenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", raising=False)
    seen = []

    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma3:12b"}]})
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": "1|HELLO\n2|\n3|WHAT?\n4|BYE\n"}})

    crops = [Image.new("RGB", (200, 60), "white") for _ in range(4)]
    out = ocr.read_many_with_vision(crops, httpx.MockTransport(handler))
    assert out == ["HELLO", "", "WHAT?", "BYE"]
    assert len(seen) == 1 and len(seen[0]["messages"][0]["images"]) == 1


def test_vision_board_falls_back_to_single_reads(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_BOARD", raising=False)
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_MODEL", raising=False)
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_OCR", raising=False)
    monkeypatch.delenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", raising=False)
    sizes = []

    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma3:12b"}]})
        sizes.append(len(json.loads(request.content)["messages"][0]["images"]))
        return httpx.Response(200, json={"message": {"content": "1|ONE" if len(sizes) == 1 else "ALONE"}})

    crops = [Image.new("RGB", (200, 60)) for _ in range(2)]
    assert ocr.read_many_with_vision(crops, httpx.MockTransport(handler)) == ["ONE", "ALONE"]
    assert sizes == [1, 1]


def test_board_groups_are_capped():
    crops = [Image.new("RGB", (200, 60)) for _ in range(9)]
    assert [len(g) for g in ocr._board_groups(crops)] == [4, 4, 1]


def test_credits_pages_are_recognised_only_when_obvious():
    assert ocr.is_credits_page(["JOIN OUR DISCORD", "discord.gg/abc"])
    assert ocr.is_credits_page(["Translated by Foo", "Typeset by Bar"])
    assert ocr.is_credits_page(["READ AT www.example.com", "SCAN TEAM"])
    assert not ocr.is_credits_page(["We must scan the area"])  # un seul mot faible
    assert not ocr.is_credits_page(["www.example.com"])  # un seul marqueur
    assert not ocr.is_credits_page(["Thanks for reading"])
    assert not ocr.is_credits_page([])
    long = "join our discord " + "word " * 100
    assert not ocr.is_credits_page([long])


def make_page(tmp_path, blocks):
    folder = PageDir(tmp_path / "p")
    folder.root.mkdir()
    Image.new("RGB", (40, 50), "white").save(folder.original)
    return folder, Page("s", "en", blocks=blocks)


def test_page_without_bubbles_skips_render(tmp_path, monkeypatch):
    folder, page = make_page(tmp_path, [])
    monkeypatch.setattr(pipeline, "render", lambda *a, **k: (_ for _ in ()).throw(AssertionError("render")))
    out = pipeline._finalize(page, folder, pipeline.Options())
    assert folder.final.read_bytes() == folder.original.read_bytes()
    assert (out.width, out.height) == (40, 50)


def test_credits_page_is_copied_without_calling_the_model(tmp_path, monkeypatch):
    folder, page = make_page(tmp_path, [Block(1, [0, 0, 20, 10]), Block(2, [0, 20, 20, 30])])
    page.translator = "ollama"
    texts = iter(["JOIN OUR DISCORD", "discord.gg/abc"])
    monkeypatch.setattr(ocr, "_read_tesseract", lambda crop, code, vertical: ocr._reading(next(texts), 90.0, "t"))
    monkeypatch.setattr(ocr, "tesseract_languages", lambda: ["eng"])
    monkeypatch.setattr(translate, "translate_ollama", lambda *a, **k: (_ for _ in ()).throw(AssertionError("modèle")))
    monkeypatch.setattr(pipeline, "render", lambda *a, **k: (_ for _ in ()).throw(AssertionError("render")))
    image = Image.open(folder.original)
    pipeline._translate(image, page, folder, pipeline.Options(source_lang="en"))
    assert page.credits and all(b.skip and not b.translation for b in page.blocks)
    pipeline._apply_skip_rules(page, pipeline.Options())
    pipeline._finalize(page, folder, pipeline.Options())
    assert folder.final.is_file()


def test_credits_detection_can_be_disabled(monkeypatch):
    monkeypatch.setenv("TRADUCTION_WEBTOON_SKIP_CREDITS", "0")
    assert config.skip_credits() is False
    monkeypatch.delenv("TRADUCTION_WEBTOON_SKIP_CREDITS")
    assert config.skip_credits() is True


def test_remote_http_ollama_is_reported_once(monkeypatch, caplog):
    monkeypatch.setattr(ollama, "_warned_hosts", set())
    with caplog.at_level("WARNING", logger="traduction_webtoon.ollama"):
        for host in ("127.0.0.1:11434", "localhost", "https://serveur.home"):
            monkeypatch.setenv("OLLAMA_HOST", host)
            ollama._ollama_url()
        assert caplog.text == ""
        monkeypatch.setenv("OLLAMA_HOST", "http://serveur.home:11434")
        ollama._ollama_url()
        ollama._ollama_url()
    assert caplog.text.count("sans chiffrement") == 1
