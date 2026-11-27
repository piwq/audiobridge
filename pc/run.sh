#!/bin/sh
# Запуск демона из любого места: ./run.sh [опции], список опций: ./run.sh --help
cd "$(dirname "$0")" && exec python3 -m audiobridge "$@"
