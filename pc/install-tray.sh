#!/bin/sh
# Добавляет AudioBridge в меню приложений. С --autostart ещё и запуск при входе в систему.
set -e
DIR=$(cd "$(dirname "$0")" && pwd)
APPS=${XDG_DATA_HOME:-$HOME/.local/share}/applications
mkdir -p "$APPS"
cat > "$APPS/audiobridge.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=AudioBridge
Comment=Звук между ПК и Android по Wi-Fi
Exec=$DIR/tray.sh
Icon=audio-speakers
Terminal=false
Categories=AudioVideo;Audio;
DESK
echo "Добавлено в меню: $APPS/audiobridge.desktop"
if [ "$1" = "--autostart" ]; then
    AUTO=${XDG_CONFIG_HOME:-$HOME/.config}/autostart
    mkdir -p "$AUTO"
    cp "$APPS/audiobridge.desktop" "$AUTO/"
    echo "Автозапуск включён: $AUTO/audiobridge.desktop (убрать: удалить этот файл)"
fi
