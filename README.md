# Traduction Webtoon

Collez le lien d'un manga libre de droits : l'application lit le texte, le traduit en français et le réécrit dans les bulles.

[![tests](https://github.com/RandomElo/traduction-webtoon/actions/workflows/ci.yml/badge.svg)](https://github.com/RandomElo/traduction-webtoon/actions/workflows/ci.yml)
![Windows et Linux](https://img.shields.io/badge/Windows%20%7C%20Linux-gris?style=flat&color=555)

```
   lien de la série  ->  lecture du texte  ->  traduction  ->  bulles réécrites
```

## Installer

Windows
1. Téléchargez `Installeur-Traduction-Webtoon.exe` dans les [releases](https://github.com/RandomElo/traduction-webtoon/releases/latest).
2. Double-cliquez. Il regarde votre PC, propose ce qu'il faut (avec la taille de chaque téléchargement) et l'installe.
3. Cliquez sur Lancer.

Linux
1. Téléchargez `Traduction-Webtoon-x86_64.AppImage` dans les [releases](https://github.com/RandomElo/traduction-webtoon/releases/latest).
2. `chmod +x Traduction-Webtoon-x86_64.AppImage`
3. `./Traduction-Webtoon-x86_64.AppImage`

Depuis les sources
```
python -m venv .venv && . .venv/bin/activate
pip install .
traduction-webtoon-app
```

## Utiliser

1. Collez le lien de la page d'une série et cochez les chapitres.
2. Gardez le mode essai pour juger le résultat sur un seul chapitre.
3. Lisez dans la Bibliothèque, avec le curseur Avant / Après pour comparer.
4. Exportez en CBZ si vous voulez lire ailleurs.

## Ce qu'il faut

| Votre PC | Ce que l'installeur propose |
|---|---|
| Carte Nvidia, 12 Go ou plus | gros modèle Ollama (gemma3:12b, ou 27b à partir de 20 Go), traduction rapide et hors ligne |
| Carte Nvidia ou AMD, 4 à 8 Go | petit modèle (gemma3:4b) |
| Sans carte graphique | moteur en ligne ou modèle hors ligne léger, plus lent |

## Confidentialité et sécurité

- La traduction avec Ollama tourne sur votre PC : rien n'est envoyé ailleurs.
- Aucun modèle de langage chez un fournisseur. Google Traduction n'est utilisé que si vous le choisissez.
- L'installeur ne télécharge qu'en HTTPS et vérifie les sommes SHA-256 connues. Sans somme, l'application n'est pas installée.
- Le téléphone joint le PC sans chiffrement : à réserver à un réseau de confiance. Le lien change à chaque activation, et l'effacement se fait depuis le PC.
- Aucun captcha ni paiement n'est contourné, et `robots.txt` est respecté.

<details>
<summary>Pour les développeurs</summary>

```
pip install --require-hashes -r requirements.lock -r requirements-dev.lock
pip install --no-deps --no-build-isolation -e .
ruff check . && pytest -q
```

- Les exécutables sont fabriqués par GitHub : `release.yml` (application) à chaque push, `publier.yml` à chaque tag `v*` (installeur, AppImage et release).
- `installer/` contient l'installeur Windows (tkinter) : `sources.json` regroupe les URLs, versions et sommes, `tw_installer/` la logique sans interface (téléchargement avec reprise, détection, plan).
- `installer/build-appimage.sh` fabrique l'AppImage depuis le dossier PyInstaller. Il faut `APPIMAGETOOL_SHA256` (variable du dépôt) pour vérifier appimagetool.
- Variables utiles : `TRADUCTION_WEBTOON_OLLAMA_MODEL` impose un modèle, `TRADUCTION_WEBTOON_VISION_OCR=0` coupe la relecture par le modèle multimodal.
- Données : `%APPDATA%\traduction-webtoon` (Windows) ou `~/.local/share/traduction-webtoon` (Linux).
- Le client Android (`android/`) est un compagnon du PC : réglages, puis Autoriser le téléphone.
  Le téléphone garde l'adresse du PC, pas le lien avec jeton : le cookie expire après une heure sans
  usage, il faut alors recopier le lien.
- APK signé : `android/creer-cle.sh` crée la clé (une fois) dans `~/.config/traduction-webtoon/` et
  fabrique l'APK. À la main, les variables sont celles de `.env.example`, puis
  `gradle -p android assembleRelease`. En CI, secrets `ANDROID_KEYSTORE_BASE64` (keystore en base64)
  et `ANDROID_KEYSTORE_PASSWORD`. Alias de la clé : `traduction-webtoon`.

</details>
