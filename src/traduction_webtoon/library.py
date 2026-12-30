"""Bibliothèque sur disque : series.json par série, un dossier par chapitre et par page."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import zipfile
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image

from .models import FINAL_NAME, PageDir

log = logging.getLogger(__name__)

ID_RE = re.compile(r"^[a-z0-9-]{1,80}$")


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Temporaire unique (deux écrivains ne se mélangent pas), créé directement en 0600.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=2))
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


WEBP_MAX_SIDE = 16383  # limite du format : au-delà (très long ruban), l'image reste en PNG
WEBP_QUALITY = 85


def light_variant(image: Path) -> Path | None:
    """Copie WebP d'une page, bien plus légère pour le téléphone, gardée à côté du PNG.

    None si l'image ne tient pas dans ce format. FileNotFoundError si la page n'existe pas."""
    source = image.stat()
    light = image.with_suffix(".webp")
    with contextlib.suppress(OSError):
        if light.stat().st_mtime_ns >= source.st_mtime_ns:
            return light
    with Image.open(image) as img:
        if max(img.size) > WEBP_MAX_SIDE:
            return None
        fd, tmp = tempfile.mkstemp(dir=image.parent, prefix=light.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as out:
                img.convert("RGB").save(out, "WEBP", quality=WEBP_QUALITY)
            os.replace(tmp, light)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    return light


def series_id(url: str, title: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:50]
    base = base or urlparse(url).netloc.replace(".", "-")[:50] or "serie"
    return f"{base}-{hashlib.sha1(url.encode()).hexdigest()[:8]}"


class Library:
    def __init__(self, root: Path):
        self.root = root
        self.lock = threading.RLock()
        # Séries déjà lues, valables tant que les fichiers ne changent pas (taille et date).
        self._cache: tuple[tuple, list[dict]] | None = None

    def _dir(self, sid: str) -> Path:
        if not ID_RE.match(sid):
            raise KeyError(sid)
        return self.root / "library" / sid

    def get(self, sid: str) -> dict:
        path = self._dir(sid) / "series.json"
        with self.lock:
            if not path.is_file():
                raise KeyError(sid)
            return json.loads(path.read_text("utf-8"))

    def list(self) -> list[dict]:
        """Séries de la bibliothèque. Les dictionnaires renvoyés sont partagés : ne pas les modifier."""
        with self.lock:
            paths = sorted((self.root / "library").glob("*/series.json"))
            stamp = []
            for path in paths:
                try:
                    info = path.stat()
                except OSError:
                    continue
                stamp.append((str(path), info.st_mtime_ns, info.st_size))
            signature = tuple(stamp)
            if self._cache and self._cache[0] == signature:
                return list(self._cache[1])
            found = []
            for path in paths:
                try:
                    series = json.loads(path.read_text("utf-8"))
                    if not isinstance(series, dict) or not isinstance(series.get("chapters"), list):
                        raise TypeError("structure inattendue")
                except (OSError, ValueError, TypeError):
                    log.exception("series.json illisible, série ignorée : %s", path)
                    continue
                found.append(series)
            self._cache = (signature, found)
            return list(found)

    def save(self, series: dict) -> None:
        with self.lock:
            write_json(self._dir(series["id"]) / "series.json", series)
            self._cache = None

    def add(self, url: str, title: str, lang: str, translator: str, chapters: list[dict]) -> str:
        """Ajoute une série, ou de nouveaux chapitres à une série déjà présente."""
        sid = series_id(url, title)
        with self.lock:
            try:
                series = self.get(sid)
            except KeyError:
                series = {"id": sid, "url": url, "title": title, "chapters": []}
            series.update(lang=lang, translator=translator, paused=False, error="")
            known = {c["url"] for c in series["chapters"]}
            for chapter in chapters:
                if chapter["url"] not in known:
                    series["chapters"].append({
                        "id": f"{len(series['chapters']) + 1:04d}",
                        "title": str(chapter.get("title", ""))[:120],
                        "url": str(chapter["url"]),
                        "status": "pending",
                        "pages": 0,
                        "done": 0,
                        "error": "",
                    })
            for chapter in series["chapters"]:
                if chapter["status"] == "failed":
                    chapter.update(status="pending", error="")
            self.save(series)
        return sid

    def update(
        self, sid: str, cid: str | None = None, *, clear_error: bool = False, **values
    ) -> bool:
        """Modifie la série (ou un chapitre). False si elle a été supprimée.

        clear_error efface au passage l'erreur de la série, si elle en a une."""
        with self.lock:
            try:
                series = self.get(sid)
            except KeyError:
                return False
            if cid is None:
                series.update(values)
            else:
                next(c for c in series["chapters"] if c["id"] == cid).update(values)
            if clear_error and series.get("error"):
                series["error"] = ""
            self.save(series)
        return True

    def set_paused(self, sid: str, paused: bool) -> None:
        """Met la série en pause ou la reprend (les chapitres en échec repartent à la reprise)."""
        with self.lock:  # lecture, modification et écriture d'un seul tenant : le worker écrit aussi
            series = self.get(sid)
            series.update(paused=paused, error="")
            if not paused:
                for chapter in series["chapters"]:
                    if chapter["status"] == "failed":
                        chapter["status"] = "pending"
            self.save(series)

    def delete(self, sid: str) -> None:
        with self.lock:
            shutil.rmtree(self._dir(sid), ignore_errors=True)
            self._cache = None

    def reset_chapter(self, sid: str, cid: str, *, removed: bool = False) -> None:
        """Efface tout ce qui a été produit pour le chapitre (pages, originaux, liste des pages).

        Le chapitre repart de zéro (`pending`), ou devient `removed` : il reste dans la série sans
        être retraduit, jusqu'à ce qu'on le relance."""
        with self.lock:
            self.check_chapter(sid, cid)
            shutil.rmtree(self.chapter_dir(sid, cid), ignore_errors=True)
            (self._dir(sid) / "cover.jpg").unlink(missing_ok=True)
            self.update(sid, cid, status="removed" if removed else "pending", pages=0, done=0,
                        error="", redo=0)

    def retry_chapter(self, sid: str, cid: str) -> None:
        """Remet un chapitre en échec (ou supprimé) en file, sans effacer ce qui est déjà fait."""
        with self.lock:
            self.check_chapter(sid, cid)
            self.update(sid, cid, status="pending", error="", redo=0)
            self.update(sid, error="")

    def reset_series(self, sid: str) -> None:
        """Tous les chapitres repartent de zéro ; la série reste, sans pause ni erreur."""
        with self.lock:
            series = self.get(sid)
            for chapter in series["chapters"]:
                shutil.rmtree(self.chapter_dir(sid, chapter["id"]), ignore_errors=True)
                chapter.update(status="pending", pages=0, done=0, error="", redo=0)
            (self._dir(sid) / "cover.jpg").unlink(missing_ok=True)
            series.update(paused=False, error="")
            self.save(series)

    def discard_orphan(self, sid: str) -> None:
        """Supprime le dossier d'une série supprimée pendant qu'on y écrivait une page."""
        with self.lock:
            folder = self._dir(sid)
            if folder.is_dir() and not (folder / "series.json").exists():
                shutil.rmtree(folder, ignore_errors=True)
                self._cache = None

    def chapter_dir(self, sid: str, cid: str) -> Path:
        if not re.fullmatch(r"\d{4}", cid):
            raise KeyError(cid)
        return self._dir(sid) / "chapters" / cid

    def page_dir(self, sid: str, cid: str, number: int) -> Path:
        return self.chapter_dir(sid, cid) / f"{number:03d}"

    def check_chapter(self, sid: str, cid: str) -> None:
        """KeyError si la série ou le chapitre n'existe pas."""
        if not any(c["id"] == cid for c in self.get(sid)["chapters"]):
            raise KeyError(cid)

    def pages(self, sid: str, cid: str) -> list[int]:
        """Numéros des pages traduites."""
        folder = self.chapter_dir(sid, cid)
        return sorted(int(p.parent.name) for p in folder.glob(f"*/{FINAL_NAME}"))

    def chapter_pages(self, sid: str, cid: str) -> list[dict]:
        """Pages traduites du chapitre pour le lecteur : numéro, taille et textes des bulles.

        KeyError si la série ou le chapitre n'existe pas."""
        self.check_chapter(sid, cid)
        result = []
        for n in self.pages(sid, cid):
            folder = self.page_dir(sid, cid, n)
            page = PageDir(folder).load()
            blocks = [
                {"id": b.id, "source": b.source_text, "text": b.translation, "bbox": b.bbox,
                 "kind": b.kind, "skip": b.skip}
                for b in page.blocks
            ]
            width, height = page.width, page.height
            if not (width and height):  # ancienne page : taille non enregistrée
                with Image.open(PageDir(folder).final) as img:
                    width, height = img.size
            try:  # version de l'image : l'adresse change quand la page est refaite, pas sinon
                version = PageDir(folder).final.stat().st_mtime_ns
            except OSError:
                version = 0
            result.append({"n": n, "w": width, "h": height, "blocks": blocks, "v": version,
                           "original": PageDir(folder).original.is_file()})
        return result

    def request_redo(self, sid: str, cid: str, number: int) -> None:
        """Efface la page traduite et la remet en file (KeyError si elle n'existe pas)."""
        with self.lock:
            self.check_chapter(sid, cid)
            folder = PageDir(self.page_dir(sid, cid, number))
            if not folder.original.is_file():
                raise KeyError(number)
            for path in (folder.final, folder.clean, folder.debug):
                path.unlink(missing_ok=True)
            self.update(sid, cid, redo=number)

    def cover(self, sid: str) -> bytes:
        """Vignette tirée de la première page traduite."""
        path = self._dir(sid) / "cover.jpg"
        if path.is_file():
            return path.read_bytes()
        for chapter in self.get(sid)["chapters"]:
            if pages := self.pages(sid, chapter["id"]):
                with Image.open(PageDir(self.page_dir(sid, chapter["id"], pages[0])).final) as img:
                    top = img.crop((0, 0, img.width, min(img.height, img.width * 3 // 2)))
                    top.thumbnail((440, 660))
                    top.convert("RGB").save(path, "JPEG", quality=85)
                return path.read_bytes()
        raise KeyError(sid)

    def cbz(self, sid: str, cid: str) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as archive:
            for n in self.pages(sid, cid):
                archive.write(PageDir(self.page_dir(sid, cid, n)).final, f"{n:03d}.png")
        return buf.getvalue()
