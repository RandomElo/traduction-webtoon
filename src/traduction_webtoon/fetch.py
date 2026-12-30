"""Récupère une image de page depuis un fichier, un lien d'image ou une page web."""

from __future__ import annotations

import io
import ipaddress
import logging
import socket
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from PIL import Image

from .config import https_proxy

MAX_IMAGE_BYTES = 30 * 1024 * 1024
MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_PIXELS = 60_000_000
MAX_REDIRECTS = 5
MAX_CANDIDATES = 8
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
# Certains sites (Wikimedia) limitent les programmes qui ne disent pas ce qu'ils sont.
USER_AGENT = "TraductionWebtoon/0.3 (desktop comic reader; httpx)"

log = logging.getLogger(__name__)


class FetchError(Exception):
    def __init__(self, message: str, status: int | None = None, retry_after: str | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def proxy_from_env() -> bool:
    return bool(https_proxy())


def resolve_public(host: str, port: int | None = None) -> str:
    """Résout `host` une seule fois et retourne une adresse, si toutes sont publiques.

    Un échec de résolution est un refus (jamais un succès). L'appelant doit se connecter à
    l'adresse retournée, sans résoudre le nom une seconde fois.
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise FetchError(f"Nom d'hôte introuvable : {host}") from exc
    addresses = [info[4][0].split("%")[0] for info in infos]
    if not addresses or not all(ipaddress.ip_address(a).is_global for a in addresses):
        raise FetchError(f"Adresse locale ou privée refusée : {host}")
    return addresses[0]


def check_url(url: str, allow_private: bool = False) -> None:
    """Refuse les schémas autres que http(s) et les adresses du réseau local."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise FetchError(f"Lien non pris en charge : {url}")
    if not allow_private:
        resolve_public(parsed.hostname)


class PinnedTransport(httpx.HTTPTransport):
    """Se connecte à l'adresse vérifiée, pas à celle qu'une seconde résolution donnerait.

    Évite le DNS rebinding : l'en-tête Host et le nom TLS (SNI) restent ceux du site.
    """

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        ip = resolve_public(host, request.url.port)
        if ip != host:
            request.extensions = {**request.extensions, "sni_hostname": host}
            request.url = request.url.copy_with(host=ip)
        return super().handle_request(request)


def make_transport(
    transport: httpx.BaseTransport | None, allow_private: bool
) -> httpx.BaseTransport | None:
    """Transport fourni (tests), sinon connexion épinglée. Derrière un proxy, c'est lui qui
    se connecte : seule la vérification de check_url s'applique."""
    if transport is not None or allow_private or proxy_from_env():
        return transport
    return PinnedTransport()


def http_get(client, url: str, allow_private: bool, referer: str | None = None):
    """GET avec redirections vérifiées une par une et taille plafonnée."""
    headers = {"Referer": referer} if referer else {}
    for _ in range(MAX_REDIRECTS + 1):
        check_url(url, allow_private)
        with client.stream("GET", url, headers=headers) as resp:
            if 300 <= resp.status_code < 400:
                if not (location := resp.headers.get("location")):
                    raise FetchError(f"Redirection sans destination pour {url}", resp.status_code)
                log.debug("%s redirige vers %s", url, location)
                url = urljoin(url, location)
                continue
            if resp.status_code != 200:
                log.debug("HTTP %s pour %s", resp.status_code, url)
                raise FetchError(
                    f"Erreur HTTP {resp.status_code} pour {url}",
                    resp.status_code,
                    resp.headers.get("retry-after"),
                )
            ctype = resp.headers.get("content-type", "")
            limit = MAX_HTML_BYTES if "html" in ctype else MAX_IMAGE_BYTES
            data = bytearray()
            for chunk in resp.iter_bytes():
                data += chunk
                if len(data) > limit:
                    raise FetchError(f"Fichier trop volumineux : {url}")
            log.debug("HTTP 200 %s (%s, %d Ko)", url, ctype.split(";")[0], len(data) // 1024)
            return bytes(data), ctype, url
    raise FetchError("Trop de redirections")


def _open_checked(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    if img.format not in ("PNG", "JPEG", "WEBP", "GIF", "AVIF"):
        raise FetchError(f"Format d'image non pris en charge : {img.format}")
    if img.width * img.height > MAX_PIXELS:
        raise FetchError("Image trop grande")
    return img


def image_size(data: bytes) -> tuple[int, int]:
    """(largeur, hauteur) lues dans l'en-tête, sans décoder l'image."""
    try:
        with _open_checked(data) as img:
            return img.size
    except (OSError, Image.DecompressionBombError) as exc:
        raise FetchError("Le contenu n'est pas une image lisible") from exc


def decode_image(data: bytes) -> Image.Image:
    try:
        img = _open_checked(data)
        img.load()
    except (OSError, Image.DecompressionBombError) as exc:
        raise FetchError("Le contenu n'est pas une image lisible") from exc
    if img.mode in ("RGBA", "LA", "P"):
        rgba = img.convert("RGBA")
        white = Image.new("RGBA", rgba.size, "white")
        img = Image.alpha_composite(white, rgba)
    return img.convert("RGB")


def find_images(html: bytes, base_url: str) -> list[str]:
    """Liens d'images d'une page web, les plus prometteurs d'abord."""
    soup = BeautifulSoup(html, "html.parser")
    scored: dict[str, int] = {}

    def add(link: str | None, score: int) -> None:
        if not link or link.startswith("data:"):
            return
        url = urljoin(base_url, link.strip())
        scored[url] = max(score, scored.get(url, 0))

    for meta in soup.find_all("meta"):
        if meta.get("property") == "og:image" or meta.get("name") == "twitter:image":
            add(meta.get("content"), 2)
    for img in soup.find_all("img"):
        hint = " ".join([str(img.get("src")), str(img.get("alt")), str(img.get("class"))]).lower()
        score = 3 if any(w in hint for w in ("page", "manga", "comic", "scan")) else 1
        if any(w in hint for w in ("logo", "icon", "avatar", "banner")):
            score = 0
        add(img.get("data-src") or img.get("data-original") or img.get("src"), score)
        for part in (img.get("srcset") or "").split(","):
            if part.strip():
                add(part.split()[0], score)
    for a in soup.find_all("a", href=True):
        if urlparse(a["href"]).path.lower().endswith(IMAGE_EXTS):
            add(a["href"], 2)
    return sorted(scored, key=lambda u: -scored[u])


def load_page(
    source: str,
    allow_private: bool = False,
    image_index: int | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[Image.Image, str]:
    """Retourne (image RVB, adresse réelle de l'image)."""
    if not urlparse(source).scheme.startswith("http"):
        path = Path(source)
        if not path.is_file():
            raise FetchError(f"Fichier introuvable : {source}")
        return decode_image(path.read_bytes()), str(path)

    with httpx.Client(
        timeout=httpx.Timeout(30, connect=10),
        headers={"User-Agent": USER_AGENT},
        transport=make_transport(transport, allow_private),
    ) as client:
        try:
            data, ctype, url = http_get(client, source, allow_private)
            if "html" not in ctype:
                return decode_image(data), url
            links = find_images(data, url)
            if image_index is not None:
                if not 0 <= image_index < len(links):
                    raise FetchError(f"--image-index doit être entre 0 et {len(links) - 1}")
                links = [links[image_index]]
            best = None
            for link in links[:MAX_CANDIDATES]:
                try:
                    img_data, _, img_url = http_get(client, link, allow_private, referer=url)
                    img = decode_image(img_data)
                except (FetchError, httpx.HTTPError):
                    continue
                # Une page de manga est grande et plutôt en portrait.
                score = img.width * img.height * (1.0 if img.height >= img.width else 0.5)
                if best is None or score > best[0]:
                    best = (score, img, img_url)
        except httpx.HTTPError as exc:
            raise FetchError(f"Téléchargement impossible : {exc}") from exc
    if best is None:
        raise FetchError("Aucune image exploitable trouvée dans cette page")
    return best[1], best[2]
