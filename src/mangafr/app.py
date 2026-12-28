"""Lance l'application : serveur local, traduction en arrière-plan et navigateur."""

from __future__ import annotations

import argparse
import sys
import webbrowser

from .library import data_dir
from .ocr import tesseract_languages, use_bundled_tesseract
from .server import App


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mangafr-app")
    parser.add_argument("--port", type=int, default=8737)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--check", action="store_true", help="vérifie l'installation et quitte")
    args = parser.parse_args(argv)
    use_bundled_tesseract()
    if args.check:
        missing = {"eng", "jpn", "jpn_vert", "kor"} - set(tesseract_languages())
        print("Tesseract : " + (f"manque {sorted(missing)}" if missing else "ok"))
        return 1 if missing else 0
    try:
        app = App(data_dir(), args.port)
    except OSError:
        print(f"Le port {args.port} est occupé : l'application est-elle déjà ouverte ?")
        return 1
    app.worker.start()
    print(f"mangafr est ouvert. Adresse : {app.local_url()}")
    print("Fermez cette fenêtre (ou Ctrl+C) pour quitter.")
    if not args.no_browser:
        webbrowser.open(app.local_url())
    try:
        app.worker.join()
    except KeyboardInterrupt:
        app.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
