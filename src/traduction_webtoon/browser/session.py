"""Ouvre une page (sans fenêtre, puis avec si une vérification l'exige) et la lit."""

from __future__ import annotations

import logging
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from .. import config, progress
from ..fetch import check_url
from .capture import _Capture, _fill_from_chrome, _keep_images, _report_capture, current_capture
from .challenge import CLOSED_MESSAGE, _is_challenge, _is_closed, _passes
from .chrome import _first_browser, _launch_real_chrome
from .errors import BrowserError, CaptchaError, waiting
from .guard import _guard_proxy, _watch
from .scroll import _scroll
from .series import PageCallback, _read_series

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Page, Playwright

log = logging.getLogger("traduction_webtoon.browser")


NAV_TIMEOUT_MS = 45_000  # ouverture de la page
KIND_CHAPTER = "chapter"  # lecture d'un chapitre : défilement jusqu'à la dernière image
KIND_SERIES = "series"  # page d'une série : on ne lit que la liste des chapitres (pages, « voir plus »)


WINDOW_MEMORY_SECONDS = 1800  # un site qui a exigé une fenêtre n'est plus essayé sans pendant ce temps

_window_hosts: dict[str, float] = {}

def _needs_window(host: str) -> bool:
    stamp = _window_hosts.get(host)
    if stamp is not None and time.monotonic() - stamp > WINDOW_MEMORY_SECONDS:
        del _window_hosts[host]
        return False
    return stamp is not None

AUTO_WAIT = 8  # certaines vérifications passent seules
HUMAN_WAIT = 300

_lock = threading.Lock()  # un seul navigateur à la fois

def _visit(
    playwright: Playwright,
    url: str,
    allow_private: bool,
    images: dict[str, bytes],
    profile: str,
    visible: bool,
    guard: str | None = None,
) -> tuple[BrowserContext, Page, _Capture, int]:
    """Ouvre la page. En mode visible, Chrome fait lui-même ses requêtes (et l'utilisateur voit)."""
    real = _launch_real_chrome(playwright, url, profile, guard) if visible else None
    if real:
        context, page, _ = real
        received = _Capture(images)
        try:
            # Avec le proxy de garde, c'est lui qui contrôle chaque connexion de Chrome (adresses,
            # redirections, WebSocket) et la refuse en la journalisant. L'interception de
            # Playwright (route) fait bloquer Cloudflare : on ne la pose que sans garde.
            if not guard:
                _watch(context, allow_private, images, True)
            context.on("response", received.on_response)  # avant tout chargement de la page
            page.wait_for_load_state("domcontentloaded", timeout=NAV_TIMEOUT_MS)
        except BaseException:
            context.close()
            raise
        return context, page, received, 200
    context = _first_browser(
        lambda **options: playwright.chromium.launch_persistent_context(
            profile,
            headless=not visible,
            service_workers="block",
            accept_downloads=False,
            viewport={"width": 1280, "height": 1000 if visible else 1600},
            **options,
        ),
        guard,
    )
    received = _Capture(images)
    _watch(context, allow_private, images, visible)
    if visible:
        context.on("response", received.on_response)
    page = context.pages[0] if context.pages else context.new_page()
    response = page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
    status = response.status if response else 200
    log.debug("Navigateur : HTTP %s pour %s", status, url)
    return context, page, received, status

def _try_headless(
    playwright: Playwright,
    url: str,
    allow_private: bool,
    images: dict[str, bytes],
    profile: str,
    guard: str | None,
    kind: str = KIND_CHAPTER,
    on_page: PageCallback | None = None,
) -> list[str] | None:
    """Lit la page sans fenêtre. None si le site demande une vérification que seul un humain passe."""
    context, page, received, status = _visit(
        playwright, url, allow_private, images, profile, False, guard)
    capture = received if isinstance(received, _Capture) else None
    token = current_capture.set(capture)
    try:
        challenged = _is_challenge(page)
        if _passes(page, AUTO_WAIT):
            # Une page d'erreur ne doit pas passer pour une série ou un chapitre.
            if status >= 400 and not challenged:
                raise BrowserError(f"Le site répond par une erreur {status} : {url}")
            snapshots = _read(page, kind, on_page)
            if kind == KIND_CHAPTER:
                _report_capture(capture, _fill_from_chrome(context, page, capture))
            return snapshots
        return None
    finally:
        current_capture.reset(token)
        context.close()

def _solve_visible(
    playwright: Playwright,
    url: str,
    allow_private: bool,
    images: dict[str, bytes],
    profile: str,
    guard: str | None,
    show: bool,
    on_challenge: Callable[[Page], None] | None,
    kind: str = KIND_CHAPTER,
    on_page: PageCallback | None = None,
) -> list[str]:
    """Rouvre la page (en fenêtre si `show`) et attend que l'utilisateur passe la vérification."""
    from playwright.sync_api import Error

    opened = time.monotonic()
    context, page, received, _ = _visit(playwright, url, allow_private, images, profile, show, guard)
    log.info("Chrome ouvert en %.1f s", time.monotonic() - opened)
    try:
        with waiting.waiting_for(url):
            log.warning("Vérification demandée par le site, en attente : %s", url)
            progress.current.set("human")
            try:
                if on_challenge:
                    on_challenge(page)
                if not _passes(page, HUMAN_WAIT):
                    raise CaptchaError("La vérification du site n'a pas été faite à temps")
            except Error as exc:
                # Une navigation (redirection, rechargement) n'est pas une fenêtre fermée.
                if _is_closed(page, exc, getattr(context, "process", None)):
                    raise CaptchaError("Fenêtre fermée avant la fin de la vérification") from exc
                log.warning("Erreur du navigateur pendant la vérification : %s", exc.message)
                raise BrowserError(
                    f"Le navigateur a échoué pendant la vérification : {exc.message[:200]}"
                ) from exc
        log.info("Vérification faite en %.1f s, lecture de la page", time.monotonic() - opened)
        progress.current.set("browser")
        capture = received if isinstance(received, _Capture) else None
        token = current_capture.set(capture)
        try:
            snapshots = _read(page, kind, on_page)
        finally:
            current_capture.reset(token)
        _keep_images(received, images)
        if kind == KIND_CHAPTER:
            _report_capture(capture, _fill_from_chrome(context, page, capture))
        return snapshots
    finally:
        context.close()

def render(
    url: str,
    allow_private: bool = False,
    profile: Path | None = None,
    on_challenge: Callable[[Page], None] | None = None,
    show: bool = True,
    kind: str = KIND_CHAPTER,
    blocked: bool = False,
    on_page: PageCallback | None = None,
) -> tuple[list[str], dict[str, bytes]]:
    """Charge la page et la lit. Retourne (états HTML successifs, images reçues).

    `kind` choisit la lecture : « chapter » fait défiler comme un lecteur (images à la demande),
    « series » ne parcourt que la liste des chapitres (pages numérotées, « voir plus »).
    `blocked` : le téléchargement simple vient d'être refusé (403), inutile d'essayer sans fenêtre.
    Si le site demande une vérification (captcha), une fenêtre s'ouvre et attend que
    l'utilisateur la fasse lui-même : rien n'est résolu automatiquement.
    """
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as exc:
        raise BrowserError("Playwright n'est pas installé") from exc
    check_url(url, allow_private)
    images: dict[str, bytes] = {}
    host = urlparse(url).hostname or ""
    progress.current.set("browser")
    try:
        with (
            _lock,
            tempfile.TemporaryDirectory() as temporary,
            sync_playwright() as playwright,
            _guard_proxy(allow_private) as guard,
        ):
            # Profil réservé à l'application (jamais celui de votre Chrome) : garde les cookies.
            folder = str(profile or temporary)
            direct = show and config.has_display() and (blocked or _needs_window(host))
            if direct:
                log.info("Fenêtre nécessaire pour %s (déjà constaté) : pas d'essai sans fenêtre", host)
            else:
                began = time.monotonic()
                snapshots = _try_headless(
                    playwright, url, allow_private, images, folder, guard, kind, on_page
                )
                log.info("Essai sans fenêtre : %s en %.1f s", "réussi" if snapshots else "refusé",
                         time.monotonic() - began)
                if snapshots:
                    _window_hosts.pop(host, None)
                    return snapshots, images
            if show and not config.has_display():
                raise CaptchaError("Le site demande une vérification et aucun écran n'est là")
            if show:
                _window_hosts[host] = time.monotonic()
            snapshots = _solve_visible(
                playwright, url, allow_private, images, folder, guard, show, on_challenge,
                kind, on_page,
            )
            return snapshots, images
    except Error as exc:
        if CLOSED_MESSAGE.search(exc.message):
            raise CaptchaError("Fenêtre fermée avant la fin de la vérification") from exc
        log.warning("Erreur du navigateur : %s", exc.message.split("\n")[0])
        raise BrowserError(f"Le navigateur n'a pas pu lire la page : {exc.message[:200]}") from exc

def _read(page: Page, kind: str, on_page: PageCallback | None = None) -> list[str]:
    if kind == KIND_SERIES:
        return _read_series(page, on_page)
    return _scroll(page)
