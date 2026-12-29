"""État en direct du worker de traduction, pour que l'interface montre ce qu'il fait.

Écrit par jobs.py et pipeline.py (via un rappel `on_step`), lu par /api/state.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

LINE_MAX = 60
WINDOW = 8  # pages terminées prises en compte pour la vitesse
DEFAULT_PAGE_S = 40.0  # durée par page supposée tant que rien n'a été mesuré
LAST_LINES = 3
STEPS = {
    "listing": "Lecture de la liste des pages…",
    "download": "Téléchargement de la page…",
    "detect": "Détection des bulles…",
    "ocr": "Lecture du texte (OCR)…",
    "erase": "Effacement du texte d'origine…",
    "typeset": "Écriture du texte français…",
    "done": "Page terminée",
}


def step_text(name: str, engine: str = "") -> str:
    if name == "translate":
        return f"Traduction avec {engine}…" if engine else "Traduction…"
    return STEPS.get(name, name)


def shorten(text: str, limit: int = LINE_MAX) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def format_eta(seconds: float | None) -> str:
    """« moins d'1 min », « 12 min », « 1 h 05 min » (même règle que l'interface)."""
    if seconds is None:
        return ""
    minutes = int(seconds // 60 + (1 if seconds % 60 >= 30 else 0))
    if seconds < 60:
        return "moins d'1 min"
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d} min"


def queue_eta(chapters_left: int, pages_each: float, page_s: float) -> int:
    """Durée estimée de `chapters_left` chapitres de `pages_each` pages (secondes)."""
    return int(max(chapters_left, 0) * max(pages_each, 0) * max(page_s, 0))


class WorkStatus:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.default_page_s = DEFAULT_PAGE_S  # vitesse de départ (réglage « dernière vitesse mesurée »)
        self._clear()

    def _clear(self) -> None:
        self._state: str | None = None  # None (repos), running, retry, paused, failed
        self._series_id = ""
        self._series = ""
        self._chapter = ""
        self._page = 0  # première page en cours (ou dernière terminée)
        self._page_to = 0  # dernière page en cours (plusieurs à la fois en mode parallèle)
        self._active: dict[int, float] = {}  # pages en cours -> heure de début
        self._multi = False  # plusieurs pages ont été en cours en même temps
        self._finished = 0  # pages terminées ou déjà faites
        self._fresh = 0  # pages réellement traitées (hors déjà faites)
        self._work_start: float | None = None
        self._pages = 0
        self._trial = False  # mode essai : un seul chapitre pour cette série
        self._step = ""
        self._engine = ""
        self._message = ""
        self._blocks: int | None = None
        self._retry_until = 0.0
        self._step_start = 0.0
        self._page_start = 0.0
        self._durations: list[float] = []
        self._done_at: deque[float] = deque(maxlen=WINDOW)  # heures de fin des dernières pages traitées
        self._peak = 1  # plus grand nombre de pages en cours en même temps
        self._lines: deque[dict[str, str]] = deque(maxlen=LAST_LINES)

    def idle(self) -> None:
        with self._lock:
            self._clear()

    def begin_chapter(self, series_id: str, series: str, chapter: str) -> None:
        with self._lock:
            self._clear()
            now = time.monotonic()
            self._state, self._series_id, self._series, self._chapter = (
                "running", series_id, series, chapter)
            self._step, self._step_start, self._page_start = "listing", now, now

    def set_pages(self, total: int, trial: bool = False) -> None:
        with self._lock:
            self._pages = total
            self._trial = trial

    def begin_page(self, number: int) -> None:
        with self._lock:
            now = time.monotonic()
            self._active[number] = now
            self._multi = self._multi or len(self._active) > 1
            self._peak = max(self._peak, len(self._active))
            self._page, self._page_to = min(self._active), max(self._active)
            self._state, self._blocks = "running", None
            self._step, self._engine = "download", ""
            self._step_start = self._page_start = now

    def step(self, name: str, **info: Any) -> None:
        with self._lock:
            if self._state is None:
                return
            if self._state != "running":
                self._state = "running"
            self._step, self._step_start = name, time.monotonic()
            self._engine = str(info.get("engine", self._engine if name == "translate" else ""))
            if (blocks := info.get("blocks")) is not None:
                self._blocks = int(blocks)

    def page_done(
        self, blocks: list[Any] | None = None, *, skipped: bool = False, number: int | None = None
    ) -> None:
        """Termine la page ; `skipped` : page déjà traduite, hors de la moyenne."""
        with self._lock:
            if self._state is None:
                return
            now = time.monotonic()
            started = self._active.pop(number, None) if number is not None else None
            if number is None:
                self._active.clear()
            if self._active:
                self._page, self._page_to = min(self._active), max(self._active)
            self._finished += 1
            if not skipped:
                begun = started if started is not None else self._page_start
                self._durations.append(now - begun)
                self._fresh += 1
                self._done_at.append(now)
                if self._work_start is None:
                    self._work_start = begun
            for b in blocks or []:
                if getattr(b, "skip", False) or not getattr(b, "translation", ""):
                    continue
                self._lines.append({
                    "src": shorten(getattr(b, "source_text", "")),
                    "fr": shorten(b.translation),
                })
            self._step, self._step_start = "done", now

    def retry(self, message: str, delay: float) -> None:
        with self._lock:
            if self._state is None:
                return
            self._state, self._message = "retry", message
            self._retry_until = time.monotonic() + delay

    def pause(self, message: str, *, failed: bool = False) -> None:
        with self._lock:
            if self._state is None:
                return
            self._state, self._message = ("failed" if failed else "paused"), message

    def _page_seconds(self) -> tuple[float, bool]:
        """Durée moyenne d'une page, parallélisme compris : (secondes, mesurée ?).

        Moyenne glissante sur les dernières pages terminées ; avec une seule page, sa durée
        divisée par le nombre de pages faites en même temps ; sinon la vitesse de départ."""
        times = self._done_at
        if len(times) >= 2 and times[-1] > times[0]:
            return (times[-1] - times[0]) / (len(times) - 1), True
        if self._durations:
            return self._durations[-1] / max(self._peak, 1), True
        return self.default_page_s, False

    def last_speed(self) -> float | None:
        """Vitesse mesurée pendant ce chapitre (secondes par page), à garder pour la suite."""
        with self._lock:
            if self._fresh < 2:
                return None
            spp, measured = self._page_seconds()
            return round(spp, 1) if measured else None

    def snapshot(self) -> dict[str, Any] | None:
        with self._lock:
            if self._state is None:
                return None
            now = time.monotonic()
            spp, measured = self._page_seconds()
            left = max(self._pages - self._finished, 0)
            ref = self._done_at[-1] if self._done_at else (self._work_start or self._page_start)
            eta = None
            if self._pages:
                eta = max(left * spp - (min(now - ref, spp) if left else 0), 0)
            page_s = now - self._page_start
            avg = sum(self._durations) / len(self._durations) if self._durations else None
            remaining = per_min = None
            if self._work_start is not None and self._fresh and now > self._work_start:
                per_min = round(self._fresh * 60 / (now - self._work_start), 1)
            if self._multi and per_min:
                # Plusieurs pages à la fois : le débit mesuré vaut mieux que la durée d'une page.
                remaining = max(self._pages - self._finished, 0) * 60 / per_min
            elif avg is not None and self._pages and self._page:
                left = max(self._pages - self._page, 0)
                remaining = left * avg + max(avg - page_s, 0)
            if self._state == "retry":
                wait = max(int(self._retry_until - now + 0.999), 0)
                text = f"Nouvel essai dans {wait} s : {self._message}"
            elif self._state == "paused":
                text = f"En pause : {self._message}"
            elif self._state == "failed":
                text = f"Échec : {self._message}"
            else:
                text = step_text(self._step, self._engine)
            return {
                "state": self._state,
                "series_id": self._series_id,
                "series": self._series,
                "chapter": self._chapter,
                "page": self._page,
                "page_to": self._page_to or self._page,
                "done": self._finished,
                "per_min": per_min,
                "pages": self._pages,
                "trial": self._trial,
                "step": self._step,
                "text": text,
                "blocks": self._blocks,
                "step_s": int(now - self._step_start),
                "page_s": int(page_s),
                "avg_s": None if avg is None else round(avg, 1),
                "remaining_s": None if remaining is None else int(remaining),
                "eta_s": None if eta is None else int(eta),  # reste de ce chapitre
                "eta_chapter_s": int(self._pages * spp) if self._pages else None,  # un chapitre entier
                "page_speed_s": round(spp, 1),
                "speed_measured": measured,
                "lines": list(self._lines),
            }


current = WorkStatus()
