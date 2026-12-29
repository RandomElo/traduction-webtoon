"""Lecture centralisée de l'environnement, et clé d'API transmise sans toucher à os.environ."""

import os
from pathlib import Path

import pytest
from test_app import POST, app, client  # noqa: F401 - fixture
from test_traduction_webtoon import fake_client, make_page

from traduction_webtoon import config, translate
from traduction_webtoon.models import Block


def test_data_dir_follows_traduction_webtoon_home(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADUCTION_WEBTOON_HOME", str(tmp_path))
    assert config.data_dir() == tmp_path


def test_cache_dir_and_proxy_and_models(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADUCTION_WEBTOON_CACHE", str(tmp_path))
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.setenv("TRADUCTION_WEBTOON_OLLAMA_MODEL", "m1")
    assert config.cache_dir() == Path(tmp_path)
    assert config.https_proxy() is None
    monkeypatch.setenv("https_proxy", "http://p:1")
    assert config.https_proxy() == "http://p:1"
    assert config.ollama_model_name() == "m1"


def test_settings_api_key_is_never_copied_to_the_environment(app, monkeypatch):  # noqa: F811
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with client(app, headers=POST) as c:
        c.get(f"/?token={app.config['token']}")
        assert c.post("/api/settings", json={"api_key": "cle-de-test"}).status_code == 200
    assert app.config["api_key"] == "cle-de-test"
    assert "ANTHROPIC_API_KEY" not in os.environ
    assert app.worker.api_key() == "cle-de-test"


def test_claude_available_accepts_an_explicit_key(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert not translate.claude_available()
    assert translate.claude_available("k")


def test_translate_claude_passes_the_key_to_the_sdk(monkeypatch):
    anthropic = pytest.importorskip("anthropic")
    seen = {}

    class Recorder:
        def __init__(self, api_key=None):
            seen["key"] = api_key
            self._inner = fake_client("end_turn", {"blocks": [
                {"id": 1, "source_text": "a", "french": "b", "kind": "dialogue"}]}, {})

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(anthropic, "Anthropic", Recorder)
    translate.translate_claude(make_page(), [Block(1, [5, 5, 60, 60])], "ja", api_key="k1")
    assert seen["key"] == "k1"


def test_old_data_dir_is_moved_once(monkeypatch, tmp_path):
    monkeypatch.delenv("TRADUCTION_WEBTOON_HOME", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    old = tmp_path / ("manga" + "fr")  # ancien nom, seul test autorisé à le connaître
    old.mkdir()
    (old / "config.json").write_text("{}")
    new = config.data_dir()
    assert new == tmp_path / "traduction-webtoon"
    assert (new / "config.json").exists() and not old.exists()
    assert config.data_dir() == new
