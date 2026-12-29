"""Options du pipeline, règles de bulles laissées telles quelles, dossier d'une page."""

import dataclasses

import pytest
from test_traduction_webtoon import make_page

from traduction_webtoon import pipeline
from traduction_webtoon.models import BadRequest, Block, Page, PageDir, require


def fake_engines(monkeypatch):
    monkeypatch.setattr(pipeline.ocr, "read_text", lambda *a: "HELLO")

    def google(blocks, lang):
        for b in blocks:
            b.translation = "Bonjour"

    monkeypatch.setattr(pipeline.translate, "translate_google", google)


def test_options_are_frozen_with_the_documented_defaults():
    options = pipeline.Options()
    assert (options.source_lang, options.detector, options.translator) == ("ja", "auto", "auto")
    assert options.uppercase and not options.translate_sfx and options.font is None
    assert dataclasses.is_dataclass(options) and options.__dataclass_params__.frozen


def test_options_object_and_keyword_overrides_give_the_same_page(tmp_path, monkeypatch):
    fake_engines(monkeypatch)
    options = pipeline.Options(detector="classical", translator="google")
    first = pipeline.process_image(make_page(), "p", tmp_path / "a", options)
    second = pipeline.process_image(
        make_page(), "p", tmp_path / "b", detector="classical", translator="google"
    )
    third = pipeline.process_image(
        make_page(), "p", tmp_path / "c", pipeline.Options(detector="ctd"),
        detector="classical", translator="google",  # les mots-clés l'emportent
    )
    assert first.blocks and [b.translation for b in first.blocks] == [
        b.translation for b in second.blocks] == [b.translation for b in third.blocks]
    assert first.translator == second.translator == "google"


def test_unknown_option_is_refused(tmp_path):
    with pytest.raises(TypeError):
        pipeline.process_image(make_page(), "p", tmp_path, colour="red")


def test_skip_rules_keep_unreadable_bubbles_and_sfx():
    page = Page("s", "en", translator="google", blocks=[
        Block(1, [0, 0, 5, 5], source_text="...", translation="x"),
        Block(2, [0, 0, 5, 5], source_text="BOOM!", translation="Boum", kind="onomatopee"),
        Block(3, [0, 0, 5, 5], source_text="Hello", translation="Salut"),
    ])
    pipeline._apply_skip_rules(page, pipeline.Options())
    assert [(b.skip, b.translation) for b in page.blocks] == [
        (True, ""), (True, "Boum"), (False, "Salut")]
    page.blocks[1].skip = False
    pipeline._apply_skip_rules(page, pipeline.Options(translate_sfx=True))
    assert page.blocks[1].skip is False


def test_page_dir_names_and_cleanup(tmp_path):
    folder = PageDir(tmp_path)
    assert folder.final.name == "final.png" and folder.page_json.name == "page.json"
    assert not folder.has_final()
    for path in (folder.final, folder.clean, folder.debug):
        path.write_bytes(b"x")
    assert folder.has_final()
    folder.cleanup()
    assert folder.has_final() and not folder.clean.exists() and not folder.debug.exists()


def test_edit_page_changes_only_known_blocks(tmp_path, monkeypatch):
    fake_engines(monkeypatch)
    work = tmp_path / "w"
    pipeline.process_image(make_page(), "p", work, detector="classical", translator="google")
    pipeline.edit_page(work, {"1": "Salut", "99": "x"})
    page = PageDir(work).load()
    assert page.blocks[0].translation == "Salut" and not PageDir(work).clean.exists()
    with pytest.raises(FileNotFoundError):
        pipeline.edit_page(tmp_path / "absent", {"1": "x"})


def test_require_helper():
    assert require({"a": "x"}, "a", ("x", "y")) == "x"
    for bad in (({}, "a"), ({"a": "z"}, "a", ("x",)), ({"a": 1}, "a", None, str), ([], "a")):
        with pytest.raises(BadRequest):
            require(*bad)
