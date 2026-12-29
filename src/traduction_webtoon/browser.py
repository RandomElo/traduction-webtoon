"""Affiche une page dans un navigateur sans fenêtre, pour les sites chargés par JavaScript.

On utilise le navigateur déjà installé (Edge, Chrome ou Chromium). Chaque requête de la page est
vérifiée comme les autres téléchargements : une page web ne peut pas atteindre le réseau local.
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import unquote, urljoin, urlparse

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
SCROLL_PAUSE_MS = 50  # puis on attend aussi que les images proches de l'écran se chargent
END_CONFIRMATIONS = 3  # défilements consécutifs en bas de page avant de s'arrêter
MAX_LOAD_MORE = 30  # clics sur « voir plus »
SETTLE_MS = 5000
FIRST_SETTLE_MS = 10_000
LOAD_MORE = re.compile(
    r"load more|show more|more chapters|voir plus|afficher plus|더보기", re.IGNORECASE
)

KIND_CHAPTER = "chapter"  # lecture d'un chapitre : défilement jusqu'à la dernière image
KIND_SERIES = "series"  # page d'une série : on ne lit que la liste des chapitres (pages, « voir plus »)
PageCallback = Callable[[int, int | None, str], None]  # (n° de page lue, total ou None, HTML)

WINDOW_MEMORY_SECONDS = 1800  # un site qui a exigé une fenêtre n'est plus essayé sans pendant ce temps
_window_hosts: dict[str, float] = {}

log = logging.getLogger(__name__)


def _needs_window(host: str) -> bool:
    stamp = _window_hosts.get(host)
    if stamp is not None and time.monotonic() - stamp > WINDOW_MEMORY_SECONDS:
        del _window_hosts[host]
        return False
    return stamp is not None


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


# Un navigateur piloté par un robot se signale (bandeau « automatisé ») : on retire ces marques.
# Mesuré sur un site protégé par Cloudflare : ces deux drapeaux suffisent, alors que forcer la langue,
# le fuseau ou masquer navigator.webdriver le fait bloquer. La vérification reste faite par la personne.
ANTI_AUTOMATION_ARGS = ["--disable-blink-features=AutomationControlled"]
IGNORED_DEFAULT_ARGS = ["--enable-automation"]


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


REAL_CHROME_NAMES = (
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge",
)
CDP_WAIT_SECONDS = 20
CDP_TERMINATE_SECONDS = 5


def _real_chrome_path() -> str | None:
    if custom := config.browser_path():
        return shutil.which(custom)
    for name in REAL_CHROME_NAMES:
        if path := shutil.which(name):
            return path
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _chrome_command(chrome: str, port: int, profile: str, guard: str | None, url: str) -> list[str]:
    """Chrome lancé comme un programme ordinaire : aucun drapeau d'automatisation, que le port CDP local."""
    command = [
        chrome,
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={profile}",
    ]
    if guard:
        command += [f"--proxy-server={guard}", "--proxy-bypass-list=<-loopback>"]
    elif proxy := config.https_proxy():
        command += [f"--proxy-server={proxy}", "--proxy-bypass-list=127.0.0.1,localhost"]
    command += ["--no-first-run", "--no-default-browser-check", "--window-size=1280,1000", url]
    return command


def _stop_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(CDP_TERMINATE_SECONDS)
    except Exception:  # noqa: BLE001 - ne répond pas : on force
        process.kill()
        with contextlib.suppress(Exception):
            process.wait(CDP_TERMINATE_SECONDS)


class _RealChrome:
    """Contexte Playwright relié à un Chrome ordinaire ; `close()` ferme aussi sa fenêtre."""

    def __init__(self, context: Any, browser: Any, process: subprocess.Popen) -> None:
        self._context, self._browser, self.process = context, browser, process

    def __getattr__(self, name: str) -> Any:
        return getattr(self._context, name)

    def close(self) -> None:
        try:
            with contextlib.suppress(Exception):
                self._browser.close()
        finally:
            _stop_process(self.process)


def _launch_real_chrome(playwright: Playwright, url: str, profile: str, guard: str | None):
    """Démarre le Chrome installé sans drapeau d'automatisation puis s'y relie par CDP.

    Retourne (contexte, page, fermeture), ou None s'il n'y a pas de Chrome ou si le démarrage échoue
    (l'appelant retombe alors sur le lancement par Playwright)."""
    chrome = _real_chrome_path()
    if not chrome:
        return None
    port = _free_port()
    try:
        process = subprocess.Popen(
            _chrome_command(chrome, port, profile, guard, url),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        log.debug("Chrome ne démarre pas : %s", exc)
        return None
    browser = None
    try:
        deadline = time.monotonic() + CDP_WAIT_SECONDS
        while browser is None:
            try:
                browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            except Exception as exc:  # pas encore prêt
                if process.poll() is not None or time.monotonic() > deadline:
                    raise
                log.debug("CDP pas prêt : %s", str(exc).split("\n")[0])
                time.sleep(0.5)
        context = browser.contexts[0]
        page = context.pages[0] if context.pages else context.new_page()
    except BaseException as exc:
        log.debug("Connexion à Chrome impossible : %s", str(exc).split("\n")[0])
        if browser is not None:
            with contextlib.suppress(Exception):
                browser.close()
        _stop_process(process)
        if isinstance(exc, Exception):
            return None
        raise
    real = _RealChrome(context, browser, process)
    return real, page, real.close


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


IMAGE_KEY_MIN_PATH = 12  # « /logo.png » est trop banal pour désigner une image précise


def image_key(url: str) -> str:
    """Clé de correspondance tolérante : le chemin (avec le nom du fichier), sans domaine ni
    paramètres. Certains CDN changent de sous-domaine d'un chargement à l'autre (8pl.xxx.site)."""
    path = unquote(urlparse(url).path)
    return path if len(path) >= IMAGE_KEY_MIN_PATH else url


def find_image(images: dict[str, Any], url: str) -> str | None:
    """Clé de `images` qui désigne la même image que `url` (adresse exacte, sinon même chemin)."""
    if url in images:
        return url
    key = image_key(url)
    if key == url:
        return None
    return next((u for u in images if image_key(u) == key), None)


class _Capture(list):
    """Écoute des réponses d'images du navigateur : posée avant le chargement de la page, elle lit
    le corps de chaque image dès sa réponse (le navigateur peut le libérer ensuite).

    C'est aussi une liste des réponses d'images, pour la relecture finale (`_keep_images`)."""

    def __init__(self, images: dict[str, bytes]) -> None:
        super().__init__()
        self.images = images
        self.seen: set[str] = set()  # adresses d'images vues passer sur le réseau
        self.wanted: dict[str, None] = {}  # adresses d'images du DOM, dans l'ordre de la page
        self.late: list[Any] = []  # réponses dont le corps n'était pas encore lisible
        self.started = time.monotonic()

    def on_response(self, response: Any) -> None:
        try:
            if response.request.resource_type != "image" or response.status != 200:
                return
            url = response.url
        except Exception:  # noqa: BLE001 - page fermée
            return
        self.append(response)
        self.seen.add(url)
        if not self._read(response):
            self.late.append(response)

    def _read(self, response: Any) -> bool:
        try:
            body = response.body()
        except Exception:  # noqa: BLE001 - réponse pas finie, ou déjà libérée
            return False
        _keep(self.images, response.url, body)
        return True

    def drain(self) -> None:
        """Relit les corps qui n'étaient pas prêts à la réponse (appelé entre deux pas)."""
        if self.late:
            self.late = [r for r in self.late if r.url not in self.images and not self._read(r)]

    def see(self, urls: Iterable[str]) -> None:
        for url in urls:
            if url and not url.startswith("data:"):
                self.wanted.setdefault(url, None)

    def covers(self, urls: Iterable[str]) -> bool:
        """Toutes ces images sont déjà gardées (ou vues sur le réseau, corps à relire)."""
        return all(find_image(self.images, u) or u in self.seen for u in urls
                   if u and not u.startswith("data:"))

    def missing(self) -> list[str]:
        return [u for u in self.wanted if find_image(self.images, u) is None]


current_capture: contextvars.ContextVar[_Capture | None] = contextvars.ContextVar(
    "current_capture", default=None)


def _resource_images(node: dict) -> list[tuple[str, str]]:
    """(frame, adresse) des images connues de Chrome dans l'arbre de ressources."""
    found = [(node["frame"]["id"], r["url"]) for r in node.get("resources", [])
             if r.get("type") == "Image" and r.get("url")]
    for child in node.get("childFrames", []):
        found += _resource_images(child)
    return found


def _fill_from_chrome(context: Any, page: Any, capture: _Capture | None) -> int:
    """Demande à Chrome lui-même les images vues dans la page mais pas gardées : son cache les a
    déjà (`Page.getResourceContent`). Aucune requête de plus, aucune route : le proxy de garde
    reste seul maître des connexions. Retourne le nombre d'images récupérées."""
    if capture is None or not capture.missing():
        return 0
    cdp = None
    got = 0
    try:
        cdp = context.new_cdp_session(page)
        cdp.send("Page.enable")
        known = _resource_images(cdp.send("Page.getResourceTree")["frameTree"])
        for url in capture.missing():
            hit = next(((f, u) for f, u in known if u == url), None) or next(
                ((f, u) for f, u in known if image_key(u) == image_key(url)), None)
            if hit is None:
                continue
            try:
                result = cdp.send("Page.getResourceContent", {"frameId": hit[0], "url": hit[1]})
                body = (base64.b64decode(result["content"]) if result.get("base64Encoded")
                        else result["content"].encode())
            except Exception:  # noqa: BLE001, S112 - plus dans le cache de Chrome
                continue
            if body and _keep(capture.images, url, body):
                got += 1
    except Exception as exc:  # noqa: BLE001 - pas de CDP (autre navigateur) ou page fermée
        log.debug("Images demandées à Chrome : %s", str(exc).split("\n")[0])
    finally:
        if cdp is not None:
            with contextlib.suppress(Exception):
                cdp.detach()
    return got


def _report_capture(capture: _Capture | None, from_chrome: int) -> None:
    if capture is None:
        return
    left = len(capture.missing())
    log.info("Images : %d capturée(s), %d demandée(s) à Chrome, %d manquante(s), %d vue(s) en %.1f s",
             len(capture.images), from_chrome, left, len(capture.wanted),
             time.monotonic() - capture.started)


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


def _watch(context: Any, allow_private: bool, images: dict[str, bytes], visible: bool) -> None:
    """Pose les vérifications de chaque requête de la page (et refuse les WebSocket)."""
    if visible:

        def check(route: Route) -> None:
            try:
                check_url(route.request.url, allow_private)
                route.continue_()
            except Exception:  # noqa: BLE001 - adresse refusée
                route.abort()

        context.route("**/*", check)
    else:
        context.route("**/*", lambda route: _guard(route, allow_private, images))
    context.route_web_socket("**/*", lambda socket: socket.close())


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


def _keep_images(responses: Iterable[Response], images: dict[str, bytes]) -> None:
    for response in responses:
        try:
            if (response.request.resource_type == "image" and response.status == 200
                    and response.url not in images):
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


def _settle(page: Page, timeout: int = SETTLE_MS) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=timeout)
    except Exception:  # noqa: BLE001, S110 - certaines pages ne sont jamais au repos
        pass


# Certains lecteurs (long ruban à la demande) défilent dans un conteneur, pas dans la page :
# on suit le plus grand élément défilable (retenu d'un pas à l'autre : le parcours de tout le DOM
# est ce qui coûte cher), à défaut la page elle-même.
_SCROLLER_JS = """(() => {
  let el = window.__traductionWebtoonScroller;
  if (el && el.isConnected && el.scrollHeight > el.clientHeight + 50) return el;
  const found = [...document.querySelectorAll('*')].filter(e =>
    e.scrollHeight > e.clientHeight + 50 && ['auto', 'scroll'].includes(getComputedStyle(e).overflowY));
  found.sort((a, b) => (b.scrollHeight - b.clientHeight) - (a.scrollHeight - a.clientHeight));
  el = found[0] || null;
  window.__traductionWebtoonScroller = el;
  return el;
})()"""

SCROLL_INNER_JS = "(step) => { const el = " + _SCROLLER_JS + "; if (!el) return false; " \
    "el.scrollBy({top: step, behavior: 'instant'}); return true; }"

# État léger, à chaque pas, à la place d'un instantané complet de la page :
# images présentes (adresse et attributs qui servent à écarter les publicités), images pas encore
# chargées près de l'écran, hauteur visible et fin de défilement atteinte ou non.
STATE_JS = "() => { const el = " + _SCROLLER_JS + """;
  const ih = innerHeight;
  const imgs = [...document.images];
  const pending = imgs.filter(i => {
    if (i.complete) return false;
    const r = i.getBoundingClientRect();
    return r.bottom > -ih && r.top < 2 * ih;
  }).length;
  const loaded = imgs.filter(i => i.complete && i.naturalWidth > 0).length;
  const end = el ? el.scrollTop + el.clientHeight >= el.scrollHeight - 5
                 : scrollY + innerHeight >= document.documentElement.scrollHeight - 5;
  return {
    imgs: imgs.map(i => [i.currentSrc || i.src, i.className || '', i.alt || '', i.id || '',
                         i.getAttribute('width') || '']),
    pending, loaded, end, height: el ? el.clientHeight : ih,
  };
}"""

SCROLL_VIEWPORTS = 2  # hauteurs d'écran par défilement
MIN_STEP = 600
SNAPSHOT_EVERY = 20  # un vrai instantané de la page tous les N pas
LOAD_POLL_MS = 50
END_QUIET_S = 1.5  # en bas, aucune nouvelle image depuis ce délai avant de s'arrêter
LOAD_WAIT_MS = 2000  # attente maximale d'images en cours de chargement, à chaque pas


def _synthetic_snapshot(images: dict[str, tuple[str, ...]]) -> str:
    """Page minimale qui ne contient que les images vues pendant le défilement."""
    tags = []
    for url, (cls, alt, ident, width) in images.items():
        attrs = {"src": url, "class": cls, "alt": alt, "id": ident, "width": width}
        shown = " ".join(f'{k}="{escape(v, quote=True)}"' for k, v in attrs.items() if v)
        tags.append(f"<img {shown}>")
    return "<html><body>" + "".join(tags) + "</body></html>"


def _read_state(page: Page, images: dict[str, tuple[str, ...]]) -> dict:
    state = page.evaluate(STATE_JS)
    for url, *attrs in state["imgs"]:
        if url and not url.startswith("data:"):
            images.setdefault(url, tuple(attrs))
    if capture := current_capture.get():
        capture.see(url for url, *_ in state["imgs"])
        capture.drain()
    return state


EARLY_MIN_IMAGES = 5  # moins d'images que cela : la liste n'est pas assez sûre pour s'arrêter
EARLY_STABLE = 2  # relevés de suite avec la même liste d'images, tout chargé


def _list_complete(state: dict, capture: _Capture | None) -> bool:
    """Le DOM donne la liste des images du chapitre et tout est déjà là (chargé dans la page, ou
    reçu sur le réseau) : défiler plus bas n'apporterait rien."""
    count = len(state["imgs"])
    if count < EARLY_MIN_IMAGES or state["pending"]:
        return False
    if state["loaded"] >= count:
        return True
    return bool(capture and capture.covers(url for url, *_ in state["imgs"]))


# Images du DOM pas (encore) chargées en vraie taille : les chargements à la demande ne partent que
# pour ce qui passe à l'écran, et un pas de défilement de plusieurs écrans en saute.
UNLOADED_JS = ("() => [...document.images].map((im, i) => [i, im.complete && im.naturalWidth >= "
               "%d]).filter(x => !x[1]).map(x => x[0])")
VISIT_JS = ("(i) => { const im = document.images[i]; if (!im) return false; "
            "im.scrollIntoView({block: 'center', behavior: 'instant'}); return true; }")
LOADED_JS = "(i) => { const im = document.images[i]; return !im || (im.complete && im.naturalWidth >= %d); }"
# Bouton « Tap to retry » que certains lecteurs affichent à la place d'une image en échec.
RETRY_JS = """() => {
  const re = /^\\s*(tap to retry|click to retry|retry|reload|réessayer)\\s*$/i;
  let n = 0;
  for (const el of document.querySelectorAll('button, a, div, span, p')) {
    if (el.children.length === 0 && re.test(el.textContent || '')) { el.click(); n++; }
  }
  return n;
}"""
SWEEP_ROUNDS = 3  # passes finales au plus tant qu'il reste des images en échec
SWEEP_MIN_WIDTH = 100
SWEEP_MAX = 400  # images visitées au plus
SWEEP_WAIT_MS = 2500  # attente maximale de chaque image
SWEEP_SECONDS = 120


def _sweep(page: Page, images: dict[str, tuple[str, ...]]) -> int:
    """Passe finale : va voir une à une les images que le défilement a laissées non chargées,
    et appuie sur « Tap to retry » quand le site propose de recommencer.

    Retourne le nombre d'images encore absentes à la fin."""
    try:
        todo = page.evaluate(UNLOADED_JS % SWEEP_MIN_WIDTH)
    except Exception:  # noqa: BLE001 - page fermée ou navigation : rien à compléter
        return 0
    if not isinstance(todo, list):
        return 0
    log.debug("Défilement terminé : %d image(s) de la page pas encore chargée(s) sur %d vue(s)",
              len(todo), len(images))
    deadline = time.monotonic() + SWEEP_SECONDS
    visited = 0
    for index in todo[:SWEEP_MAX]:
        if time.monotonic() > deadline:
            break
        try:
            if not page.evaluate(VISIT_JS, index):
                continue
            visited += 1
            waited = 0
            while waited < SWEEP_WAIT_MS and not page.evaluate(LOADED_JS % SWEEP_MIN_WIDTH, index):
                page.wait_for_timeout(LOAD_POLL_MS * 2)
                waited += LOAD_POLL_MS * 2
            if not page.evaluate(LOADED_JS % SWEEP_MIN_WIDTH, index) and page.evaluate(RETRY_JS):
                log.debug("Image %d en échec : nouvel essai demandé au site", index)
                waited = 0
                while waited < SWEEP_WAIT_MS and not page.evaluate(
                        LOADED_JS % SWEEP_MIN_WIDTH, index):
                    page.wait_for_timeout(LOAD_POLL_MS * 2)
                    waited += LOAD_POLL_MS * 2
            _read_state(page, images)
        except Exception:  # noqa: BLE001 - la page a changé sous nos pieds
            break
    if visited:
        log.debug("Passe finale : %d image(s) visitée(s), %d vue(s) au total", visited, len(images))
    try:
        left = page.evaluate(UNLOADED_JS % SWEEP_MIN_WIDTH)
    except Exception:  # noqa: BLE001
        return 0
    return len(left) if isinstance(left, list) else 0


def _scroll(page: Page) -> list[str]:
    """Fait défiler comme un lecteur, pour déclencher les chargements à la demande.

    Un instantané complet de la page coûte cher sur un long chapitre : on suit les images par un
    petit script à chaque pas, et on ne prend un vrai instantané qu'au début, de temps en temps
    et à la fin. Un instantané synthétique reprend toutes les images vues."""
    _settle(page, FIRST_SETTLE_MS)
    snapshots, bottom, clicks = [page.content()], 0, 0
    images: dict[str, tuple[str, ...]] = {}
    state = _read_state(page, images)
    deadline = time.monotonic() + MAX_SECONDS
    last_growth, known = time.monotonic(), (len(images), state["loaded"])
    size = page.viewport_size or {"width": 1280, "height": 1000}
    # La molette agit sur ce qui est sous le pointeur : au centre, on atteint le lecteur du site.
    page.mouse.move(size["width"] / 2, size["height"] / 2)
    back = False  # pas en arrière : en bas, remonter puis redescendre refait partir les « scroll »
    capture, began, early, stable, last_list = current_capture.get(), time.monotonic(), False, 0, None
    for count in range(1, MAX_SCROLLS + 1):
        step = max(int(state["height"] * SCROLL_VIEWPORTS), MIN_STEP)
        if back:
            step = -max(int(state["height"] / 2), MIN_STEP // 2)
        # Un lecteur qui défile dans son propre conteneur ignore la molette de Chrome piloté :
        # on le fait défiler directement ; sinon, molette comme avant.
        if not page.evaluate(SCROLL_INNER_JS, step):
            page.mouse.wheel(0, step)
        page.wait_for_timeout(SCROLL_PAUSE_MS)
        seen = len(state["imgs"])
        state, waited = _read_state(page, images), 0
        # Tant que des images près de l'écran se chargent (ou apparaissent), on attend un peu.
        while waited < LOAD_WAIT_MS and (state["pending"] or len(state["imgs"]) != seen):
            seen = len(state["imgs"])
            page.wait_for_timeout(LOAD_POLL_MS)
            waited += LOAD_POLL_MS
            state = _read_state(page, images)
        if count % SNAPSHOT_EVERY == 0:
            html = page.content()
            if html != snapshots[-1]:
                snapshots.append(html)
        progress_now = (len(images), state["loaded"])
        if progress_now != known or state["pending"]:
            last_growth, known = time.monotonic(), progress_now
        # Liste complète déjà connue (même nombre sur 2 relevés, tout reçu) : pas besoin d'aller
        # jusqu'en bas. Le défilement jusqu'au bout reste le secours dans tous les autres cas.
        signature = (len(state["imgs"]), state["loaded"], len(capture.seen) if capture else 0)
        stable = stable + 1 if signature == last_list and _list_complete(state, capture) else 0
        last_list = signature
        if stable >= EARLY_STABLE - 1 and not state["end"] and not back:
            early = True
            break
        if back:
            back = False
        else:
            bottom = bottom + 1 if state["end"] else 0
            back = bool(bottom)
        # Le site ajoute ses images au fil de l'eau : en bas, on attend qu'il ait fini.
        if bottom >= END_CONFIRMATIONS and time.monotonic() - last_growth >= END_QUIET_S:
            more = page.locator("button", has_text=LOAD_MORE)
            if clicks < MAX_LOAD_MORE and more.count() and more.first.is_visible():
                more.first.click()
                clicks, bottom = clicks + 1, 0
                _settle(page)
                last_growth = time.monotonic()
                continue
            break
        if time.monotonic() > deadline:
            break
    log.debug("Défilement : %d pas en %.1f s%s, %d image(s) vue(s)", count, time.monotonic() - began,
              " (liste complète, arrêt anticipé)" if early else "", len(images))
    for _ in range(0 if early and capture and capture.covers(images) else SWEEP_ROUNDS):
        # une image en échec peut réussir au deuxième ou troisième essai
        if not _sweep(page, images):
            break
    _settle(page)
    _read_state(page, images)
    if images:
        snapshots.append(_synthetic_snapshot(images))
    snapshots.append(page.content())
    return snapshots


# --- Page d'une série : lire la liste des chapitres, pas la défiler comme un chapitre -----------

LIST_WAIT_S = 8.0  # attente maximale que la liste s'affiche (chargée après la page)
LIST_STABLE_S = 0.3  # liens de chapitres inchangés depuis ce délai : la liste est là
LIST_BARE_STABLE_S = 4.0  # sans aucun lien qui ressemble à un chapitre : on patiente plus
LIST_POLL_MS = 100
PAGER_SECONDS = 60  # parcours des pages numérotées : borné par le nombre de pages, pas par le temps
PAGER_CHANGE_S = 3.0  # attente du changement de liste après un clic
PAGER_GRACE_S = 1.5  # liste sans pager à l'instant : on lui laisse ce délai pour apparaître
PAGER_NO_NEWS = 2  # pages de suite sans nouveau lien : on arrête
FALLBACK_SECONDS = 8  # liste sans pages numérotées : budget dur
FALLBACK_NO_NEWS = 2  # pas de suite sans nouveau lien
FALLBACK_WAIT_MS = 600  # attente maximale de nouveaux liens après un pas
FALLBACK_SNAPSHOTS = 40

# Signature de la liste : nombre de liens et empreinte de leurs adresses, plus la présence d'un pager.
LIST_STATE_JS = """() => {
  let h = 0;
  const links = [...document.links].map(a => a.href);
  for (const s of links) for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) | 0;
  const labelled = [...document.links].filter(a =>
    /\\b(chapitre|chapter|chap|episode|ep|ch)[\\s_.\\-/#:=]*\\d/i.test(a.pathname.split('/').pop() + ' ' + a.innerText)).length;
  return {sig: links.length + ':' + h, count: links.length, labelled};
}"""
LIST_LINKS_JS = "() => [...document.links].map(a => a.href)"

# Pages numérotées : trouve le pager (nav « Pagination » ou classe pager), la page courante, et sait
# cliquer « suivante » ou « première ». Le clic est fait par le script (un bandeau publicitaire
# peut recouvrir les boutons et capter un vrai clic).
PAGER_JS = """(action) => {
  const hint = e => (e.getAttribute('aria-label') || '') + ' ' + (typeof e.className === 'string' ? e.className : '');
  const roots = [...document.querySelectorAll('nav, ul, ol, div, section')]
    .filter(e => /pagina|pager|page-numbers|page-nav/i.test(hint(e)));
  const num = e => { const t = (e.innerText || '').trim(); return /^\\d{1,4}$/.test(t) ? +t : null; };
  const active = e => {
    if (e.getAttribute('aria-current') && e.getAttribute('aria-current') !== 'false') return true;
    if (e.getAttribute('aria-selected') === 'true') return true;
    const own = (typeof e.className === 'string' ? e.className : '') + ' ' + (e.parentElement && typeof e.parentElement.className === 'string' ? e.parentElement.className : '');
    return /(^|[\\s_-])(active|current|selected|is-on)([\\s_-]|$)/i.test(own);
  };
  const dead = e => e.disabled || e.getAttribute('aria-disabled') === 'true' || /disabled/i.test(typeof e.className === 'string' ? e.className : '');
  let best = null;
  for (const root of roots) {
    let items = [...root.querySelectorAll('a, button, [role=button]')];
    if (!items.length) items = [...root.querySelectorAll('li')];
    const numbered = items.filter(i => num(i) !== null);
    if (numbered.length >= 2 && (!best || root.contains(best.root))) best = {root, items, numbered};
  }
  if (!best) return null;
  const {items, numbered} = best;
  const cur = numbered.find(active);
  const current = cur ? num(cur) : null;
  const total = Math.max(...numbered.map(num));
  const nextish = items.find(i => !dead(i) && num(i) === null &&
    /next|suivant|siguiente|›|»|→|^>$/i.test((i.getAttribute('aria-label') || '') + ' ' + (i.getAttribute('rel') || '') + ' ' + (i.getAttribute('title') || '') + ' ' + (i.innerText || '')));
  const byNumber = current !== null ? numbered.find(i => num(i) === current + 1 && !dead(i)) : null;
  const next = byNumber || (current !== null ? nextish : null);
  const first = current !== null && current > 1 ? numbered.find(i => num(i) === 1) : null;
  if (action === 'next' && next) { next.click(); return {clicked: true}; }
  if (action === 'first' && first) { first.click(); return {clicked: true}; }
  return {current, total, hasNext: !!next, hasFirst: !!first};
}"""

# Liste sans pages numérotées : bouton « voir plus » à cliquer, sinon bas du conteneur à atteindre.
MORE_JS = """(pattern) => {
  const re = new RegExp(pattern, 'i');
  const b = [...document.querySelectorAll('button, a[role=button]')].find(e =>
    re.test(e.innerText || '') && !e.disabled && e.getClientRects().length);
  if (!b) return false;
  b.click();
  return true;
}"""
BOTTOM_JS = "() => { const el = " + _SCROLLER_JS + """;
  if (el) el.scrollTo(0, el.scrollHeight); else scrollTo(0, document.documentElement.scrollHeight);
  return true; }"""


def _list_state(page: Page) -> dict:
    return page.evaluate(LIST_STATE_JS)


def _wait_list(page: Page) -> float:
    """Attend que la liste soit affichée : liens de chapitres (ou pager) présents et inchangés."""
    start = time.monotonic()
    last, since, seen_at = None, start, {}
    while time.monotonic() - start < LIST_WAIT_S:
        try:
            state = _list_state(page)
            if state["sig"] != last:
                last, since = state["sig"], time.monotonic()
            quiet = time.monotonic() - since
            if state["labelled"] and "first" not in seen_at:
                seen_at["first"] = time.monotonic() - start
                log.debug("Liste : premiers liens de chapitres après %.1f s (%d lien(s))",
                          seen_at["first"], state["labelled"])
            if state["labelled"] and (quiet >= LIST_STABLE_S or page.evaluate(PAGER_JS, "info")):
                break
            if quiet >= LIST_BARE_STABLE_S:
                break
        except Exception:  # navigation en cours
            if page.is_closed():
                raise
            last, since = None, time.monotonic()
        page.wait_for_timeout(LIST_POLL_MS)
    return time.monotonic() - start


def _wait_change(page: Page, before: str, seconds: float) -> bool:
    """Attend que la liste change puis se stabilise ; False si elle reste identique."""
    deadline = time.monotonic() + seconds
    changed: str | None = None
    while time.monotonic() < deadline:
        try:
            sig = _list_state(page)["sig"]
        except Exception:
            if page.is_closed():
                raise
            sig = None
        if sig is not None and sig != before:
            if sig == changed:
                return True
            changed = sig
        page.wait_for_timeout(LIST_POLL_MS // 2)
    return changed is not None


def _wait_page(page: Page, before: str, expected: int | None, seconds: float) -> dict | None:
    """Après un clic de pager : attend la page `expected` (si connue) avec une liste différente de
    `before` et inchangée sur deux contrôles. Retourne l'état du pager, ou None au délai."""
    deadline = time.monotonic() + seconds
    previous = None
    while time.monotonic() < deadline:
        try:
            sig = _list_state(page)["sig"]
            info = page.evaluate(PAGER_JS, "info")
        except Exception:  # navigation en cours
            if page.is_closed():
                raise
            sig, info = None, None
        if sig and sig != before and info and (expected is None or info["current"] == expected):
            if sig == previous:
                return info
            previous = sig
        page.wait_for_timeout(LIST_POLL_MS // 2)
    return None


def _read_series(page: Page, on_page: PageCallback | None = None) -> list[str]:
    """Lit la liste des chapitres d'une série : un instantané par page de la liste.

    Pages numérotées : on clique « suivante » (par le script) jusqu'à la dernière, ou jusqu'à
    deux pages de suite sans nouveau lien. Sinon : « voir plus » et bas du conteneur, avec un
    budget dur. Aucun délai d'attente de fin de défilement : on s'arrête dès qu'il n'y a plus rien."""
    started = time.monotonic()
    waited = _wait_list(page)
    snapshots: list[str] = []
    seen: set[str] = set()
    state = {"news": 0}

    def take(total: int | None) -> int:
        html = page.content()
        links = page.evaluate(LIST_LINKS_JS)
        new = len(set(links) - seen)
        seen.update(links)
        state["news"] = 0 if new else state["news"] + 1
        snapshots.append(html)
        if on_page:
            on_page(len(snapshots), total, html)
        return new

    pager = page.evaluate(PAGER_JS, "info")
    grace = time.monotonic() + PAGER_GRACE_S
    while not pager and time.monotonic() < grace:  # le pager arrive parfois après les premiers liens
        page.wait_for_timeout(LIST_POLL_MS)
        pager = page.evaluate(PAGER_JS, "info")
    if pager and pager.get("current") is not None:
        if pager.get("hasFirst"):  # page ouverte au milieu de la liste : on repart de la première
            before = _list_state(page)["sig"]
            page.evaluate(PAGER_JS, "first")
            pager = _wait_page(page, before, 1, PAGER_CHANGE_S) or pager
        deadline = started + PAGER_SECONDS
        while True:
            take(pager.get("total"))
            log.debug("Liste : page %s / %s, %d lien(s) vu(s)", pager.get("current"),
                      pager.get("total"), len(seen))
            if state["news"] >= PAGER_NO_NEWS or time.monotonic() > deadline:
                break
            if not pager.get("hasNext") or len(snapshots) >= MAX_SCROLLS:
                break
            before = _list_state(page)["sig"]
            page.evaluate(PAGER_JS, "next")
            if not (pager := _wait_page(page, before, pager["current"] + 1, PAGER_CHANGE_S)):
                break
        mode = f"{len(snapshots)} page(s)"
    else:
        _read_unpaged(page, take, started)
        mode = f"{len(snapshots)} état(s), sans pages numérotées"
    log.info("Liste des chapitres lue en %.1f s (attente de la liste %.1f s) : %s, %d lien(s)",
             time.monotonic() - started, waited, mode, len(seen))
    return snapshots


def _read_unpaged(page: Page, take: Callable[[int | None], int], started: float) -> None:
    """Sans pages numérotées : descend ou clique « voir plus » tant que de nouveaux liens arrivent."""
    take(None)
    deadline = started + FALLBACK_SECONDS
    quiet, taken = 0, 1
    while quiet < FALLBACK_NO_NEWS and time.monotonic() < deadline and taken < FALLBACK_SNAPSHOTS:
        before = _list_state(page)["sig"]
        if not page.evaluate(MORE_JS, LOAD_MORE.pattern):
            page.evaluate(BOTTOM_JS)
        if _wait_change(page, before, FALLBACK_WAIT_MS / 1000):
            taken += 1
            quiet = 0 if take(None) else quiet + 1
        else:
            quiet += 1
