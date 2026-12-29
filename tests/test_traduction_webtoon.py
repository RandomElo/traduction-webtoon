"""Tests hors ligne : réseau et modèles sont remplacés par des doublures."""

import io
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from PIL import Image, ImageDraw

from traduction_webtoon import fetch, pipeline, translate
from traduction_webtoon.detect import bubble_region, detect, detect_classical, reading_order
from traduction_webtoon.models import Block, Page
from traduction_webtoon.typeset import NBSP, french_typography, typeset

BUBBLES = [(80, 80, 380, 400), (480, 500, 780, 820)]


def make_page() -> Image.Image:
    img = Image.new("RGB", (900, 1200), (150, 150, 150))
    d = ImageDraw.Draw(img)
    for x0, y0, x1, y1 in BUBBLES:
        d.ellipse((x0, y0, x1, y1), fill="white", outline="black", width=4)
        cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
        for i in range(3):
            d.text((cx - 50, cy - 40 + i * 30), "HELLO THERE", fill="black", font_size=18)
    return img


def png(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def test_classical_detection_finds_bubbles():
    boxes, mask = detect_classical(np.array(make_page()))
    assert len(boxes) == 2
    assert mask.any()
    for box, (x0, y0, x1, y1) in zip(sorted(boxes), BUBBLES, strict=True):
        assert x0 < box[0] < box[2] < x1 and y0 < box[1] < box[3] < y1


def test_bubble_region():
    gray = np.array(make_page().convert("L"))
    boxes, _ = detect_classical(np.array(make_page()))
    region = bubble_region(gray, min(boxes))
    assert region is not None
    assert region[240, 230] and not region[20, 20]


def test_reading_order_right_to_left():
    left, right, below = [10, 10, 60, 90], [200, 20, 260, 90], [50, 300, 90, 400]
    assert reading_order([below, left, right], rtl=True) == [right, left, below]


def test_french_typography():
    assert french_typography("Quoi ?! Non...") == f"Quoi{NBSP}?! Non…"
    assert french_typography("Viens!") == f"Viens{NBSP}!"


def test_typeset_stays_inside_bubble_and_flags_overflow():
    page = Image.new("RGB", (900, 1200), (150, 150, 150))
    ImageDraw.Draw(page).ellipse(BUBBLES[0], fill="white")
    gray = np.array(page.convert("L"))
    block = Block(1, [180, 200, 280, 280], translation="Extraordinairement anticonstitutionnel !")
    region = bubble_region(gray, block.bbox)
    out = typeset(page, [block], {1: region})
    changed = np.any(np.array(out) != np.array(page), axis=2)
    assert changed.any() and not (changed & (region == 0)).any()
    assert not block.overflow

    block.translation = "mot " * 500
    typeset(page, [block], {1: region})
    assert block.overflow


def test_pipeline_then_manual_correction(tmp_path, monkeypatch):
    source = tmp_path / "page.png"
    make_page().save(source)
    monkeypatch.setattr(pipeline.ocr, "read_text", lambda *a: "HELLO THERE")

    def fake_google(blocks, lang):
        for b in blocks:
            b.translation = "Bonjour à toi"

    monkeypatch.setattr(pipeline.translate, "translate_google", fake_google)
    work = tmp_path / "work"
    page = pipeline.process(str(source), work, detector="classical", translator="google")
    assert [b.translation for b in page.blocks] == ["Bonjour à toi"] * 2
    before = np.array(Image.open(work / "final.png"))

    data = json.loads((work / "page.json").read_text("utf-8"))
    data["blocks"][0]["translation"] = "Salut !"
    (work / "page.json").write_text(json.dumps(data), "utf-8")
    pipeline.render(work)
    after = np.array(Image.open(work / "final.png"))
    ys, xs = np.nonzero(np.any(before != after, axis=2))
    x0, y0, x1, y1 = Page.load(work / "page.json").blocks[0].bbox
    assert ys.size and abs(xs.mean() - (x0 + x1) / 2) < 100 and abs(ys.mean() - (y0 + y1) / 2) < 100


def test_fetch_picks_largest_image_from_html():
    big, small = png(Image.new("RGB", (800, 1100))), png(Image.new("RGB", (100, 100)))
    html = b'<img src="/logo.png"><img src="/page1.png">'

    def handler(request):
        path = request.url.path
        if path == "/":
            return httpx.Response(200, content=html, headers={"content-type": "text/html"})
        return httpx.Response(200, content=big if path == "/page1.png" else small)

    img, url = fetch.load_page(
        "https://example.org/", allow_private=True, transport=httpx.MockTransport(handler)
    )
    assert img.size == (800, 1100) and url.endswith("/page1.png")


@pytest.mark.parametrize(
    "url", ["file:///etc/passwd", "http://127.0.0.1/x.png", "http://169.254.169.254/"]
)
def test_fetch_refuses_local_addresses(url):
    with pytest.raises(fetch.FetchError):
        fetch.check_url(url)


def test_fetch_rechecks_redirects():
    transport = httpx.MockTransport(
        lambda r: httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})
    )
    with pytest.raises(fetch.FetchError, match="privée"):
        fetch.load_page("http://93.184.215.14/", transport=transport)


def test_fetch_rejects_non_image():
    with pytest.raises(fetch.FetchError):
        fetch.decode_image(b"not an image")


def test_google_translation():
    transport = httpx.MockTransport(
        lambda r: httpx.Response(200, json=[[["Bonjour", "こんにちは"]], None, "ja"])
    )
    blocks = [Block(1, [0, 0, 1, 1], source_text="こんにちは")]
    translate.translate_google(blocks, "ja", transport=transport)
    assert blocks[0].translation == "Bonjour"


def fake_client(stop_reason, payload, seen):
    response = SimpleNamespace(
        stop_reason=stop_reason,
        content=[SimpleNamespace(type="text", text=json.dumps(payload))],
    )

    class Stream:
        def __enter__(self):
            return SimpleNamespace(get_final_message=lambda: response)

        def __exit__(self, *exc):
            return False

    def stream(**params):
        seen.update(params)
        return Stream()

    return SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)))


def test_claude_translation(monkeypatch):
    pytest.importorskip("anthropic")
    monkeypatch.delenv("TRADUCTION_WEBTOON_CLAUDE_MODEL", raising=False)
    result = {"id": 1, "source_text": "やあ", "french": "Salut", "kind": "dialogue"}
    blocks, seen = [Block(1, [10, 10, 60, 90])], {}
    client = fake_client("end_turn", {"blocks": [result]}, seen)
    translate.translate_claude(make_page(), blocks, "ja", client=client)
    assert blocks[0].translation == "Salut"
    assert seen["model"] == translate.DEFAULT_MODEL
    assert [c["type"] for c in seen["messages"][0]["content"]] == ["image", "text", "image", "text"]

    with pytest.raises(translate.TranslateError, match="refusal"):
        translate.translate_claude(make_page(), blocks, "ja", client=fake_client("refusal", {}, {}))


def test_blocked_google_keeps_read_text(tmp_path, monkeypatch):
    source = tmp_path / "page.png"
    make_page().save(source)
    monkeypatch.setattr(pipeline.ocr, "read_text", lambda *a: "HELLO THERE")
    real = translate.translate_google
    blocked = httpx.MockTransport(lambda r: httpx.Response(302, headers={"location": "/sorry"}))
    monkeypatch.setattr(
        pipeline.translate, "translate_google", lambda b, lang: real(b, lang, transport=blocked)
    )
    with pytest.raises(translate.TranslateError, match="bloque"):
        pipeline.process(str(source), tmp_path / "w", detector="classical", translator="google")
    assert Page.load(tmp_path / "w" / "page.json").blocks[0].source_text == "HELLO THERE"


def test_long_webtoon_strip_is_tiled():
    strip = Image.new("RGB", (900, 6000), (150, 150, 150))
    for top in (0, 1500, 4800):  # la 2e bulle chevauche deux tranches
        strip.paste(make_page().crop((0, 0, 900, 600)), (0, top))
    boxes, mask, _ = detect(np.array(strip), "classical")
    assert len(boxes) == 3
    assert mask.shape == (6000, 900)


def test_text_box_larger_than_bubble_does_not_leak():
    page = Image.new("RGB", (900, 1200), (215, 215, 215))  # fond clair autour de la bulle
    ImageDraw.Draw(page).ellipse(BUBBLES[0], fill="white", outline="black", width=5)
    gray = np.array(page.convert("L"))
    region = bubble_region(gray, [95, 130, 365, 350])  # les coins dépassent de l'ellipse
    assert region is not None and region[240, 230] and not region[90, 90]
    assert region.sum() // 255 < 80_000


def test_letter_touching_the_outline_is_still_inside_the_bubble():
    page = Image.new("RGB", (900, 1200), (150, 150, 150))
    d = ImageDraw.Draw(page)
    d.ellipse(BUBBLES[0], fill="white", outline="black", width=4)
    d.rectangle((84, 232, 110, 250), fill="black")  # « lettre » collée au bord gauche
    region = bubble_region(np.array(page.convert("L")), [130, 200, 330, 280])
    assert region[240, 95] and region[240, 230] and not region[30, 30]


@pytest.mark.parametrize("text", ["eee", "...", "U\\4...", "", "7", "a", "!!"])
def test_has_words_rejects_noise(text):
    assert not pipeline.has_words(text)


@pytest.mark.parametrize("text", ["NO.", "明日に?", "Hi", "ab"])
def test_has_words_accepts_real_text(text):
    assert pipeline.has_words(text)


@pytest.mark.parametrize(("text", "expected"), [
    ("IF YoU LOVED ME.", "If you loved me."),
    ("", ""),
])
def test_sentence_case(text, expected):
    from traduction_webtoon.offline import sentence_case

    assert sentence_case(text) == expected


def test_merge_boxes_absorbs_a_box_inside_another():
    from traduction_webtoon.detect import merge_boxes

    assert merge_boxes([[0, 0, 200, 180], [30, 0, 170, 60]]) == [[0, 0, 200, 180]]


def test_merge_boxes_keeps_distant_boxes():
    from traduction_webtoon.detect import merge_boxes

    far = [[0, 0, 50, 50], [500, 500, 550, 550]]
    assert sorted(merge_boxes(far)) == far


def test_complete_boxes_grows_to_the_whole_text_line():
    from traduction_webtoon.detect import complete_boxes

    mask = np.zeros((600, 900), np.uint8)
    mask[100:120, 100:300] = 255  # une ligne de texte
    [box] = complete_boxes([[140, 100, 300, 120]], mask)
    assert box[0] <= 105 and box[2] >= 295


def test_page_without_bubble_gives_no_block():
    blank = np.full((800, 600, 3), 255, np.uint8)
    boxes, mask, used = detect(blank, "classical")
    assert boxes == [] and not mask.any() and used == "classical"


def test_typeset_without_block_returns_identical_pixels():
    page = make_page()
    out = typeset(page, [], {})
    assert out is not page and out.size == page.size
    assert np.array_equal(np.array(out), np.array(page))


def test_typeset_skips_blocks_without_translation():
    page = make_page()
    blocks = [Block(1, [100, 100, 300, 300], translation="  "),
              Block(2, [500, 500, 700, 700], translation="Salut", skip=True)]
    assert np.array_equal(np.array(typeset(page, blocks, {1: None, 2: None})), np.array(page))


def test_tiny_image_goes_through_detection_and_typesetting():
    tiny = Image.new("RGB", (8, 8), "white")
    boxes, mask, _ = detect(np.array(tiny), "classical")
    assert boxes == [] and mask.shape == (8, 8)
    assert typeset(tiny, [], {}).size == (8, 8)
    block = Block(1, [0, 0, 8, 8], translation="Bonjour tout le monde")
    assert typeset(tiny, [block], {1: None}).size == (8, 8)  # ne plante pas, même sans place


def test_rgba_page_is_accepted_by_process_image(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline.ocr, "read_text", lambda *a: "HELLO")
    monkeypatch.setattr(pipeline.translate, "translate_google",
                        lambda blocks, lang: [setattr(b, "translation", "Salut") for b in blocks])
    page = pipeline.process_image(make_page().convert("RGBA"), "x", tmp_path / "w",
                                  detector="classical", translator="google")
    assert page.width == 900 and (tmp_path / "w" / "final.png").is_file()


def test_ollama_malformed_json_is_a_transient_translate_error():
    for content in ("pas du json", "[1, 2]", '{"translations": "non"}',
                    '{"translations": [{"id": "x", "french": "a"}]}', "{}"):
        def handler(request, content=content):
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "qwen3:8b"}]})
            return httpx.Response(200, json={"message": {"content": content}})

        blocks = [Block(1, [0, 0, 1, 1], source_text="Hi")]
        with pytest.raises(translate.TranslateError) as info:
            translate.translate_ollama(blocks, "en", transport=httpx.MockTransport(handler))
        assert not isinstance(info.value, translate.PermanentTranslateError)


def test_ollama_http_error_is_a_translate_error():
    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:8b"}]})
        return httpx.Response(500, text="boum")

    blocks = [Block(1, [0, 0, 1, 1], source_text="Hi")]
    with pytest.raises(translate.TranslateError, match="a échoué"):
        translate.translate_ollama(blocks, "en", transport=httpx.MockTransport(handler))


def test_claude_missing_block_is_a_transient_error():
    pytest.importorskip("anthropic")
    one = {"id": 1, "source_text": "やあ", "french": "Salut", "kind": "dialogue"}
    blocks = [Block(1, [10, 10, 60, 90]), Block(2, [70, 10, 120, 90])]
    client = fake_client("end_turn", {"blocks": [one]}, {})
    with pytest.raises(translate.TranslateError, match="oublié les zones \\[2\\]") as info:
        translate.translate_claude(make_page(), blocks, "ja", client=client)
    assert not isinstance(info.value, translate.PermanentTranslateError)

    broken = fake_client("end_turn", {"blocks": [{"id": 1}, {"id": 2}]}, {})
    with pytest.raises(translate.TranslateError, match="illisible"):
        translate.translate_claude(make_page(), blocks, "ja", client=broken)


def test_save_png_atomic_never_leaves_a_half_written_file(tmp_path, monkeypatch):
    final = tmp_path / "final.png"
    img = Image.new("RGB", (8, 8), "white")
    pipeline.save_png_atomic(img, final)
    assert Image.open(final).size == (8, 8)
    assert not (tmp_path / "final.png.tmp").exists()

    def broken_save(self, fp, *a, **k):
        Path(fp).write_bytes(b"\x89PNG trunc")
        raise OSError("disque plein")

    other = tmp_path / "x" / "final.png"
    other.parent.mkdir()
    monkeypatch.setattr(Image.Image, "save", broken_save)
    with pytest.raises(OSError):
        pipeline.save_png_atomic(img, other)
    assert not other.exists()
    assert list(other.parent.iterdir()) == []
