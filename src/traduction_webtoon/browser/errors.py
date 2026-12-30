"""Erreurs du navigateur et attente d'une vérification par la personne."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator

from ..fetch import FetchError


class WaitingState:
    """Adresse dont la vérification attend l'utilisateur dans la fenêtre ouverte.

    Écrite par le worker, lue par le serveur (l'interface affiche l'invitation)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._url: str | None = None

    @property
    def url(self) -> str | None:
        with self._lock:
            return self._url

    @contextlib.contextmanager
    def waiting_for(self, url: str) -> Iterator[None]:
        with self._lock:
            self._url = url
        try:
            yield
        finally:
            with self._lock:
                self._url = None

waiting = WaitingState()

class BrowserError(FetchError):
    pass

class CaptchaError(BrowserError):
    pass
