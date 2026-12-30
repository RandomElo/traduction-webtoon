"""Client d'Ollama : adresse, modèles installés, choix du modèle, appels et mesures.

Ne dépend ni de la traduction ni de la lecture du texte : les deux s'appuient sur lui."""

from __future__ import annotations

import logging
import os
import threading
import time
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import config

log = logging.getLogger(__name__)

OLLAMA_PREFERRED = ("gemma3", "qwen3", "qwen2.5", "gemma2", "mistral", "llama3")
VISION_PREFERRED = ("gemma3", "qwen2.5vl", "llama3.2-vision", "llava", "minicpm-v", "mistral-small3")


def _ollama_url() -> str:
    host = config.ollama_host()
    host = host.replace("0.0.0.0", "127.0.0.1")
    url = (host if "://" in host else f"http://{host}").rstrip("/")
    _warn_if_remote(url)
    return url


_warned_hosts: set[str] = set()


def _warn_if_remote(url: str) -> None:
    """Une adresse distante en HTTP envoie les textes en clair sur le réseau : on le signale."""
    parts = urlsplit(url)
    name = parts.hostname or ""
    if parts.scheme != "http" or name == "localhost" or name == "::1" or name.startswith("127."):
        return
    if url not in _warned_hosts:
        _warned_hosts.add(url)
        log.warning("OLLAMA_HOST désigne une autre machine (%s) sans chiffrement : les textes "
                    "des pages circulent en clair.", name)


def _ollama_client(transport=None) -> httpx.Client:
    # Serveur local : on ne passe pas par un proxy.
    return httpx.Client(base_url=_ollama_url(), timeout=600, transport=transport, trust_env=False)


def ollama_options(**extra: Any) -> dict[str, Any]:
    """Réglages communs à tous les appels (traduction et lecture par vision) : même `num_ctx`
    (et même `num_thread`), sinon Ollama décharge puis recharge le modèle à chaque changement."""
    opts: dict[str, Any] = {"num_ctx": config.OLLAMA_NUM_CTX, **extra}
    threads = config.ollama_num_thread() or (config.cpu_budget() if _overflowing else None)
    if threads:
        opts["num_thread"] = threads
    return opts


# --- liste des modèles installés (une seule source, mise en cache) --------------------------

TAGS_TTL = 30  # secondes
TAGS_FAIL_TTL = 5
_tags_lock = threading.Lock()
_tags_cache: tuple[float, list[dict] | None] | None = None


def ollama_tags(transport=None, timeout: float = 2) -> list[dict] | None:
    """Modèles installés d'après /api/tags (dicts avec `name`, souvent `size`), ou None si Ollama
    ne répond pas. Mis en cache TAGS_TTL secondes ; jamais avec un transport simulé."""
    global _tags_cache
    now = time.monotonic()
    if transport is None:
        with _tags_lock:
            if _tags_cache and now - _tags_cache[0] < (TAGS_TTL if _tags_cache[1] is not None else TAGS_FAIL_TTL):
                return _tags_cache[1]
    try:
        with _ollama_client(transport) as client:
            resp = client.get("/api/tags", timeout=timeout)
            resp.raise_for_status()
            models = [m for m in resp.json()["models"] if isinstance(m, dict) and "name" in m]
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        models = None
    if transport is None:
        with _tags_lock:
            _tags_cache = (now, models)
    return models


def reset_ollama_cache() -> None:
    """Oublie la liste des modèles (après un `ollama pull` ou un changement d'adresse)."""
    global _tags_cache
    with _tags_lock:
        _tags_cache = None


@lru_cache(maxsize=1)
def _hardware():
    from . import hardware

    return hardware.detect()


def pick_model(models: list[dict], vram_mb: int = 0, recommended: str = "") -> str | None:
    """Meilleur modèle installé qui tient dans la mémoire vidéo avec 1 Go de marge.

    Sans mémoire vidéo connue (vram_mb = 0) ou sans taille dans la liste : le défaut historique
    (ordre de OLLAMA_PREFERRED). Si rien ne tient, le défaut aussi."""
    names = [m["name"] for m in models if "embed" not in m["name"]]
    if not names:
        return None

    def default() -> str:
        for prefix in OLLAMA_PREFERRED:
            for name in names:
                if name.startswith(prefix):
                    return name
        return names[0]

    if vram_mb <= 0:
        return default()
    budget = (vram_mb - config.VRAM_MARGIN_MB) * 1024 * 1024
    sized = {m["name"]: int(m.get("size") or 0) for m in models if m["name"] in names}
    if not any(sized.values()):
        return default()
    fits = [n for n in names if 0 < sized[n] <= budget]
    if not fits:
        return default()
    if recommended in fits:
        return recommended
    preferred = [n for n in fits if n.startswith(OLLAMA_PREFERRED)]
    return max(preferred or fits, key=lambda n: sized[n])


_vision_cache: dict[str, tuple[float, str | None]] = {}


def vision_model(transport=None) -> str | None:
    """Modèle multimodal, ou None (Ollama absent, aucun modèle de vision, ou désactivé).

    Le modèle de traduction est réutilisé quand il sait lire les images : un seul modèle en
    mémoire, aucun rechargement."""
    if os.environ.get("TRADUCTION_WEBTOON_VISION_OCR", "1") == "0":
        return None
    now = time.monotonic()
    cached = _vision_cache.get("model")
    if cached and now - cached[0] < 30 and transport is None:
        return cached[1]
    found = None
    models = ollama_tags(transport)
    if models is not None:
        names = [m["name"] for m in models]
        if wanted := os.environ.get("TRADUCTION_WEBTOON_VISION_MODEL"):
            found = wanted if wanted in names else None
        else:
            main = ollama_model(transport)
            if main and main in names and main.startswith(VISION_PREFERRED):
                found = main
            else:
                for prefix in VISION_PREFERRED:
                    found = next((n for n in names if n.startswith(prefix)), None)
                    if found:
                        break
    if transport is None:
        _vision_cache["model"] = (now, found)
    return found


def unload_ollama(transport=None) -> bool:
    """Raccourcit le délai du modèle de l'application (fin du travail) : Ollama le libère après
    `TRADUCTION_WEBTOON_OLLAMA_IDLE_KEEP_ALIVE` (1 minute ; 0 = tout de suite).

    Ne touche qu'à ce modèle, s'il est chargé. Retourne False si rien n'a été déchargé."""
    try:
        with _ollama_client(transport) as client:
            resp = client.get("/api/ps", timeout=2)
            resp.raise_for_status()
            loaded = {m["name"] for m in resp.json().get("models", [])}
            mine = {m for m in (ollama_model(transport), vision_model(transport)) if m} & loaded
            for name in mine:
                client.post("/api/generate", json={"model": name, "keep_alive": config.ollama_idle_keep_alive()}, timeout=15)
            return bool(mine)
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return False


def ollama_installed(transport=None) -> list[str] | None:
    """Noms des modèles Ollama installés, ou None si Ollama ne répond pas (délai court)."""
    models = ollama_tags(transport, timeout=1.5)
    return None if models is None else [str(m["name"]) for m in models]


def ollama_model(transport=None) -> str | None:
    """Modèle à utiliser, ou None si Ollama ne tourne pas ou n'a aucun modèle.

    Imposé par l'utilisateur (environnement ou « Appliquer ») sinon le meilleur modèle installé
    qui tient dans la mémoire vidéo détectée."""
    models = ollama_tags(transport)
    if models is None:
        return None
    if wanted := config.ollama_model_name():
        return wanted
    vram, recommended = 0, ""
    if any(m.get("size") for m in models):
        try:
            from . import hardware

            hw = _hardware()
            if hw.gpu_vendor not in ("none", "intel"):
                vram = hw.vram_mb
                recommended = hardware.recommend(hw, [m["name"] for m in models]).model
        except Exception:
            log.debug("Détection du matériel impossible", exc_info=True)
    return pick_model(models, vram, recommended)


# --- mesures et vérification du débordement -------------------------------------------------

_stats_lock = threading.Lock()
_last_stats: dict[str, Any] = {}
_overflowing = False
_overflow_warned: set[str] = set()


def last_stats() -> dict[str, Any]:
    """Mesures du dernier appel à Ollama (copie, utilisable depuis un autre fil) : `model`,
    `load_s`, `prompt_tokens`, `prompt_s`, `eval_tokens`, `eval_s`, `tokens_per_s`. Vide avant
    le premier appel."""
    with _stats_lock:
        return dict(_last_stats)


def record_stats(model: str, data: dict) -> dict[str, Any]:
    """Extrait les durées (en nanosecondes chez Ollama) de la réponse, les journalise et les garde."""
    def num(key: str) -> float:
        value = data.get(key)
        return float(value) if isinstance(value, int | float) else 0.0

    eval_s = num("eval_duration") / 1e9
    stats = {
        "model": model,
        "load_s": round(num("load_duration") / 1e9, 3),
        "prompt_tokens": int(num("prompt_eval_count")),
        "prompt_s": round(num("prompt_eval_duration") / 1e9, 3),
        "eval_tokens": int(num("eval_count")),
        "eval_s": round(eval_s, 3),
        "tokens_per_s": round(num("eval_count") / eval_s, 1) if eval_s > 0 else 0.0,
    }
    with _stats_lock:
        _last_stats.clear()
        _last_stats.update(stats)
    log.debug("Ollama %s : chargement %.1f s, invite %d jetons en %.1f s, réponse %d jetons à %.1f jetons/s",
              model, stats["load_s"], stats["prompt_tokens"], stats["prompt_s"],
              stats["eval_tokens"], stats["tokens_per_s"])
    return stats


def check_overflow(model: str, transport=None) -> bool:
    """True si le modèle chargé déborde sur le processeur (/api/ps : size_vram < size).
    L'avertissement n'est journalisé qu'une fois par modèle."""
    global _overflowing
    try:
        with _ollama_client(transport) as client:
            resp = client.get("/api/ps", timeout=2)
            resp.raise_for_status()
            loaded = resp.json().get("models", [])
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return False
    for m in loaded:
        if not isinstance(m, dict) or m.get("name") != model:
            continue
        size, in_vram = m.get("size"), m.get("size_vram")
        if isinstance(size, int | float) and isinstance(in_vram, int | float) and size > 0 and in_vram < size:
            _overflowing = True
            if model not in _overflow_warned:
                _overflow_warned.add(model)
                log.warning(
                    "Le modèle %s déborde sur le processeur (%.0f %% en mémoire vidéo) : choisir un "
                    "modèle plus petit dans Réglages.", model, 100 * in_vram / size)
            return True
    return False


_checked_models: set[str] = set()


def ollama_chat(body: dict, transport=None, timeout: float | None = None) -> str:
    """Appel /api/chat : renvoie le texte de la réponse, garde les mesures (`last_stats`) et, au
    premier appel d'un modèle, vérifie qu'il tient dans la mémoire vidéo."""
    with _ollama_client(transport) as client:
        resp = client.post("/api/chat", json=body, **({"timeout": timeout} if timeout else {}))
        resp.raise_for_status()
        data = resp.json()
        content = str(data["message"]["content"])
    model = str(body.get("model", ""))
    if isinstance(data, dict):
        record_stats(model, data)
    if transport is None and model and model not in _checked_models:
        _checked_models.add(model)
        check_overflow(model)
    return content


PROBE_TTL = 10  # secondes : l'interface interroge l'état toutes les 2,5 s
_probe_lock = threading.Lock()
_probe: tuple[float, str | None] | None = None


def translator_status() -> str | None:
    """Modèle Ollama, mis en cache quelques secondes."""
    global _probe
    with _probe_lock:
        now = time.monotonic()
        if _probe is None or now - _probe[0] >= PROBE_TTL:
            _probe = (now, ollama_model())
        return _probe[1]


def reset_translator_status() -> None:
    """Oublie la sonde : la prochaine lecture est fraîche."""
    global _probe
    with _probe_lock:
        _probe = None
