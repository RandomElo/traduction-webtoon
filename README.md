# traduction-webtoon (mangafr)

Donnez un lien vers une page de manga libre de droits : `mangafr` la télécharge, repère le texte,
le lit, le traduit en français, efface l'original et réécrit la version française dans les bulles.

## Installation

Python 3.10 ou plus.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows : .venv\Scripts\activate
pip install -e '.[claude]'         # recommandé
```

Ensuite, choisissez un moteur :

| Moteur | Lecture du texte | Traduction | Ce qu'il faut |
|---|---|---|---|
| `claude` (recommandé) | Claude (vision) | Claude, avec le contexte de la page | une clé API Anthropic (payant) |
| `google` | Tesseract ou manga-ocr | Google Traduction (accès non officiel) | rien à payer |

- **Claude** : `export ANTHROPIC_API_KEY=...` (PowerShell : `$env:ANTHROPIC_API_KEY="..."`).
  Modèle par défaut : `claude-opus-5-6`, modifiable avec `MANGAFR_CLAUDE_MODEL`.
- **Sans clé, japonais** : `pip install -e '.[mangaocr]'` (bien meilleur que Tesseract sur les
  mangas, gros téléchargement au premier lancement), ou installez Tesseract :
  - Debian/Ubuntu : `sudo apt install tesseract-ocr tesseract-ocr-jpn tesseract-ocr-jpn-vert tesseract-ocr-eng`
  - macOS : `brew install tesseract tesseract-lang`
  - Windows : installateur UB Mannheim, avec les langues japonaises, ajouté au `PATH`.

`mangafr doctor` indique ce qui est prêt.

## Utilisation

```bash
mangafr translate https://exemple.org/page01.png          # lien direct vers l'image
mangafr translate https://exemple.org/chapitre/1          # page web : prend la plus grande image
mangafr translate scan.jpg --source-lang en               # scan déjà en anglais
mangafr translate URL --image-index 2 --translate-sfx
```

Chaque page a son dossier dans `out/` :

| Fichier | Contenu |
|---|---|
| `final.png` | la page en français |
| `debug.png` | les zones détectées et leur numéro |
| `page.json` | texte d'origine et traduction de chaque zone |
| `original.png`, `clean.png`, `mask.png` | images intermédiaires |

### Corriger à la main

Modifiez dans `page.json` le champ `translation` (ou `bbox`, `font_size`, `skip`), puis :

```bash
mangafr render out/<dossier>
```

Aucun appel réseau n'est fait. Les onomatopées sont laissées telles quelles
(`skip: true`) sauf avec `--translate-sfx`.

## Limites

- Les pages chargées par JavaScript ne sont pas lues : donnez le lien direct de l'image.
- Le texte posé sur le dessin ou les trames est effacé de façon approximative.
- Sans Claude ni manga-ocr, la lecture du japonais est souvent fautive.
- Les longues bandes de webtoon sont analysées par tranches. Langues sources : japonais et anglais
  seulement (pas le coréen ni le chinois).
- Une seule page par lien (plusieurs liens possibles sur la même commande).

## Droits et confidentialité

N'utilisez que des pages du domaine public ou sous une licence qui autorise la modification et la
traduction (CC BY, CC BY-SA…), en respectant l'attribution et le partage à l'identique. L'adresse
de la source est conservée dans `page.json`. Avec `claude`, l'image est envoyée à Anthropic ; avec
`google`, le texte lu est envoyé à Google.

## Développement

```bash
pip install -e '.[dev]'
pytest
ruff check .
```

Police Comic Neue sous licence SIL OFL (`src/mangafr/fonts/OFL.txt`). Le modèle de détection
[comic-text-detector](https://github.com/dmMaze/comic-text-detector) est téléchargé depuis les
publications de `zyddnys/manga-image-translator` et n'est pas redistribué ici.
