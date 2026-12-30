"""Page d'une série : lit la liste des chapitres, sans défiler comme un chapitre."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from .challenge import _page_errors
from .scroll import _SCROLLER_JS, LOAD_MORE, MAX_SCROLLS

if TYPE_CHECKING:
    from playwright.sync_api import Page

log = logging.getLogger("traduction_webtoon.browser")

PageCallback = Callable[[int, int | None, str], None]  # (n° de page lue, total ou None, HTML)


# --- Page d'une série : lire la liste des chapitres, pas la défiler comme un chapitre -----------
LIST_WAIT_S = 8.0  # attente maximale que la liste s'affiche (chargée après la page)
LIST_STABLE_S = 0.3  # liens de chapitres inchangés depuis ce délai : la liste est là
LIST_BARE_STABLE_S = 4.0  # sans aucun lien qui ressemble à un chapitre : on patiente plus
LIST_POLL_MS = 100
FAST_POLL_MS = LIST_POLL_MS // 2  # pendant un changement de page attendu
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
PAGER_JS = (Path(__file__).parent / "js" / "pager.js").read_text("utf-8")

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
        except _page_errors():  # navigation en cours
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
        except _page_errors():
            if page.is_closed():
                raise
            sig = None
        if sig is not None and sig != before:
            if sig == changed:
                return True
            changed = sig
        page.wait_for_timeout(FAST_POLL_MS)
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
        except _page_errors():  # navigation en cours
            if page.is_closed():
                raise
            sig, info = None, None
        if sig and sig != before and info and (expected is None or info["current"] == expected):
            if sig == previous:
                return info
            previous = sig
        page.wait_for_timeout(FAST_POLL_MS)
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
    no_news = 0  # pages de suite sans nouveau lien

    def take(total: int | None) -> int:
        nonlocal no_news
        html = page.content()
        links = page.evaluate(LIST_LINKS_JS)
        new = len(set(links) - seen)
        seen.update(links)
        no_news = 0 if new else no_news + 1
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
            if no_news >= PAGER_NO_NEWS or time.monotonic() > deadline:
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
