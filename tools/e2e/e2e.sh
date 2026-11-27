#!/bin/bash
# Сквозной тест без телефона: демон на этом ПК + JVM-клиент на том же ядре, что в приложении.
#   e2e.sh <секунд> <дрейф_ppm> [порт клиента]
# Нужны: собранный tools/jvm-client (см. README рядом), pacat/parec, numpy.
# Звук телефона демон играет в устройство вывода по умолчанию: для чистоты лучше завести фейковое
#   pactl load-module module-null-sink sink_name=speakers && pactl set-default-sink speakers
set -e
HERE=$(cd "$(dirname "$0")" && pwd); ROOT=$HERE/../..
SECS=${1:-25}; PPM=${2:-0}; CPORT=${3:-48321}
CP=${HARNESS_CP:?укажи HARNESS_CP: classpath с kotlin-stdlib, concentus, ядром и Harness}
W=$(mktemp -d); cd "$W"
python3 -c "
import math,array
a=array.array('h')
for i in range(48000*($SECS+5)):
    v=int(9000*math.sin(2*math.pi*600*i/48000)); a.extend((v,v))
open('tone600.raw','wb').write(a.tobytes())"
(cd "$ROOT/pc" && XDG_CONFIG_HOME=$W/cfg exec python3 -m audiobridge --pin 123456 -v) > daemon.log 2>&1 &
DPID=$!; sleep 1.5
SINK=$(pactl get-default-sink)
pacat --device=ab_speaker --format=s16le --rate=48000 --channels=2 tone600.raw & P1=$!
parec --device=ab_mic --format=s16le --rate=48000 --channels=2 mic.raw & P2=$!
parec --device="$SINK.monitor" --format=s16le --rate=48000 --channels=2 media.raw & P3=$!
java -Dstdout.encoding=UTF-8 -cp "$CP" HarnessKt 127.0.0.1 "$CPORT" 123456 "$SECS" 7 "$PPM" from_pc.raw
sleep 0.5; kill $P1 $P2 $P3 2>/dev/null || true; kill -TERM $DPID; wait $DPID 2>/dev/null || true
tail -8 daemon.log
python3 "$HERE/analyze.py" from_pc.raw 2 600 "ПК→телефон   " mic.raw 2 1000 "микрофон→ПК  " media.raw 2 440 "медиа тел.→ПК"
