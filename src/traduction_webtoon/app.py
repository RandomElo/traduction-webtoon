"""Lance l'application : serveur local, traduction en arrière-plan et navigateur."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import webbrowser

from . import logs
from .browser import launch
from .library import data_dir
from .ocr import tesseract_languages, use_bundled_tesseract
from .server import App

log = logging.getLogger(__name__)


def check_browser() -> int:
    """Démarre réellement le navigateur et les bibliothèques de traduction hors ligne."""
    import ctranslate2
    import sentencepiece
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = launch(playwright)
        page = browser.new_page()
        page.set_content("<script>document.write(6 * 7)</script>")
        ok = "42" in page.content()
        browser.close()
    print(f"Navigateur : {'ok' if ok else 'échec'} ; CTranslate2 {ctranslate2.__version__},"
          f" SentencePiece {sentencepiece.__version__}")
    return 0 if ok else 1


def _open_running(port: int, no_browser: bool) -> int:
    """Application déjà lancée (ex. relance depuis le menu) : on rouvre simplement sa page."""
    try:
        token = json.loads((data_dir() / "config.json").read_text("utf-8"))["token"]
    except (OSError, ValueError, KeyError):
        print(f"Le port {port} est occupé et le jeton est introuvable.", file=sys.stderr)
        return 1
    url = f"http://127.0.0.1:{port}/?token={token}"
    print("Traduction Webtoon est déjà ouvert : ouverture de sa page.")
    if not no_browser:
        webbrowser.open(url)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="traduction-webtoon-app")
    parser.add_argument("--port", type=int, default=8737)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--check", action="store_true", help="vérifie l'installation et quitte")
    parser.add_argument("-v", "--verbose", action="store_true", help="journal détaillé")
    parser.add_argument("--check-browser", action="store_true", help="vérifie le navigateur")
    args = parser.parse_args(argv)
    use_bundled_tesseract()
    if args.check_browser:
        return check_browser()
    if args.check:
        missing = {"eng", "jpn", "jpn_vert", "kor"} - set(tesseract_languages())
        print("Tesseract : " + (f"manque {sorted(missing)}" if missing else "ok"))
        return 1 if missing else 0
    logs.setup(data_dir(), args.verbose)
    logs.install_excepthooks()
    try:
        app = App(data_dir(), args.port)
    except OSError:
        log.exception("Le port %d est occupé : l'application est-elle déjà ouverte ?", args.port)
        return _open_running(args.port, args.no_browser)
    app.worker.start()
    print(f"Journal : {logs.log_file(data_dir())}")
    print(f"Traduction Webtoon est ouvert. Adresse : {app.local_url()}")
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
