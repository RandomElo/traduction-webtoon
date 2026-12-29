"""Bibliothèque sur disque : ajout, modification, suppression, identifiants et export."""

import json
import zipfile
from io import BytesIO

import pytest
from PIL import Image

from traduction_webtoon.library import Library, series_id
from traduction_webtoon.models import Page

CHAPTERS = [{"url": "https://example.org/c1", "title": "Un"},
            {"url": "https://example.org/c2", "title": "Deux"}]


@pytest.fixture
def lib(tmp_path):
    return Library(tmp_path)


def add(lib, url="https://example.org/s", title="Ma série"):
    return lib.add(url, title, "en", "google", CHAPTERS)


def write_page(lib, sid, cid, number):
    folder = lib.page_dir(sid, cid, number)
    folder.mkdir(parents=True)
    Image.new("RGB", (4, 4), "white").save(folder / "final.png")


def test_add_then_get(lib):
    sid = add(lib)
    series = lib.get(sid)
    assert series["title"] == "Ma série" and series["lang"] == "en"
    assert [(c["id"], c["status"]) for c in series["chapters"]] == [
        ("0001", "pending"), ("0002", "pending")]
    assert lib.list() == [series]


def test_add_again_keeps_chapters_and_resets_failed(lib):
    sid = add(lib)
    lib.update(sid, "0001", status="failed", error="boum")
    lib.update(sid, "0002", status="done")
    more = CHAPTERS + [{"url": "https://example.org/c3", "title": "Trois"}]
    assert lib.add("https://example.org/s", "Ma série", "en", "google", more) == sid
    chapters = lib.get(sid)["chapters"]
    assert [c["id"] for c in chapters] == ["0001", "0002", "0003"]
    assert [c["status"] for c in chapters] == ["pending", "done", "pending"]
    assert chapters[0]["error"] == ""


def test_update_series_and_chapter(lib):
    sid = add(lib)
    assert lib.update(sid, paused=True, error="x")
    assert lib.update(sid, "0002", done=3)
    series = lib.get(sid)
    assert series["paused"] is True and series["chapters"][1]["done"] == 3
    assert lib.update(sid, "0001", clear_error=True, status="done")
    assert lib.get(sid)["error"] == ""


def test_update_unknown_series_returns_false(lib):
    assert lib.update("inconnue-12345678", paused=True) is False


def test_get_unknown_or_invalid_id_raises_keyerror(lib):
    for sid in ("inconnue-12345678", "../etc", "A B", ""):
        with pytest.raises(KeyError):
            lib.get(sid)


def test_delete_removes_series_and_is_idempotent(lib):
    sid = add(lib)
    assert lib.list()
    lib.delete(sid)
    lib.delete(sid)
    assert lib.list() == []
    with pytest.raises(KeyError):
        lib.get(sid)


def test_series_id_is_stable_and_distinct():
    a = series_id("https://example.org/s", "Ma série")
    assert a == series_id("https://example.org/s", "Ma série")
    assert a != series_id("https://example.org/autre", "Ma série")
    assert series_id("https://example.org/s", "") .startswith("example-org-")
    assert series_id("https://example.org/s", "日本語").startswith("example-org-")


def test_corrupt_series_is_skipped_by_list(lib):
    good = add(lib)
    broken = lib.root / "library" / "casse-00000000"
    broken.mkdir(parents=True)
    (broken / "series.json").write_text("{pas du json", "utf-8")
    wrong = lib.root / "library" / "mauvais-00000000"
    wrong.mkdir()
    (wrong / "series.json").write_text(json.dumps({"id": "x"}), "utf-8")
    assert [s["id"] for s in lib.list()] == [good]


def test_cbz_contains_translated_pages_in_order(lib):
    sid = add(lib)
    write_page(lib, sid, "0001", 2)
    write_page(lib, sid, "0001", 1)
    assert lib.pages(sid, "0001") == [1, 2]
    with zipfile.ZipFile(BytesIO(lib.cbz(sid, "0001"))) as archive:
        assert archive.namelist() == ["001.png", "002.png"]
        assert Image.open(BytesIO(archive.read("001.png"))).size == (4, 4)


def test_cbz_of_chapter_without_page_is_empty_archive(lib):
    sid = add(lib)
    with zipfile.ZipFile(BytesIO(lib.cbz(sid, "0002"))) as archive:
        assert archive.namelist() == []


def test_chapter_id_must_be_four_digits(lib):
    sid = add(lib)
    for cid in ("1", "../0001", "abcd"):
        with pytest.raises(KeyError):
            lib.chapter_dir(sid, cid)


def test_discard_orphan_removes_only_folders_without_series_json(lib):
    sid = add(lib)
    write_page(lib, sid, "0001", 1)
    lib.discard_orphan(sid)  # série vivante : rien ne bouge
    assert lib.pages(sid, "0001") == [1]
    (lib.root / "library" / sid / "series.json").unlink()
    lib.discard_orphan(sid)
    assert not (lib.root / "library" / sid).exists()
    lib.discard_orphan(sid)  # déjà parti : sans erreur


def test_set_paused_and_resume_restart_failed_chapters(lib):
    sid = add(lib)
    lib.update(sid, "0001", status="failed", error="x")
    lib.set_paused(sid, True)
    series = lib.get(sid)
    assert series["paused"] and series["chapters"][0]["status"] == "failed"
    lib.set_paused(sid, False)
    series = lib.get(sid)
    assert not series["paused"] and series["chapters"][0]["status"] == "pending"


def test_chapter_pages_lists_sizes_without_http(lib):
    sid = add(lib)
    assert lib.chapter_pages(sid, "0001") == []
    write_page(lib, sid, "0001", 1)
    Page("p", "en").save(lib.page_dir(sid, "0001", 1) / "page.json")
    pages = lib.chapter_pages(sid, "0001")
    assert [(p["n"], p["w"], p["h"], p["blocks"]) for p in pages] == [(1, 4, 4, [])]
    with pytest.raises(KeyError):
        lib.chapter_pages(sid, "0009")
    with pytest.raises(KeyError):
        lib.chapter_pages("inconnue-1234", "0001")
