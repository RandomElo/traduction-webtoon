"""Traduit en arrière-plan les chapitres en attente. L'état est sur disque : tout reprend."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from pathlib import Path

from PIL import Image

from .browser import CaptchaError
from .crawler import Fetcher, chapter_images, stored_images
from .library import Library, write_json
from .models import PageDir
from .pipeline import Options, process_image
from .translate import PermanentTranslateError, TranslateError

RETRY_DELAYS = (60, 300, 900)

log = logging.getLogger(__name__)


class Worker(threading.Thread):
    def __init__(
        self,
        library: Library,
        make_fetcher: Callable[[], Fetcher] = Fetcher,
        detector: str = "auto",
        api_key: Callable[[], str] = lambda: "",
    ):
        super().__init__(daemon=True)
        self.library = library
        self.make_fetcher = make_fetcher
        self.detector = detector
        self.api_key = api_key  # lu à chaque page : la clé peut changer pendant le travail
        self.wake = threading.Event()
        self.stopping = threading.Event()

    def next_task(self) -> tuple[dict, dict] | None:
        for series in self.library.list():
            if series.get("paused"):
                continue
            for chapter in series["chapters"]:
                if chapter["status"] in ("pending", "running"):
                    return series, chapter
        return None

    def run(self) -> None:
        while not self.stopping.is_set():
            try:
                task = self.next_task()
                if task is None:
                    self.wake.wait(5)
                    self.wake.clear()
                    continue
                self.run_chapter(*task)
            except Exception:
                # Un series.json illisible ne doit pas tuer le worker : on réessaie plus tard.
                log.exception("Erreur inattendue dans la file de traduction")
                self.stopping.wait(5)

    def _paused(self, sid: str) -> bool:
        try:
            return self.stopping.is_set() or self.library.get(sid).get("paused", False)
        except KeyError:
            return True

    def _translate_page(self, series: dict, url: str, image: Image.Image, folder: Path) -> None:
        for delay in (*RETRY_DELAYS, None):
            try:
                process_image(
                    image, url, folder,
                    options=Options(
                        source_lang=series["lang"], translator=series["translator"],
                        detector=self.detector, api_key=self.api_key(),
                    ),
                )
                return
            except PermanentTranslateError:
                raise
            except TranslateError as exc:
                if delay is None:
                    raise
                log.warning("%s Nouvel essai dans %d s.", exc, delay)
                self.library.update(series["id"], error=f"{exc} Nouvel essai dans {delay} s.")
                self.wake.clear()
                # « Reprendre » (wake) relance l'essai tout de suite ; l'arrêt ou la pause l'annulent.
                self.wake.wait(delay)
                if self.stopping.is_set() or self._paused(series["id"]):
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

    def run_chapter(self, series: dict, chapter: dict) -> None:
        sid, cid = series["id"], chapter["id"]
        log.info("Chapitre %s de « %s » : %s", cid, series["title"], chapter["url"])
        self.library.update(sid, cid, status="running", error="")
        fetcher = self.make_fetcher()
        try:
            pages_file = self.library.chapter_dir(sid, cid) / "pages.json"
            if links := self._page_links(pages_file):
                images = stored_images(fetcher, chapter["url"], links)
            else:
                images = chapter_images(
                    fetcher, chapter["url"], series.get("image_selector"),
                    series.get("browser", False),
                )
                if self.library.update(sid, cid):  # la série existe encore
                    write_json(pages_file, {"pages": [url for url, _ in images]})
            self.library.update(sid, cid, pages=len(images))
            for number, (url, load) in enumerate(images, 1):
                if self._paused(sid):
                    self.library.update(sid, cid, status="pending")
                    return
                folder = self.library.page_dir(sid, cid, number)
                if not PageDir(folder).has_final():
                    log.info("Page %d/%d", number, len(images))
                    self._translate_page(series, url, load(), folder)
                    PageDir(folder).cleanup()
                if not self.library.update(sid, cid, clear_error=True, done=number):
                    return  # série supprimée en cours de route
            self.library.update(sid, cid, status="done")
            log.info("Chapitre %s terminé (%d pages)", cid, len(images))
        except CaptchaError as exc:
            log.warning("Série mise en pause : %s", exc)
            self.library.update(sid, cid, status="pending")
            self.library.update(sid, paused=True, error=f"{exc}. Cliquez sur Reprendre.")
        except TranslateError as exc:
            # Le traducteur ne répond plus : inutile d'enchaîner les chapitres.
            log.error("Série mise en pause, traducteur en échec : %s", exc)
            self.library.update(sid, cid, status="pending")
            self.library.update(sid, paused=True, error=str(exc))
        except Exception as exc:
            log.exception("Chapitre %s en échec", cid)
            self.library.update(sid, cid, status="failed", error=str(exc)[:300])
        finally:
            fetcher.close()
            self.library.discard_orphan(sid)
