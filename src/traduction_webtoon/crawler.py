"""Trouve les chapitres d'une série et les images de chaque chapitre.

Règles : robots.txt respecté, une requête à la fois avec une pause, aucun contournement de
connexion ou de paiement.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup
from PIL import Image

from . import browser, progress
from .fetch import USER_AGENT, FetchError, decode_image, http_get, image_size, make_transport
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
        self.stats = {"captured": 0, "downloaded": 0}  # images prises du navigateur / retéléchargées
        self._robots: dict[str, RobotFileParser] = {}
        self._last: dict[str, float] = {}
        # Les pages d'un chapitre peuvent être téléchargées en parallèle (jobs.py) : la politesse
        # (pause par site, robots.txt) reste appliquée une requête à la fois.
        self._wait_lock = threading.Lock()
        self._robots_lock = threading.Lock()

    def close(self) -> None:
        self.client.close()

    def _wait(self, host: str) -> None:
        with self._wait_lock:
            pause = self._last.get(host, -self.delay) + self.delay - time.monotonic()
            if pause > 0:
                self.sleep(pause)
            self._last[host] = time.monotonic()

    def _allowed(self, url: str) -> bool:
        parsed = urlparse(url)
        root = f"{parsed.scheme}://{parsed.netloc}"
        with self._robots_lock:
            if root not in self._robots:
                robots = RobotFileParser()
                try:
                    data, _, _ = http_get(self.client, root + "/robots.txt", self.allow_private)
                    robots.parse(data.decode("utf-8", "replace").splitlines())
                except FetchError as exc:
                    if exc.status in (401, 403) or (exc.status or 0) >= 500:
                        robots.disallow_all = True
                    else:
                        robots.allow_all = True
                robots.modified()
                self._robots[root] = robots
            robots = self._robots[root]
        allowed = robots.can_fetch(USER_AGENT, url)
        if not allowed:
            log.warning("robots.txt interdit %s", url)
        return allowed

    def render(
        self, url: str, kind: str = browser.KIND_CHAPTER, blocked: bool = False, on_page=None,
    ) -> list[str]:
        """Page affichée par le navigateur ; les images qu'il reçoit sont gardées.

        `kind="series"` : lecture de la liste des chapitres seulement (voir browser.render)."""
        if not self._allowed(url):
            raise FetchError(f"Le site interdit ce téléchargement (robots.txt) : {url}")
        self._wait(urlparse(url).netloc)
        log.info("Lecture avec le navigateur : %s", url)
        with timed(log, "Navigateur sur %s", url):
            extra = {}
            if kind != browser.KIND_CHAPTER:
                extra["kind"] = kind
            if blocked:
                extra["blocked"] = True
            if on_page:
                extra["on_page"] = on_page
            snapshots, images = self._render(url, self.allow_private, **extra)
        log.debug("Navigateur : %d état(s) de page, %d image(s) reçue(s)", len(snapshots),
                  len(images))
        self._captured = images
        return snapshots

    def take_captured(self, url: str) -> bytes | None:
        """Octets d'une image reçue par le navigateur (une seule fois), sinon None.

        Certains sites changent de sous-domaine à chaque chargement (8pl.xxx.site) mais gardent le
        même chemin : à défaut de l'adresse exacte, l'image se retrouve par son chemin."""
        match = browser.find_image(self._captured, url)
        return self._captured.pop(match) if match else None

    def drop_captured(self) -> None:
        self._captured = {}

    def get(self, url: str, referer: str | None = None) -> tuple[bytes, str, str]:
        try:
            # Image déjà reçue par le navigateur pendant la lecture de la page : aucune requête de
            # plus, comme pour un lecteur humain, donc robots.txt (qui vise les robots qui
            # téléchargent) n'a rien à contrôler. Sans cela, les pages hébergées sur un domaine
            # qui interdit les robots disparaissaient du chapitre.
            if (captured := self.take_captured(url)) is not None:
                self.stats["captured"] += 1
                return captured, "image", url
            if not self._allowed(url):
                raise FetchError(f"Le site interdit ce téléchargement (robots.txt) : {url}")
            for attempt in range(4):
                self._wait(urlparse(url).netloc)
                try:
                    self.stats["downloaded"] += 1
                    return http_get(self.client, url, self.allow_private, referer)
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


# Rubriques d'un site dont les adresses sont aussi numérotées (/groups/403) sans être des chapitres.
NOT_CHAPTER_SECTIONS = frozenset((
    "group", "groups", "collection", "collections", "user", "users", "tag", "tags", "genre",
    "genres", "author", "authors", "artist", "artists", "category", "categories", "page", "pages",
    "team", "teams", "scanlator", "scanlators", "publisher", "publishers", "member", "members",
    "profile", "profiles", "forum", "forums", "thread", "threads", "comment", "comments",
))


def _numbered_links(links) -> dict[str, Chapter]:
    """Listes sans mot-clé : au moins cinq adresses du type /123/ (ex. archives de xkcd)."""
    found: dict[str, Chapter] = {}
    for link, url, text in links:
        match = re.fullmatch(r"(?:/(?!(?:19|20)\d\d/)[\w-]+)?/(\d{1,5})/?", urlparse(url).path)
        first = urlparse(url).path.strip("/").split("/", 1)[0].lower()
        if match and not urlparse(url).query and first not in NOT_CHAPTER_SECTIONS:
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
            # « Ch.33.5 » dans le texte, « chapter-33-5 » dans l'adresse : le texte est plus juste.
            labelled = CHAPTER_RE.search(text)
            if labelled and "." in labelled.group(1) and int(float(labelled.group(1))) == number:
                number = float(labelled.group(1))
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


def _one_per_number(chapters) -> list[Chapter]:
    """Un seul lien par numéro (un chapitre est souvent proposé par plusieurs groupes de
    traduction), le premier rencontré dans l'ordre de la page ; triés par numéro croissant."""
    first: dict[float, Chapter] = {}
    for chapter in chapters:
        first.setdefault(chapter.number, chapter)
    return sorted(first.values(), key=lambda c: c.number)


def find_series(
    fetcher: Fetcher, url: str, selector: str | None = None, use_browser: bool = False
):
    """Retourne (titre, chapitres dans l'ordre). Sans liste : la page est l'unique chapitre."""
    title, chapters, refused = "", {}, None
    started = time.monotonic()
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
    log.debug("Liens de chapitres sans navigateur : %d (%.1f s)", len(chapters),
              time.monotonic() - started)
    if not chapters:
        if not refused:
            progress.current.set("browser")
        parsed: dict[int, list[Chapter]] = {}

        def on_page(number: int, total: int | None, html: str) -> None:
            nonlocal title
            soup = BeautifulSoup(html, "html.parser")
            title = title or _title(soup)
            found = parsed[id(html)] = parse_chapters(soup, url, selector)
            for chapter in found:
                chapters.setdefault(chapter.url, chapter)
            count = len({c.number for c in chapters.values()})
            where = f"page {number} / {total}" if total else f"étape {number}"
            progress.current.note(
                f"Lecture de la liste des chapitres : {where}, {count} chapitre(s) trouvé(s)…"
            )

        try:
            for html in fetcher.render(
                url, kind=browser.KIND_SERIES, blocked=bool(refused), on_page=on_page
            ):
                if id(html) in parsed:
                    continue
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
    ordered = _one_per_number(chapters.values())[:MAX_CHAPTERS]
    title = " ".join(str(title or url).split())[:120]
    if not ordered:
        log.info("Aucune liste de chapitres : la page est traitée comme un chapitre unique")
    log.info("Série « %s » : %d chapitre(s) (%d lien(s)), trouvés en %.1f s", title,
             len(ordered) or 1, len(chapters), time.monotonic() - started)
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


def original_path(store: Path, link: str, data: bytes | None = None, ext: str | None = None) -> Path:
    """Fichier de l'image d'origine : nom stable tiré de l'adresse (reprise, refaire une page)."""
    stem = hashlib.sha1(link.encode()).hexdigest()[:16]
    if ext is None:
        ext = _extension(data) if data is not None else ""
    return store / f"{stem}{ext}"


def _extension(data: bytes) -> str:
    try:
        with Image.open(io.BytesIO(data)) as img:
            return {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}.get(
                img.format or "", ".img")
    except (OSError, Image.DecompressionBombError):
        return ".img"


def find_original(store: Path | None, link: str) -> Path | None:
    """Copie sur disque de l'image d'adresse `link`, si elle existe."""
    if store is None or not store.is_dir():
        return None
    stem = original_path(store, link, ext="").name
    return next((p for p in sorted(store.glob(stem + ".*")) if not p.name.endswith(".tmp")), None)


def save_original(store: Path, link: str, data: bytes) -> Path:
    """Écrit les octets reçus (fichier voisin puis renommage : jamais d'image tronquée)."""
    store.mkdir(parents=True, exist_ok=True)
    path = original_path(store, link, data)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


class LazyImage:
    """Image téléchargée mais pas encore décodée : on ne garde que son chemin (ou ses octets) et
    sa taille.

    L'appel décode l'image ; le fichier d'origine reste sur disque (reprise et « refaire »).
    Sans fichier ni octets, elle est d'abord téléchargée."""

    def __init__(self, data: bytes | None = None, size: tuple[int, int] = (0, 0), fetch=None,
                 path: Path | None = None):
        self._data, self._fetch, self.path = data, fetch, path
        self.width, self.height = size

    def discard(self) -> None:
        """Supprime la copie sur disque (page terminée : original.png et final.png existent)."""
        if self.path is not None:
            self.path.unlink(missing_ok=True)
        self.path = None

    def __call__(self) -> Image.Image:
        data, self._data = self._data, None
        if data is None and self.path is not None:
            try:
                data = self.path.read_bytes()
            except OSError:
                data = None
        if data is None:
            if self._fetch is None:
                raise FetchError("Image déjà utilisée")
            data = self._fetch()
        return decode_image(data)


def _download(fetcher, links, referer, url, selector, store: Path | None = None):
    pages: list[tuple[str, LazyImage]] = []
    refused: FetchError | None = None
    started = time.monotonic()
    before = dict(getattr(fetcher, "stats", None) or {})
    for link in links:
        try:
            img_data, _, img_url = fetcher.get(link, referer=referer)
            size = image_size(img_data)
            path = save_original(store, img_url, img_data) if store is not None else None
            # Sur disque : les octets ne restent pas en mémoire (un chapitre fait des centaines de Mo).
            image = LazyImage(None if path else img_data, size, path=path)
        except FetchError as exc:
            log.debug("Image ignorée %s : %s", link, exc)
            if exc.status in (401, 402, 403):
                refused = refused or exc  # un miroir ou une pub refusée ne coule pas tout le chapitre
            continue
        if selector or (image.width >= MIN_WIDTH and image.height >= MIN_HEIGHT):
            pages.append((img_url, image))
        else:
            log.debug("Image trop petite (%dx%d) : %s", image.width, image.height, img_url)
            if image.path:
                image.path.unlink(missing_ok=True)
    stats = getattr(fetcher, "stats", None)
    if stats:
        log.info("Images du chapitre : %d reçue(s) sur %d, %d prise(s) du navigateur, "
                 "%d retéléchargée(s), %d manquante(s), en %.1f s", len(pages), len(links),
                 stats["captured"] - before.get("captured", 0),
                 stats["downloaded"] - before.get("downloaded", 0),
                 len(links) - len(pages), time.monotonic() - started)
    if refused is not None and not pages:
        raise FetchError(
            f"Chapitre non accessible librement : {url}", refused.status) from refused
    if refused is not None:
        log.warning("Une ou plusieurs images refusées (HTTP %s) sont ignorées : %s",
                    refused.status, url)
    kept = pages if selector else _only_pages(pages)
    if store is not None and not selector:
        for _, image in pages:
            if image.path and all(image is not k for _, k in kept):
                image.path.unlink(missing_ok=True)
    return kept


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
    fetcher: Fetcher, url: str, selector: str | None = None, use_browser: bool = False,
    store: Path | None = None,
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
            try:
                pages = _download(fetcher, links, final, url, selector, store)
            except FetchError as exc:
                if exc.status not in (401, 402, 403):
                    raise
                log.info("Images refusées au téléchargement simple : essai avec le navigateur")
    if len(pages) < FEW_PAGES:
        try:
            found: dict[str, None] = {}
            for html in fetcher.render(url):
                soup = BeautifulSoup(html, "html.parser")
                found.update(dict.fromkeys(image_links(soup, url, selector)))
            rendered = _download(fetcher, list(found)[:MAX_IMAGES], url, url, selector, store)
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


class _Refill:
    """Relecture du chapitre avec le navigateur, une seule fois, quand le site refuse le simple
    téléchargement d'une image (le navigateur, lui, a le droit : cookies, vérification)."""

    def __init__(self, fetcher: Fetcher, url: str, links: list[str], store: Path | None):
        self.fetcher, self.url, self.links, self.store = fetcher, url, links, store
        self.lock = threading.Lock()
        self.done = False

    def run(self) -> None:
        with self.lock:
            if self.done:
                return
            self.done = True
            log.info("Image refusée : relecture du chapitre avec le navigateur (%s)", self.url)
            self.fetcher.render(self.url)
            for link in self.links:
                data = self.fetcher.take_captured(link)
                if data is not None and self.store is not None:
                    save_original(self.store, link, data)
            self.fetcher.drop_captured()


def stored_images(
    fetcher: Fetcher, url: str, links: list[str], store: Path | None = None
) -> list[tuple[str, LazyImage]]:
    """Pages d'un chapitre déjà repérées : chaque image vient d'abord du disque, sinon elle est
    téléchargée à l'appel ; si le site la refuse (401/403), le chapitre est relu une fois avec le
    navigateur, puis l'échec est explicite."""
    refill = _Refill(fetcher, url, links, store)

    def lazy(link: str) -> LazyImage:
        def fetch() -> bytes:
            if (path := find_original(store, link)) is not None:
                image.path = path
                return path.read_bytes()
            try:
                data = fetcher.get(link, referer=url)[0]
            except FetchError as exc:
                if exc.status not in (401, 403):
                    raise
                try:
                    refill.run()
                except (browser.BrowserError, FetchError) as inner:
                    raise FetchError(
                        f"Image refusée (HTTP {exc.status}) et chapitre illisible avec le "
                        f"navigateur : {inner}", exc.status) from inner
                if (path := find_original(store, link)) is None:
                    raise FetchError(
                        f"Image refusée (HTTP {exc.status}) même après relecture du chapitre "
                        f"avec le navigateur : {link}", exc.status) from exc
                image.path = path
                return path.read_bytes()
            if store is not None:
                image.path = save_original(store, link, data)
            return data

        image = LazyImage(fetch=fetch, path=find_original(store, link))
        return image

    return [(link, lazy(link)) for link in links]
