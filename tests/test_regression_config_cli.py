"""Caractérisation de la configuration (variables d'environnement) et de la ligne de commande."""

import pytest

from traduction_webtoon import cli, config
from traduction_webtoon.fetch import FetchError
from traduction_webtoon.models import Block, Page


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    import os

    for name in list(os.environ):
        if name.startswith("TRADUCTION_WEBTOON_") or name in (
                "OLLAMA_HOST", "HTTPS_PROXY", "https_proxy"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("TRADUCTION_WEBTOON_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(config, "_chosen", {})


def test_defaults():
    assert config.ollama_host() == "127.0.0.1:11434"
    assert config.parallel() == 2 and config.ollama_model_name() is None
    assert config.ollama_keep_alive() == "5m" and config.ollama_idle_keep_alive() == "1m"
    assert config.skip_credits() and config.ollama_num_thread() is None
    assert config.browser_path() is None and config.https_proxy() is None


@pytest.mark.parametrize(("raw", "value"), [("0", 1), ("3", 3), ("99", 8), ("x", 2), ("", 2)])
def test_parallel(monkeypatch, raw, value):
    monkeypatch.setenv("TRADUCTION_WEBTOON_PARALLEL", raw)
    assert config.parallel() == value


def test_environment_wins_over_the_interface_choice(monkeypatch):
    config.set_chosen("m:1", 4)
    assert (config.ollama_model_name(), config.parallel()) == ("m:1", 4)
    monkeypatch.setenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", "m:2")
    monkeypatch.setenv("TRADUCTION_WEBTOON_PARALLEL", "1")
    assert (config.ollama_model_name(), config.parallel()) == ("m:2", 1)


@pytest.mark.parametrize(("raw", "value"), [("0", 0), ("-1", -1), ("30", 30), ("10m", "10m")])
def test_keep_alive(monkeypatch, raw, value):
    monkeypatch.setenv("TRADUCTION_WEBTOON_OLLAMA_KEEP_ALIVE", raw)
    assert config.ollama_keep_alive() == value


@pytest.mark.parametrize(("raw", "value"), [("4", 4), ("0", None), ("x", None)])
def test_num_thread(monkeypatch, raw, value):
    monkeypatch.setenv("TRADUCTION_WEBTOON_OLLAMA_NUM_THREAD", raw)
    assert config.ollama_num_thread() == value


def test_data_dir_migrates_the_old_folder_once(monkeypatch, tmp_path):
    monkeypatch.delenv("TRADUCTION_WEBTOON_HOME")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "x"))
    old = tmp_path / "x" / config._OLD_NAME
    old.mkdir(parents=True)
    (old / "f").write_text("1")
    new = config.data_dir()
    assert new.name == "traduction-webtoon" and (new / "f").exists() and not old.exists()


def test_slug():
    a = cli.slug("https://example.org/a b/../c d.png")
    assert a.startswith("c-d-") and "/" not in a and ".." not in a
    assert cli.slug("https://example.org/").startswith("page-")
    assert cli.slug("x") != cli.slug("y")
    assert len(cli.slug("a" * 200 + ".png")) == 47


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(cli.logs, "setup", lambda *a: None)
    monkeypatch.setattr(cli.logs, "install_excepthooks", lambda: None)


@pytest.mark.parametrize("argv", [["--help"], ["translate", "--help"], ["render", "--help"]])
def test_help(argv, capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(argv)
    assert stop.value.code == 0 and "usage" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [[], ["nope"], ["translate"], ["translate", "a", "--detector", "x"]])
def test_bad_arguments(argv):
    with pytest.raises(SystemExit) as stop:
        cli.main(argv)
    assert stop.value.code == 2


def test_render_without_page_json(quiet, tmp_path, capsys):
    assert cli.main(["render", str(tmp_path)]) == 1
    assert "page.json" in capsys.readouterr().err


def test_render(quiet, tmp_path, monkeypatch, capsys):
    (tmp_path / "page.json").write_text("{}")
    seen = {}
    monkeypatch.setattr(cli, "render", lambda w, **k: seen.update(k, w=w) or w / "final.png")
    assert cli.main(["render", str(tmp_path), "--no-uppercase", "--font", "f.ttf"]) == 0
    assert seen == {"w": tmp_path, "font": "f.ttf", "uppercase": False}
    assert "final.png" in capsys.readouterr().out


def test_translate_passes_options_and_counts_failures(quiet, tmp_path, monkeypatch, capsys):
    calls = []

    def process(source, workdir, options, **kwargs):
        calls.append((source, workdir, options, kwargs))
        if source == "bad":
            raise FetchError("introuvable")
        page = Page(source, "en", translator="local")
        page.blocks = [Block(1, [0, 0, 1, 1], overflow=True)]
        return page

    monkeypatch.setattr(cli, "process", process)
    code = cli.main(["translate", "bad", "good.png", "-o", str(tmp_path), "--source-lang", "en",
                     "--translator", "local", "--translate-sfx", "--image-index", "2",
                     "--allow-private"])
    assert code == 1 and [c[0] for c in calls] == ["bad", "good.png"]
    _, workdir, options, kwargs = calls[1]
    assert workdir == tmp_path / cli.slug("good.png")
    assert (options.source_lang, options.translator, options.translate_sfx) == ("en", "local", True)
    assert kwargs == {"allow_private": True, "image_index": 2}
    out = capsys.readouterr().out
    assert "1 bloc(s), traducteur local" in out and "Texte trop long" in out


def test_doctor(quiet, monkeypatch, capsys):
    monkeypatch.setattr(cli.ocr, "tesseract_languages", lambda: ["eng"])
    monkeypatch.setattr(cli.ocr, "has_manga_ocr", lambda: False)
    monkeypatch.setattr(cli.translate, "ollama_model", lambda: None)
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "Tesseract eng : ok" in out and "Tesseract kor : absent" in out
    assert "Ollama : absent" in out
