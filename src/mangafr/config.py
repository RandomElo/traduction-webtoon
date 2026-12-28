"""Seul endroit qui lit les variables d'environnement de l'application.

Les valeurs sont lues à chaque appel (pas au chargement du module) : un réglage change sans
redémarrer, et les tests peuvent poser une variable.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def data_dir() -> Path:
    """Dossier des données (bibliothèque, réglages, journal)."""
    if custom := os.environ.get("MANGAFR_HOME"):
        return Path(custom)
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", str(Path.home()))) / "mangafr"
    return Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "mangafr"


def cache_dir() -> Path:
    """Dossier du modèle de détection téléchargé."""
    return Path(os.environ.get("MANGAFR_CACHE") or Path.home() / ".cache" / "mangafr")


def browser_path() -> str | None:
    """Navigateur imposé par l'utilisateur, sinon None (détection automatique)."""
    return os.environ.get("MANGAFR_BROWSER") or None


def https_proxy() -> str | None:
    return os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or None


def has_display() -> bool:
    """False sous Linux sans écran (serveur) : aucune fenêtre ne peut s'ouvrir."""
    if not sys.platform.startswith("linux"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def claude_model(default: str) -> str:
    return os.environ.get("MANGAFR_CLAUDE_MODEL", default)


def anthropic_credentials() -> bool:
    """Clé ou jeton Anthropic dans l'environnement (hors clé saisie dans l'application)."""
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def ollama_host() -> str:
    return os.environ.get("OLLAMA_HOST", "127.0.0.1:11434")


def ollama_model_name() -> str | None:
    return os.environ.get("MANGAFR_OLLAMA_MODEL") or None
