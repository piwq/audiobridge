#!/bin/sh
# Значок AudioBridge в трее (вместо консольного ./run.sh)
cd "$(dirname "$0")" && exec python3 -m audiobridge.tray "$@"
