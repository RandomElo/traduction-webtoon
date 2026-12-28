"""Traduit en arrière-plan les chapitres en attente. L'état est sur disque : tout reprend."""

from __future__ import annotations

import logging
import threading

from .browser import CaptchaError
from .crawler import Fetcher, chapter_images
from .library import Library
from .pipeline import process_image
from .translate import TranslateError

RETRY_DELAYS = (60, 300, 900)

log = logging.getLogger(__name__)


class Worker(threading.Thread):
    def __init__(self, library: Library, make_fetcher=Fetcher, detector="auto"):
        super().__init__(daemon=True)
        self.library = library
        self.make_fetcher = make_fetcher
        self.detector = detector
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
            task = self.next_task()
            if task is None:
                self.wake.wait(5)
                self.wake.clear()
                continue
            self.run_chapter(*task)

    def _paused(self, sid: str) -> bool:
        try:
            return self.stopping.is_set() or self.library.get(sid).get("paused", False)
        except KeyError:
            return True

    def _translate_page(self, series: dict, url: str, image, folder) -> None:
        for delay in (*RETRY_DELAYS, None):
            try:
                process_image(
                    image, url, folder, source_lang=series["lang"],
                    translator=series["translator"], detector=self.detector,
                )
                return
            except TranslateError as exc:
                if delay is None:
                    raise
                log.warning("%s Nouvel essai dans %d s.", exc, delay)
                self.library.update(series["id"], error=f"{exc} Nouvel essai dans {delay} s.")
                if self.stopping.wait(delay) or self._paused(series["id"]):
                    raise

    def run_chapter(self, series: dict, chapter: dict) -> None:
        sid, cid = series["id"], chapter["id"]
        log.info("Chapitre %s de « %s » : %s", cid, series["title"], chapter["url"])
        self.library.update(sid, cid, status="running", error="")
        fetcher = self.make_fetcher()
        try:
            images = chapter_images(
                fetcher, chapter["url"], series.get("image_selector"), series.get("browser", False)
            )
            self.library.update(sid, cid, pages=len(images))
            for number, (url, image) in enumerate(images, 1):
                if self._paused(sid):
                    self.library.update(sid, cid, status="pending")
                    return
                folder = self.library.page_dir(sid, cid, number)
                if not (folder / "final.png").is_file():
                    log.info("Page %d/%d", number, len(images))
                    self._translate_page(series, url, image, folder)
                    for name in ("clean.png", "debug.png"):
                        (folder / name).unlink(missing_ok=True)
                self.library.update(sid, cid, done=number)
                self.library.update(sid, error="")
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
