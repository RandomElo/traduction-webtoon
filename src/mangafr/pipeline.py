"""Enchaîne les étapes et tient le dossier de travail d'une page."""

from __future__ import annotations

import logging
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from . import detect as det
from . import ocr, translate
from .erase import erase
from .fetch import load_page
from .logs import timed
from .models import Block, Page
from .typeset import typeset

log = logging.getLogger(__name__)


def resolve_translator(name: str) -> str:
    if name != "auto":
        return name
    if translate.claude_available():
        return "claude"
    return "ollama" if translate.ollama_model() else "local"


def has_words(text: str) -> bool:
    letters = [c.lower() for c in text if c.isalpha()]
    return len(letters) >= 2 and len(set(letters)) >= 2


def process(
    source: str,
    workdir: Path,
    *,
    source_lang: str = "ja",
    detector: str = "auto",
    ocr_engine: str = "auto",
    translator: str = "auto",
    translate_sfx: bool = False,
    allow_private: bool = False,
    image_index: int | None = None,
    font: str | None = None,
    uppercase: bool = True,
) -> Page:
    image, real_source = load_page(source, allow_private, image_index)
    return process_image(
        image, real_source, workdir,
        source_lang=source_lang, detector=detector, ocr_engine=ocr_engine,
        translator=translator, translate_sfx=translate_sfx, font=font, uppercase=uppercase,
    )


def process_image(
    image: Image.Image,
    real_source: str,
    workdir: Path,
    *,
    source_lang: str = "ja",
    detector: str = "auto",
    ocr_engine: str = "auto",
    translator: str = "auto",
    translate_sfx: bool = False,
    font: str | None = None,
    uppercase: bool = True,
) -> Page:
    workdir.mkdir(parents=True, exist_ok=True)
    image.save(workdir / "original.png")
    rgb = np.array(image)

    log.debug("Page %dx%d : %s", image.width, image.height, real_source)
    with timed(log, "Détection"):
        boxes, mask, used_detector = det.detect(rgb, detector)
    log.info("%d bloc(s) de texte (%s)", len(boxes), used_detector)
    cv2.imwrite(str(workdir / "mask.png"), mask)
    boxes = det.reading_order(boxes, rtl=source_lang == "ja")
    page = Page(real_source, source_lang, used_detector, resolve_translator(translator))
    page.blocks = [Block(i, box) for i, box in enumerate(boxes, 1)]
    translate.annotate(image, page.blocks).save(workdir / "debug.png")

    if page.blocks:
        if page.translator == "claude":
            with timed(log, "Claude"):
                translate.translate_claude(image, page.blocks, source_lang)
        else:
            with timed(log, "Lecture du texte"):
                for b in page.blocks:
                    b.source_text = ocr.read_text(image.crop(b.bbox), source_lang, ocr_engine)
            engines = {
                "google": translate.translate_google,
                "ollama": translate.translate_ollama,
                "local": translate.translate_offline,
            }
            if page.translator in engines:
                try:
                    with timed(log, "Traduction (%s)", page.translator):
                        engines[page.translator](page.blocks, source_lang)
                except translate.TranslateError as exc:
                    page.save(workdir / "page.json")  # garde le texte lu
                    raise translate.TranslateError(
                        f"{exc}\n  Texte lu conservé dans {workdir}/page.json : remplissez "
                        f"« translation » puis lancez : mangafr render {workdir}"
                    ) from exc
    for b in page.blocks:
        # « ... » lu « eee », un chiffre isolé : on laisse le dessin tel quel.
        if page.translator != "claude" and not has_words(b.source_text):
            log.debug("Bulle %d laissée telle quelle : %r", b.id, b.source_text)
            b.translation, b.skip = "", True
    if not translate_sfx:
        for b in page.blocks:
            b.skip = b.skip or b.kind == "onomatopee"
    for b in page.blocks:
        log.debug("Bulle %d %s : %r -> %r", b.id, b.bbox, b.source_text, b.translation)
    page.save(workdir / "page.json")
    render(workdir, font=font, uppercase=uppercase)
    return Page.load(workdir / "page.json")


def render(workdir: Path, *, font: str | None = None, uppercase: bool = True) -> Path:
    """Efface et réécrit à partir de page.json (utilisable après correction à la main)."""
    page = Page.load(workdir / "page.json")
    image = Image.open(workdir / "original.png").convert("RGB")
    rgb = np.array(image)
    mask = cv2.imread(str(workdir / "mask.png"), cv2.IMREAD_GRAYSCALE)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    regions = {b.id: det.bubble_region(gray, b.bbox) for b in page.blocks}
    clean = Image.fromarray(erase(rgb, mask, page.blocks, regions))
    clean.save(workdir / "clean.png")
    final = workdir / "final.png"
    typeset(clean, page.blocks, regions, font, uppercase).save(final)
    if overflow := [b.id for b in page.blocks if b.overflow]:
        log.warning("Texte trop long dans les bulles %s", overflow)
    page.save(workdir / "page.json")
    return final
