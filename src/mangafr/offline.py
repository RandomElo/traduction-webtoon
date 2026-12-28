"""Traduction hors ligne avec les modèles libres Argos (OPUS-MT), sans compte ni limite."""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
import tempfile
import zipfile
from functools import lru_cache
from pathlib import Path

import httpx

from .detect import model_path

BASE = "https://argos-net.com/v1/"

log = logging.getLogger(__name__)
# nom -> (fichier, empreinte SHA-256 vérifiée après téléchargement)
PACKAGES: dict[str, tuple[str, str]] = {
    "en_fr": ("translate-en_fr-1_9.argosmodel",
             "3a65ed83364f4e7b06e30f9dd823db1934899ed3ce839e63f46dc7b09dc797b4"),
    "ja_en": ("translate-ja_en-1_1.argosmodel",
             "623e3477959a815eb0a5ef53e09079ae8f1f9d3bbcd230473baf28c03fb83335"),
    "ko_en": ("translate-ko_en-1_1.argosmodel",
             "6da8f3db6ca40f42b1875570a1c06856f6e17c7ef62845d85de217ba548c1471"),
}
# Il n'existe pas de modèle direct : le japonais et le coréen passent par l'anglais.
ROUTES = {"en": ["en_fr"], "ja": ["ja_en", "en_fr"], "ko": ["ko_en", "en_fr"]}


def extract(archive: Path, target: Path) -> None:
    """N'extrait que le modèle et son découpeur de mots."""
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            parts = member.filename.split("/")[1:]
            wanted = parts == ["sentencepiece.model"] or parts[:1] == ["model"]
            if member.is_dir() or not wanted or ".." in parts or "\\" in member.filename:
                continue
            path = target.joinpath(*parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as src, path.open("wb") as dst:
                shutil.copyfileobj(src, dst)


def fetch_package(name: str) -> Path:
    root = model_path().parent / "argos"
    target = root / name
    if target.is_dir():
        return target
    filename, expected = PACKAGES[name]
    root.mkdir(parents=True, exist_ok=True)
    log.info("Téléchargement du modèle de traduction %s (une seule fois)...", name)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        archive, digest = Path(tmp) / filename, hashlib.sha256()
        with httpx.stream("GET", BASE + filename, follow_redirects=True, timeout=120) as resp:
            resp.raise_for_status()
            with archive.open("wb") as fh:
                for chunk in resp.iter_bytes():
                    digest.update(chunk)
                    fh.write(chunk)
        if digest.hexdigest() != expected:
            raise RuntimeError(f"Le modèle {name} n'a pas l'empreinte attendue")
        unpacked = Path(tmp) / "model"
        extract(archive, unpacked)
        unpacked.replace(target)
    return target


@lru_cache(maxsize=4)
def _load(name: str):
    import ctranslate2
    import sentencepiece

    folder = fetch_package(name)
    translator = ctranslate2.Translator(str(folder / "model"), device="cpu")
    pieces = sentencepiece.SentencePieceProcessor(model_file=str(folder / "sentencepiece.model"))
    return translator, pieces


def sentence_case(line: str) -> str:
    """Les bulles sont en majuscules, ce qui déroute les modèles."""
    letters = [c for c in line if c.isalpha() and c.lower() != c.upper()]
    # Le lettrage mêle parfois des minuscules (« YoU ») : la majorité décide.
    if not letters or sum(c.isupper() for c in letters) < 0.7 * len(letters):
        return line
    line = re.sub(r"(^|[.!?…]\s+)(\w)", lambda m: m[1] + m[2].upper(), line.lower())
    return re.sub(r"\bi\b", "I", line)


def translate_lines(lines: list[str], lang: str) -> list[str]:
    lines = [sentence_case(line) for line in lines]
    for name in ROUTES[lang]:
        translator, pieces = _load(name)
        results = translator.translate_batch(
            [pieces.encode(line, out_type=str) for line in lines],
            beam_size=4,
            replace_unknowns=True,
            max_decoding_length=256,
        )
        lines = ["".join(r.hypotheses[0]).replace("▁", " ").strip() for r in results]
    return lines
