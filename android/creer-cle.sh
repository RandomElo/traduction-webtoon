#!/usr/bin/env bash
# Crée la clé de signature Android (une seule fois) puis fabrique l'APK signé.
# Relancer le script ne remplace jamais une clé existante : il refait seulement l'APK.
set -euo pipefail
umask 077

racine=$(cd "$(dirname "$0")/.." && pwd)
dossier="$HOME/.config/traduction-webtoon"
cle="$dossier/traduction-webtoon.keystore"
reglages="$dossier/.env"
sortie="$HOME/demo-claude/traduction-webtoon"

mkdir -p "$dossier" "$sortie"
if [ ! -e "$cle" ] && [ ! -e "$reglages" ]; then
    ANDROID_KEYSTORE_PASSWORD=$(openssl rand -hex 24)
    export ANDROID_KEYSTORE_PASSWORD
    keytool -genkeypair -keystore "$cle" -storetype PKCS12 -alias traduction-webtoon \
        -keyalg RSA -keysize 4096 -validity 10000 -dname "CN=Traduction Webtoon" \
        -storepass:env ANDROID_KEYSTORE_PASSWORD -keypass:env ANDROID_KEYSTORE_PASSWORD
    printf 'ANDROID_KEYSTORE=%s\nANDROID_KEYSTORE_PASSWORD=%s\n' \
        "$cle" "$ANDROID_KEYSTORE_PASSWORD" > "$reglages"
elif [ ! -e "$cle" ] || [ ! -e "$reglages" ]; then
    echo "Clé ou mot de passe manquant dans $dossier : restaure la sauvegarde." >&2
    exit 1
fi

export ANDROID_HOME="${ANDROID_HOME:-$HOME/Android/Sdk}"
gradle=$(command -v gradle || ls -d "$HOME"/.gradle/wrapper/dists/gradle-8.9-bin/*/gradle-8.9/bin/gradle | head -1)
"$gradle" -p "$racine/android" assembleRelease
cp "$racine/android/app/build/outputs/apk/release/app-release.apk" "$sortie/traduction-webtoon-android.apk"
"$(ls -d "$ANDROID_HOME"/build-tools/*/ | tail -1)apksigner" verify --print-certs "$sortie/traduction-webtoon-android.apk" | head -2

cat <<FIN

APK signé : $sortie/traduction-webtoon-android.apk
1. Désinstalle l'ancienne appli du téléphone avant d'installer celui-ci.
2. Sauvegarde tout le dossier $dossier (gestionnaire de mots de passe ou NAS).
3. Secrets de la CI GitHub, à lancer toi-même depuis $racine :
   base64 -w0 "$cle" | gh secret set ANDROID_KEYSTORE_BASE64
   sed -n 's/^ANDROID_KEYSTORE_PASSWORD=//p' "$reglages" | tr -d '\n' | gh secret set ANDROID_KEYSTORE_PASSWORD
FIN
