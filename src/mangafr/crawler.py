"""Trouve les chapitres d'une série et les images de chaque chapitre.

Règles : robots.txt respecté, une requête à la fois avec une pause, aucun contournement de
connexion ou de paiement.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from functools import partial
from statistics import median
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup
from PIL import Image

from . import browser
from .fetch import USER_AGENT, FetchError, _get, decode_image

MAX_LIST_PAGES = 50
MAX_CHAPTERS = 2000
MAX_IMAGES = 300
MIN_WIDTH = 400
MIN_HEIGHT = 60  # en dessous : un filet ou une signature, pas une page
PROTECTED = (403, 429, 503)  # le site refuse le simple téléchargement
FEW_PAGES = 3  # en dessous, on retente avec le navigateur

CHAPTER_RE = re.compile(
    r"(?:chapitre|chapter|chap|episode|épisode|ep|ch)(?:_no=|no=|=|[\s_\-./#:])*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
SKIP_HINTS = ("logo", "icon", "avatar", "banner", "thumb", "button", "emoji")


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
            transport=transport,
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
        return self._robots[root].can_fetch(USER_AGENT, url)

    def render(self, url: str) -> list[str]:
        """Page affichée par le navigateur ; les images qu'il reçoit sont gardées."""
        if not self._allowed(url):
            raise FetchError(f"Le site interdit ce téléchargement (robots.txt) : {url}")
        self._wait(urlparse(url).netloc)
        snapshots, images = self._render(url, self.allow_private)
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
                    self.sleep(min(int(wait) if wait.isdigit() else 10 * 2**attempt, 120))
        except httpx.HTTPError as exc:
            raise FetchError(f"Téléchargement impossible : {exc}") from exc
        raise AssertionError("inaccessible")


def parse_chapters(soup: BeautifulSoup, base_url: str, selector: str | None) -> list[Chapter]:
    host = urlparse(base_url).netloc
    groups: dict[str, dict[str, Chapter]] = {}
    for a in soup.select(selector or "a[href]"):
        href = a.get("href")
        if not href:
            continue
        url = urljoin(base_url, href).split("#")[0]
        if urlparse(url).netloc != host or url == base_url:
            continue
        text = " ".join(a.get_text(" ").split())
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
        groups.setdefault(shape, {}).setdefault(url, Chapter(number, text or url, url))
    if not groups:
        return []
    return list(max(groups.values(), key=len).values())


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


def find_series(
    fetcher: Fetcher, url: str, selector: str | None = None, use_browser: bool = False
):
    """Retourne (titre, chapitres dans l'ordre). Sans liste : la page est l'unique chapitre."""
    title, chapters, refused = "", {}, None
    if not use_browser:
        try:
            title, chapters = _static_list(fetcher, url, selector)
        except FetchError as exc:
            if exc.status not in PROTECTED:
                raise
            refused = exc
    if not chapters:
        try:
            for html in fetcher.render(url):
                soup = BeautifulSoup(html, "html.parser")
                title = _title(soup) or title
                for chapter in parse_chapters(soup, url, selector):
                    chapters.setdefault(chapter.url, chapter)
        except browser.CaptchaError:
            raise
        except browser.BrowserError:
            if use_browser:
                raise
        if refused and not chapters and not title:
            raise refused
    ordered = sorted(chapters.values(), key=lambda c: c.number)[:MAX_CHAPTERS]
    title = " ".join(str(title or url).split())[:120]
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


def _download(fetcher, links, referer, url, selector):
    pages: list[tuple[str, Image.Image]] = []
    for link in links:
        try:
            img_data, _, img_url = fetcher.get(link, referer=referer)
            image = decode_image(img_data)
        except FetchError as exc:
            if exc.status in (401, 402, 403):
                raise FetchError(f"Chapitre non accessible librement : {url}") from exc
            continue
        if selector or (image.width >= MIN_WIDTH and image.height >= MIN_HEIGHT):
            pages.append((img_url, image))
    if pages and not selector:
        # Les pages d'un chapitre ont à peu près la même largeur, pas les publicités.
        usual = median(img.width for _, img in pages)
        pages = [(u, i) for u, i in pages if abs(i.width - usual) <= 0.3 * usual]
    return pages


def chapter_images(
    fetcher: Fetcher, url: str, selector: str | None = None, use_browser: bool = False
):
    """Images d'un chapitre, dans l'ordre de la page : liste de (adresse, image)."""
    pages: list[tuple[str, Image.Image]] = []
    if not use_browser:
        try:
            data, ctype, final = fetcher.get(url)
        except FetchError as exc:
            if exc.status not in PROTECTED:
                raise
        else:
            if "html" not in ctype:
                return [(final, decode_image(data))]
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
        except browser.BrowserError:
            if not pages:
                raise
    if not pages:
        raise FetchError(f"Aucune page de manga trouvée : {url}")
    return pages
