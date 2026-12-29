"""Essai sur un vrai site : liste des chapitres, images du premier, traduction d'une page.

python tools/try_site.py URL [--lang en]
"""

import argparse
from pathlib import Path

from traduction_webtoon.crawler import Fetcher, chapter_images, find_series
from traduction_webtoon.pipeline import process_image

parser = argparse.ArgumentParser()
parser.add_argument("url")
parser.add_argument("--lang", default="en", choices=["en", "ja", "ko"])
parser.add_argument("--out", type=Path, default=Path("essai"))
args = parser.parse_args()

fetcher = Fetcher()
try:
    title, chapters = find_series(fetcher, args.url)
    print(f"Série : {title}\n{len(chapters)} chapitre(s)")
    for chapter in chapters[:5]:
        print(f"  {chapter.number:g}  {chapter.title[:60]}  {chapter.url}")
    images = chapter_images(fetcher, chapters[0].url)
    print(f"Premier chapitre : {len(images)} image(s)")
    for url, image in images:
        print(f"  {image.width}x{image.height}  {url}")
    # La première image est souvent un titre : on traduit la suivante.
    url, image = images[min(1, len(images) - 1)]
    page = process_image(image, url, args.out, source_lang=args.lang, translator="local")
    print(f"{len(page.blocks)} bloc(s) traduits sur {url}")
    for block in page.blocks:
        print(f"  {block.source_text!r} -> {block.translation!r}")
finally:
    fetcher.close()
