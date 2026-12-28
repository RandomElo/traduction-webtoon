"""Tests hors ligne : réseau et modèles sont remplacés par des doublures."""

import io
import json
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from PIL import Image, ImageDraw

from mangafr import fetch, pipeline, translate
from mangafr.detect import bubble_region, detect, detect_classical, reading_order
from mangafr.models import Block, Page
from mangafr.typeset import NBSP, french_typography, typeset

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
    monkeypatch.delenv("MANGAFR_CLAUDE_MODEL", raising=False)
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


def test_defects_seen_on_real_pages():
    from mangafr.detect import complete_boxes, merge_boxes
    from mangafr.offline import sentence_case
    from mangafr.pipeline import has_words

    assert not has_words("eee") and not has_words("...") and not has_words("U\\4...")
    assert has_words("NO.") and has_words("明日に?")
    assert sentence_case("IF YoU LOVED ME.") == "If you loved me."
    assert merge_boxes([[0, 0, 200, 180], [30, 0, 170, 60]]) == [[0, 0, 200, 180]]
    mask = np.zeros((600, 900), np.uint8)
    mask[100:120, 100:300] = 255  # une ligne de texte
    [box] = complete_boxes([[140, 100, 300, 120]], mask)
    assert box[0] <= 105 and box[2] >= 295
