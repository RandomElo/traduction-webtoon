"""Images reçues par le navigateur, gardées en mémoire sous plafonds."""

from __future__ import annotations

import base64
import contextlib
import contextvars
import logging
import time
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlparse

from ..fetch import MAX_IMAGE_BYTES

if TYPE_CHECKING:
    from playwright.sync_api import Response

log = logging.getLogger("traduction_webtoon.browser")


MAX_KEPT_BYTES = 150 * 1024 * 1024  # total des images gardées en mémoire
MAX_KEPT_IMAGES = 400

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

def _keep_images(responses: Iterable[Response], images: dict[str, bytes]) -> None:
    for response in responses:
        try:
            if (response.request.resource_type == "image" and response.status == 200
                    and response.url not in images):
                _keep(images, response.url, response.body())
        except Exception:  # noqa: BLE001, S112 - image déjà libérée par le navigateur
            continue
