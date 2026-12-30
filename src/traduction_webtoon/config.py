"""Seul endroit qui lit les variables d'environnement de l'application.

Les valeurs sont lues à chaque appel (pas au chargement du module) : un réglage change sans
redémarrer, et les tests peuvent poser une variable.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
from pathlib import Path

# Ancien nom de l'application, connu ici seulement pour déplacer les données existantes.
_OLD_NAME = "manga" + "fr"
_NEW_NAME = "traduction-webtoon"
log = logging.getLogger("traduction_webtoon.config")


def _migrate(new: Path) -> Path:
    """Déplace une seule fois l'ancien dossier vers le nouveau s'il existe et que le nouveau n'existe pas."""
    old = new.with_name(_OLD_NAME)
    try:
        if old.is_dir() and not new.exists():
            new.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old), str(new))
            log.info("Données déplacées : %s -> %s", old, new)
    except OSError as exc:
        log.warning("Déplacement des données impossible (%s -> %s) : %s", old, new, exc)
    return new


def data_dir() -> Path:
    """Dossier des données (bibliothèque, réglages, journal)."""
    if custom := os.environ.get("TRADUCTION_WEBTOON_HOME"):
        return Path(custom)
    if os.name == "nt":
        return _migrate(Path(os.environ.get("APPDATA", str(Path.home()))) / _NEW_NAME)
    return _migrate(Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / _NEW_NAME)


def private_dir(path: Path) -> Path:
    """Crée le dossier s'il manque et le réserve au compte courant (sans effet sous Windows)."""
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            path.chmod(0o700)
        except OSError as exc:  # dossier partagé ou système de fichiers sans droits
            log.warning("Droits du dossier %s inchangés : %s", path, exc)
    return path


def cache_dir() -> Path:
    """Dossier du modèle de détection téléchargé."""
    if custom := os.environ.get("TRADUCTION_WEBTOON_CACHE"):
        return Path(custom)
    return _migrate(Path.home() / ".cache" / _NEW_NAME)


def browser_path() -> str | None:
    """Navigateur imposé par l'utilisateur, sinon None (détection automatique)."""
    return os.environ.get("TRADUCTION_WEBTOON_BROWSER") or None


def https_proxy() -> str | None:
    return os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or None


def has_display() -> bool:
    """False sous Linux sans écran (serveur) : aucune fenêtre ne peut s'ouvrir."""
    if not sys.platform.startswith("linux"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def ollama_host() -> str:
    return os.environ.get("OLLAMA_HOST", "127.0.0.1:11434")


# Réglages choisis dans l'interface (bouton « Appliquer » de « Ton ordinateur »). L'environnement
# garde la priorité ; sans rien de choisi, le comportement ne change pas.
_chosen: dict[str, object] = {}


def set_chosen(model: str | None = None, parallel: int | None = None) -> None:
    """Mémorise le modèle et le parallélisme choisis (None : pas de choix)."""
    _chosen["model"] = model or None
    _chosen["parallel"] = parallel or None


def ollama_model_name() -> str | None:
    return os.environ.get("TRADUCTION_WEBTOON_OLLAMA_MODEL") or _chosen.get("model") or None  # type: ignore[return-value]


def ollama_keep_alive() -> str | int:
    """Durée pendant laquelle Ollama garde le modèle en mémoire après un appel (« 5m » par défaut).

    Plus court : la mémoire est rendue plus vite ; plus long : moins de rechargements entre deux
    chapitres. Un nombre seul = des secondes (0 : décharger tout de suite)."""
    value = os.environ.get("TRADUCTION_WEBTOON_OLLAMA_KEEP_ALIVE", "").strip() or "5m"
    return int(value) if value.lstrip("-").isdigit() else value


def ollama_idle_keep_alive() -> str | int:
    """Délai laissé au modèle une fois la file de traduction vide (« 1m » : le temps d'enchaîner
    deux chapitres, puis la mémoire est rendue)."""
    value = os.environ.get("TRADUCTION_WEBTOON_OLLAMA_IDLE_KEEP_ALIVE", "").strip() or "1m"
    return int(value) if value.lstrip("-").isdigit() else value


# Même fenêtre de contexte pour tous les appels : Ollama recharge le modèle (10 à 30 s) dès que
# `num_ctx` change d'un appel à l'autre.
OLLAMA_NUM_CTX = 4096


MAX_PARALLEL = 8


def parallel() -> int:
    """Pages d'un chapitre traitées en même temps (1 : une à une, comme avant)."""
    raw = os.environ.get("TRADUCTION_WEBTOON_PARALLEL") or str(_chosen.get("parallel") or 2)
    try:
        value = int(raw)
    except ValueError:
        return 2
    return max(1, min(value, MAX_PARALLEL))


def cpu_budget() -> int:
    """Fils de calcul laissés au traitement (cœurs - 2, au moins 1) : le bureau garde de la place."""
    return max(1, (os.cpu_count() or 4) - 2)


def ollama_num_thread() -> int | None:
    """Fils imposés à Ollama (variable d'environnement), sinon rien : Ollama choisit seul."""
    raw = os.environ.get("TRADUCTION_WEBTOON_OLLAMA_NUM_THREAD", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def skip_credits() -> bool:
    """Pages de crédits de scan copiées telles quelles (0 pour tout traduire)."""
    return os.environ.get("TRADUCTION_WEBTOON_SKIP_CREDITS", "1").strip() != "0"


# Marge de mémoire vidéo laissée au bureau quand on choisit le modèle (en Mo).
VRAM_MARGIN_MB = 1024
