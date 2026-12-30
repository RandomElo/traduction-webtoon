"""Tests légers de la logique de l'installeur (serveur HTTP local, fichiers de quelques Ko)."""

import hashlib
import http.server
import json
import sys
import threading
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "installer"))

from tw_installer import download as dlm
from tw_installer import hardware, install, plan, sources
from tw_installer.detect import State

DATA = bytes(range(256)) * 40  # 10 Ko


class Handler(http.server.BaseHTTPRequestHandler):
    cut_after = None  # coupe la première réponse après N octets

    def log_message(self, *a):
        pass

    def do_GET(self):
        data, start = DATA, 0
        rng = self.headers.get("Range")
        if rng and self.path != "/norange":
            start = int(rng.split("=")[1].split("-")[0])
            if start >= len(data):
                self.send_response(416)
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
        else:
            self.send_response(200)
        body = data[start:]
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if Handler.cut_after is not None and start == 0:
            n, Handler.cut_after = Handler.cut_after, None
            self.wfile.write(body[:n])
            self.wfile.flush()
            self.close_connection = True
            return
        self.wfile.write(body)


@pytest.fixture()
def server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    Handler.cut_after = None
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_download_ok_and_sha(server, tmp_path):
    d = dlm.Downloader(allow_loopback_http=True)
    seen = []
    out = d.download(server + "/f", tmp_path / "f.bin", hashlib.sha256(DATA).hexdigest(), seen.append)
    assert out.read_bytes() == DATA and seen[-1].done == len(DATA)


def test_bad_sha_removes_file(server, tmp_path):
    d = dlm.Downloader(allow_loopback_http=True)
    with pytest.raises(dlm.DownloadError):
        d.download(server + "/f", tmp_path / "f.bin", "0" * 64)
    assert not (tmp_path / "f.bin").exists() and not (tmp_path / "f.bin.part").exists()


def test_resume_from_part(server, tmp_path):
    (tmp_path / "f.bin.part").write_bytes(DATA[:4000])
    d = dlm.Downloader(allow_loopback_http=True)
    d.download(server + "/f", tmp_path / "f.bin")
    assert (tmp_path / "f.bin").read_bytes() == DATA


def test_server_without_range_restarts(server, tmp_path):
    (tmp_path / "f.bin.part").write_bytes(b"garbage")
    d = dlm.Downloader(allow_loopback_http=True)
    d.download(server + "/norange", tmp_path / "f.bin")
    assert (tmp_path / "f.bin").read_bytes() == DATA


def test_cut_connection_is_resumed(server, tmp_path):
    Handler.cut_after = 3000
    d = dlm.Downloader(allow_loopback_http=True, retries=2)
    logs = []
    d.download(server + "/f", tmp_path / "f.bin", log=logs.append)
    assert (tmp_path / "f.bin").read_bytes() == DATA


def test_cancel(server, tmp_path):
    d = dlm.Downloader(allow_loopback_http=True)
    d.cancel.set()
    with pytest.raises(dlm.Cancelled):
        d.download(server + "/f", tmp_path / "f.bin")


def test_https_only(tmp_path):
    with pytest.raises(dlm.DownloadError):
        dlm.Downloader().download("http://example.com/x", tmp_path / "x")
    with pytest.raises(dlm.DownloadError):
        dlm.Downloader().download("file:///etc/passwd", tmp_path / "x")


def test_safe_filename():
    assert dlm.safe_filename("../../etc/pass wd.exe") == "pass_wd.exe"
    assert dlm.safe_filename("..\\..\\a.zip") == "a.zip"
    assert dlm.safe_filename("") == "fichier"


def test_speed_and_eta():
    t = [0.0]
    m = dlm.SpeedMeter(clock=lambda: t[0])
    m.add(0)
    t[0] = 2.0
    m.add(2000)
    assert m.speed() == 1000 and m.eta(2000, 12000) == 10
    assert dlm.format_eta(75) == "1 min 15 s"


def test_zip_slip_refused(tmp_path):
    z = tmp_path / "a.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("../evil.txt", "x")
    with pytest.raises(dlm.DownloadError):
        install.safe_extract(z, tmp_path / "out")
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("ok/a.txt", "x")
    install.safe_extract(z, tmp_path / "out")
    assert (tmp_path / "out/ok/a.txt").exists()


def test_parse_hardware():
    assert hardware.parse_nvidia_smi("NVIDIA GeForce RTX 4070, 12282\n") == ("NVIDIA GeForce RTX 4070", pytest.approx(11.99, abs=0.01))
    assert hardware.parse_video_controllers("AMD Radeon RX 7600|4293918720\n")[0][0].startswith("AMD")


def tiers():
    return sources.load()["tiers"]


def test_choose_tier():
    h = hardware.Hardware
    assert hardware.choose_tier(h("x", "nvidia", 24, 32), tiers())["id"] == "gros"
    assert hardware.choose_tier(h("x", "nvidia", 12, 32), tiers())["id"] == "moyen"
    assert hardware.choose_tier(h("x", "nvidia", 8, 16), tiers())["id"] == "petit"
    assert hardware.choose_tier(h("x", "amd", 4, 16), tiers())["id"] == "petit"
    assert hardware.choose_tier(h("", "none", 0, 16), tiers())["id"] == "en-ligne"


def test_plan_skips_present_and_adapts():
    src = sources.load()
    hw = hardware.Hardware("RTX", "nvidia", 12, 32)
    items, tier = plan.build_plan(State(), hw, src)
    ids = [i.id for i in items]
    assert tier["id"] == "moyen" and ids[0] == "app" and "model" in ids
    assert sum(i.id.startswith("lang:") for i in items) == 4
    done = State(app_version=src["app"]["version"], ollama=True, tesseract=True,
                 tesseract_langs=["jpn", "jpn_vert", "eng", "kor"], ollama_models=["gemma3:12b"])
    assert plan.build_plan(done, hw, src)[0] == []
    weak, _ = plan.build_plan(State(), hardware.Hardware("", "none", 0, 8), src)
    assert not next(i for i in weak if i.id == "ollama").checked


def test_sources_have_no_http_and_valid_sums():
    txt = json.dumps(sources.load())
    assert "http://" not in txt.replace("http://127.0.0.1:11434", "")
    for lang in sources.load()["tesseract"]["languages"].values():
        assert len(lang["sha256"]) == 64


def test_parse_sums_finds_the_file_sum():
    from tw_installer.install import parse_sums
    good = "a" * 64
    text = f"{'b' * 64}  autre.zip\n{good}  traduction-webtoon-windows.zip\n"
    assert parse_sums(text, "traduction-webtoon-windows.zip") == good
    assert parse_sums(text, "absent.zip") is None
    assert parse_sums("rien", "x") is None


def test_refused_resume_is_an_error_and_drops_the_partial_file(server, tmp_path):
    (tmp_path / "f.bin.part").write_bytes(DATA + b"reste")
    d = dlm.Downloader(allow_loopback_http=True)
    with pytest.raises(dlm.DownloadError, match="Reprise refusée"):
        d.download(server + "/f", tmp_path / "f.bin")
    assert not (tmp_path / "f.bin.part").exists() and not (tmp_path / "f.bin").exists()
