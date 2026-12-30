"""Détection du matériel (carte graphique, mémoire, processeur) et réglages conseillés.

Bibliothèque standard seulement. Rien ne lève d'exception : une information introuvable vaut
« inconnu » (vram_mb 0, gpu_vendor « none »). Chaque commande externe a un délai de 5 s.
"""

from __future__ import annotations

import ctypes
import functools
import json
import logging
import os
import platform
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("traduction_webtoon.hardware")
TIMEOUT = 5
APPLE_GPU_SHARE = 0.66  # part de la mémoire unifiée utilisable par le GPU


@dataclass(frozen=True)
class Hardware:
    gpu_vendor: str  # "nvidia" | "amd" | "apple" | "intel" | "none"
    gpu_name: str
    vram_mb: int  # 0 si inconnu
    ram_mb: int
    cpu_cores: int
    os: str  # "linux" | "windows" | "macos"


@dataclass(frozen=True)
class Recommendation:
    model: str
    parallel: int
    engine: str  # "ollama" | "local" (Argos, hors ligne) | "google"
    summary: str  # une phrase française courte


def _run(cmd: list[str]) -> str:
    """Sortie d'une commande, ou « » si elle manque, échoue ou dépasse 5 s."""
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT, check=False,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def _os_name() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _int(text: str) -> int:
    try:
        return int(float(text.strip()))
    except ValueError:
        return 0


# --- mémoire -------------------------------------------------------------------------------

def _ram_mb(system: str) -> int:
    if system == "linux":
        try:
            for line in Path("/proc/meminfo").read_text("utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    return _int(line.split()[1]) // 1024
        except OSError:
            return 0
    elif system == "macos":
        return _int(_run(["sysctl", "-n", "hw.memsize"])) // (1024 * 1024)
    elif system == "windows":
        out = _run(["powershell", "-NoProfile", "-Command",
                    "(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory"])
        if not out.strip():
            out = next((ln.split("=", 1)[1] for ln in _run(
                ["wmic", "computersystem", "get", "TotalPhysicalMemory", "/value"]).splitlines()
                if ln.startswith("TotalPhysicalMemory=")), "")
        return _int(out) // (1024 * 1024)
    return 0


# --- cartes graphiques ----------------------------------------------------------------------

def _nvidia() -> tuple[str, int] | None:
    out = _run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"])
    best: tuple[str, int] | None = None
    for line in out.splitlines():
        name, _, mem = line.rpartition(",")
        if not name.strip():
            continue
        entry = (name.strip(), _int(mem))
        if best is None or entry[1] > best[1]:
            best = entry
    return best


def _amd_sysfs() -> tuple[str, int] | None:
    best: tuple[str, int] | None = None
    try:
        for card in sorted(Path("/sys/class/drm").glob("card[0-9]*")):
            dev = card / "device"
            if (dev / "vendor").read_text("utf-8").strip().lower() != "0x1002":
                continue
            vram = _int((dev / "mem_info_vram_total").read_text("utf-8")) // (1024 * 1024)
            try:
                name = (dev / "product_name").read_text("utf-8").strip()
            except OSError:
                name = ""
            if best is None or vram > best[1]:
                best = (name or "AMD Radeon", vram)
    except (OSError, ValueError):
        pass
    return best


def _amd_rocm() -> tuple[str, int] | None:
    out = _run(["rocm-smi", "--showmeminfo", "vram", "--showproductname", "--json"])
    try:
        data = json.loads(out)
    except ValueError:
        return None
    best: tuple[str, int] | None = None
    if isinstance(data, dict):
        for card in data.values():
            if not isinstance(card, dict):
                continue
            total = _int(str(card.get("VRAM Total Memory (B)", "0"))) // (1024 * 1024)
            name = str(card.get("Card Series") or card.get("Card series") or "AMD Radeon")
            if best is None or total > best[1]:
                best = (name, total)
    return best


def _windows_gpus() -> list[tuple[str, int]]:
    out = _run(["powershell", "-NoProfile", "-Command",
                
                "Get-CimInstance Win32_VideoController | Select-Object Name,AdapterRAM "
                + "| ConvertTo-Json -Compress"])
    try:
        data = json.loads(out)
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    gpus = []
    for item in data if isinstance(data, list) else []:
        if isinstance(item, dict) and item.get("Name"):
            gpus.append((str(item["Name"]), _int(str(item.get("AdapterRAM") or 0)) // (1024 * 1024)))
    return gpus


def _vendor_of(name: str) -> str:
    low = name.lower()
    if "nvidia" in low or "geforce" in low or "rtx" in low or "quadro" in low:
        return "nvidia"
    if "amd" in low or "radeon" in low:
        return "amd"
    if "intel" in low:
        return "intel"
    if "apple" in low:
        return "apple"
    return "none"


def _gpu(system: str, ram_mb: int) -> tuple[str, str, int]:
    """(fabricant, nom, mémoire vidéo en Mo)."""
    if system == "macos":
        if platform.machine().lower() in ("arm64", "aarch64"):
            return "apple", "Apple Silicon", int(ram_mb * APPLE_GPU_SHARE)
        return "none", "", 0
    if nv := _nvidia():
        return "nvidia", nv[0], nv[1]
    if system == "linux":
        if amd := _amd_sysfs() or _amd_rocm():
            return "amd", amd[0], amd[1]
        return "none", "", 0
    if system == "windows":
        gpus = _windows_gpus()
        # AdapterRAM plafonne à 4 Go : pour une carte AMD ou Intel la valeur est approximative.
        ranked = sorted(gpus, key=lambda g: (_vendor_of(g[0]) in ("nvidia", "amd"), g[1]), reverse=True)
        if ranked:
            name, vram = ranked[0]
            return _vendor_of(name), name, vram
    return "none", "", 0


@functools.cache
def detect() -> Hardware:
    """Matériel de cette machine (mis en cache, ne lève jamais)."""
    try:
        system = _os_name()
        ram = _ram_mb(system)
        vendor, name, vram = _gpu(system, ram)
        return Hardware(vendor, name, max(vram, 0), max(ram, 0), os.cpu_count() or 1, system)
    except (OSError, ValueError, TypeError, AttributeError, LookupError, RuntimeError,
            subprocess.SubprocessError):
        log.debug("Détection du matériel impossible", exc_info=True)
        return Hardware("none", "", 0, 0, os.cpu_count() or 1, _os_name())


# --- recommandation -------------------------------------------------------------------------

def recommend(hw: Hardware, installed: list[str] | None = None) -> Recommendation:
    """Réglages conseillés. `installed` : modèles Ollama présents, pour préférer gemma3:27b s'il l'est."""
    have = set(installed or [])
    vram, notes = hw.vram_mb, []
    if 0 < hw.ram_mb < 8 * 1024:
        notes.append("Moins de 8 Go de mémoire : fermez les autres programmes.")
    if vram >= 20000 and hw.gpu_vendor != "none":
        model = "gemma3:27b" if "gemma3:27b" in have else "gemma3:12b"
        rec = (model, 3, "ollama", "Grosse carte graphique : traduction locale rapide, 3 pages à la fois.")
    elif vram >= 10000 and hw.gpu_vendor != "none":
        rec = ("gemma3:12b", 2, "ollama", "Carte graphique solide : modèle moyen, 2 pages à la fois.")
    elif vram >= 6000 and hw.gpu_vendor != "none":
        rec = ("gemma3:4b", 1, "ollama",
               "Carte graphique modeste : petit modèle qui tient en mémoire vidéo, une page à la fois.")
    elif hw.gpu_vendor == "apple" and hw.ram_mb >= 8 * 1024:
        rec = ("gemma3:4b", 1, "ollama", "Mémoire partagée limitée : petit modèle, une page à la fois.")
    else:
        rec = ("", 1, "local" if hw.ram_mb and hw.ram_mb < 8 * 1024 else "google",
               "Pas de carte graphique utile : traduction en ligne ou hors ligne légère, une page à la fois.")
    return Recommendation(rec[0], rec[1], rec[2], " ".join([rec[3], *notes]))


def describe(hw: Hardware) -> str:
    """« Carte NVIDIA GeForce RTX 4070 · 12 Go · 32 Go de RAM »."""
    parts = [f"Carte {hw.gpu_name}" if hw.gpu_name else "Pas de carte graphique reconnue"]
    if hw.vram_mb:
        parts.append(f"{round(hw.vram_mb / 1024)} Go")
    if hw.ram_mb:
        parts.append(f"{round(hw.ram_mb / 1024)} Go de RAM")
    return " · ".join(parts)


# --- priorité basse -------------------------------------------------------------------------

def lower_priority() -> bool:
    """Passe le travail en priorité basse pour ne pas faire ramer le PC. True si c'est fait."""
    try:
        if os.name == "nt":
            below_normal = 0x00004000
            kernel = ctypes.windll.kernel32  # type: ignore[attr-defined]
            return bool(kernel.SetPriorityClass(kernel.GetCurrentProcess(), below_normal))
        os.nice(10)
        return True
    except (OSError, AttributeError):  # priorité refusée ou fonction absente
        return False
