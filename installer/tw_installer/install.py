"""Exécution du plan : téléchargement, installation silencieuse, pull du modèle."""

import json
import os
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

from .detect import local_programs
from .download import Cancelled, Downloader, DownloadError, Progress, safe_filename
from .plan import Item

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def safe_extract(zip_path: Path, dest: Path) -> None:
    """Extrait en refusant tout chemin qui sortirait de dest (zip slip)."""
    dest = dest.resolve()
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            target = (dest / info.filename).resolve()
            if target != dest and dest not in target.parents:
                raise DownloadError(f"Archive refusée (chemin suspect) : {info.filename}")
        z.extractall(dest)


def write_installed(app_dir: Path, version: str) -> None:
    (app_dir / "installed.json").write_text(json.dumps({"version": version}), encoding="utf-8")


def make_shortcuts(exe: Path, name: str) -> None:
    """Raccourcis Menu Démarrer et Bureau (Windows seulement)."""
    if sys.platform != "win32":
        return
    script = (
        "$s=New-Object -ComObject WScript.Shell;"
        "foreach($d in @([Environment]::GetFolderPath('Programs'),[Environment]::GetFolderPath('Desktop'))){"
        "$l=$s.CreateShortcut((Join-Path $d ($env:TW_NAME+'.lnk')));"
        "$l.TargetPath=$env:TW_EXE;$l.WorkingDirectory=Split-Path $env:TW_EXE;$l.Save()}"
    )
    env = dict(os.environ, TW_NAME=name, TW_EXE=str(exe))
    subprocess.run(["powershell", "-NoProfile", "-Command", script], env=env, check=True,
                   creationflags=NO_WINDOW, timeout=60)


def pull_model(api: str, model: str, on_progress, cancel, log=print) -> None:
    """ollama pull via l'API locale : flux JSON, une ligne par évènement."""
    if not api.startswith(("http://127.0.0.1", "http://localhost")):
        raise DownloadError("L'API d'Ollama doit être locale")
    req = urllib.request.Request(api + "/api/pull", data=json.dumps({"model": model}).encode(),
                                 headers={"Content-Type": "application/json"})
    start, last = time.monotonic(), (0.0, 0)
    with urllib.request.urlopen(req, timeout=60) as r:
        for raw in r:
            if cancel.is_set():
                raise Cancelled("annulé")
            ev = json.loads(raw)
            if "error" in ev:
                raise DownloadError(f"Ollama : {ev['error']}")
            total, done = ev.get("total", 0), ev.get("completed", 0)
            if total:
                now = time.monotonic()
                speed = (done - last[1]) / (now - last[0]) if now > last[0] and last[0] else 0.0
                if now - last[0] >= 1 or done >= total:
                    last = (now, done)
                eta = (total - done) / speed if speed > 1 else None
                on_progress(Progress(done, total, speed, eta))
            else:
                log(ev.get("status", ""))
    log(f"Modèle {model} prêt ({time.monotonic() - start:.0f} s)")


def ensure_ollama_running(api: str, exe: str | None, wait: float = 30.0) -> None:
    from .detect import ollama_models
    if ollama_models(api) is not None:
        return
    if not exe:
        raise DownloadError("Ollama est introuvable, impossible de télécharger le modèle")
    subprocess.Popen([exe, "serve"], creationflags=NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if ollama_models(api) is not None:
            return
        time.sleep(1)
    raise DownloadError("Ollama ne répond pas après son démarrage")


def run_silent(exe: Path, args: list[str], log) -> None:
    log(f"Lancement de {exe.name} {' '.join(args)}")
    r = subprocess.run([str(exe), *args], creationflags=NO_WINDOW, timeout=1800, check=False)
    if r.returncode != 0:
        raise DownloadError(f"{exe.name} a échoué (code {r.returncode})")


def parse_sums(text: str, name: str) -> str | None:
    """Somme d'un fichier dans un SHA256SUMS.txt (`<somme>  <nom>`)."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == name and len(parts[0]) == 64:
            return parts[0].lower()
    return None


def release_sum(url: str, name: str, dl: Downloader, work: Path, log) -> str | None:
    """Somme de l'application, lue dans SHA256SUMS.txt de la même release (sinon None, avec un avertissement)."""
    sums_url = url.rsplit("/", 1)[0] + "/SHA256SUMS.txt"
    try:
        path = dl.download(sums_url, work / "SHA256SUMS.txt", None, None, log)
        found = parse_sums(path.read_text("utf-8", "replace"), name)
    except Exception as exc:  # noqa: BLE001 - l'absence de somme ne bloque pas l'installation
        log(f"SHA256SUMS.txt illisible ({exc})")
        found = None
    log("Somme de l'application vérifiée avec SHA256SUMS.txt" if found
        else "Somme de l'application introuvable : pas de vérification")
    return found


def install_item(item: Item, src: dict, dl: Downloader, work: Path, on_progress, log, state) -> None:
    """Installe un élément. `state` sert à retrouver Ollama et Tesseract déjà présents."""
    if item.id == "model":
        from .detect import detect_state
        st = detect_state(src)
        ensure_ollama_running(src["ollama"]["api"], st.ollama_exe, wait=45)
        pull_model(src["ollama"]["api"], item.model, on_progress, dl.cancel, log)
        return
    name = safe_filename(item.url.rsplit("/", 1)[-1])
    sha256 = item.sha256
    if sha256 is None and item.id == "app":
        sha256 = release_sum(item.url, name, dl, work, log)
    path = dl.download(item.url, work / name, sha256, on_progress, log)
    if item.id == "app":
        dest = local_programs() / src["install"]["app_dir"]
        dest.mkdir(parents=True, exist_ok=True)
        safe_extract(path, dest)
        write_installed(dest, src["app"]["version"])
        make_shortcuts(dest / src["app"]["exe"], src["app"]["name"])
        log(f"Application installée dans {dest}")
    elif item.id == "ollama":
        run_silent(path, src["ollama"]["silent_args"], log)
    elif item.id == "tesseract":
        t = src["tesseract"]
        target = local_programs() / src["install"]["tesseract_dir"]
        run_silent(path, [*t["silent_args"], t["dir_arg"] + str(target)], log)
    elif item.id.startswith("lang:"):
        from .detect import detect_state
        tdir = detect_state(src).tesseract_dir or (local_programs() / src["install"]["tesseract_dir"])
        out = tdir / "tessdata"
        out.mkdir(parents=True, exist_ok=True)
        path.replace(out / path.name)
        log(f"Langue {item.id[5:]} ajoutée")
