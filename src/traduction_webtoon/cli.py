"""Ligne de commande : traduction-webtoon translate | render | doctor."""

from __future__ import annotations

import argparse
import hashlib
import logging
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

from . import detect, logs, ocr, translate
from .fetch import FetchError
from .library import data_dir
from .models import LANGS, TRANSLATORS
from .pipeline import Options, process, render

log = logging.getLogger(__name__)


def slug(source: str) -> str:
    stem = Path(urlparse(source).path).stem or "page"
    stem = re.sub(r"[^\w-]+", "-", stem)[:40]
    return f"{stem}-{hashlib.sha1(source.encode()).hexdigest()[:6]}"


def doctor() -> None:
    print("Modèle de détection :", "présent" if detect.model_path().is_file()
          else "sera téléchargé au premier lancement")
    langs = ocr.tesseract_languages()
    for code in ("jpn", "jpn_vert", "eng", "kor"):
        print(f"Tesseract {code} :", "ok" if code in langs else "absent")
    print("manga-ocr :", "installé" if ocr.has_manga_ocr() else "non installé")
    print("Claude :", "configuré" if translate.claude_available() else "non configuré")
    print("Ollama :", translate.ollama_model() or "absent")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="traduction-webtoon",
        description="Traduit en français des pages de manga libres de droits.",
        epilog="N'utilisez que des pages dont la licence autorise la traduction.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    t = sub.add_parser("translate", help="traduire un ou plusieurs liens ou fichiers")
    t.add_argument("sources", nargs="+")
    t.add_argument("-o", "--out", type=Path, default=Path("out"))
    t.add_argument("--source-lang", choices=list(LANGS), default="ja")
    t.add_argument("--translator", choices=[*TRANSLATORS, "none"], default="auto")
    t.add_argument("--ocr", choices=["auto", "manga-ocr", "tesseract"], default="auto")
    t.add_argument("--detector", choices=["auto", "ctd", "classical"], default="auto")
    t.add_argument("--translate-sfx", action="store_true", help="traduire aussi les onomatopées")
    t.add_argument("--image-index", type=int, help="choisir l'image n° N d'une page web")
    t.add_argument("--allow-private", action="store_true", help="autoriser le réseau local")

    r = sub.add_parser("render", help="refaire l'image après correction de page.json")
    r.add_argument("workdir", type=Path)

    for p in (t, r):
        p.add_argument("--font", help="police TTF/OTF de remplacement")
        p.add_argument("--no-uppercase", action="store_true")

    parser.add_argument("-v", "--verbose", action="store_true", help="journal détaillé")
    sub.add_parser("doctor", help="vérifier l'installation")
    args = parser.parse_args(argv)
    logs.setup(data_dir(), args.verbose)
    logs.install_excepthooks()

    if args.command == "doctor":
        doctor()
        return 0
    if args.command == "render":
        if not (args.workdir / "page.json").is_file():
            print(f"Pas de page.json dans {args.workdir}", file=sys.stderr)
            return 1
        print(render(args.workdir, font=args.font, uppercase=not args.no_uppercase))
        return 0

    options = Options(
        source_lang=args.source_lang, detector=args.detector, ocr_engine=args.ocr,
        translator=args.translator, translate_sfx=args.translate_sfx,
        font=args.font, uppercase=not args.no_uppercase,
    )
    failures = 0
    for source in args.sources:
        workdir = args.out / slug(source)
        try:
            page = process(
                source, workdir, options,
                allow_private=args.allow_private, image_index=args.image_index,
            )
        except (FetchError, ocr.OcrError, translate.TranslateError) as exc:
            log.error("%s : %s", source, exc)
            log.debug("Détail", exc_info=True)
            failures += 1
            continue
        overflow = [b.id for b in page.blocks if b.overflow]
        print(f"{len(page.blocks)} bloc(s), traducteur {page.translator} -> {workdir}/final.png")
        if overflow:
            print(f"  Texte trop long dans les blocs {overflow} : raccourcissez dans page.json")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
