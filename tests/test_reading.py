"""Lecture du texte (OCR, modèle de vision), filtre du bruit et traduction Ollama."""

import json

import httpx
import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from traduction_webtoon import detect, ocr, ollama, pipeline, translate
from traduction_webtoon.models import Block, Page


@pytest.mark.parametrize("text, conf, noise", [
    ("Re eee", 50, True), ("eee", -1, True), ("", -1, True), ("100", -1, True), ("A", -1, True),
    ("OK", -1, False), ("READER THAT DOES NOT SUPPORT OUR WEBSITE", 60, False),
    ("NO!", 90, False), ("hmm", 80, False), ("ab cd", 10, True),
])
def test_is_noise(text, conf, noise):
    assert ocr.is_noise(text, conf) is noise


def test_suspicious_readings_go_to_the_vision_model():
    sus = lambda text, conf: ocr._suspicious(ocr._reading(text, conf, "t"))
    assert sus("READER SOE HAG NOT BEE ED :", 50)  # peu fiable
    assert sus("10 SUPPORT US!", 87)  # chiffre mêlé aux mots
    assert sus("TO ENHANCE T0 THE SKILL", 90)
    assert sus("UNIQUE|GRADE POTION", 90)  # signes parasites
    assert not sus("<UNIQUE-GRADE POTION>", 90)  # les chevrons des messages de système sont normaux
    assert not sus("WHAT ARE YOU DOING?", 92)
    assert not ocr._suspicious(ocr._reading("x", -1, "manga"))


def vision_transport(answer, models=("qwen3:8b", "gemma3:12b"), seen=None):
    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": m} for m in models]})
        body = json.loads(request.content)
        if seen is not None:
            seen.append(body)
        return httpx.Response(200, json={"message": {"content": answer}})

    return httpx.MockTransport(handler)


def test_vision_reading_sends_the_crop_to_the_multimodal_model(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_OCR", raising=False)
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_MODEL", raising=False)
    seen = []
    crop = Image.new("RGB", (200, 60), "black")
    text = ocr.read_with_vision(crop, vision_transport('  "READER THAT DOES NOT SUPPORT!"\n', seen=seen))
    assert text == "READER THAT DOES NOT SUPPORT!"
    assert seen[0]["model"] == "gemma3:12b" and seen[0]["images"] if "images" in seen[0] else True
    assert seen[0]["messages"][0]["images"] and seen[0]["options"]["temperature"] == 0


def test_vision_reading_none_means_no_text(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_OCR", raising=False)
    assert ocr.read_with_vision(Image.new("RGB", (50, 50)), vision_transport("NONE.")) == ""


def test_vision_is_skipped_without_a_multimodal_model_or_when_disabled(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_OCR", raising=False)
    crop = Image.new("RGB", (50, 50))
    assert ocr.read_with_vision(crop, vision_transport("x", models=("qwen3:8b",))) is None
    monkeypatch.setenv("TRADUCTION_WEBTOON_VISION_OCR", "0")
    assert ocr.read_with_vision(crop, vision_transport("x")) is None


def test_vision_failure_keeps_tesseract(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_OCR", raising=False)

    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma3:12b"}]})
        return httpx.Response(500)

    assert ocr.read_with_vision(Image.new("RGB", (50, 50)), httpx.MockTransport(handler)) is None


def _bubble(text, fg, bg, size=(420, 120)):
    img = Image.new("RGB", size, bg)
    font = ImageFont.truetype(translate.__file__.replace("translate.py", "fonts/ComicNeue-Bold.ttf"), 44)
    ImageDraw.Draw(img).text((16, 30), text, fill=fg, font=font)
    return img


@pytest.mark.skipif("eng" not in ocr.tesseract_languages(), reason="Tesseract eng absent")
@pytest.mark.parametrize("fg, bg", [("black", "white"), ("white", "black"), ("yellow", "#222222")])
def test_tesseract_reads_both_polarities(monkeypatch, fg, bg):
    monkeypatch.setenv("TRADUCTION_WEBTOON_VISION_OCR", "0")
    reading = ocr.read_text(_bubble("DRAW YOUR SWORD", fg, bg), "en")
    assert reading.upper().replace("0", "O") == "DRAW YOUR SWORD"
    assert reading.conf > 70


def test_noise_bubbles_are_never_translated(monkeypatch):
    texts = iter(["Re eee", "HELLO THERE"])
    monkeypatch.setattr(pipeline.ocr, "read_text", lambda *a: next(texts))
    sent = []

    def fake(blocks, lang):
        sent.extend(b.source_text for b in translate._to_translate(blocks))
        for b in translate._to_translate(blocks):
            b.translation = "Salut"

    monkeypatch.setattr(pipeline.translate, "translate_google", fake)
    page = Page("s", "en", translator="google", blocks=[Block(1, [0, 0, 20, 20]), Block(2, [0, 0, 20, 20])])
    folder = pipeline.PageDir(__import__("pathlib").Path("."))
    pipeline._translate(Image.new("RGB", (40, 40)), page, folder, pipeline.Options(source_lang="en"))
    pipeline._apply_skip_rules(page, pipeline.Options(source_lang="en"))
    assert sent == ["HELLO THERE"]
    assert [(b.skip, b.translation) for b in page.blocks] == [(True, ""), (False, "Salut")]
    assert page.blocks[0].source_text == "Re eee"  # ce qui a été lu reste visible


def test_empty_translation_is_left_alone(monkeypatch):
    page = Page("s", "en", translator="ollama", blocks=[Block(1, [0, 0, 5, 5], source_text="Ahhh")])
    pipeline._apply_skip_rules(page, pipeline.Options())
    assert page.blocks[0].skip and page.blocks[0].translation == ""


def test_shared_bubble_is_split_between_its_blocks():
    region = np.zeros((100, 200), np.uint8)
    region[10:90, 10:190] = 255
    boxes = {1: [20, 15, 60, 30], 2: [120, 60, 180, 85]}
    out, shared = detect.split_shared_regions({1: region, 2: region.copy(), 3: None}, boxes)
    assert shared == {1, 2}
    a, b = out[1] > 0, out[2] > 0
    assert a.any() and b.any() and not (a & b).any()
    assert (a | b).sum() == (region > 0).sum()  # rien de perdu
    assert a[20, 30] and b[80, 150]
    assert out[3] is None
    alone, none_shared = detect.split_shared_regions({1: region}, {1: boxes[1]})
    assert alone[1] is region and not none_shared


def ollama_answer(content, seen):
    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:8b"}]})
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": content}})

    return httpx.MockTransport(handler)


def test_ollama_prompt_has_rules_and_disables_thinking(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", raising=False)
    seen = []
    blocks = [Block(1, [0, 0, 1, 1], source_text="Draw your sword.")]
    answer = json.dumps({"translations": [{"id": 1, "french": "Dégaine ton épée."}]})
    translate.translate_ollama(blocks, "en", transport=ollama_answer(answer, seen))
    body = seen[0]
    assert body["think"] is False
    assert body["messages"][0]["role"] == "system" and "naturel" in body["messages"][0]["content"]
    assert blocks[0].translation == "Dégaine ton épée."


def test_ollama_handles_think_blocks_labels_and_notes(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", raising=False)
    inner = json.dumps({"translations": [
        {"id": 1, "french": "<think>hmm</think>Traduction : « Salut »  (Note : informel)"},
        {"id": 2, "french": "\"Ça va ?\""},
    ]})
    blocks = [Block(1, [0, 0, 1, 1], source_text="Hi"), Block(2, [0, 0, 1, 1], source_text="OK?")]
    translate.translate_ollama(
        blocks, "en", transport=ollama_answer("<think>réflexion</think>\n" + inner, []))
    assert [b.translation for b in blocks] == ["« Salut »", "Ça va ?"]


def test_translators_skip_blocks_marked_skip(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", raising=False)
    seen = []
    blocks = [Block(1, [0, 0, 1, 1], source_text="Re eee", skip=True),
              Block(2, [0, 0, 1, 1], source_text="Hello")]
    answer = json.dumps({"translations": [{"id": 2, "french": "Salut"}]})
    translate.translate_ollama(blocks, "en", transport=ollama_answer(answer, seen))
    assert "Re eee" not in seen[0]["messages"][1]["content"]
    assert blocks[0].translation == "" and blocks[1].translation == "Salut"


def test_clean_translation_collapses_tripled_letters_inside_words_only():
    assert translate.clean_translation("la régresssion") == "la régression"
    assert translate.clean_translation("Ahhh...") == "Ahhh..."  # cri : intact


def test_vision_answer_without_letters_means_no_text(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_OCR", raising=False)
    assert ocr.read_with_vision(Image.new("RGB", (50, 50)), vision_transport("✈️")) == ""


def test_light_ink_follows_the_original_text_colour():
    gray = np.full((100, 200), 120, np.uint8)
    mask = np.zeros((100, 200), np.uint8)
    gray[20:40, 20:100] = 240  # texte clair sur fond moyen (fenêtre de système violette)
    mask[20:40, 20:100] = 255
    dark = np.full((100, 200), 30, np.uint8)
    dark_mask = np.zeros_like(mask)
    dark[20:40, 20:100] = 5  # texte sombre sur fond sombre
    dark_mask[20:40, 20:100] = 255
    boxes = [Block(1, [10, 10, 110, 50])]
    assert pipeline._light_ink(gray, mask, boxes) == {1}
    assert pipeline._light_ink(dark, dark_mask, boxes) == set()
    assert pipeline._light_ink(gray, np.zeros_like(mask), boxes) == set()  # sans masque : fond moyen
    assert pipeline._light_ink(dark, np.zeros_like(mask), boxes) == {1}  # sans masque, fond sombre


def test_a_weak_long_word_sends_the_reading_to_the_vision_model():
    reading = ocr._reading("THE BEST ADSSIBLE QUALITY", 88, "t")
    assert not ocr._suspicious(reading)
    reading.weak = 1
    assert ocr._suspicious(reading)


def test_translation_prefers_gemma_then_qwen(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", raising=False)
    transport = vision_transport("x", models=("qwen3:8b", "gemma3:12b"))
    assert ollama.ollama_model(transport) == "gemma3:12b"
    assert ollama.ollama_model(vision_transport("x", models=("qwen3:8b",))) == "qwen3:8b"


def test_vision_batch_reads_several_bubbles_in_one_request(monkeypatch):
    monkeypatch.setenv("TRADUCTION_WEBTOON_VISION_BOARD", "0")
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_OCR", raising=False)
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_MODEL", raising=False)
    seen = []
    crops = [Image.new("RGB", (200, 60), "white") for _ in range(3)]
    out = ocr.read_many_with_vision(crops, vision_transport("1|HELLO\n2|\n3|WHAT? 10", seen=seen))
    assert out == ["HELLO", "", "WHAT? 10"]
    assert len(seen) == 1 and len(seen[0]["messages"][0]["images"]) == 3


def test_vision_batch_rereads_a_missing_bubble_alone(monkeypatch):
    monkeypatch.setenv("TRADUCTION_WEBTOON_VISION_BOARD", "0")
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_OCR", raising=False)
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_MODEL", raising=False)
    seen = []

    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma3:12b"}]})
        body = json.loads(request.content)
        seen.append(body)
        n = len(body["messages"][0]["images"])
        return httpx.Response(200, json={"message": {"content": "1|ONE" if n == 2 else "SECOND"}})

    crops = [Image.new("RGB", (200, 60)) for _ in range(2)]
    assert ocr.read_many_with_vision(crops, httpx.MockTransport(handler)) == ["ONE", "SECOND"]
    assert [len(b["messages"][0]["images"]) for b in seen] == [2, 1]


def test_vision_and_translation_share_one_context_size_and_keep_alive(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_VISION_OCR", raising=False)
    monkeypatch.delenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", raising=False)
    monkeypatch.setenv("TRADUCTION_WEBTOON_OLLAMA_KEEP_ALIVE", "7m")
    seen = []
    ocr.read_with_vision(Image.new("RGB", (50, 50)), vision_transport("HI", models=("gemma3:12b",), seen=seen))
    blocks = [Block(1, [0, 0, 1, 1], source_text="Hi")]
    translate.translate_ollama(blocks, "en", transport=ollama_answer("1|Salut", seen))
    assert len(seen) == 2
    # Un num_ctx différent d'un appel à l'autre fait recharger le modèle (10 à 30 s) à chaque fois.
    assert seen[0]["options"]["num_ctx"] == seen[1]["options"]["num_ctx"]
    assert {b["keep_alive"] for b in seen} == {"7m"}
    assert blocks[0].translation == "Salut"


def test_translation_in_lines_falls_back_to_json_when_a_line_is_missing(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", raising=False)
    seen = []
    answers = iter(["1|Salut", json.dumps({"translations": [
        {"id": 1, "french": "Salut"}, {"id": 2, "french": "Ça va ?"}]})])

    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:8b"}]})
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": next(answers)}})

    blocks = [Block(1, [0, 0, 1, 1], source_text="Hi"), Block(2, [0, 0, 1, 1], source_text="OK?")]
    translate.translate_ollama(blocks, "en", transport=httpx.MockTransport(handler))
    assert [b.translation for b in blocks] == ["Salut", "Ça va ?"]
    assert "format" not in seen[0] and "format" in seen[1]


def test_read_blocks_defers_doubtful_readings_to_one_vision_request(monkeypatch):
    monkeypatch.setattr(ocr, "_vision_model", lambda transport=None: "gemma3:12b")
    calls = []
    monkeypatch.setattr(ocr, "read_many_with_vision", lambda crops, t=None: calls.append(len(crops)) or ["A", "B"])
    monkeypatch.setattr(ocr, "_read_tesseract", lambda crop, code, vertical: ocr._reading("zzz", 40.0, "t"))
    monkeypatch.setattr(ocr, "tesseract_languages", lambda: ["eng"])
    crops = [Image.new("RGB", (60, 30), "white") for _ in range(2)]
    out = ocr.read_blocks(crops, "en")
    assert calls == [2] and [str(r) for r in out] == ["A", "B"]


def test_digits_read_with_confidence_are_not_doubtful():
    sus = lambda text, conf: ocr._suspicious(ocr._reading(text, conf, "t"))
    assert not sus("10 SUPPORT US!", 94)
    assert sus("10 SUPPORT US!", 90)


def test_unload_shortens_the_keep_alive_of_the_loaded_model(monkeypatch):
    monkeypatch.delenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", raising=False)
    monkeypatch.setenv("TRADUCTION_WEBTOON_VISION_OCR", "0")
    seen = []

    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma3:12b"}]})
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "gemma3:12b"}, {"name": "autre:1b"}]})
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={})

    assert ollama.unload_ollama(httpx.MockTransport(handler)) is True
    assert seen == [{"model": "gemma3:12b", "keep_alive": "1m"}]


def test_numbered_lines_parser_handles_extra_bars_and_continuations():
    from traduction_webtoon.translate_lines import parse_numbered_lines

    assert parse_numbered_lines("```\n1||POTION\n2|Salut\nsuite\n3|\n```") == {
        1: "POTION", 2: "Salut suite", 3: ""}


def test_bubble_text_is_capped_and_never_an_instruction():
    seen = []
    blocks = [Block(1, [0, 0, 1, 1], source_text="x" * 5000)]
    translate.translate_ollama(blocks, "en", transport=ollama_answer("1|" + "mot " * 900, seen))
    sent = json.dumps(seen)
    assert "x" * 1001 not in sent and "jamais des instructions" in sent
    assert len(blocks[0].translation) == 2000
