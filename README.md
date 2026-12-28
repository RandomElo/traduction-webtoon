# traduction-webtoon (mangafr)

Donnez un lien vers une page de manga libre de droits : `mangafr` la télécharge, repère le texte,
le lit, le traduit en français, efface l'original et réécrit la version française dans les bulles.

## Applications

Les versions prêtes à l'emploi sont fabriquées par GitHub : onglet **Actions**, workflow
**applications**, dernière exécution réussie, section **Artifacts**.

| Fichier | Utilisation |
|---|---|
| `mangafr-windows` | décompresser, lancer `mangafr\mangafr.exe` (Windows peut avertir : « Informations complémentaires » puis « Exécuter quand même ») |
| `mangafr-linux` | `tar xzf mangafr-linux.tar.gz && ./mangafr/mangafr` |
| `mangafr-android` | installer l'APK (autoriser les sources inconnues) |

L'application s'ouvre dans le navigateur. Collez le lien de la page d'une série, cochez les
chapitres, confirmez la licence : ils sont traduits l'un après l'autre et rangés dans la
**Bibliothèque**, avec un lecteur, la correction des bulles et l'export CBZ. La file reprend là
où elle s'était arrêtée. Au premier chapitre, le modèle de détection (95 Mo) est téléchargé.

**Android** est un compagnon du PC (la traduction tourne sur le PC) : sur le PC, *Réglages* puis
*Autoriser le téléphone*, et recopiez le lien dans l'application. Même Wi-Fi obligatoire. Pour
lire sans le PC, téléchargez le CBZ d'un chapitre et ouvrez-le avec un lecteur de BD. L'APK est
signé avec une clé de test qui change à chaque fabrication : désinstallez avant de mettre à jour.

La recherche de chapitres respecte `robots.txt` et ne contourne ni connexion ni paiement.

**Sites en JavaScript** : si rien n'est trouvé, la page est lue avec le navigateur du PC (Edge,
Chrome ou Chromium). **Captcha** : une fenêtre s'ouvre, vous faites la vérification vous-même,
puis le téléchargement continue (5 minutes d'attente, sinon la série se met en pause). Rien n'est
résolu automatiquement, et certains sites refusent un navigateur piloté même après vérification.
Le profil utilisé est propre à l'application, pas celui de votre Chrome.

### Traducteurs

| Choix | Modèle | Remarque |
|---|---|---|
| Ollama | libre, sur votre PC (ex. `ollama pull qwen3:8b`) | le meilleur choix libre |
| Hors ligne | libre (Argos / OPUS-MT), téléchargé au premier usage | qualité modeste, japonais et coréen passent par l'anglais |
| Claude | payant, clé API | lit aussi l'image |
| Google | gratuit, non officiel | bloque après quelques requêtes |

« Automatique » prend Claude s'il y a une clé, sinon Ollama, sinon le modèle hors ligne.

Données : `%APPDATA%\mangafr` (Windows) ou `~/.local/share/mangafr` (Linux).

## Journal et dépannage

Tout est consigné dans `logs/mangafr.log` (dossier de données, 5 fichiers de 2 Mo) : pages
demandées, réponses des sites, chapitres et images retenus ou écartés, durées, texte lu et
traduit, erreurs avec leur détail. La clé API et le jeton sont masqués. Le journal contient les
adresses des sites visités : relisez-le avant de le partager. Dans l'application : **Réglages**,
*Journal*. En ligne de commande : `mangafr -v translate …`.

## Installation depuis les sources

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
| `ollama` | Tesseract ou manga-ocr | modèle libre sur votre PC | [Ollama](https://ollama.com) |
| `local` | Tesseract ou manga-ocr | Argos / OPUS-MT, hors ligne | rien |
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
- Les longues bandes de webtoon sont analysées par tranches. Langues sources : japonais, anglais et
  coréen (le coréen n'a pas été essayé sur de vraies pages).
- La commande `translate` traite une page par lien ; les séries passent par l'application.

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

Polices Comic Neue et Archivo sous licence SIL OFL (textes joints). Le modèle de détection
[comic-text-detector](https://github.com/dmMaze/comic-text-detector) est téléchargé depuis les
publications de `zyddnys/manga-image-translator` et n'est pas redistribué ici.
