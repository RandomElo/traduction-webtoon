"""Reconnaît la page de vérification (captcha) et attend qu'elle passe."""

from __future__ import annotations

import re
import subprocess
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.sync_api import Page


POLL_MS = 500  # attente entre deux contrôles de vérification (captcha)
CHALLENGE_TITLE = re.compile(
    r"just a moment|attention required|verify (that )?you are (a )?human|are you a robot|"
    r"un instant|v[ée]rification de s[ée]curit[ée]|captcha",
    re.IGNORECASE,
)

CHALLENGE_JS = """() => !!document.querySelector(
  'iframe[src*="challenges.cloudflare.com"], iframe[src*="recaptcha"], iframe[src*="hcaptcha"],' +
  '.g-recaptcha, .h-captcha, .cf-turnstile') && document.body.innerText.length < 600"""

def _page_errors() -> type[Exception]:
    """Erreur attendue d'une page en train de changer (import différé : Playwright est lourd)."""
    from playwright.sync_api import Error

    return Error


def _is_challenge(page: Page) -> bool:
    try:
        return bool(CHALLENGE_TITLE.search(page.title()) or page.evaluate(CHALLENGE_JS))
    except _page_errors():  # la page est en train de changer
        if page.is_closed():
            raise
        return True

def _passes(page: Page, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while _is_challenge(page):
        if time.monotonic() > deadline:
            return False
        try:
            page.wait_for_timeout(POLL_MS)
        except _page_errors():  # redirection ou rechargement du site : on continue
            if page.is_closed():
                raise
    return True

CLOSED_MESSAGE = re.compile(r"(target|page|context|browser)\b[^\n]*\bclosed", re.IGNORECASE)

def _is_closed(page: Page, exc: Exception, process: subprocess.Popen | None = None) -> bool:
    """Vrai seulement si la page ou le navigateur est réellement fermé."""
    if process is not None and process.poll() is not None:
        return True
    try:
        if page.is_closed():
            return True
    except Exception:  # noqa: BLE001 - le navigateur ne répond plus
        return True
    return bool(CLOSED_MESSAGE.search(str(getattr(exc, "message", exc))))
