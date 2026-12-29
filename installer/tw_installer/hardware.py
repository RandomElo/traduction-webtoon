"""Détection du matériel : GPU (Nvidia, AMD), VRAM, RAM, et choix d'un niveau."""

import ctypes
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass


@dataclass
class Hardware:
    gpu_name: str = ""
    vendor: str = "none"  # nvidia, amd, other, none
    vram_gb: float = 0.0
    ram_gb: float = 0.0

    def describe(self) -> str:
        gpu = f"{self.gpu_name} ({self.vram_gb:.0f} Go)" if self.vendor != "none" else "aucune carte graphique détectée"
        return f"{gpu}, {self.ram_gb:.0f} Go de RAM"


def _run(cmd: list[str], timeout: int = 8) -> str:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, creationflags=flags, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def parse_nvidia_smi(text: str) -> tuple[str, float] | None:
    """Lit `nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits`."""
    best: tuple[str, float] | None = None
    for line in text.splitlines():
        m = re.match(r"\s*(.+?)\s*,\s*(\d+)\s*$", line)
        if m:
            vram = int(m.group(2)) / 1024
            if best is None or vram > best[1]:
                best = (m.group(1), vram)
    return best


def parse_video_controllers(text: str) -> list[tuple[str, float]]:
    """Lit `name|adapterram` (une carte par ligne), AdapterRAM en octets."""
    out = []
    for line in text.splitlines():
        if "|" in line:
            name, _, ram = line.rpartition("|")
            try:
                out.append((name.strip(), int(ram) / 1024**3))
            except ValueError:
                out.append((name.strip(), 0.0))
    return out


def _ram_gb() -> float:
    if sys.platform == "win32":
        class MS(ctypes.Structure):
            _fields_ = [("l", ctypes.c_ulong), ("m", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                        ("a", ctypes.c_ulonglong), ("b", ctypes.c_ulonglong), ("c", ctypes.c_ulonglong),
                        ("d", ctypes.c_ulonglong), ("e", ctypes.c_ulonglong), ("f", ctypes.c_ulonglong)]
        st = MS()
        st.l = ctypes.sizeof(MS)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):  # type: ignore[attr-defined]
            return st.total / 1024**3
        return 0.0
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal"):
                    return int(line.split()[1]) / 1024**2
    except OSError:
        pass
    return 0.0


def detect() -> Hardware:
    hw = Hardware(ram_gb=_ram_gb())
    smi = shutil.which("nvidia-smi")
    if smi:
        found = parse_nvidia_smi(_run([smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"]))
        if found:
            hw.gpu_name, hw.vram_gb, hw.vendor = found[0], found[1], "nvidia"
            return hw
    if sys.platform == "win32":
        txt = _run(["powershell", "-NoProfile", "-Command",
                    "Get-CimInstance Win32_VideoController | ForEach-Object { $_.Name + '|' + $_.AdapterRAM }"])
    else:
        txt = ""
    cards = parse_video_controllers(txt)
    if cards:
        name, vram = max(cards, key=lambda c: c[1])
        low = name.lower()
        hw.gpu_name, hw.vram_gb = name, vram
        hw.vendor = "amd" if ("amd" in low or "radeon" in low) else "nvidia" if "nvidia" in low else "other"
    return hw


def choose_tier(hw: Hardware, tiers: list[dict]) -> dict:
    """Premier niveau dont la marque et la VRAM conviennent (liste triée du plus gros au plus petit)."""
    for t in tiers:
        if t["vendor"] == "nvidia" and hw.vendor != "nvidia":
            continue
        if t["vendor"] == "any" and t["min_vram_gb"] > 0 and hw.vendor == "none":
            continue
        if hw.vram_gb >= t["min_vram_gb"] and hw.ram_gb >= (8 if t["min_vram_gb"] else 0):
            return t
    return tiers[-1]
