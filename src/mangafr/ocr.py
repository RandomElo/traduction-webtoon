"""Reconnaissance du texte en local (inutile avec le traducteur Claude)."""

from __future__ import annotations

import os
import sys
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageOps


class OcrError(Exception):
    pass


def use_bundled_tesseract() -> None:
    """Dans l'application empaquetée, Tesseract est livré avec elle."""
    root = Path(getattr(sys, "_MEIPASS", "")) / "tesseract"
    if not getattr(sys, "frozen", False) or not root.is_dir():
        return
    import pytesseract

    name = "tesseract.exe" if os.name == "nt" else "tesseract"
    pytesseract.pytesseract.tesseract_cmd = str(root / name)
    os.environ["TESSDATA_PREFIX"] = str(root / "tessdata")


@lru_cache(maxsize=1)
def _manga_ocr():
    from manga_ocr import MangaOcr

    return MangaOcr()


def has_manga_ocr() -> bool:
    from importlib.util import find_spec

    return find_spec("manga_ocr") is not None


def tesseract_languages() -> list[str]:
    import pytesseract

    try:
        return pytesseract.get_languages(config="")
    except (pytesseract.TesseractNotFoundError, pytesseract.TesseractError):
        return []


def read_text(crop: Image.Image, lang: str, engine: str = "auto") -> str:
    if engine == "auto":
        engine = "manga-ocr" if lang == "ja" and has_manga_ocr() else "tesseract"
    if engine == "manga-ocr":
        return _manga_ocr()(crop)

    import pytesseract

    vertical = lang == "ja" and crop.height > crop.width * 1.2
    code = {"ja": "jpn_vert" if vertical else "jpn", "en": "eng", "ko": "kor"}[lang]
    if code not in tesseract_languages():
        raise OcrError(
            f"Tesseract ou ses données « {code} » manquent. Voir le README, section Installation."
        )
    scale = max(1, min(4, round(600 / max(crop.width, 1))))
    big = crop.convert("L").resize((crop.width * scale, crop.height * scale), Image.LANCZOS)
    big = ImageOps.expand(big, border=20, fill=255)
    text = pytesseract.image_to_string(big, lang=code, config=f"--psm {5 if vertical else 6}")
    if lang == "ja":
        return "".join(text.split())
    return " ".join(text.replace("-\n", "").split())
