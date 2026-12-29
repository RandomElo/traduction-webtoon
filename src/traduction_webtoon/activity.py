"""Journal d'activité en mémoire : ce que l'application a fait, pour le panneau en bas à droite.

Écrit par le serveur et le worker, lu par /api/state (seulement les événements plus récents que
`since`). Rien n'est écrit sur disque : un redémarrage repart d'un journal vide.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

MAX_EVENTS = 200
KINDS = ("info", "ok", "error", "pause")  # pastille de l'événement dans l'interface
TEXT_MAX = 200


class Activity:
    def __init__(self, size: int = MAX_EVENTS) -> None:
        self._lock = threading.Lock()
        self._events: deque[dict[str, Any]] = deque(maxlen=size)
        self._last = 0

    def log(self, kind: str, text: str, **info: Any) -> None:
        """Ajoute un événement. `info` : dur (secondes), series_id, chapter_id, etc."""
        if kind not in KINDS:
            kind = "info"
        text = " ".join(str(text).split())
        if len(text) > TEXT_MAX:
            text = text[: TEXT_MAX - 1].rstrip() + "…"
        with self._lock:
            self._last += 1
            event: dict[str, Any] = {"id": self._last, "t": round(time.time(), 1), "kind": kind, "text": text}
            if (dur := info.get("dur")) is not None:
                event["dur"] = round(float(dur), 1)
            self._events.append(event)

    def since(self, last_id: int = 0, limit: int = 50) -> dict[str, Any]:
        """Événements après `last_id` (les `limit` plus récents). Un id trop grand : le serveur
        a redémarré depuis, on renvoie tout."""
        with self._lock:
            if last_id > self._last:
                last_id = 0
            fresh = [e for e in self._events if e["id"] > last_id]
            return {"last": self._last, "events": fresh[-limit:]}

    def clear(self) -> None:
        with self._lock:
            self._events.clear()
            self._last = 0


events = Activity()


def log(kind: str, text: str, **info: Any) -> None:
    events.log(kind, text, **info)
