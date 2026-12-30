"""Traduit en arrière-plan les chapitres en attente. L'état est sur disque : tout reprend."""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from . import activity, config, hardware, work
from .browser import CaptchaError
from .crawler import Fetcher, chapter_images, stored_images
from .library import Library, write_json
from .models import Page, PageDir
from .pipeline import (
    Cancelled,
    Options,
    Prepared,
    finish_image,
    prepare_image,
    process_image,
    resolve_translator,
)
from .translate import PermanentTranslateError, TranslateError, unload_ollama

RETRY_DELAYS = (60, 300, 900)
POLL_SECONDS = 0.5  # contrôle de la pause pendant que des pages sont en cours
REMOTE_ENGINES = ("google",)  # des appels en parallèle sont sans danger
MAX_REMOTE_CALLS = 4
AHEAD = 2  # pages préparées (détection, lecture) en avance sur celle qui se traduit : mémoire bornée

log = logging.getLogger(__name__)


class _SeriesDeleted(Cancelled):
    pass


class _Abandoned(Cancelled):
    """Page préparée en avance puis abandonnée (pause, arrêt, échec d'une autre page)."""


class _Wake(threading.Event):
    """Réveil du worker (« Reprendre », arrêt, nouvelle tâche).

    Chaque attente de nouvel essai prend son propre événement : un réveil n'est jamais avalé par
    une autre page qui efface un drapeau partagé."""

    def __init__(self) -> None:
        super().__init__()
        self._waiters: set[threading.Event] = set()
        self._waiters_lock = threading.Lock()

    def set(self) -> None:
        with self._waiters_lock:
            for waiter in self._waiters:
                waiter.set()
        super().set()

    @contextlib.contextmanager
    def waiter(self):
        """Événement privé, réveillé par tout `set()` fait pendant le bloc (inscrit dès l'entrée)."""
        mine = threading.Event()
        with self._waiters_lock:
            self._waiters.add(mine)
        try:
            yield mine
        finally:
            with self._waiters_lock:
                self._waiters.discard(mine)


@dataclass
class _Staged:
    """Page chargée et préparée en avance (`prepared` vide : à refaire en entier, `error` : l'échec)."""

    image: Image.Image
    reused: bool
    prepared: Prepared | None = None
    error: TranslateError | None = None


class Worker(threading.Thread):
    def __init__(
        self,
        library: Library,
        make_fetcher: Callable[[], Fetcher] = Fetcher,
        detector: str = "auto",
        trial: Callable[[], tuple[bool, int]] = lambda: (False, 0),
    ):
        super().__init__(daemon=True)
        self.library = library
        self.make_fetcher = make_fetcher
        self.detector = detector
        self.trial = trial  # (mode essai actif, rang du chapitre d'essai : 0 ou 1 = automatique), lu à chaque tâche
        self.wake = _Wake()
        self.stopping = threading.Event()
        self.active: tuple[str, str] | None = None  # (série, chapitre) en cours de traitement
        self.on_speed: Callable[[float], None] | None = None  # reçoit la vitesse mesurée (s / page)
        self._used_ollama = False  # un modèle a pu être chargé : à libérer quand la file est vide

    @staticmethod
    def trial_chapter(series: dict, rank: int = 0) -> dict | None:
        """Le seul chapitre autorisé en mode essai (None : la série a terminé son essai).

        Rang 2 et plus : le chapitre à cette position dans la liste. Sinon (automatique) : le
        premier chapitre non terminé, tant qu'aucun chapitre n'a déjà fini comme chapitre d'essai."""
        chapters = series["chapters"]
        if 1 < rank <= len(chapters):
            chapter = chapters[rank - 1]
            return None if chapter["status"] in ("done", "removed") else chapter
        if any(c["status"] == "done" and c.get("essai") for c in chapters):
            return None
        return next((c for c in chapters if c["status"] not in ("done", "removed")), None)

    def next_task(self) -> tuple[dict, dict] | None:
        """Page à refaire d'abord ; sinon le premier chapitre à traduire.

        En mode essai, un seul chapitre par série compte (voir `trial_chapter`)."""
        series_list = [s for s in self.library.list() if not s.get("paused")]
        for series in series_list:
            for chapter in series["chapters"]:
                if chapter.get("redo"):
                    return series, chapter
        trial_on, rank = self.trial()
        for series in series_list:
            if trial_on:
                chapter = self.trial_chapter(series, rank)
                if chapter and chapter["status"] in ("pending", "running", "trial"):
                    return series, chapter
                continue
            for chapter in series["chapters"]:
                if chapter["status"] in ("pending", "running", "trial"):
                    return series, chapter
        return None

    def run(self) -> None:
        hardware.lower_priority()  # la traduction ne doit pas faire ramer le PC
        while not self.stopping.is_set():
            try:
                task = self.next_task()
                if task is None:
                    self._release_model()
                    if (snap := work.current.snapshot()) and snap["state"] != "paused":
                        work.current.idle()
                    self.wake.wait(5)
                    self.wake.clear()
                    continue
                self.run_chapter(*task)
            except Exception:
                # Un series.json illisible ne doit pas tuer le worker : on réessaie plus tard.
                log.exception("Erreur inattendue dans la file de traduction")
                self.stopping.wait(5)

    def _release_model(self) -> None:
        """File vide : Ollama libère tout de suite le modèle (sinon il garde ~10 Go de mémoire
        jusqu'à la fin du délai `keep_alive`)."""
        if not self._used_ollama:
            return
        self._used_ollama = False
        try:
            if unload_ollama():
                log.info("Modèle Ollama bientôt libéré (plus rien à traduire)")
        except Exception:
            log.debug("Déchargement du modèle impossible", exc_info=True)

    def _paused(self, sid: str) -> bool:
        try:
            return self.stopping.is_set() or self.library.get(sid).get("paused", False)
        except KeyError:
            return True

    def _step_for(self, sid: str) -> Callable[..., None]:
        """Rappel d'étape qui interrompt la page dès que la série est supprimée."""
        def step(name: str, **info: Any) -> None:
            try:
                self.library.get(sid)
            except KeyError:
                raise _SeriesDeleted from None
            work.current.step(name, **info)
        return step

    def _translate_page(
        self, series: dict, url: str, image: Image.Image, folder: Path,
        gate: threading.Semaphore | None = None, abort: threading.Event | None = None,
        reused: bool = False, prepared: Prepared | None = None,
        error: TranslateError | None = None,
    ) -> Page | None:
        """`prepared` : détection et lecture déjà faites (seule la fin est à faire, y compris
        à chaque nouvel essai). `error` : échec de cette préparation, traité comme un premier essai."""
        step = self._step_for(series["id"])
        for delay in (*RETRY_DELAYS, None):
            try:
                if error is not None:
                    failure, error = error, None
                    raise failure
                if prepared is not None:
                    return finish_image(prepared, on_step=step, gate=gate)
                return process_image(
                    image, url, folder,
                    options=Options(
                        source_lang=series["lang"], translator=series["translator"],
                        detector=self.detector,
                        on_step=step, gate=gate, original_saved=reused,
                    ),
                )
            except PermanentTranslateError:
                raise
            except TranslateError as exc:
                if delay is None or (abort is not None and abort.is_set()):
                    raise
                # Inscrit avant d'annoncer l'attente : un « Reprendre » juste après n'est pas perdu.
                with self.wake.waiter() as mine:
                    log.warning("%s Nouvel essai dans %d s.", exc, delay)
                    self.library.update(series["id"], error=f"{exc} Nouvel essai dans {delay} s.")
                    work.current.retry(work.shorten(str(exc).splitlines()[0], 120), delay)
                    activity.log("pause", f"Nouvel essai dans {delay} s : "
                                 + work.shorten(str(exc).splitlines()[0], 100))
                    # « Reprendre » relance l'essai tout de suite ; l'arrêt ou la pause l'annulent.
                    mine.wait(delay)
                if self.stopping.is_set() or self._paused(series["id"]) or (abort and abort.is_set()):
                    raise

    def _page_links(self, path: Path) -> list[str] | None:
        """Adresses des pages mémorisées au premier passage (numérotation stable à la reprise)."""
        try:
            links = json.loads(path.read_text("utf-8"))["pages"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if isinstance(links, list) and links and all(isinstance(u, str) for u in links):
            return links
        return None

    def _gate(self, series: dict, workers: int) -> threading.Semaphore:
        """Appels au traducteur simultanés : un seul pour Ollama et le mode hors ligne (le PC est
        déjà plein), quelques-uns pour Google (appels réseau)."""
        engine = resolve_translator(series["translator"])
        return threading.Semaphore(min(workers, MAX_REMOTE_CALLS) if engine in REMOTE_ENGINES else 1)

    @staticmethod
    def _saved_original(paths: PageDir) -> tuple[Image.Image | None, bool]:
        """Refaire ou reprise : la copie de la page (original.png) fait foi."""
        if paths.original.is_file():
            try:
                with Image.open(paths.original) as saved:
                    return saved.convert("RGB"), True
            except (OSError, ValueError):
                log.warning("original.png illisible, page relue à la source : %s", paths.original)
        return None, False

    def _stage(
        self, series: dict, number: int, url: str, load: Callable[[], Image.Image], folder: Path,
        gate: threading.Semaphore | None, live: set[int], abort: threading.Event,
    ) -> _Staged:
        """Étapes sans traducteur d'une page à venir : chargement, détection, lecture du texte.

        L'affichage en direct ne suit cette page que lorsqu'elle est devenue la page en cours."""
        sid = series["id"]
        try:
            self.library.get(sid)
        except KeyError:
            raise _SeriesDeleted from None
        if abort.is_set() or self._paused(sid):  # pause ou arrêt : inutile de préparer
            raise _Abandoned
        image, reused = self._saved_original(PageDir(folder))
        if image is None:
            image = load()
        step = self._step_for(sid)

        def on_step(name: str, **info: Any) -> None:
            if number in live:
                step(name, **info)
            else:
                try:
                    self.library.get(sid)
                except KeyError:
                    raise _SeriesDeleted from None

        try:
            prepared = prepare_image(
                image, url, folder,
                options=Options(
                    source_lang=series["lang"], translator=series["translator"],
                    detector=self.detector,
                    on_step=on_step, gate=gate, original_saved=reused,
                ),
            )
        except PermanentTranslateError:
            raise
        except TranslateError as exc:
            return _Staged(image, reused, None, exc)
        return _Staged(image, reused, prepared)

    def _one_page(
        self, series: dict, number: int, url: str, load: Callable[[], Image.Image], folder: Path,
        gate: threading.Semaphore | None, abort: threading.Event | None,
        staged: Future | None = None,
    ) -> None:
        log.info("Page %d", number)
        began = time.monotonic()
        paths = PageDir(folder)
        prepared = error = None
        if staged is not None:  # préparée en avance (ou en cours) par le fil de préparation
            ready: _Staged = staged.result()
            if abort is not None and abort.is_set():
                raise _Abandoned
            image, reused, prepared, error = ready.image, ready.reused, ready.prepared, ready.error
        else:
            image, reused = self._saved_original(paths)
            if image is None:
                image = load()
        page = self._translate_page(series, url, image, folder, gate, abort, reused, prepared, error)
        paths.cleanup()
        # original.png et final.png sont là : l'image brute téléchargée ne sert plus.
        discard = getattr(load, "discard", None)
        if discard and paths.original.is_file() and paths.has_final():
            discard()
        work.current.page_done(page.blocks if page else None, number=number)
        bubbles = len(page.blocks) if page else 0
        activity.log("ok", f"Page {number} traduite ({bubbles} bulle{'s' if bubbles > 1 else ''})",
                     dur=time.monotonic() - began)

    def _process_pages(self, series: dict, chapter: dict, images: list, only: int = 0) -> bool:
        """Traduit les pages du chapitre (plusieurs à la fois selon TRADUCTION_WEBTOON_PARALLEL).

        `only` : numéro d'une seule page à traiter (page à refaire).

        Retourne False si le travail s'arrête avant la fin (pause, arrêt, série supprimée)."""
        sid, cid = series["id"], chapter["id"]
        workers = min(config.parallel(), 1 if only else max(len(images), 1))
        gate = self._gate(series, workers) if workers > 1 else None
        finished: set[int] = set()  # pages terminées ; `done` en compte le début contigu
        todo = iter([(only, images[only - 1])] if only else enumerate(images, 1))
        running: dict[Future, int] = {}
        # Plusieurs pages à faire : un fil prépare (chargement, détection, lecture) les pages
        # suivantes pendant que les autres se traduisent. Une page à la fois (workers == 1), ou
        # une page seule à refaire : tout reste dans le fil de la page, comme avant.
        staged_on = workers > 1 and not only and len(images) > 1
        remote = resolve_translator(series["translator"]) in REMOTE_ENGINES
        prep_pool = ThreadPoolExecutor(max_workers=2 if remote else 1, thread_name_prefix="prep") \
            if staged_on else None
        ahead: deque[tuple[int, str, Callable, Path, Future | None]] = deque()
        live: set[int] = set()  # pages en cours : seules elles pilotent l'affichage des étapes
        abort = threading.Event()
        failure: BaseException | None = None
        stopped = False

        def record(number: int) -> bool:
            finished.add(number)
            if only:  # pages sautées : le début contigu ne dit rien, on compte les pages faites
                return self.library.update(
                    sid, cid, clear_error=True, done=len(self.library.pages(sid, cid)))
            contiguous = 0
            while contiguous + 1 in finished:
                contiguous += 1
            return self.library.update(sid, cid, clear_error=True, done=contiguous)

        def pull() -> bool:
            """Prend la page suivante dans la file et lance sa préparation en avance."""
            item = next(todo, None)
            if item is None:
                return False
            number, (url, load) = item
            folder = self.library.page_dir(sid, cid, number)
            future = None
            if prep_pool is not None and not PageDir(folder).has_final():
                future = prep_pool.submit(self._stage, series, number, url, load, folder, gate, live, abort)
            ahead.append((number, url, load, folder, future))
            return True

        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="page")
        try:
            while True:
                # Les pages partent dans l'ordre, `workers` au plus en cours.
                while failure is None and not stopped and len(running) < workers:
                    if self._paused(sid):
                        self.library.update(sid, cid, status="pending")
                        stopped = True
                        break
                    while len(ahead) <= AHEAD and pull():
                        pass
                    if not ahead:
                        break
                    number, url, load, folder, staged = ahead.popleft()
                    live.add(number)
                    work.current.begin_page(number)
                    if PageDir(folder).has_final():
                        work.current.page_done(skipped=True, number=number)
                        live.discard(number)
                        if not record(number):
                            work.current.idle()
                            abort.set()
                            return False  # série supprimée en cours de route
                        continue
                    if workers == 1:  # mode une à une : dans ce fil, comme avant
                        try:
                            self._one_page(series, number, url, load, folder, None, None)
                        except _SeriesDeleted:
                            work.current.idle()
                            return False
                        if not record(number):
                            work.current.idle()
                            return False
                        continue
                    running[pool.submit(
                        self._one_page, series, number, url, load, folder, gate, abort, staged)] = number
                if not running:
                    break
                done, _ = wait(running, timeout=POLL_SECONDS, return_when=FIRST_COMPLETED)
                for future in done:
                    number = running.pop(future)
                    live.discard(number)
                    try:
                        future.result()
                    except _Abandoned:
                        continue  # pas comptée : la pause ou l'échec qui l'a causé est déjà géré
                    except BaseException as exc:  # noqa: BLE001 - relancée plus bas, dans l'ordre
                        if failure is None:
                            failure = exc
                            abort.set()
                            self.wake.set()  # sort les pages qui attendent un nouvel essai
                        continue
                    if not record(number) and failure is None:
                        failure = _SeriesDeleted()
                        abort.set()
                        self.wake.set()
                if failure is None and not stopped and self._paused(sid):
                    self.library.update(sid, cid, status="pending")
                    stopped = True
        except BaseException:
            abort.set()
            raise
        finally:
            for *_, future in ahead:  # préparations en avance jamais utilisées
                if future is not None:
                    future.cancel()
            if prep_pool is not None:
                prep_pool.shutdown(wait=True)
            pool.shutdown(wait=True)  # les pages en cours se terminent avant de rendre la main
        if isinstance(failure, _SeriesDeleted):
            work.current.idle()
            return False
        if failure is not None:
            raise failure
        if stopped:
            work.current.idle()
            return False
        return True

    def _redo_waiting(self, sid: str, cid: str, handled: int) -> bool:
        """Une page à refaire est demandée et pas encore refaite (autre que `handled`, ou sans
        image finale)."""
        try:
            asked = next(int(c.get("redo") or 0) for c in self.library.get(sid)["chapters"]
                         if c["id"] == cid)
        except (KeyError, StopIteration):
            return False
        if not asked:
            return False
        return asked != handled or not PageDir(self.library.page_dir(sid, cid, asked)).has_final()

    def run_chapter(self, series: dict, chapter: dict) -> None:
        sid, cid = series["id"], chapter["id"]
        log.info("Chapitre %s de « %s » : %s", cid, series["title"], chapter["url"])
        redo = int(chapter.get("redo") or 0)
        trial_on = self.trial()[0]
        previous = chapter["status"]
        began = time.monotonic()
        self.active = (sid, cid)
        self.library.update(sid, cid, status="running", error="")
        work.current.begin_chapter(sid, series["title"], chapter["title"])
        fetcher = self.make_fetcher()
        if resolve_translator(series["translator"]) == "ollama":
            self._used_ollama = True
        try:
            pages_file = self.library.chapter_dir(sid, cid) / "pages.json"
            store = self.library.chapter_dir(sid, cid) / "originals"
            known = bool(links := self._page_links(pages_file))
            if known:
                images = stored_images(fetcher, chapter["url"], links, store)
            else:
                images = chapter_images(
                    fetcher, chapter["url"], series.get("image_selector"),
                    series.get("browser", False), store,
                )
                if self.library.update(sid, cid):  # la série existe encore
                    write_json(pages_file, {"pages": [url for url, _ in images]})
            self.library.update(sid, cid, pages=len(images))
            if not known:
                activity.log("ok", f"{chapter['title']} lu : {len(images)} pages trouvées",
                             dur=time.monotonic() - began)
            only = min(redo, len(images))
            work.current.set_pages(1 if only else len(images), trial=trial_on and not redo)
            if trial_on and not redo:
                activity.log("info", f"Mode essai : chapitre {chapter['title']} seulement")
            if not self._process_pages(series, chapter, images, only):
                return
            complete = len(self.library.pages(sid, cid)) >= len(images)
            if complete:
                status = "done"
            elif redo:
                status = previous if previous in ("pending", "trial") else "trial"
            else:
                status = "trial" if trial_on else "pending"
            extra = {"essai": True} if complete and trial_on and not redo else {}
            with self.library.lock:  # une demande de « refaire » a pu arriver pendant le travail
                if self._redo_waiting(sid, cid, redo):
                    status, values = "pending" if status == "done" else status, {}
                else:
                    values = {"redo": 0, **extra}
                self.library.update(sid, cid, status=status, **values)
            log.info("Chapitre %s terminé (%d pages)", cid, len(images))
            if (speed := work.current.last_speed()) and self.on_speed:
                self.on_speed(speed)
            if status == "done":
                activity.log("ok", f"{chapter['title']} terminé ({len(images)} pages)",
                             dur=time.monotonic() - began)
            work.current.idle()
        except CaptchaError as exc:
            log.warning("Série mise en pause : %s", exc)
            self.library.update(sid, cid, status="pending")
            self.library.update(sid, paused=True, error=f"{exc}. Cliquez sur Reprendre.")
            work.current.pause(work.shorten(str(exc), 120))
            activity.log("pause", f"En pause : {work.shorten(str(exc), 120)}")
        except TranslateError as exc:
            # Le traducteur ne répond plus : inutile d'enchaîner les chapitres.
            log.error("Série mise en pause, traducteur en échec : %s", exc)
            self.library.update(sid, cid, status="pending")
            self.library.update(sid, paused=True, error=str(exc))
            work.current.pause(work.shorten(str(exc).splitlines()[0], 120))
            activity.log("pause", f"En pause, traducteur en échec : "
                         f"{work.shorten(str(exc).splitlines()[0], 120)}")
        except Exception as exc:
            log.exception("Chapitre %s en échec", cid)
            self.library.update(sid, cid, status="failed", error=str(exc)[:300], redo=0)
            work.current.pause(work.shorten(str(exc), 120), failed=True)
            activity.log("error", f"Échec de {chapter['title']} : {work.shorten(str(exc), 120)}")
        finally:
            self.active = None
            fetcher.close()
            self.library.discard_orphan(sid)
