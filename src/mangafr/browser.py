"""Affiche une page dans un navigateur sans fenêtre, pour les sites chargés par JavaScript.

On utilise le navigateur déjà installé (Edge, Chrome ou Chromium). Chaque requête de la page est
vérifiée comme les autres téléchargements : une page web ne peut pas atteindre le réseau local.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urljoin

from .fetch import MAX_IMAGE_BYTES, FetchError, check_url

MAX_SCROLLS = 300
MAX_SECONDS = 180
LOAD_MORE = re.compile(
    r"load more|show more|more chapters|voir plus|afficher plus|더보기", re.IGNORECASE
)

log = logging.getLogger(__name__)


AUTO_WAIT = 8  # certaines vérifications passent seules
HUMAN_WAIT = 300
CHALLENGE_TITLE = re.compile(
    r"just a moment|attention required|verify (that )?you are (a )?human|are you a robot|"
    r"un instant|v[ée]rification de s[ée]curit[ée]|captcha",
    re.IGNORECASE,
)
CHALLENGE_JS = """() => !!document.querySelector(
  'iframe[src*="challenges.cloudflare.com"], iframe[src*="recaptcha"], iframe[src*="hcaptcha"],' +
  '.g-recaptcha, .h-captcha, .cf-turnstile') && document.body.innerText.length < 600"""

# Adresse dont la vérification attend l'utilisateur dans la fenêtre ouverte.
waiting_url: str | None = None
_lock = threading.Lock()


class BrowserError(FetchError):
    pass


class CaptchaError(BrowserError):
    pass


def _candidates() -> list[dict]:
    if custom := os.environ.get("MANGAFR_BROWSER"):
        return [{"executable_path": custom}]
    found = [{"channel": "msedge"}, {"channel": "chrome"}, {}]
    for name in ("chromium", "chromium-browser", "microsoft-edge", "google-chrome"):
        if path := shutil.which(name):
            found.append({"executable_path": path})
    return found


def _options() -> dict:
    # Le bac à sable protège le PC des pages visitées ; il est impossible sous le compte root.
    sandbox = not (hasattr(os, "geteuid") and os.geteuid() == 0)
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    options: dict = {"chromium_sandbox": sandbox}
    if proxy:
        options["proxy"] = {"server": proxy, "bypass": "127.0.0.1,localhost"}
    return options


def _first_browser(start):
    for candidate in _candidates():
        try:
            started = start(**_options(), **candidate)
            log.debug("Navigateur démarré : %s", candidate or "Chromium de Playwright")
            return started
        except Exception as exc:  # noqa: BLE001 - on essaie le navigateur suivant
            log.debug("Navigateur %s indisponible : %s", candidate, str(exc).split("\n")[0])
    raise BrowserError(
        "Ce site a besoin d'un navigateur : installez Google Chrome, Microsoft Edge ou Chromium."
    )


def launch(playwright):
    return _first_browser(playwright.chromium.launch)


def _guard(route, allow_private: bool, images: dict[str, bytes]) -> None:
    request = route.request
    try:
        if request.resource_type in ("media", "font"):
            return route.abort()
        url = request.url
        for _ in range(6):
            check_url(url, allow_private)
            response = route.fetch(url=url, max_redirects=0, timeout=30000)
            location = response.headers.get("location")
            if not (300 <= response.status < 400 and location):
                break
            url = urljoin(url, location)
        else:
            return route.abort()
        if request.resource_type == "image" and response.status == 200:
            body = response.body()
            if len(body) <= MAX_IMAGE_BYTES:
                images[request.url] = body
        route.fulfill(response=response)
    except Exception as exc:  # noqa: BLE001 - adresse refusée, réseau coupé ou page fermée
        log.debug("Requête de la page abandonnée %s : %s", request.url,
                  str(exc).split("\n")[0])
        try:
            route.abort()
        except Exception:  # noqa: BLE001, S110
            pass


def _is_challenge(page) -> bool:
    try:
        return bool(CHALLENGE_TITLE.search(page.title()) or page.evaluate(CHALLENGE_JS))
    except Exception:  # la page est en train de changer
        if page.is_closed():
            raise
        return True


def _passes(page, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while _is_challenge(page):
        if time.monotonic() > deadline:
            return False
        page.wait_for_timeout(500)
    return True


def _visit(playwright, url, allow_private, images, profile: str, visible: bool):
    """Ouvre la page. En mode visible, Chrome fait lui-même ses requêtes (et l'utilisateur voit)."""
    context = _first_browser(
        lambda **options: playwright.chromium.launch_persistent_context(
            profile,
            headless=not visible,
            service_workers="block",
            accept_downloads=False,
            viewport={"width": 1280, "height": 1000 if visible else 1600},
            **options,
        )
    )
    received: list = []
    if visible:

        def check(route):
            try:
                check_url(route.request.url, allow_private)
                route.continue_()
            except Exception:  # noqa: BLE001 - adresse refusée
                route.abort()

        context.route("**/*", check)
        context.on("response", received.append)
    else:
        context.route("**/*", lambda route: _guard(route, allow_private, images))
        context.route_web_socket("**/*", lambda socket: socket.close())
    page = context.pages[0] if context.pages else context.new_page()
    response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
    status = response.status if response else 200
    log.debug("Navigateur : HTTP %s pour %s", status, url)
    return context, page, received, status


def _keep_images(responses, images: dict[str, bytes]) -> None:
    for response in responses:
        try:
            if response.request.resource_type == "image" and response.status == 200:
                body = response.body()
                if len(body) <= MAX_IMAGE_BYTES:
                    images[response.url] = body
        except Exception:  # noqa: BLE001, S112 - image déjà libérée par le navigateur
            continue


def render(
    url: str,
    allow_private: bool = False,
    profile: Path | None = None,
    on_challenge=None,
    show: bool = True,
) -> tuple[list[str], dict[str, bytes]]:
    """Charge la page et la fait défiler. Retourne (états HTML successifs, images reçues).

    Si le site demande une vérification (captcha), une fenêtre s'ouvre et attend que
    l'utilisateur la fasse lui-même : rien n'est résolu automatiquement.
    """
    global waiting_url
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as exc:
        raise BrowserError("Playwright n'est pas installé") from exc
    check_url(url, allow_private)
    images: dict[str, bytes] = {}
    try:
        with _lock, tempfile.TemporaryDirectory() as temporary, sync_playwright() as playwright:
            # Profil réservé à l'application (jamais celui de votre Chrome) : garde les cookies.
            folder = str(profile or temporary)
            context, page, _, status = _visit(
                playwright, url, allow_private, images, folder, False
            )
            try:
                challenged = _is_challenge(page)
                if _passes(page, AUTO_WAIT):
                    # Une page d'erreur ne doit pas passer pour une série ou un chapitre.
                    if status >= 400 and not challenged:
                        raise BrowserError(f"Le site répond par une erreur {status} : {url}")
                    return _scroll(page), images
            finally:
                context.close()
            no_screen = sys.platform.startswith("linux") and not (
                os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
            )
            if show and no_screen:
                raise CaptchaError("Le site demande une vérification et aucun écran n'est là")
            context, page, received, _ = _visit(
                playwright, url, allow_private, images, folder, show
            )
            try:
                waiting_url = url
                log.warning("Vérification demandée par le site, en attente : %s", url)
                if on_challenge:
                    on_challenge(page)
                if not _passes(page, HUMAN_WAIT):
                    raise CaptchaError("La vérification du site n'a pas été faite à temps")
                waiting_url = None
                log.info("Vérification faite, lecture de la page")
                snapshots = _scroll(page)
                _keep_images(received, images)
                return snapshots, images
            finally:
                waiting_url = None
                context.close()
    except Error as exc:
        if waiting_url or "closed" in exc.message:
            raise CaptchaError("Fenêtre fermée avant la fin de la vérification") from exc
        raise BrowserError(f"Le navigateur n'a pas pu lire la page : {exc.message[:200]}") from exc


def _settle(page, timeout=5000) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=timeout)
    except Exception:  # noqa: BLE001, S110 - certaines pages ne sont jamais au repos
        pass


def _scroll(page) -> list[str]:
    """Fait défiler comme un lecteur, pour déclencher les chargements à la demande."""
    _settle(page, 10000)
    snapshots, bottom, clicks = [page.content()], 0, 0
    deadline = time.monotonic() + MAX_SECONDS
    for _ in range(MAX_SCROLLS):
        page.mouse.wheel(0, 1200)
        page.wait_for_timeout(300)
        html = page.content()
        if html != snapshots[-1]:
            snapshots.append(html)
        at_end = page.evaluate(
            "scrollY + innerHeight >= document.documentElement.scrollHeight - 5"
        )
        bottom = bottom + 1 if at_end else 0
        if bottom >= 3:
            more = page.locator("button", has_text=LOAD_MORE)
            if clicks < 30 and more.count() and more.first.is_visible():
                more.first.click()
                clicks, bottom = clicks + 1, 0
                _settle(page)
                continue
            break
        if time.monotonic() > deadline:
            break
    _settle(page)
    snapshots.append(page.content())
    return snapshots
