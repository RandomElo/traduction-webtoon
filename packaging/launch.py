"""Point d'entrée de l'exécutable : sans commande, ouvre l'application."""

import sys

from mangafr import app, cli
from mangafr.ocr import use_bundled_tesseract

if __name__ == "__main__":
    if sys.argv[1:2] and sys.argv[1] in ("translate", "render", "doctor"):
        use_bundled_tesseract()
        sys.exit(cli.main())
    sys.exit(app.main())
