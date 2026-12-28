"""Affiche une page dans un navigateur sans fenêtre, pour les sites chargés par JavaScript.

On utilise le navigateur déjà installé (Edge, Chrome ou Chromium). Chaque requête de la page est
vérifiée comme les autres téléchargements : une page web ne peut pas atteindre le réseau local.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import urljoin

from . import config, guard_proxy, progress
from .fetch import MAX_IMAGE_BYTES, FetchError, check_url, proxy_from_env

if TYPE_CHECKING:
    from playwright.sync_api import Browser, BrowserContext, Page, Playwright, Response, Route

T = TypeVar("T")

MAX_SCROLLS = 300
MAX_SECONDS = 180
MAX_KEPT_BYTES = 150 * 1024 * 1024  # total des images gardées en mémoire
MAX_KEPT_IMAGES = 400
MAX_RELAY_BYTES = 60 * 1024 * 1024  # une réponse plus grosse n'est pas relayée à la page
MAX_REDIRECTS = 6  # redirections suivies (et vérifiées une à une) pour une requête de la page
NAV_TIMEOUT_MS = 45_000  # ouverture de la page
FETCH_TIMEOUT_MS = 30_000  # une requête relayée par le garde
POLL_MS = 500  # attente entre deux contrôles de vérification (captcha)
SCROLL_STEP = 1200  # pixels par défilement
SCROLL_PAUSE_MS = 300
END_CONFIRMATIONS = 3  # défilements consécutifs en bas de page avant de s'arrêter
MAX_LOAD_MORE = 30  # clics sur « voir plus »
SETTLE_MS = 5000
FIRST_SETTLE_MS = 10_000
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

_lock = threading.Lock()  # un seul navigateur à la fois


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


# Chrome installé d'abord : c'est le navigateur que les sites protégés voient le plus souvent.
def _candidates() -> list[dict[str, str]]:
    if custom := config.browser_path():
        return [{"executable_path": custom}]
    found = [{"channel": "chrome"}, {"channel": "msedge"}, {}]
    for name in ("chromium", "chromium-browser", "microsoft-edge", "google-chrome"):
        if path := shutil.which(name):
            found.append({"executable_path": path})
    return found


# Un navigateur piloté par un robot se signale (bandeau « automatisé », navigator.webdriver) :
# on retire ces marques pour qu'il se comporte comme un navigateur ordinaire. La vérification
# du site reste faite par la personne, rien n'est résolu automatiquement.
ANTI_AUTOMATION_ARGS = ["--disable-blink-features=AutomationControlled"]
IGNORED_DEFAULT_ARGS = ["--enable-automation"]
LOCALE = "fr-FR"
TIMEZONE = "Europe/Paris"
HIDE_WEBDRIVER_JS = """() => {
  try { delete Navigator.prototype.webdriver; } catch (e) {}
  if (navigator.webdriver) {
    Object.defineProperty(navigator, 'webdriver', {get: () => undefined, configurable: true});
  }
}"""


def _options(guard: str | None = None) -> dict[str, Any]:
    # Le bac à sable protège le PC des pages visitées ; il est impossible sous le compte root.
    sandbox = not (hasattr(os, "geteuid") and os.geteuid() == 0)
    proxy = config.https_proxy()
    options: dict[str, Any] = {
        "chromium_sandbox": sandbox,
        "ignore_default_args": list(IGNORED_DEFAULT_ARGS),
        "args": list(ANTI_AUTOMATION_ARGS),
    }
    if guard:
        # <-loopback> : Chromium n'évite pas le proxy pour localhost, qui est donc refusé aussi.
        options["proxy"] = {"server": guard, "bypass": "<-loopback>"}
    elif proxy:
        options["proxy"] = {"server": proxy, "bypass": "127.0.0.1,localhost"}
    return options


def _first_browser(start: Callable[..., T], guard: str | None = None) -> T:
    for candidate in _candidates():
        try:
            started = start(**_options(guard), **candidate)
            log.debug("Navigateur démarré : %s", candidate or "Chromium de Playwright")
            return started
        except Exception as exc:  # noqa: BLE001 - on essaie le navigateur suivant
            log.debug("Navigateur %s indisponible : %s", candidate, str(exc).split("\n")[0])
    raise BrowserError(
        "Ce site a besoin d'un navigateur : installez Google Chrome, Microsoft Edge ou Chromium."
    )


def launch(playwright: Playwright) -> Browser:
    return _first_browser(playwright.chromium.launch)


def _keep(images: dict[str, bytes], url: str, body: bytes) -> bool:
    """Garde l'image si les plafonds (taille unitaire, nombre, total) le permettent."""
    if len(body) > MAX_IMAGE_BYTES or (url not in images and len(images) >= MAX_KEPT_IMAGES):
        return False
    total = sum(len(v) for k, v in images.items() if k != url)
    if total + len(body) > MAX_KEPT_BYTES:
        return False
    images[url] = body
    return True


def _guard(route: Route, allow_private: bool, images: dict[str, bytes]) -> None:
    request = route.request
    try:
        if request.resource_type in ("media", "font"):
            return route.abort()
        url = request.url
        for _ in range(MAX_REDIRECTS):
            check_url(url, allow_private)
            response = route.fetch(url=url, max_redirects=0, timeout=FETCH_TIMEOUT_MS)
            location = response.headers.get("location")
            if not (300 <= response.status < 400 and location):
                break
            url = urljoin(url, location)
        else:
            return route.abort()
        body = response.body()
        if len(body) > MAX_RELAY_BYTES:
            log.debug("Réponse trop volumineuse refusée : %s", request.url)
            return route.abort()
        if request.resource_type == "image" and response.status == 200:
            _keep(images, request.url, body)
        route.fulfill(response=response)
    except Exception as exc:  # noqa: BLE001 - adresse refusée, réseau coupé ou page fermée
        log.debug("Requête de la page abandonnée %s : %s", request.url,
                  str(exc).split("\n")[0])
        try:
            route.abort()
        except Exception:  # noqa: BLE001, S110
            pass


@contextlib.contextmanager
def _guard_proxy(allow_private: bool):
    """Proxy de garde pour tout le trafic du navigateur, sauf en mode privé voulu ou derrière
    le proxy de l'utilisateur (c'est lui qui se connecte alors)."""
    if allow_private or proxy_from_env():
        yield None
    else:
        with guard_proxy.running() as address:
            yield address


def _is_challenge(page: Page) -> bool:
    try:
        return bool(CHALLENGE_TITLE.search(page.title()) or page.evaluate(CHALLENGE_JS))
    except Exception:  # la page est en train de changer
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
        except Exception:  # redirection ou rechargement du site : on continue
            if page.is_closed():
                raise
    return True


CLOSED_MESSAGE = re.compile(r"(target|page|context|browser)\b[^\n]*\bclosed", re.IGNORECASE)


def _is_closed(page: Page, exc: Exception) -> bool:
    """Vrai seulement si la page ou le navigateur est réellement fermé."""
    try:
        if page.is_closed():
            return True
    except Exception:  # noqa: BLE001 - le navigateur ne répond plus
        return True
    return bool(CLOSED_MESSAGE.search(str(getattr(exc, "message", exc))))


def _visit(
    playwright: Playwright,
    url: str,
    allow_private: bool,
    images: dict[str, bytes],
    profile: str,
    visible: bool,
    guard: str | None = None,
) -> tuple[BrowserContext, Page, list[Response], int]:
    """Ouvre la page. En mode visible, Chrome fait lui-même ses requêtes (et l'utilisateur voit)."""
    context = _first_browser(
        lambda **options: playwright.chromium.launch_persistent_context(
            profile,
            headless=not visible,
            service_workers="block",
            locale=LOCALE,
            timezone_id=TIMEZONE,
            accept_downloads=False,
            viewport={"width": 1280, "height": 1000 if visible else 1600},
            **options,
        ),
        guard,
    )
    context.add_init_script(f"({HIDE_WEBDRIVER_JS})()")
    received: list[Response] = []
    if visible:

        def check(route: Route) -> None:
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
    response = page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
    status = response.status if response else 200
    log.debug("Navigateur : HTTP %s pour %s", status, url)
    return context, page, received, status


def _keep_images(responses: Iterable[Response], images: dict[str, bytes]) -> None:
    for response in responses:
        try:
            if response.request.resource_type == "image" and response.status == 200:
                _keep(images, response.url, response.body())
        except Exception:  # noqa: BLE001, S112 - image déjà libérée par le navigateur
            continue


def _try_headless(
    playwright: Playwright,
    url: str,
    allow_private: bool,
    images: dict[str, bytes],
    profile: str,
    guard: str | None,
) -> list[str] | None:
    """Lit la page sans fenêtre. None si le site demande une vérification que seul un humain passe."""
    context, page, _, status = _visit(playwright, url, allow_private, images, profile, False, guard)
    try:
        challenged = _is_challenge(page)
        if _passes(page, AUTO_WAIT):
            # Une page d'erreur ne doit pas passer pour une série ou un chapitre.
            if status >= 400 and not challenged:
                raise BrowserError(f"Le site répond par une erreur {status} : {url}")
            return _scroll(page)
        return None
    finally:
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
) -> list[str]:
    """Rouvre la page (en fenêtre si `show`) et attend que l'utilisateur passe la vérification."""
    from playwright.sync_api import Error

    context, page, received, _ = _visit(playwright, url, allow_private, images, profile, show, guard)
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
                if _is_closed(page, exc):
                    raise CaptchaError("Fenêtre fermée avant la fin de la vérification") from exc
                log.warning("Erreur du navigateur pendant la vérification : %s", exc.message)
                raise BrowserError(
                    f"Le navigateur a échoué pendant la vérification : {exc.message[:200]}"
                ) from exc
        log.info("Vérification faite, lecture de la page")
        progress.current.set("browser")
        snapshots = _scroll(page)
        _keep_images(received, images)
        return snapshots
    finally:
        context.close()


def render(
    url: str,
    allow_private: bool = False,
    profile: Path | None = None,
    on_challenge: Callable[[Page], None] | None = None,
    show: bool = True,
) -> tuple[list[str], dict[str, bytes]]:
    """Charge la page et la fait défiler. Retourne (états HTML successifs, images reçues).

    Si le site demande une vérification (captcha), une fenêtre s'ouvre et attend que
    l'utilisateur la fasse lui-même : rien n'est résolu automatiquement.
    """
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as exc:
        raise BrowserError("Playwright n'est pas installé") from exc
    check_url(url, allow_private)
    images: dict[str, bytes] = {}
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
            if (snapshots := _try_headless(playwright, url, allow_private, images, folder, guard)):
                return snapshots, images
            if show and not config.has_display():
                raise CaptchaError("Le site demande une vérification et aucun écran n'est là")
            snapshots = _solve_visible(
                playwright, url, allow_private, images, folder, guard, show, on_challenge
            )
            return snapshots, images
    except Error as exc:
        if CLOSED_MESSAGE.search(exc.message):
            raise CaptchaError("Fenêtre fermée avant la fin de la vérification") from exc
        log.warning("Erreur du navigateur : %s", exc.message.split("\n")[0])
        raise BrowserError(f"Le navigateur n'a pas pu lire la page : {exc.message[:200]}") from exc


def _settle(page: Page, timeout: int = SETTLE_MS) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=timeout)
    except Exception:  # noqa: BLE001, S110 - certaines pages ne sont jamais au repos
        pass


def _scroll(page: Page) -> list[str]:
    """Fait défiler comme un lecteur, pour déclencher les chargements à la demande."""
    _settle(page, FIRST_SETTLE_MS)
    snapshots, bottom, clicks = [page.content()], 0, 0
    deadline = time.monotonic() + MAX_SECONDS
    for _ in range(MAX_SCROLLS):
        page.mouse.wheel(0, SCROLL_STEP)
        page.wait_for_timeout(SCROLL_PAUSE_MS)
        html = page.content()
        if html != snapshots[-1]:
            snapshots.append(html)
        at_end = page.evaluate(
            "scrollY + innerHeight >= document.documentElement.scrollHeight - 5"
        )
        bottom = bottom + 1 if at_end else 0
        if bottom >= END_CONFIRMATIONS:
            more = page.locator("button", has_text=LOAD_MORE)
            if clicks < MAX_LOAD_MORE and more.count() and more.first.is_visible():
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
