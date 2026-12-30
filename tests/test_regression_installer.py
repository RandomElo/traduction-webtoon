"""Caractérisation de l'installeur : exécution du plan, détection, adresses, sans réseau."""

import io
import json
import sys
import threading
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "installer"))

from tw_installer import detect, download, hardware, install, plan, sources

SRC = sources.load()


@pytest.fixture(autouse=True)
def local(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "programs"))


class Downloader:
    """Écrit un contenu préparé par nom de fichier."""

    def __init__(self, files=None):
        self.files, self.calls, self.cancel = files or {}, [], threading.Event()

    def download(self, url, dest, sha256=None, on_progress=None, log=None):
        self.calls.append((url, dest.name, sha256))
        if dest.name not in self.files:
            raise download.DownloadError("404")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.files[dest.name])
        return dest


def app_zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("traduction-webtoon/traduction-webtoon.exe", "exe")
    return buf.getvalue()


def install_app(dl, tmp_path, sha=None):
    item = plan.Item("app", "a", 1, True, url=SRC["app"]["url"], sha256=sha)
    logs = []
    install.install_item(item, SRC, dl, tmp_path / "work", None, logs.append, None)
    return logs


def test_install_app_with_the_release_sum(tmp_path):
    name = SRC["app"]["url"].rsplit("/", 1)[-1]
    good = "a" * 64
    dl = Downloader({name: app_zip(), "SHA256SUMS.txt": f"{good}  {name}\n".encode()})
    install_app(dl, tmp_path)
    assert dl.calls[0][0].endswith("/SHA256SUMS.txt") and dl.calls[1][2] == good
    dest = detect.local_programs() / SRC["install"]["app_dir"]
    assert detect.read_app_version(dest) == SRC["app"]["version"]
    assert (dest / "traduction-webtoon" / "traduction-webtoon.exe").is_file()


@pytest.mark.xfail(strict=True, reason="TW2 : sans somme SHA-256, l'installeur doit refuser le zip")
def test_app_without_any_sum_is_refused(tmp_path):
    name = SRC["app"]["url"].rsplit("/", 1)[-1]
    with pytest.raises(download.DownloadError):
        install_app(Downloader({name: app_zip()}), tmp_path)


def test_silent_installers(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(install, "run_silent", lambda exe, args, log: ran.append((exe.name, args)))
    for key in ("ollama", "tesseract"):
        url = SRC[key]["url"]
        name = url.rsplit("/", 1)[-1]
        item = plan.Item(key, key, 1, True, url=url, sha256=SRC[key]["sha256"])
        install.install_item(item, SRC, Downloader({name: b"x"}), tmp_path, None, lambda m: None, None)
    assert ran[0][1] == SRC["ollama"]["silent_args"]
    assert ran[1][1][:-1] == SRC["tesseract"]["silent_args"]
    assert ran[1][1][-1].startswith(SRC["tesseract"]["dir_arg"])


def test_language_goes_to_tessdata(tmp_path, monkeypatch):
    monkeypatch.setattr(detect, "detect_state",
                        lambda src: detect.State(tesseract_dir=tmp_path / "tess"))
    item = plan.Item("lang:eng", "l", 1, True, url="https://x.test/eng.traineddata", sha256="0")
    dl = Downloader({"eng.traineddata": b"data"})
    install.install_item(item, SRC, dl, tmp_path / "w", None, lambda m: None, None)
    assert (tmp_path / "tess" / "tessdata" / "eng.traineddata").read_bytes() == b"data"


def test_run_silent_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(install.subprocess, "run",
                        lambda *a, **k: type("R", (), {"returncode": 3})())
    with pytest.raises(download.DownloadError, match="code 3"):
        install.run_silent(tmp_path / "s.exe", ["/S"], lambda m: None)


@pytest.mark.parametrize("api", ["http://example.com", "https://127.0.0.1:11434", ""])
def test_model_pull_refuses_a_remote_api(api):
    with pytest.raises(download.DownloadError, match="locale"):
        install.pull_model(api, "m", None, threading.Event())


@pytest.mark.xfail(strict=True, reason="TW-D20 : le préfixe « http://localhost » accepte localhost.evil.test")
def test_model_pull_parses_the_host(monkeypatch):
    class Reached(Exception):
        pass

    def reached(*a, **k):
        raise Reached

    monkeypatch.setattr(install.urllib.request, "urlopen", reached)
    with pytest.raises(download.DownloadError, match="locale"):
        install.pull_model("http://localhost.evil.test", "m", None, threading.Event())


def pull(monkeypatch, lines, cancel=None):
    body = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    monkeypatch.setattr(install.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(body))
    progress, logs = [], []
    install.pull_model("http://127.0.0.1:1", "m", progress.append, cancel or threading.Event(),
                       logs.append)
    return progress, logs


def test_model_pull_progress_errors_and_cancel(monkeypatch):
    progress, logs = pull(monkeypatch, [{"status": "pulling"}, {"total": 10, "completed": 10}])
    assert progress[0].done == 10 and logs[0] == "pulling" and "prêt" in logs[-1]
    with pytest.raises(download.DownloadError, match="boum"):
        pull(monkeypatch, [{"error": "boum"}])
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(download.Cancelled):
        pull(monkeypatch, [{}], cancel)


def test_ensure_ollama_running(monkeypatch):
    monkeypatch.setattr(detect, "ollama_models", lambda api: [])
    install.ensure_ollama_running("x", None)
    monkeypatch.setattr(detect, "ollama_models", lambda api: None)
    with pytest.raises(download.DownloadError, match="introuvable"):
        install.ensure_ollama_running("x", None)
    monkeypatch.setattr(install.subprocess, "Popen", lambda *a, **k: None)
    with pytest.raises(download.DownloadError, match="ne répond pas"):
        install.ensure_ollama_running("x", "ollama", wait=0)


@pytest.mark.parametrize("url", ["http://example.com/a", "ftp://x/a", "https:///a",
                                 "http://127.0.0.1.evil.test/a"])
def test_check_url_refusals(url):
    with pytest.raises(download.DownloadError):
        download.check_url(url, True)


def test_redirect_to_http_is_refused():
    handler = download._HttpsOnly(False)
    with pytest.raises(download.DownloadError):
        handler.redirect_request(None, None, 302, "", {}, "http://x.test/")


def test_formats():
    assert download.filename_from_url("https://x.test/a%20b.zip?q=1") == "a_b.zip"
    assert download.format_eta(None) == "calcul en cours"
    assert download.format_eta(3700) == "1 h 01 min"
    assert download.format_size(1024**3) == "1.0 Go" and download.format_size(1024**2) == "1.0 Mo"
    assert plan.Item("a", "a", 2048, True).size_text == "2.0 Go"
    assert plan.Item("a", "a", 48, True).size_text == "48 Mo"


def test_detect_state_reads_what_is_there(monkeypatch, tmp_path):
    monkeypatch.setattr(detect, "ollama_models", lambda api: ["m"])
    monkeypatch.setattr(detect.shutil, "which", lambda name: None)
    monkeypatch.setattr(detect, "_chrome_present", lambda: False)
    tess = detect.local_programs() / SRC["install"]["tesseract_dir"]
    (tess / "tessdata").mkdir(parents=True)
    (tess / "tessdata" / "eng.traineddata").write_text("")
    exe = "tesseract.exe" if sys.platform == "win32" else "tesseract"
    (tess / exe).write_text("")
    state = detect.detect_state(SRC)
    assert state.ollama and state.ollama_models == ["m"] and state.tesseract
    assert state.tesseract_langs == ["eng"] and state.app_version is None
    assert state.missing_langs() == ["jpn", "jpn_vert", "kor"]


def test_app_version_unreadable(tmp_path):
    assert detect.read_app_version(tmp_path) is None
    (tmp_path / "installed.json").write_text("{}")
    assert detect.read_app_version(tmp_path) is None


def test_hardware_description_and_bad_input():
    assert "aucune carte" in hardware.Hardware().describe()
    assert hardware.parse_nvidia_smi("n'importe quoi") is None
    assert hardware.parse_video_controllers("x|abc\nsans") == [("x", 0.0)]


def test_update_is_proposed_for_an_old_version():
    items, _ = plan.build_plan(detect.State(app_version="0.0.1", ollama=True, tesseract=True,
                                            tesseract_langs=list(detect.REQUIRED_LANGS),
                                            ollama_models=["gemma3:4b", "gemma3:12b"]),
                               hardware.Hardware("R", "nvidia", 12, 32), SRC)
    assert [i.id for i in items] == ["app"] and items[0].label.startswith("Mettre à jour")
