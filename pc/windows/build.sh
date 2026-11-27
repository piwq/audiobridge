#!/bin/bash
# Собирает портативный AudioBridge для Windows прямо на Linux: windows/dist/AudioBridge-win64.zip
# Внутри: AudioBridge.exe, встроенный Python, numpy/soundcard/pystray, opus.dll, код из pc/audiobridge.
# Нужно: sudo apt install mingw-w64 cmake python3-pip python3-pil curl unzip zip
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
PC=$(dirname "$HERE")
PYVER=3.12.10
OPUSVER=1.5.2
WORK=${WORK:-$HERE/build}
OUT=$WORK/AudioBridge
mkdir -p "$WORK" "$HERE/dist"
rm -rf "$OUT"; mkdir -p "$OUT/python" "$OUT/app"

echo "== Python $PYVER (embeddable)"
[ -f "$WORK/python.zip" ] || curl -fsSL "https://www.python.org/ftp/python/$PYVER/python-$PYVER-embed-amd64.zip" -o "$WORK/python.zip"
unzip -q "$WORK/python.zip" -d "$OUT/python"
PTH=$(ls "$OUT"/python/python3*._pth)
printf '%s\r\n' "$(basename "${PTH%._pth}").zip" "." "Lib\\site-packages" "..\\app" "import site" > "$PTH"

echo "== пакеты для win_amd64"
mkdir -p "$WORK/wheels" "$OUT/python/Lib/site-packages"
rm -f "$WORK"/wheels/numpy-*
    pip3 download -q --platform win_amd64 --python-version "${PYVER%.*}" --implementation cp \
    --abi "cp$(echo "${PYVER%.*}" | tr -d .)" --only-binary=:all: -d "$WORK/wheels" "numpy<2" soundcard cffi pystray Pillow
for w in "$WORK"/wheels/*.whl; do
    case "$(basename "$w")" in python_xlib*) continue;; esac  # нужен pystray только на Linux
    unzip -qo "$w" -d "$OUT/python/Lib/site-packages"
done

echo "== opus.dll $OPUSVER"
if [ ! -f "$WORK/opus.dll" ]; then
    [ -d "$WORK/opus-$OPUSVER" ] || curl -fsSL "https://downloads.xiph.org/releases/opus/opus-$OPUSVER.tar.gz" | tar xz -C "$WORK"
    cmake -S "$WORK/opus-$OPUSVER" -B "$WORK/opus-build" -DCMAKE_SYSTEM_NAME=Windows \
        -DCMAKE_C_COMPILER=x86_64-w64-mingw32-gcc -DCMAKE_RC_COMPILER=x86_64-w64-mingw32-windres \
        -DBUILD_SHARED_LIBS=ON -DOPUS_BUILD_PROGRAMS=OFF -DOPUS_BUILD_TESTING=OFF -DCMAKE_BUILD_TYPE=Release \
        "-DCMAKE_SHARED_LINKER_FLAGS=-static-libgcc -static" > /dev/null
    cmake --build "$WORK/opus-build" -j"$(nproc)" > /dev/null
    cp "$WORK/opus-build/libopus.dll" "$WORK/opus.dll"
fi
cp "$WORK/opus.dll" "$OUT/app/opus.dll"

echo "== код"
mkdir -p "$OUT/app/audiobridge"
cp "$PC"/audiobridge/*.py "$OUT/app/audiobridge/"
rm -f "$OUT/app/audiobridge/tray.py"   # это трей для Linux (GTK)

echo "== AudioBridge.exe"
python3 - "$WORK/icon.ico" <<'PY'
import sys
from PIL import Image, ImageDraw
img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
c = (46, 180, 90, 255)
d.rounded_rectangle((8, 8, 248, 248), 48, fill=(30, 34, 40, 255))
d.rectangle((44, 100, 92, 156), fill=c)
d.polygon([(92, 100), (148, 52), (148, 204), (92, 156)], fill=c)
for r in (40, 76):
    d.arc((148 - r, 128 - r, 148 + r, 128 + r), -50, 50, fill=c, width=18)
img.save(sys.argv[1], sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
PY
printf '1 ICON "%s"\n' "$WORK/icon.ico" > "$WORK/launcher.rc"
x86_64-w64-mingw32-windres "$WORK/launcher.rc" -O coff -o "$WORK/launcher.res"
x86_64-w64-mingw32-gcc -O2 -municode -mwindows -static "$HERE/launcher.c" "$WORK/launcher.res" -o "$OUT/AudioBridge.exe"
x86_64-w64-mingw32-strip "$OUT/AudioBridge.exe"

cp "$HERE/README-windows.txt" "$OUT/ПРОЧТИ.txt"
rm -f "$HERE/dist/AudioBridge-win64.zip"
(cd "$WORK" && zip -qr9 "$HERE/dist/AudioBridge-win64.zip" AudioBridge)
echo "Готово: $HERE/dist/AudioBridge-win64.zip ($(du -h "$HERE/dist/AudioBridge-win64.zip" | cut -f1))"
