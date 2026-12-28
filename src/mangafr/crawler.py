"""Trouve les chapitres d'une série et les images de chaque chapitre.

Règles : robots.txt respecté, une requête à la fois avec une pause, aucun contournement de
connexion ou de paiement.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from functools import partial
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup
from PIL import Image

from . import browser, progress
from .fetch import USER_AGENT, FetchError, _get, decode_image, image_size, make_transport
from .logs import timed

MAX_LIST_PAGES = 50
MAX_CHAPTERS = 2000
MAX_IMAGES = 300
NAVIGATION_LINKS = 8  # « premier, précédent, suivant, dernier » et variantes
MIN_WIDTH = 400
MIN_HEIGHT = 60  # en dessous : un filet ou une signature, pas une page
PROTECTED = (403, 429, 503)  # le site refuse le simple téléchargement
FEW_PAGES = 3  # en dessous, on retente avec le navigateur

CHAPTER_RE = re.compile(
    r"(?<![a-zà-ÿ])(?:chapitre|chapter|chap|episode|épisode|ep|ch)(?:_no=|no=|=|[\s_\-./#:])*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
SKIP_HINTS = ("logo", "icon", "avatar", "banner", "thumb", "button", "emoji")

log = logging.getLogger(__name__)


@dataclass
class Chapter:
    number: float
    title: str
    url: str


class Fetcher:
    """Téléchargements polis : robots.txt, pause entre requêtes, reprise après 429/503."""

    def __init__(
        self, allow_private=False, delay=1.5, transport=None, sleep=time.sleep,
        render=None, profile=None,
    ):
        self.client = httpx.Client(
            timeout=httpx.Timeout(30, connect=10),
            headers={"User-Agent": USER_AGENT},
            transport=make_transport(transport, allow_private),
        )
        self.allow_private = allow_private
        self.delay = delay
        self.sleep = sleep
        self._render = render or partial(browser.render, profile=profile)
        self._captured: dict[str, bytes] = {}
        self._robots: dict[str, RobotFileParser] = {}
        self._last: dict[str, float] = {}

    def close(self) -> None:
        self.client.close()

    def _wait(self, host: str) -> None:
        pause = self._last.get(host, -self.delay) + self.delay - time.monotonic()
        if pause > 0:
            self.sleep(pause)
        self._last[host] = time.monotonic()

    def _allowed(self, url: str) -> bool:
        parsed = urlparse(url)
        root = f"{parsed.scheme}://{parsed.netloc}"
        if root not in self._robots:
            robots = RobotFileParser()
            try:
                data, _, _ = _get(self.client, root + "/robots.txt", self.allow_private)
                robots.parse(data.decode("utf-8", "replace").splitlines())
            except FetchError as exc:
                if exc.status in (401, 403) or (exc.status or 0) >= 500:
                    robots.disallow_all = True
                else:
                    robots.allow_all = True
            robots.modified()
            self._robots[root] = robots
        allowed = self._robots[root].can_fetch(USER_AGENT, url)
        if not allowed:
            log.warning("robots.txt interdit %s", url)
        return allowed

    def render(self, url: str) -> list[str]:
        """Page affichée par le navigateur ; les images qu'il reçoit sont gardées."""
        if not self._allowed(url):
            raise FetchError(f"Le site interdit ce téléchargement (robots.txt) : {url}")
        self._wait(urlparse(url).netloc)
        log.info("Lecture avec le navigateur : %s", url)
        with timed(log, "Navigateur sur %s", url):
            snapshots, images = self._render(url, self.allow_private)
        log.debug("Navigateur : %d état(s) de page, %d image(s) reçue(s)", len(snapshots),
                  len(images))
        self._captured = images
        return snapshots

    def get(self, url: str, referer: str | None = None) -> tuple[bytes, str, str]:
        try:
            if not self._allowed(url):
                raise FetchError(f"Le site interdit ce téléchargement (robots.txt) : {url}")
            if url in self._captured:
                return self._captured.pop(url), "image", url
            for attempt in range(4):
                self._wait(urlparse(url).netloc)
                try:
                    return _get(self.client, url, self.allow_private, referer)
                except FetchError as exc:
                    if exc.status not in (429, 503) or attempt == 3:
                        raise
                    wait = exc.retry_after or ""
                    log.warning("Le site demande d'attendre (HTTP %s) : %s", exc.status, url)
                    self.sleep(min(int(wait) if wait.isdigit() else 10 * 2**attempt, 120))
        except httpx.HTTPError as exc:
            raise FetchError(f"Téléchargement impossible : {exc}") from exc
        raise AssertionError("inaccessible")


def _chapter_title(link, text: str, url: str) -> str:
    """Le texte du lien, sinon son infobulle ou celle de sa vignette, sinon l'adresse lisible."""
    image = link.find("img")
    for value in (text, link.get("title"), image and image.get("alt"), image and image.get("title")):
        if value and value.strip() and not value.strip().lower().startswith("http"):
            return " ".join(re.sub(r"\((?:click|cliquez)[^)]*\)", "", value, flags=re.IGNORECASE).split())
    slug = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    slug = re.sub(r"\.\w{2,5}$", "", slug)
    return " ".join(re.split(r"[_\-]+", slug)).strip() or url


def _numbered_links(links) -> dict[str, Chapter]:
    """Listes sans mot-clé : au moins cinq adresses du type /123/ (ex. archives de xkcd)."""
    found: dict[str, Chapter] = {}
    for link, url, text in links:
        match = re.fullmatch(r"(?:/(?!(?:19|20)\d\d/)[\w-]+)?/(\d{1,5})/?", urlparse(url).path)
        if match and not urlparse(url).query:
            number = float(match.group(1))
            found.setdefault(url, Chapter(number, _chapter_title(link, text, url), url))
    return found if len(found) >= 5 else {}


def _without_variants(chapters: list[Chapter]) -> list[Chapter]:
    """Retire les variantes d'un même chapitre (version « haute définition », etc.)."""
    stems = {(c.number, re.sub(r"(\.html?|/)$", "", c.url)) for c in chapters}
    return [
        c for c in chapters
        if not any(
            number == c.number and c.url.startswith((stem + "_", stem + "-hd"))
            for number, stem in stems
        )
    ]


def parse_chapters(soup: BeautifulSoup, base_url: str, selector: str | None) -> list[Chapter]:
    host = urlparse(base_url).netloc
    groups: dict[str, dict[str, Chapter]] = {}
    links = []
    for a in soup.select(selector or "a[href]"):
        href = a.get("href")
        if not href:
            continue
        url = urljoin(base_url, href).split("#")[0]
        if urlparse(url).netloc != host or url == base_url:
            continue
        text = " ".join(a.get_text(" ").split())
        links.append((a, url, text))
        tail = url.split(host, 1)[1]
        match = CHAPTER_RE.search(tail) or CHAPTER_RE.search(text)
        if match:
            number = float(match.group(1))
        elif selector:
            number = float(len(groups.get("", {})) + 1)
        else:
            continue
        # Des liens de même forme d'adresse appartiennent à la même liste.
        path = urlparse(url).path
        shape = "" if selector else re.sub(r"\d+", "#", path.rsplit("/", 2)[0]) + (
            f"|{path.count('/')}"
        )
        chapter = Chapter(number, _chapter_title(a, text, url), url)
        known = groups.setdefault(shape, {}).setdefault(url, chapter)
        if not known.title or (text and known.url == url and len(text) > len(known.title)):
            known.title = chapter.title
    best = max(groups.values(), key=len, default={})
    numbered = {} if selector else _numbered_links(links)
    return _without_variants(list((numbered if len(numbered) > len(best) else best).values()))


def _title(soup: BeautifulSoup) -> str:
    meta = soup.find("meta", property="og:title")
    return (meta and meta.get("content")) or (soup.title and soup.title.string) or ""


def _static_list(fetcher: Fetcher, url: str, selector: str | None):
    chapters: dict[str, Chapter] = {}
    title, next_url, seen = "", url, set()
    while next_url and next_url not in seen and len(seen) < MAX_LIST_PAGES:
        seen.add(next_url)
        data, ctype, final = fetcher.get(next_url)
        if "html" not in ctype:
            raise FetchError("Ce lien n'est pas une page web de série")
        soup = BeautifulSoup(data, "html.parser")
        title = title or _title(soup)
        for chapter in parse_chapters(soup, final, selector):
            chapters.setdefault(chapter.url, chapter)
        nxt = soup.find(["a", "link"], rel="next", href=True)
        next_url = urljoin(final, nxt["href"]) if nxt and chapters else None
        if next_url and next_url in chapters:  # « suivant » mène à un chapitre, pas à la liste
            next_url = None
    return title, chapters


def _is_chapter_url(url: str) -> bool:
    path = urlparse(url).path
    return bool(CHAPTER_RE.search(path) or re.fullmatch(r"(?:/[a-z]+)?/\d{1,5}/?", path))


def find_series(
    fetcher: Fetcher, url: str, selector: str | None = None, use_browser: bool = False
):
    """Retourne (titre, chapitres dans l'ordre). Sans liste : la page est l'unique chapitre."""
    title, chapters, refused = "", {}, None
    progress.current.set("reading")
    if not use_browser:
        try:
            title, chapters = _static_list(fetcher, url, selector)
        except FetchError as exc:
            if exc.status not in PROTECTED:
                raise
            refused = exc
            log.info("Le site refuse le téléchargement simple (HTTP %s)", exc.status)
            progress.current.set("blocked")
    log.debug("Liens de chapitres sans navigateur : %d", len(chapters))
    if not chapters:
        if not refused:
            progress.current.set("browser")
        try:
            for html in fetcher.render(url):
                soup = BeautifulSoup(html, "html.parser")
                title = title or _title(soup)
                for chapter in parse_chapters(soup, url, selector):
                    chapters.setdefault(chapter.url, chapter)
        except browser.CaptchaError:
            raise
        except browser.BrowserError as exc:
            log.warning("Navigateur : %s", exc)
            if use_browser:
                raise
        if refused and not chapters and not title:
            raise refused
    # Sur la page d'un chapitre, les quelques liens trouvés ne sont que la navigation.
    if not selector and _is_chapter_url(url) and len(chapters) <= NAVIGATION_LINKS:
        chapters = {}
    if len(chapters) > MAX_CHAPTERS:
        log.warning("%d chapitres, seuls les %d premiers sont gardés", len(chapters),
                    MAX_CHAPTERS)
    ordered = sorted(chapters.values(), key=lambda c: c.number)[:MAX_CHAPTERS]
    title = " ".join(str(title or url).split())[:120]
    if not ordered:
        log.info("Aucune liste de chapitres : la page est traitée comme un chapitre unique")
    log.info("Série « %s » : %d chapitre(s)", title, len(ordered) or 1)
    return title, ordered or [Chapter(1, title, url)]


def image_links(soup: BeautifulSoup, base_url: str, selector: str | None) -> list[str]:
    links: dict[str, None] = {}
    for img in soup.select(selector or "img"):
        hint = " ".join(str(img.get(k, "")) for k in ("src", "data-src", "class", "alt", "id"))
        if not selector and any(word in hint.lower() for word in SKIP_HINTS):
            continue
        width = str(img.get("width", ""))
        if not selector and width.isdigit() and int(width) < MIN_WIDTH:
            continue
        src = img.get("data-src") or img.get("data-original") or img.get("data-lazy-src")
        if not src and img.get("srcset"):
            parts = [p.split() for p in img["srcset"].split(",") if p.strip()]
            src = max(parts, key=lambda p: float(p[1][:-1]) if len(p) > 1 else 0)[0]
        src = src or img.get("src")
        if src and not src.startswith("data:"):
            links[urljoin(base_url, src.strip())] = None
    return list(links)[:MAX_IMAGES]


class LazyImage:
    """Image téléchargée mais pas encore décodée : on ne garde que ses octets et sa taille.

    L'appel décode l'image (une seule fois, les octets sont libérés) ; sans octets, elle est
    d'abord téléchargée."""

    def __init__(self, data: bytes | None = None, size: tuple[int, int] = (0, 0), fetch=None):
        self._data, self._fetch = data, fetch
        self.width, self.height = size

    def __call__(self) -> Image.Image:
        data, self._data = self._data, None
        if data is None:
            if self._fetch is None:
                raise FetchError("Image déjà utilisée")
            data = self._fetch()
        return decode_image(data)


def _download(fetcher, links, referer, url, selector):
    pages: list[tuple[str, LazyImage]] = []
    for link in links:
        try:
            img_data, _, img_url = fetcher.get(link, referer=referer)
            image = LazyImage(img_data, image_size(img_data))
        except FetchError as exc:
            log.debug("Image ignorée %s : %s", link, exc)
            if exc.status in (401, 402, 403):
                raise FetchError(f"Chapitre non accessible librement : {url}") from exc
            continue
        if selector or (image.width >= MIN_WIDTH and image.height >= MIN_HEIGHT):
            pages.append((img_url, image))
        else:
            log.debug("Image trop petite (%dx%d) : %s", image.width, image.height, img_url)
    return pages if selector else _only_pages(pages)


def _only_pages(pages):
    """Écarte bannières et publicités d'après les formes et les largeurs."""
    # Une bande très plate est une bannière, sauf s'il n'y a rien d'autre.
    tall = [(u, i) for u, i in pages if i.height >= 0.22 * i.width]
    if tall:
        pages = tall
    if len(pages) > 2:
        # Les pages d'un chapitre ont à peu près la même largeur. La référence est pondérée
        # par la surface : quelques petites images ne doivent pas évincer les vraies pages.
        ranked = sorted((i.width, i.width * i.height) for _, i in pages)
        half, total = sum(area for _, area in ranked) / 2, 0
        for usual, area in ranked:
            total += area
            if total >= half:
                break
        kept = [(u, i) for u, i in pages if abs(i.width - usual) <= 0.3 * usual]
        if len(kept) < len(pages):
            log.debug("%d image(s) de largeur inhabituelle écartées", len(pages) - len(kept))
        pages = kept
    return pages


def chapter_images(
    fetcher: Fetcher, url: str, selector: str | None = None, use_browser: bool = False
):
    """Images d'un chapitre, dans l'ordre de la page : liste de (adresse, LazyImage).

    Chaque image se décode à l'appel, au moment de la traiter."""
    pages: list[tuple[str, LazyImage]] = []
    if not use_browser:
        try:
            data, ctype, final = fetcher.get(url)
        except FetchError as exc:
            if exc.status not in PROTECTED:
                raise
            log.info("Le site refuse le téléchargement simple (HTTP %s)", exc.status)
        else:
            if "html" not in ctype:
                return [(final, LazyImage(data, image_size(data)))]
            links = image_links(BeautifulSoup(data, "html.parser"), final, selector)
            pages = _download(fetcher, links, final, url, selector)
    if len(pages) < FEW_PAGES:
        try:
            found: dict[str, None] = {}
            for html in fetcher.render(url):
                soup = BeautifulSoup(html, "html.parser")
                found.update(dict.fromkeys(image_links(soup, url, selector)))
            rendered = _download(fetcher, list(found)[:MAX_IMAGES], url, url, selector)
            if len(rendered) > len(pages):
                pages = rendered
        except browser.CaptchaError:
            raise
        except browser.BrowserError as exc:
            log.warning("Navigateur : %s", exc)
            if not pages:
                raise
    if not pages:
        raise FetchError(f"Aucune page de manga trouvée : {url}")
    log.info("%d page(s) trouvée(s) : %s", len(pages), url)
    return pages


def stored_images(fetcher: Fetcher, url: str, links: list[str]) -> list[tuple[str, LazyImage]]:
    """Pages d'un chapitre déjà repérées : chaque image n'est téléchargée que si on l'appelle."""
    def lazy(link: str) -> LazyImage:
        return LazyImage(fetch=lambda: fetcher.get(link, referer=url)[0])

    return [(link, lazy(link)) for link in links]
