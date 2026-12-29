"""Point d'entrée de l'exécutable : sans commande, ouvre l'application."""

import sys

from traduction_webtoon import app, cli
from traduction_webtoon.ocr import use_bundled_tesseract

if __name__ == "__main__":
    if sys.argv[1:2] and sys.argv[1] in ("translate", "render", "doctor"):
        use_bundled_tesseract()
        sys.exit(cli.main())
    sys.exit(app.main())
