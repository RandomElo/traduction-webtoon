"""Enchaîne les étapes et tient le dossier de travail d'une page."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

from . import config, ocr, translate
from . import detect as det
from .erase import erase
from .fetch import load_page
from .logs import timed
from .models import Block, Page, PageDir
from .typeset import typeset

log = logging.getLogger(__name__)

# Plusieurs pages peuvent être traitées à la fois (jobs.py) : le tracé du texte partage des
# polices FreeType (non réentrantes) et l'OCR manga-ocr (PyTorch) n'est pas fait pour ça.
_typeset_lock = threading.Lock()


def resolve_translator(name: str, api_key: str = "") -> str:
    if name != "auto":
        return name
    if translate.claude_available(api_key):
        return "claude"
    return "ollama" if translate.ollama_model() else "local"


class Cancelled(Exception):
    """Travail interrompu par l'appelant (série supprimée) : jamais avalé par un rappel d'étape."""


def _emit(opts: Options, name: str, **info: Any) -> None:
    """Prévient l'affichage en direct ; une erreur de ce côté ne doit jamais casser la page."""
    if opts.on_step is None:
        return
    try:
        opts.on_step(name, **info)
    except Cancelled:
        raise
    except Exception:
        log.exception("Rappel d'étape en échec")


def _gated(opts: Options) -> contextlib.AbstractContextManager:
    return opts.gate if opts.gate is not None else contextlib.nullcontext()


def engine_label(translator: str, api_key: str = "") -> str:
    """Nom du moteur de traduction tel qu'on l'affiche (modèle pour Ollama)."""
    if translator == "ollama":
        return translate.translator_status(api_key)[1] or "Ollama"
    return {"claude": "Claude", "google": "Google", "local": "hors ligne"}.get(translator, translator)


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
    # Rappel on_step(nom, **infos) à chaque étape, pour l'affichage en direct (None : rien).
    on_step: Callable[..., None] | None = None
    # Contexte (ex. sémaphore) pris pendant l'appel au traducteur : limite les appels simultanés
    # quand plusieurs pages sont traitées en parallèle (None : aucune limite).
    gate: contextlib.AbstractContextManager | None = None
    # original.png vient d'être relu depuis le dossier de la page : inutile de le réécrire.
    original_saved: bool = False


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


@dataclass
class Prepared:
    """Page détectée et lue (étapes sans traducteur) : prête pour `finish_image`."""

    image: Image.Image
    page: Page
    folder: PageDir
    opts: Options


def prepare_image(
    image: Image.Image,
    real_source: str,
    workdir: Path,
    options: Options | None = None,
    **overrides: Any,
) -> Prepared:
    """Première moitié du travail d'une page : copie de l'original, détection des bulles et
    lecture du texte (Tesseract). N'appelle pas le modèle de traduction, donc elle peut tourner
    pendant que la page précédente se traduit."""
    opts = replace(options or Options(), **overrides)
    folder = PageDir(workdir)
    folder.root.mkdir(parents=True, exist_ok=True)
    if not (opts.original_saved and folder.original.is_file()):
        save_png_atomic(image, folder.original, level=3)
    page = _detect(image, real_source, folder, opts)
    if page.blocks:
        _read(image, page, opts)
    return Prepared(image, page, folder, opts)


def finish_image(prepared: Prepared, **overrides: Any) -> Page:
    """Seconde moitié : traduction, effacement et écriture. Peut être relancée après une erreur
    de traduction sans refaire la détection ni la lecture. `overrides` : réglages à remplacer
    (ex. on_step, gate, api_key)."""
    opts = replace(prepared.opts, **overrides)
    page, folder = prepared.page, prepared.folder
    if page.blocks:
        _translate_blocks(prepared.image, page, folder, opts)
    _apply_skip_rules(page, opts)
    return _finalize(page, folder, opts)


def process_image(
    image: Image.Image,
    real_source: str,
    workdir: Path,
    options: Options | None = None,
    **overrides: Any,
) -> Page:
    return finish_image(prepare_image(image, real_source, workdir, options, **overrides))


def _detect(image: Image.Image, real_source: str, folder: PageDir, opts: Options) -> Page:
    """Repère les zones de texte, dans l'ordre de lecture, et écrit masque et image annotée."""
    log.debug("Page %dx%d : %s", image.width, image.height, real_source)
    _emit(opts, "detect")
    with timed(log, "Détection"):
        boxes, mask, used_detector = det.detect(np.array(image), opts.detector)
    log.info("%d bloc(s) de texte (%s)", len(boxes), used_detector)
    _emit(opts, "detect", blocks=len(boxes))
    cv2.imwrite(str(folder.mask), mask)
    boxes = det.reading_order(boxes, rtl=opts.source_lang == "ja")
    page = Page(
        real_source, opts.source_lang, used_detector, resolve_translator(opts.translator, opts.api_key)
    )
    page.blocks = [Block(i, box) for i, box in enumerate(boxes, 1)]
    translate.annotate(image, page.blocks).save(folder.debug, compress_level=1)
    return page


def _read(image: Image.Image, page: Page, opts: Options) -> None:
    """Lit le texte des blocs (Claude lit et traduit d'un coup : rien à faire ici)."""
    if page.translator == "claude":
        return
    _emit(opts, "ocr")
    with timed(log, "Lecture du texte"):
        crops = [_padded_crop(image, b.bbox) for b in page.blocks]
        credits: list[bool] = []

        def credits_check(texts: list[str]) -> bool:
            if config.skip_credits() and ocr.is_credits_page(texts):
                credits.append(True)
            return bool(credits)

        readings = ocr.read_blocks(crops, opts.source_lang, opts.ocr_engine, gate=opts.gate,
                                   early_stop=credits_check)
        for b, text in zip(page.blocks, readings, strict=True):
            b.source_text, b.conf = str(text), float(getattr(text, "conf", -1.0))
            # Lecture sans sens (« Re eee ») : laissée telle quelle, jamais envoyée au traducteur.
            if opts.source_lang == "en" and ocr.is_noise(b.source_text, b.conf):
                log.debug("Bulle %d : lecture sans sens %r (%.0f %%)", b.id, b.source_text, b.conf)
                b.skip = True
    if credits:
        log.info("Page de crédits de scan : laissée telle quelle (%s)", " | ".join(
            " ".join(b.source_text.split()) for b in page.blocks)[:200])
        page.credits = True
        for b in page.blocks:
            b.translation, b.skip = "", True


def _translate(image: Image.Image, page: Page, folder: PageDir, opts: Options) -> None:
    """Lit puis traduit les blocs (les deux moitiés de `prepare_image` et `finish_image`)."""
    _read(image, page, opts)
    _translate_blocks(image, page, folder, opts)


def _translate_blocks(image: Image.Image, page: Page, folder: PageDir, opts: Options) -> None:
    """Traduit les blocs déjà lus (Claude fait la lecture et la traduction d'un coup)."""
    if page.credits:
        return
    engine = engine_label(page.translator, opts.api_key)
    if page.translator == "claude":
        _emit(opts, "translate", engine=engine)
        with _gated(opts), timed(log, "Claude"):
            translate.translate_claude(image, page.blocks, opts.source_lang, api_key=opts.api_key)
        return
    engines = {
        "google": translate.translate_google,
        "ollama": translate.translate_ollama,
        "local": translate.translate_offline,
    }
    if page.translator in engines:
        _emit(opts, "translate", engine=engine)
        try:
            with _gated(opts), timed(log, "Traduction (%s)", page.translator):
                engines[page.translator](page.blocks, opts.source_lang)
        except translate.TranslateError as exc:
            page.save(folder.page_json)  # garde le texte lu
            raise type(exc)(
                f"{exc}\n  Texte lu conservé dans {folder.page_json} : remplissez "
                f"« translation » puis lancez : traduction-webtoon render {folder.root}"
            ) from exc


def _padded_crop(image: Image.Image, bbox: list[int]) -> Image.Image:
    """Le bloc détecté colle aux lettres : une marge évite de couper celles du bord (« WITHOU »)."""
    pad = max(4, round(image.width / 130))
    x0, y0, x1, y1 = bbox
    return image.crop((max(0, x0 - pad), max(0, y0 - pad),
                       min(image.width, x1 + pad), min(image.height, y1 + pad)))


def _apply_skip_rules(page: Page, opts: Options) -> None:
    """Bulles à laisser telles quelles : sans mot lisible, et onomatopées sauf demande."""
    for b in page.blocks:
        # « ... » lu « eee », un chiffre isolé : on laisse le dessin tel quel.
        if page.translator != "claude" and (
            not has_words(b.source_text) or not b.translation.strip()
        ):
            log.debug("Bulle %d laissée telle quelle : %r", b.id, b.source_text)
            b.translation, b.skip = "", True
        if not opts.translate_sfx:
            b.skip = b.skip or b.kind == "onomatopee"
        log.debug("Bulle %d %s : %r -> %r", b.id, b.bbox, b.source_text, b.translation)


def _copy_original(page: Page, folder: PageDir) -> Page:
    """Page sans bulle ou de crédits : l'original devient la page finale, sans effacer ni écrire."""
    with Image.open(folder.original) as img:
        page.width, page.height = img.size
    tmp = folder.final.with_name(folder.final.name + ".tmp")
    try:
        shutil.copyfile(folder.original, tmp)
        os.replace(tmp, folder.final)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    page.save(folder.page_json)
    return folder.load()


def _finalize(page: Page, folder: PageDir, opts: Options) -> Page:
    if not page.blocks or page.credits:
        _emit(opts, "typeset")
        return _copy_original(page, folder)
    page.save(folder.page_json)
    render(folder.root, font=opts.font, uppercase=opts.uppercase, on_step=opts.on_step)
    return folder.load()


def save_png_atomic(image: Image.Image, path: Path, level: int | None = None) -> None:
    """Écrit le PNG dans un fichier voisin puis le renomme : jamais d'image tronquée."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        if level is None:
            image.save(tmp, format="PNG")
        else:  # intermédiaires : moins de compression, écriture plus rapide
            image.save(tmp, format="PNG", compress_level=level)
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


def _light_ink(gray: np.ndarray, mask: np.ndarray, blocks: list[Block]) -> set[int]:
    """Blocs dont le texte d'origine est plus clair que son fond (se lit dans l'original)."""
    light = set()
    for b in blocks:
        x0, y0, x1, y1 = b.bbox
        g, m = gray[y0:y1, x0:x1], mask[y0:y1, x0:x1] > 0
        if g.size == 0:
            continue
        outside = ~(cv2.dilate(m.astype(np.uint8), np.ones((5, 5), np.uint8)) > 0)
        if m.sum() < 20 or outside.sum() < 20:  # masque inutilisable : d'après la luminosité du fond
            if float(np.median(g)) < 110:
                light.add(b.id)
        elif float(np.median(g[m])) > float(np.median(g[outside])) + 25:
            light.add(b.id)
    return light


def render(
    workdir: Path,
    *,
    font: str | None = None,
    uppercase: bool = True,
    on_step: Callable[..., None] | None = None,
) -> Path:
    """Efface et réécrit à partir de page.json (utilisable après correction à la main)."""
    opts = Options(on_step=on_step)
    folder = PageDir(workdir)
    page = folder.load()
    image = Image.open(folder.original).convert("RGB")
    rgb = np.array(image)
    mask = cv2.imread(str(folder.mask), cv2.IMREAD_GRAYSCALE)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    regions = {b.id: det.bubble_region(gray, b.bbox) for b in page.blocks}
    regions, shared = det.split_shared_regions(regions, {b.id: b.bbox for b in page.blocks})
    _emit(opts, "erase")
    clean = Image.fromarray(erase(rgb, mask, page.blocks, regions))
    clean.save(folder.clean, compress_level=1)
    _emit(opts, "typeset")
    with _typeset_lock:
        typeset_image = typeset(
            clean, page.blocks, regions, font, uppercase, shared, _light_ink(gray, mask, page.blocks))
    save_png_atomic(typeset_image, folder.final)
    page.width, page.height = typeset_image.size
    if overflow := [b.id for b in page.blocks if b.overflow]:
        log.warning("Texte trop long dans les bulles %s", overflow)
    page.save(folder.page_json)
    return folder.final
