"""Lit un chapitre : fait défiler comme un lecteur jusqu'à la dernière image."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from html import escape
from typing import TYPE_CHECKING

from .capture import _Capture, current_capture

if TYPE_CHECKING:
    from playwright.sync_api import Page

log = logging.getLogger("traduction_webtoon.browser")


MAX_SCROLLS = 300
MAX_SECONDS = 180
SCROLL_PAUSE_MS = 50  # puis on attend aussi que les images proches de l'écran se chargent
END_CONFIRMATIONS = 3  # défilements consécutifs en bas de page avant de s'arrêter
MAX_LOAD_MORE = 30  # clics sur « voir plus »
SETTLE_MS = 5000
FIRST_SETTLE_MS = 10_000
LOAD_MORE = re.compile(
    r"load more|show more|more chapters|voir plus|afficher plus|더보기", re.IGNORECASE
)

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
DEFAULT_VIEWPORT = {"width": 1280, "height": 1000}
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

def _step_size(state: dict, back: bool) -> int:
    """Pas de défilement : plusieurs écrans vers le bas, un demi-écran en arrière."""
    if back:
        return -max(int(state["height"] / 2), MIN_STEP // 2)
    return max(int(state["height"] * SCROLL_VIEWPORTS), MIN_STEP)


def _move(page: Page, step: int) -> None:
    # Un lecteur qui défile dans son propre conteneur ignore la molette de Chrome piloté :
    # on le fait défiler directement ; sinon, molette comme avant.
    if not page.evaluate(SCROLL_INNER_JS, step):
        page.mouse.wheel(0, step)
    page.wait_for_timeout(SCROLL_PAUSE_MS)


def _wait_images(page: Page, images: dict[str, tuple[str, ...]], seen: int) -> dict:
    """Tant que des images près de l'écran se chargent (ou apparaissent), on attend un peu."""
    state, waited = _read_state(page, images), 0
    while waited < LOAD_WAIT_MS and (state["pending"] or len(state["imgs"]) != seen):
        seen = len(state["imgs"])
        page.wait_for_timeout(LOAD_POLL_MS)
        waited += LOAD_POLL_MS
        state = _read_state(page, images)
    return state


@dataclass
class _ScrollState:
    """Ce qui décide de l'arrêt du défilement, d'un pas à l'autre."""

    last_growth: float
    known: tuple[int, int]  # (images vues, images chargées) au dernier progrès
    bottom: int = 0  # pas de suite en bas de page
    clicks: int = 0  # clics sur « voir plus »
    back: bool = False  # pas en arrière : en bas, remonter puis redescendre refait partir les « scroll »
    stable: int = 0  # relevés de suite avec la même liste d'images, complète
    last_list: tuple | None = None

    def note_growth(self, found: int, state: dict) -> None:
        now = (found, state["loaded"])
        if now != self.known or state["pending"]:
            self.last_growth, self.known = time.monotonic(), now

    def list_is_complete(self, state: dict, capture: _Capture | None) -> bool:
        """Liste complète déjà connue (même nombre sur 2 relevés, tout reçu) : pas besoin
        d'aller jusqu'en bas. Le défilement jusqu'au bout reste le secours sinon."""
        signature = (len(state["imgs"]), state["loaded"], len(capture.seen) if capture else 0)
        same = signature == self.last_list and _list_complete(state, capture)
        self.stable = self.stable + 1 if same else 0
        self.last_list = signature
        return self.stable >= EARLY_STABLE - 1 and not state["end"] and not self.back

    def turn(self, at_end: bool) -> None:
        """Après un pas : en bas, le suivant remonte ; après un pas en arrière, on redescend."""
        if self.back:
            self.back = False
        else:
            self.bottom = self.bottom + 1 if at_end else 0
            self.back = bool(self.bottom)

    def settled_at_bottom(self) -> bool:
        """Le site ajoute ses images au fil de l'eau : en bas, on attend qu'il ait fini."""
        return (self.bottom >= END_CONFIRMATIONS
                and time.monotonic() - self.last_growth >= END_QUIET_S)


def _load_more(page: Page, scroll: _ScrollState) -> bool:
    """Clique « voir plus » s'il y en a un (nombre de clics plafonné)."""
    more = page.locator("button", has_text=LOAD_MORE)
    if scroll.clicks >= MAX_LOAD_MORE or not more.count() or not more.first.is_visible():
        return False
    more.first.click()
    scroll.clicks, scroll.bottom = scroll.clicks + 1, 0
    _settle(page)
    scroll.last_growth = time.monotonic()
    return True


def _finish_scroll(page: Page, images: dict[str, tuple[str, ...]], complete: bool) -> None:
    """Passe finale sur les images restées non chargées (inutile si tout est déjà reçu)."""
    for _ in range(0 if complete else SWEEP_ROUNDS):
        # une image en échec peut réussir au deuxième ou troisième essai
        if not _sweep(page, images):
            break
    _settle(page)
    _read_state(page, images)


def _scroll(page: Page) -> list[str]:
    """Fait défiler comme un lecteur, pour déclencher les chargements à la demande.

    Un instantané complet de la page coûte cher sur un long chapitre : on suit les images par un
    petit script à chaque pas, et on ne prend un vrai instantané qu'au début, de temps en temps
    et à la fin. Un instantané synthétique reprend toutes les images vues."""
    _settle(page, FIRST_SETTLE_MS)
    snapshots = [page.content()]
    images: dict[str, tuple[str, ...]] = {}
    state = _read_state(page, images)
    deadline = time.monotonic() + MAX_SECONDS
    scroll = _ScrollState(last_growth=time.monotonic(), known=(len(images), state["loaded"]))
    size = page.viewport_size or DEFAULT_VIEWPORT
    # La molette agit sur ce qui est sous le pointeur : au centre, on atteint le lecteur du site.
    page.mouse.move(size["width"] / 2, size["height"] / 2)
    capture, began, early = current_capture.get(), time.monotonic(), False
    for count in range(1, MAX_SCROLLS + 1):
        seen = len(state["imgs"])
        _move(page, _step_size(state, scroll.back))
        state = _wait_images(page, images, seen)
        if count % SNAPSHOT_EVERY == 0 and (html := page.content()) != snapshots[-1]:
            snapshots.append(html)
        scroll.note_growth(len(images), state)
        if scroll.list_is_complete(state, capture):
            early = True
            break
        scroll.turn(state["end"])
        if scroll.settled_at_bottom():
            if _load_more(page, scroll):
                continue
            break
        if time.monotonic() > deadline:
            break
    log.debug("Défilement : %d pas en %.1f s%s, %d image(s) vue(s)", count, time.monotonic() - began,
              " (liste complète, arrêt anticipé)" if early else "", len(images))
    _finish_scroll(page, images, bool(early and capture and capture.covers(images)))
    if images:
        snapshots.append(_synthetic_snapshot(images))
    snapshots.append(page.content())
    return snapshots
