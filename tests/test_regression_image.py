"""Caractérisation de `erase`, `typeset` et des règles du `pipeline`, sur de petites images."""

import numpy as np
import pytest
from PIL import Image

from traduction_webtoon import pipeline, typeset
from traduction_webtoon.erase import erase
from traduction_webtoon.models import Block, Page, PageDir
from traduction_webtoon.translate_lines import parse_numbered_lines


def block(**k):
    return Block(**{"id": 1, "bbox": [30, 30, 70, 70], "translation": "Salut", **k})


def scene(background=255, ink=0):
    rgb = np.full((100, 100, 3), background, np.uint8)
    rgb[40:60, 40:60] = ink
    mask = np.zeros((100, 100), np.uint8)
    mask[40:60, 40:60] = 255
    return rgb, mask


@pytest.mark.parametrize(("background", "ink"), [(255, 0), (20, 250), (128, 0)])
def test_erase_restores_a_plain_background(background, ink):
    rgb, mask = scene(background, ink)
    out = erase(rgb, mask, [block()], {})
    assert np.abs(out.astype(int) - background).max() <= 3
    assert rgb[50, 50, 0] == ink  # l'entrée n'est pas modifiée


def test_erase_vertical_gradient():
    rgb = np.repeat(np.linspace(20, 80, 100).astype(np.uint8)[:, None], 100, axis=1)
    rgb = np.dstack([rgb] * 3)
    expected = rgb.copy()
    mask = np.zeros((100, 100), np.uint8)
    mask[40:60, 40:60] = 255
    rgb[40:60, 40:60] = 255
    out = erase(rgb, mask, [block()], {})
    assert np.abs(out.astype(int) - expected.astype(int)).max() <= 6


@pytest.mark.parametrize("change", [{"skip": True}, {"translation": "  "}])
def test_erase_leaves_skipped_or_empty_blocks(change):
    rgb, mask = scene()
    assert np.array_equal(erase(rgb, mask, [block(**change)], {}), rgb)


def test_erase_empty_mask_and_border_box():
    rgb, _ = scene()
    empty = np.zeros((100, 100), np.uint8)
    assert np.array_equal(erase(rgb, empty, [block()], {}), rgb)
    full = np.full((100, 100), 255, np.uint8)
    erase(rgb, full, [block(bbox=[0, 0, 100, 100])], {})


def test_erase_stays_inside_the_bubble_region():
    rgb, mask = scene()
    region = np.zeros((100, 100), np.uint8)
    region[35:65, 35:50] = 255
    out = erase(rgb, mask, [block()], {1: region})
    assert out[50, 42, 0] > 200 and out[50, 55, 0] == 0


@pytest.mark.parametrize(("raw", "expected"), [
    ("Quoi ?", "Quoi\u00a0?"),
    ("Non?!", "Non\u00a0?!"),
    ("Attends...  là", "Attends… là"),
    ("« oui »", "«\u00a0oui\u00a0»"),
    ("Dis : non", "Dis\u00a0: non"),
])
def test_french_typography(raw, expected):
    assert typeset.french_typography(raw) == expected


class Mono:
    def getlength(self, text):
        return len(text) * 10


def test_wrap():
    words = ["aaa", "bbb", "cc"]
    assert typeset._wrap(words, Mono(), [70, 70], False) == ["aaa bbb", "cc"]
    assert typeset._wrap(words, Mono(), [30], False) is None
    assert words == ["aaa", "bbb", "cc"]
    cut = typeset._wrap(["ordinateur"], Mono(), [60, 60, 60], True)
    assert cut and cut[0].endswith("-") and "".join(cut).replace("-", "") == "ordinateur"


def test_typeset_draws_only_translated_blocks():
    white = Image.new("RGB", (400, 600), "white")
    for change in ({"skip": True}, {"translation": " "}):
        out = typeset.typeset(white, [block(bbox=[100, 100, 300, 250], **change)], {})
        assert out.tobytes() == white.tobytes()
    item = block(bbox=[100, 100, 300, 250], overflow=True)
    out = typeset.typeset(white, [item], {})
    assert out.tobytes() != white.tobytes() and item.overflow is False
    assert white.getextrema() == ((255, 255),) * 3


def test_typeset_marks_overflow():
    item = block(bbox=[10, 10, 30, 20], translation="Un texte beaucoup trop long " * 10)
    typeset.typeset(Image.new("RGB", (100, 100), "white"), [item], {})
    assert item.overflow is True


def test_typeset_light_ink_gives_white_text():
    dark = Image.new("RGB", (400, 600), (100, 100, 100))
    out = typeset.typeset(dark, [block(bbox=[100, 100, 300, 250])], {}, light_ink={1})
    assert max(out.convert("L").tobytes()) == 255
    out = typeset.typeset(dark, [block(bbox=[100, 100, 300, 250])], {}, light_ink=set())
    assert min(out.convert("L").tobytes()) == 0


@pytest.mark.parametrize(("text", "expected"), [
    ("Ab", True), ("aaa", False), ("...", False), ("a1", False), ("ééà", True),
])
def test_has_words(text, expected):
    assert pipeline.has_words(text) is expected


def test_resolve_translator_local_engines(monkeypatch):
    monkeypatch.setattr(pipeline.translate, "ollama_model", lambda: "m")
    assert pipeline.resolve_translator("auto") == "ollama"
    monkeypatch.setattr(pipeline.translate, "ollama_model", lambda: None)
    assert pipeline.resolve_translator("auto") == "local"
    assert pipeline.resolve_translator("google") == "google"
    assert pipeline.engine_label("local") == "hors ligne"


def test_skip_rules():
    page = Page("s", "en", translator="local", blocks=[
        block(source_text="Hello", translation="Salut"),
        block(source_text="...", translation="..."),
        block(source_text="Hello", translation=" "),
        block(source_text="Boom", translation="Boum", kind="onomatopee"),
    ])
    pipeline._apply_skip_rules(page, pipeline.Options())
    assert [b.skip for b in page.blocks] == [False, True, True, True]
    assert page.blocks[1].translation == ""


def test_padded_crop_stays_inside():
    image = Image.new("RGB", (1300, 100))
    assert pipeline._padded_crop(image, [0, 0, 50, 50]).size == (60, 60)


def make_folder(tmp_path):
    folder = PageDir(tmp_path)
    rgb, mask = scene()
    Image.fromarray(rgb).save(folder.original)
    Image.fromarray(mask).save(folder.mask)
    Page("s", "en", translator="local", blocks=[block(source_text="Hi")]).save(folder.page_json)
    return folder


def test_render_writes_final_and_size(tmp_path):
    folder = make_folder(tmp_path)
    steps = []
    assert pipeline.render(tmp_path, on_step=lambda name, **k: steps.append(name)) == folder.final
    assert steps == ["erase", "typeset"]
    page = folder.load()
    assert (page.width, page.height) == (100, 100)
    assert not list(tmp_path.glob("*.tmp"))


def test_edit_page_truncates_unskips_and_cleans(tmp_path):
    folder = make_folder(tmp_path)
    pipeline.edit_page(tmp_path, {"1": "abcdef", "9": "rien"}, max_length=3)
    assert folder.load().blocks[0].translation == "abc"
    assert folder.final.is_file() and not folder.clean.exists()


def test_page_without_blocks_copies_the_original(tmp_path):
    folder = PageDir(tmp_path)
    Image.new("RGB", (5, 7)).save(folder.original)
    page = pipeline._finalize(Page("s", "en"), folder, pipeline.Options())
    assert (page.width, page.height) == (5, 7)
    assert folder.final.read_bytes() == folder.original.read_bytes()


def test_save_png_atomic_cleans_up_on_failure(tmp_path):
    class Broken:
        def save(self, path, **k):
            path.write_bytes(b"x")
            raise OSError("disque plein")

    with pytest.raises(OSError):
        pipeline.save_png_atomic(Broken(), tmp_path / "a.png")
    assert list(tmp_path.iterdir()) == []


def test_emit_swallows_errors_but_not_cancellation():
    def boom(*a, **k):
        raise ValueError

    pipeline._emit(pipeline.Options(on_step=boom), "x")

    def cancel(*a, **k):
        raise pipeline.Cancelled

    with pytest.raises(pipeline.Cancelled):
        pipeline._emit(pipeline.Options(on_step=cancel), "x")


def test_parse_numbered_lines():
    text = "```\n1|Bonjour\n suite\n2||Salut`\n\n```\nsans numéro"
    assert parse_numbered_lines(text) == {1: "Bonjour suite", 2: "Salut sans numéro"}
