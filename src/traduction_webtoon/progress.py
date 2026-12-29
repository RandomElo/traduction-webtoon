"""État de lecture d'un site, pour que l'interface montre où on en est.

Écrit par le code qui lit le site (serveur, explorateur, navigateur), lu par /api/state.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Any
from urllib.parse import urlparse

STAGES = {
    "reading": "Lecture de la page…",
    "blocked": "Le site bloque les robots, ouverture du navigateur…",
    "human": "Une fenêtre s'est ouverte : faites la vérification du site, puis laissez-la ouverte",
    "browser": "Lecture des chapitres dans le navigateur…",
}
HINT_403 = "Le site refuse les robots : réessayez et faites la vérification dans la fenêtre."
HINT_CLOSED = "Laissez la fenêtre ouverte jusqu'à la fin de la vérification."
HINT_TIMEOUT = "La vérification doit être faite dans les 5 minutes : réessayez."


def hint_for(message: str, status: int | None = None) -> str | None:
    if status == 403 or re.search(r"\b403\b", message):
        return HINT_403
    if "Fenêtre fermée" in message:
        return HINT_CLOSED
    if "à temps" in message:
        return HINT_TIMEOUT
    return None


class Progress:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reset()

    def _reset(self) -> None:
        self._stage: str | None = None
        self._host = ""
        self._started = 0.0
        self._ended: float | None = None
        self._error: str | None = None
        self._hint: str | None = None
        self._note: str | None = None

    def start(self, url: str) -> None:
        with self._lock:
            self._reset()
            self._stage = "reading"
            self._host = urlparse(url).hostname or ""
            self._started = time.monotonic()

    def set(self, stage: str) -> None:
        """Change l'étape, seulement si une lecture est en cours."""
        with self._lock:
            if self._stage in STAGES:
                self._stage = stage
                self._note = None

    def note(self, text: str) -> None:
        """Précise l'étape en cours (ex. « page 3 / 7 · 41 chapitres »), sans la changer."""
        with self._lock:
            if self._stage in STAGES:
                self._note = text

    def fail(self, message: str, status: int | None = None) -> None:
        with self._lock:
            if self._stage is None:
                return
            self._stage, self._ended = "error", time.monotonic()
            self._error, self._hint = message, hint_for(message, status)

    def finish(self) -> None:
        with self._lock:
            if self._stage != "error":
                self._reset()

    def clear(self) -> None:
        with self._lock:
            self._reset()

    def snapshot(self) -> dict[str, Any] | None:
        with self._lock:
            if self._stage is None:
                return None
            end = self._ended if self._ended is not None else time.monotonic()
            return {
                "stage": self._stage,
                "text": self._note or STAGES.get(self._stage, ""),
                "host": self._host,
                "elapsed": int(end - self._started),
                "error": self._error,
                "hint": self._hint,
            }


current = Progress()
