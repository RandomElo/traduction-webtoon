"""Enchaîne les étapes et tient le dossier de travail d'une page."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

from . import detect as det
from . import ocr, translate
from .erase import erase
from .fetch import load_page
from .logs import timed
from .models import Block, Page, PageDir
from .typeset import typeset

log = logging.getLogger(__name__)


def resolve_translator(name: str, api_key: str = "") -> str:
    if name != "auto":
        return name
    if translate.claude_available(api_key):
        return "claude"
    return "ollama" if translate.ollama_model() else "local"


def has_words(text: str) -> bool:
    letters = [c.lower() for c in text if c.isalpha()]
    return len(letters) >= 2 and len(set(letters)) >= 2


@dataclass(frozen=True)
class Options:
    """Réglages d'une traduction de page (les mêmes pour la ligne de commande et l'application)."""

    source_lang: str = "ja"
    detector: str = "auto"
    ocr_engine: str = "auto"
    translator: str = "auto"
    translate_sfx: bool = False
    font: str | None = None
    uppercase: bool = True
    api_key: str = ""  # clé Anthropic saisie dans l'application (sinon l'environnement)


def process(
    source: str,
    workdir: Path,
    options: Options | None = None,
    *,
    allow_private: bool = False,
    image_index: int | None = None,
    **overrides: Any,
) -> Page:
    """Télécharge ou ouvre la page puis la traduit. Les réglages se donnent par `options`,
    ou champ par champ (ex. translator="google") : ils remplacent ceux de `options`."""
    image, real_source = load_page(source, allow_private, image_index)
    return process_image(image, real_source, workdir, options, **overrides)


def process_image(
    image: Image.Image,
    real_source: str,
    workdir: Path,
    options: Options | None = None,
    **overrides: Any,
) -> Page:
    opts = replace(options or Options(), **overrides)
    folder = PageDir(workdir)
    folder.root.mkdir(parents=True, exist_ok=True)
    image.save(folder.original)
    page = _detect(image, real_source, folder, opts)
    if page.blocks:
        _translate(image, page, folder, opts)
    _apply_skip_rules(page, opts)
    return _finalize(page, folder, opts)


def _detect(image: Image.Image, real_source: str, folder: PageDir, opts: Options) -> Page:
    """Repère les zones de texte, dans l'ordre de lecture, et écrit masque et image annotée."""
    log.debug("Page %dx%d : %s", image.width, image.height, real_source)
    with timed(log, "Détection"):
        boxes, mask, used_detector = det.detect(np.array(image), opts.detector)
    log.info("%d bloc(s) de texte (%s)", len(boxes), used_detector)
    cv2.imwrite(str(folder.mask), mask)
    boxes = det.reading_order(boxes, rtl=opts.source_lang == "ja")
    page = Page(
        real_source, opts.source_lang, used_detector, resolve_translator(opts.translator, opts.api_key)
    )
    page.blocks = [Block(i, box) for i, box in enumerate(boxes, 1)]
    translate.annotate(image, page.blocks).save(folder.debug)
    return page


def _translate(image: Image.Image, page: Page, folder: PageDir, opts: Options) -> None:
    """Lit puis traduit le texte des blocs (Claude fait les deux d'un coup)."""
    if page.translator == "claude":
        with timed(log, "Claude"):
            translate.translate_claude(image, page.blocks, opts.source_lang, api_key=opts.api_key)
        return
    with timed(log, "Lecture du texte"):
        for b in page.blocks:
            b.source_text = ocr.read_text(image.crop(b.bbox), opts.source_lang, opts.ocr_engine)
    engines = {
        "google": translate.translate_google,
        "ollama": translate.translate_ollama,
        "local": translate.translate_offline,
    }
    if page.translator in engines:
        try:
            with timed(log, "Traduction (%s)", page.translator):
                engines[page.translator](page.blocks, opts.source_lang)
        except translate.TranslateError as exc:
            page.save(folder.page_json)  # garde le texte lu
            raise type(exc)(
                f"{exc}\n  Texte lu conservé dans {folder.page_json} : remplissez "
                f"« translation » puis lancez : mangafr render {folder.root}"
            ) from exc


def _apply_skip_rules(page: Page, opts: Options) -> None:
    """Bulles à laisser telles quelles : sans mot lisible, et onomatopées sauf demande."""
    for b in page.blocks:
        # « ... » lu « eee », un chiffre isolé : on laisse le dessin tel quel.
        if page.translator != "claude" and not has_words(b.source_text):
            log.debug("Bulle %d laissée telle quelle : %r", b.id, b.source_text)
            b.translation, b.skip = "", True
        if not opts.translate_sfx:
            b.skip = b.skip or b.kind == "onomatopee"
        log.debug("Bulle %d %s : %r -> %r", b.id, b.bbox, b.source_text, b.translation)


def _finalize(page: Page, folder: PageDir, opts: Options) -> Page:
    page.save(folder.page_json)
    render(folder.root, font=opts.font, uppercase=opts.uppercase)
    return folder.load()


def save_png_atomic(image: Image.Image, path: Path) -> None:
    """Écrit le PNG dans un fichier voisin puis le renomme : jamais d'image tronquée."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        image.save(tmp, format="PNG")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def edit_page(workdir: Path, texts: dict[str, Any], max_length: int = 2000) -> None:
    """Applique des traductions corrigées à la main (par numéro de bulle) et refait l'image."""
    folder = PageDir(workdir)
    page = folder.load()
    for block in page.blocks:
        if str(block.id) in texts:
            block.translation = str(texts[str(block.id)])[:max_length]
            block.skip = False
    page.save(folder.page_json)
    render(workdir)
    folder.clean.unlink(missing_ok=True)


def render(workdir: Path, *, font: str | None = None, uppercase: bool = True) -> Path:
    """Efface et réécrit à partir de page.json (utilisable après correction à la main)."""
    folder = PageDir(workdir)
    page = folder.load()
    image = Image.open(folder.original).convert("RGB")
    rgb = np.array(image)
    mask = cv2.imread(str(folder.mask), cv2.IMREAD_GRAYSCALE)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    regions = {b.id: det.bubble_region(gray, b.bbox) for b in page.blocks}
    clean = Image.fromarray(erase(rgb, mask, page.blocks, regions))
    clean.save(folder.clean)
    typeset_image = typeset(clean, page.blocks, regions, font, uppercase)
    save_png_atomic(typeset_image, folder.final)
    page.width, page.height = typeset_image.size
    if overflow := [b.id for b in page.blocks if b.overflow]:
        log.warning("Texte trop long dans les bulles %s", overflow)
    page.save(folder.page_json)
    return folder.final
