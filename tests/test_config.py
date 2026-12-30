"""Lecture centralisée de l'environnement."""

from pathlib import Path

from traduction_webtoon import config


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
