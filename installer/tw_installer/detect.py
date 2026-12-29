"""Ce qui est déjà installé sur la machine."""

import json
import os
import shutil
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

REQUIRED_LANGS = ("jpn", "jpn_vert", "eng", "kor")


@dataclass
class State:
    app_version: str | None = None
    app_dir: Path | None = None
    ollama: bool = False
    ollama_exe: str | None = None
    ollama_models: list[str] = field(default_factory=list)
    tesseract: bool = False
    tesseract_dir: Path | None = None
    tesseract_langs: list[str] = field(default_factory=list)
    chrome: bool = False

    def missing_langs(self) -> list[str]:
        return [lang for lang in REQUIRED_LANGS if lang not in self.tesseract_langs]


def local_programs() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local/share")
    return Path(base)


def read_app_version(app_dir: Path) -> str | None:
    try:
        return json.loads((app_dir / "installed.json").read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError):
        return None


def list_traineddata(tessdata: Path) -> list[str]:
    if not tessdata.is_dir():
        return []
    return sorted(p.name[: -len(".traineddata")] for p in tessdata.glob("*.traineddata"))


def ollama_models(api: str, timeout: float = 2.0) -> list[str] | None:
    """Modèles présents, ou None si le service ne répond pas."""
    try:
        with urllib.request.urlopen(api + "/api/tags", timeout=timeout) as r:
            return [m["name"] for m in json.load(r).get("models", [])]
    except (OSError, ValueError, KeyError):
        return None


def _tesseract_candidates(sources: dict) -> list[Path]:
    rel = sources["install"]["tesseract_dir"]
    c = [local_programs() / rel]
    for env in ("ProgramFiles", "ProgramFiles(x86)"):
        if os.environ.get(env):
            c.append(Path(os.environ[env]) / "Tesseract-OCR")
    return c


def _chrome_present() -> bool:
    if sys.platform != "win32":
        return bool(shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser"))
    roots = [os.environ.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
    return any(r and (Path(r) / "Google/Chrome/Application/chrome.exe").exists() for r in roots)


def detect_state(sources: dict) -> State:
    st = State()
    app_dir = local_programs() / sources["install"]["app_dir"]
    if app_dir.is_dir():
        st.app_dir = app_dir
        st.app_version = read_app_version(app_dir)
    exe = shutil.which("ollama") or next(
        (str(p) for p in [local_programs() / "Programs/Ollama/ollama.exe"] if p.exists()), None
    )
    models = ollama_models(sources["ollama"]["api"])
    st.ollama = bool(exe) or models is not None
    st.ollama_exe = exe
    st.ollama_models = models or []
    exe_name = "tesseract.exe" if sys.platform == "win32" else "tesseract"
    for d in _tesseract_candidates(sources):
        if (d / exe_name).exists():
            st.tesseract, st.tesseract_dir = True, d
            st.tesseract_langs = list_traineddata(d / "tessdata")
            break
    else:
        found = shutil.which("tesseract")
        if found:
            st.tesseract, st.tesseract_dir = True, Path(found).parent
            try:
                out = subprocess.run([found, "--list-langs"], capture_output=True, text=True, timeout=8, check=False).stdout
                st.tesseract_langs = [x.strip() for x in out.splitlines()[1:] if x.strip()]
            except (OSError, subprocess.SubprocessError):
                pass
    st.chrome = _chrome_present()
    return st
