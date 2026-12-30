"""Ce que font les requêtes, sans HTTP : ajouter, piloter une série, changer les réglages."""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from . import activity, config, progress, work
from .crawler import find_series
from .fetch import FetchError, check_url
from .models import LANGS, TRANSLATORS, BadRequest, require
from .pipeline import edit_page

if TYPE_CHECKING:
    from .server import App

MAX_TRIAL_CHAPTER = 9999
MAX_TEXT_LENGTH = 2000  # une traduction corrigée à la main
MODEL_NAME = re.compile(r"[\w.:/-]*")
MAX_MODEL_NAME = 80


def preview(app: App, data: dict[str, Any]) -> dict[str, Any]:
    """Lit la page d'une série : titre et chapitres trouvés."""
    url = require(data, "url", kind=str)
    progress.current.start(url)
    began = time.monotonic()
    fetcher = app.make_fetcher()
    try:
        title, chapters = find_series(
            fetcher, url, data.get("selector") or None, bool(data.get("browser"))
        )
    except FetchError as exc:
        progress.current.fail(str(exc), exc.status)
        activity.log("error", f"Lecture du site impossible : {str(exc)[:120]}")
        raise
    except Exception:
        progress.current.fail("Erreur interne : consultez le journal")
        raise
    finally:
        fetcher.close()
    progress.current.finish()
    activity.log("ok", f"Site lu : {len(chapters)} chapitres trouvés", dur=time.monotonic() - began)
    return {"title": title, "chapters": [vars(c) for c in chapters]}


def _check_series_urls(app: App, url: str, chapters: list[Any]) -> None:
    """Refuse tout de suite une adresse privée (un contrôle par site, pas par chapitre)."""
    fetcher = app.make_fetcher()
    try:
        allow_private = fetcher.allow_private
    finally:
        fetcher.close()
    urls = [url]
    for chapter in chapters:
        if not isinstance(chapter, dict) or not isinstance(chapter.get("url"), str):
            raise BadRequest("Chapitre invalide")
        urls.append(chapter["url"])
    for one_per_site in {urlparse(u).hostname or u: u for u in urls}.values():
        check_url(one_per_site, allow_private)


def add_series(app: App, data: dict[str, Any]) -> dict[str, Any]:
    lib = app.library
    if data.get("confirm") is not True:
        raise FetchError("Confirmez que la licence autorise la traduction")
    url = require(data, "url", kind=str)
    title = str(require(data, "title"))
    lang = require(data, "lang", LANGS)
    translator = require(data, "translator", TRANSLATORS)
    chapters = require(data, "chapters", kind=list)
    _check_series_urls(app, url, chapters)
    with lib.lock:
        sid = lib.add(url, title, lang, translator, chapters)
        lib.update(sid, image_selector=str(data.get("image_selector") or "") or None,
                   browser=bool(data.get("browser")))
    activity.log("info", f"Série ajoutée : {title[:80]} ({len(chapters)} chapitres)")
    app.worker.wake.set()
    return {"id": sid}


def series_action(app: App, sid: str, action: str) -> None:
    title = app.library.get(sid)["title"]  # KeyError -> 404
    if action == "delete":
        app.library.delete(sid)
        if app.worker.active and app.worker.active[0] == sid:
            work.current.idle()  # le bandeau ne doit plus montrer un travail abandonné
        activity.log("info", f"Série supprimée : {title[:80]}")
    elif action == "reset":
        app.release(sid)
        app.library.reset_series(sid)
        activity.log("info", f"Série réinitialisée : {title[:80]}")
        app.worker.wake.set()
    else:
        app.library.set_paused(sid, action == "pause")
        activity.log("pause" if action == "pause" else "info",
                     f"{'Pause' if action == 'pause' else 'Reprise'} : {title[:80]}")
        app.worker.wake.set()


def chapter_action(app: App, sid: str, cid: str, action: str) -> None:
    lib = app.library
    lib.check_chapter(sid, cid)  # KeyError -> 404
    title = next(c["title"] for c in lib.get(sid)["chapters"] if c["id"] == cid)
    if action == "retry":
        lib.retry_chapter(sid, cid)
        activity.log("info", f"Nouvel essai demandé : {title[:80]}")
    else:
        released = app.release(sid, cid)
        lib.reset_chapter(sid, cid, removed=action == "delete")
        if released:  # c'est la réinitialisation qui a mis la série en pause : on la relance
            lib.set_paused(sid, False)
        activity.log("info", f"{title[:80]} " + (
            "supprimé (pages et images effacées)" if action == "delete" else "réinitialisé"))
    app.worker.wake.set()


def correct_page(app: App, sid: str, cid: str, number: int, data: dict[str, Any]) -> None:
    texts = require(data, "texts", kind=dict)
    edit_page(app.library.page_dir(sid, cid, number), texts, MAX_TEXT_LENGTH)


def redo_page(app: App, sid: str, cid: str, number: int) -> None:
    app.library.request_redo(sid, cid, number)
    app.worker.wake.set()


def _check_hardware(value: object) -> tuple[str, int] | None:
    """(modèle, parallélisme) demandés, ou None pour revenir au réglage d'origine."""
    if value is None or value is False:
        return None
    if not isinstance(value, dict):
        raise BadRequest("Réglage du matériel invalide")
    model, parallel = value.get("model", ""), value.get("parallel", 1)
    if not isinstance(model, str) or len(model) > MAX_MODEL_NAME or not MODEL_NAME.fullmatch(model):
        raise BadRequest("Nom de modèle invalide")
    if (isinstance(parallel, bool) or not isinstance(parallel, int)
            or not 1 <= parallel <= config.MAX_PARALLEL):
        raise BadRequest(f"Le parallélisme va de 1 à {config.MAX_PARALLEL}")
    return model, parallel


def _check_trial(data: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    if "trial" in data:
        values["trial"] = bool(data["trial"])
    if "trial_chapter" in data:
        rank = data["trial_chapter"]
        if rank in (None, ""):
            rank = 0
        if isinstance(rank, bool) or not isinstance(rank, int) or not 0 <= rank <= MAX_TRIAL_CHAPTER:
            raise BadRequest(f"Le chapitre d'essai va de 1 à {MAX_TRIAL_CHAPTER} (0 : automatique)")
        values["trial_chapter"] = rank
    return values


def update_settings(app: App, data: dict[str, Any]) -> bool:
    """Tout est vérifié avant d'appliquer quoi que ce soit. True si le jeton a changé."""
    values = _check_trial(data)
    hardware_set = "hardware" in data  # bouton « Appliquer » : modèle et parallélisme conseillés
    chosen = _check_hardware(data["hardware"]) if hardware_set else None
    rotated = "lan" in data and app.set_lan(bool(data["lan"]))
    if hardware_set:
        app.choose_hardware(chosen)
    if values:
        app.apply_settings(values)
    return rotated
