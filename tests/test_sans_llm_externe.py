"""L'application n'utilise plus aucun modèle de langage chez un fournisseur : tout le LLM est local."""

import json
import re
import shutil
from pathlib import Path

import pytest
from test_regression_front import run as run_js
from test_traduction_webtoon import make_page

from traduction_webtoon import cli, pipeline, translate
from traduction_webtoon.models import Block, Page
from traduction_webtoon.server import App

ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN = re.compile(r"anthropic|claude", re.IGNORECASE)
POST = {"X-Traduction-Webtoon": "1"}


class NoFetch:
    allow_private = False

    def close(self):
        pass


@pytest.fixture(autouse=True)
def no_ollama(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "127.0.0.1:9")
    translate.reset_ollama_cache()
    translate.reset_translator_status()
    yield
    translate.reset_ollama_cache()
    translate.reset_translator_status()


@pytest.fixture
def app(tmp_path):
    app = App(tmp_path, port=0, make_fetcher=NoFetch, detector="classical")
    yield app
    app.close()


@pytest.fixture
def api(app):
    import httpx

    with httpx.Client(base_url=f"http://127.0.0.1:{app.port}", headers=POST) as c:
        c.get(f"/?token={app.config['token']}")
        yield c


def test_series_saved_with_a_removed_engine_falls_back_to_auto(monkeypatch):
    monkeypatch.setattr(translate, "ollama_model", lambda: None)
    assert pipeline.resolve_translator("claude") == "local"
    monkeypatch.setattr(translate, "ollama_model", lambda: "m")
    assert pipeline.resolve_translator("claude") == "ollama"


def test_page_json_with_a_removed_engine_is_never_finished_untranslated(tmp_path):
    page = Page("s", "en", translator="claude", blocks=[Block(1, [0, 0, 5, 5], "Hello")])
    prepared = pipeline.Prepared(make_page(), page, pipeline.PageDir(tmp_path),
                                 pipeline.Options())
    with pytest.raises(translate.PermanentTranslateError, match="claude"):
        pipeline.finish_image(prepared)
    assert not (tmp_path / "final.png").exists()


def test_server_has_no_external_llm_setting(app, api):
    assert "claude" not in api.get("/api/state").json()["settings"]
    body = {"url": "https://example.org/s", "title": "T", "lang": "en", "translator": "claude",
            "chapters": [{"url": "https://example.org/s/1", "title": "1"}], "confirm": True}
    assert api.post("/api/series", json=body).status_code == 400
    assert app.library.list() == []
    api.post("/api/settings", json={"api_key": "cle-de-test"})
    assert "api_key" not in app.config
    assert "api_key" not in app.config_path.read_text("utf-8")


def test_old_config_with_a_key_starts_and_drops_it(tmp_path):
    (tmp_path / "config.json").write_text(
        json.dumps({"token": "x" * 40, "api_key": "cle-de-test"}), "utf-8")
    App(tmp_path, port=0, make_fetcher=NoFetch).close()
    assert "api_key" not in (tmp_path / "config.json").read_text("utf-8")


@pytest.mark.skipif(not shutil.which("node"), reason="node absent")
def test_front_settings_and_add_form_render_without_external_llm():
    run_js("""
    const texts = n => typeof n === "string" ? [n]
      : n && n.children ? n.children.flatMap(texts) : [];
    fetch = async () => ({ok: true, json: async () => ({text: "", path: "p",
      recommendation: {summary: "s", model: "", parallel: 1}, applied: {}})});
    state = {series: [], settings: {local: true, lan: false, ollama: null, trial: false}};
    const all = [settingsView(), addView()].flat(Infinity).filter(Boolean).flatMap(texts).join(" ");
    assert.ok(all.includes("Traducteur"), all);
    assert.ok(!/claude|anthropic|clé/i.test(all), all);
    """)


def test_sources_and_build_files_never_mention_the_removed_provider():
    files = [ROOT / "pyproject.toml", ROOT / "requirements.lock",
             ROOT / ".github/workflows/release.yml",
             *(p for p in (ROOT / "src").rglob("*")
               if p.suffix in (".py", ".js", ".html", ".css", ".md"))]
    found = [f"{p.relative_to(ROOT)}" for p in files if FORBIDDEN.search(p.read_text("utf-8"))]
    assert found == []


def test_cli_refuses_the_removed_engine_and_doctor_is_silent_about_it(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("TRADUCTION_WEBTOON_HOME", str(tmp_path))
    monkeypatch.setattr(cli.logs, "setup", lambda *a: None)
    monkeypatch.setattr(cli.logs, "install_excepthooks", lambda: None)
    with pytest.raises(SystemExit) as stop:
        cli.main(["translate", "p.png", "--translator", "claude"])
    assert stop.value.code == 2
    monkeypatch.setattr(cli.ocr, "tesseract_languages", list)
    capsys.readouterr()
    assert cli.main(["doctor"]) == 0
    assert not FORBIDDEN.search(capsys.readouterr().out)
