"""Détection du matériel : sorties de commandes simulées, aucun appel réel."""

from traduction_webtoon import hardware
from traduction_webtoon.hardware import Hardware


def fake_run(outputs):
    def run(cmd):
        return outputs.get(cmd[0], "")
    return run


def test_nvidia_picks_biggest_gpu(monkeypatch):
    out = "NVIDIA GeForce GTX 1050, 2048\nNVIDIA GeForce RTX 4070, 12282\n"
    monkeypatch.setattr(hardware, "_run", fake_run({"nvidia-smi": out}))
    assert hardware._gpu("linux", 32000) == ("nvidia", "NVIDIA GeForce RTX 4070", 12282)


def test_no_gpu_and_missing_commands(monkeypatch):
    monkeypatch.setattr(hardware, "_run", fake_run({}))
    monkeypatch.setattr(hardware, "_amd_sysfs", lambda: None)
    assert hardware._gpu("linux", 8000) == ("none", "", 0)
    assert hardware._nvidia() is None


def test_amd_sysfs(monkeypatch):
    monkeypatch.setattr(hardware, "_run", fake_run({}))
    monkeypatch.setattr(hardware, "_amd_sysfs", lambda: ("AMD Radeon RX 7600", 8176))
    assert hardware._gpu("linux", 32000) == ("amd", "AMD Radeon RX 7600", 8176)


def test_windows_prefers_nvidia_smi_then_powershell(monkeypatch):
    ps = '[{"Name":"Intel UHD","AdapterRAM":1073741824},{"Name":"AMD Radeon RX 6600","AdapterRAM":4293918720}]'
    monkeypatch.setattr(hardware, "_run", fake_run({"powershell": ps}))
    assert hardware._gpu("windows", 16000)[:2] == ("amd", "AMD Radeon RX 6600")
    monkeypatch.setattr(hardware, "_run", fake_run({"nvidia-smi": "NVIDIA GeForce RTX 3080, 10240", "powershell": ps}))
    assert hardware._gpu("windows", 16000) == ("nvidia", "NVIDIA GeForce RTX 3080", 10240)


def test_apple_silicon_uses_unified_memory(monkeypatch):
    monkeypatch.setattr(hardware.platform, "machine", lambda: "arm64")
    assert hardware._gpu("macos", 16000) == ("apple", "Apple Silicon", int(16000 * 0.66))


def test_detect_never_raises(monkeypatch):
    def boom(*_a):
        raise RuntimeError("x")
    monkeypatch.setattr(hardware, "_ram_mb", boom)
    hardware.detect.cache_clear()
    try:
        hw = hardware.detect()
        assert hw.gpu_vendor == "none" and hw.vram_mb == 0
    finally:
        hardware.detect.cache_clear()


def hw(vendor, vram, ram=32000):
    return Hardware(vendor, "X", vram, ram, 8, "linux")


def test_recommend_table():
    assert hardware.recommend(hw("nvidia", 24000), ["gemma3:27b"]).model == "gemma3:27b"
    big = hardware.recommend(hw("nvidia", 24000))
    assert (big.model, big.parallel) == ("gemma3:12b", 3)
    assert hardware.recommend(hw("nvidia", 12000)).parallel == 2
    mid = hardware.recommend(hw("amd", 8000))
    assert (mid.model, mid.parallel) == ("gemma3:4b", 1)
    cpu = hardware.recommend(hw("none", 0))
    assert cpu.model == "" and cpu.engine == "google" and cpu.parallel == 1
    assert "8 Go" in hardware.recommend(hw("none", 0, ram=4096)).summary


def test_describe():
    text = hardware.describe(Hardware("nvidia", "NVIDIA GeForce RTX 4070", 12282, 32000, 8, "linux"))
    assert text == "Carte NVIDIA GeForce RTX 4070 · 12 Go · 31 Go de RAM"
