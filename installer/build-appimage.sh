#!/usr/bin/env bash
# Fabrique Traduction-Webtoon-x86_64.AppImage à partir du dossier PyInstaller.
# Usage : installer/build-appimage.sh [dist/traduction-webtoon] [sortie]
set -euo pipefail

SRC="${1:-dist/traduction-webtoon}"
OUT="${2:-Traduction-Webtoon-x86_64.AppImage}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ICON="${ICON:-$HERE/assets/traduction-webtoon.png}"
# Version épinglée d'appimagetool et sa somme SHA-256 (somme relevée sur la version 1.9.0).
TOOL_URL="${APPIMAGETOOL_URL:-https://github.com/AppImage/appimagetool/releases/download/1.9.0/appimagetool-x86_64.AppImage}"
TOOL_SHA256="${APPIMAGETOOL_SHA256:-46fdd785094c7f6e545b61afcfb0f3d98d8eab243f644b4b17698c01d06083d1}"

[ -x "$SRC/traduction-webtoon" ] || { echo "Introuvable : $SRC/traduction-webtoon" >&2; exit 1; }
[ -f "$ICON" ] || { echo "Icône introuvable : $ICON" >&2; exit 1; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
APPDIR="$WORK/Traduction-Webtoon.AppDir"
mkdir -p "$APPDIR/usr/lib" "$APPDIR/usr/share/icons/hicolor/256x256/apps"
cp -r "$SRC" "$APPDIR/usr/lib/traduction-webtoon"
cp "$ICON" "$APPDIR/traduction-webtoon.png"
cp "$ICON" "$APPDIR/usr/share/icons/hicolor/256x256/apps/traduction-webtoon.png"
ln -s traduction-webtoon.png "$APPDIR/.DirIcon"

cat > "$APPDIR/traduction-webtoon.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=Traduction Webtoon
Comment=Traduit une page de manga en français
Exec=traduction-webtoon
Icon=traduction-webtoon
Categories=Graphics;Utility;
Terminal=false
DESKTOP

cat > "$APPDIR/AppRun" <<'APPRUN'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/lib/traduction-webtoon/traduction-webtoon" "$@"
APPRUN
chmod +x "$APPDIR/AppRun"

if [ "${APPDIR_ONLY:-0}" = 1 ]; then
  cp -r "$APPDIR" "${OUT%/}.AppDir"
  echo "AppDir prêt : ${OUT%/}.AppDir"
  exit 0
fi

TOOL="$WORK/appimagetool.AppImage"
[ -n "$TOOL_SHA256" ] || { echo "Définissez APPIMAGETOOL_SHA256 (somme de $TOOL_URL)" >&2; exit 1; }
case "$TOOL_URL" in https://*) ;; *) echo "URL HTTPS requise" >&2; exit 1 ;; esac
curl --proto '=https' --tlsv1.2 -sSfL -o "$TOOL" "$TOOL_URL"
echo "$TOOL_SHA256  $TOOL" | sha256sum -c -
chmod +x "$TOOL"
# --appimage-extract-and-run : pas besoin de FUSE (CI)
ARCH=x86_64 "$TOOL" --appimage-extract-and-run "$APPDIR" "$OUT"
chmod +x "$OUT"
echo "Créé : $OUT"
