"""Запуск: python3 -m audiobridge [опции]"""
import argparse
import json
import os
import secrets
import signal
import socket
import subprocess
import sys

from . import proto
from . import backend as pulse
from .server import Config, Server, log

if sys.platform == "win32":
    CONFIG_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "AudioBridge")
else:
    CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "audiobridge")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")


def load_config() -> dict:
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def new_pin() -> str:
    return f"{secrets.randbelow(10**6):06d}"


def local_ips() -> list:
    ips = []
    if sys.platform == "win32":
        try:
            ips = sorted({a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
                          if not a[4][0].startswith(("127.", "169.254."))})
        except OSError:
            pass
    else:
        try:
            out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=3).stdout
            ips = [ip for ip in out.split() if "." in ip]
        except (OSError, subprocess.TimeoutExpired):
            pass
    if not ips:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("192.0.2.1", 9))
            ips = [s.getsockname()[0]]
            s.close()
        except OSError:
            pass
    return ips


def main() -> None:
    ap = argparse.ArgumentParser(prog="audiobridge", description="Звуковой мост между ПК и Android по Wi-Fi")
    ap.add_argument("--port", type=int, help=f"UDP-порт (по умолчанию {proto.DEFAULT_PORT})")
    ap.add_argument("--pin", help="задать PIN вручную (запоминается)")
    ap.add_argument("--new-pin", action="store_true", help="сгенерировать новый PIN")
    ap.add_argument("--name", help="имя этого ПК в списке на телефоне")
    ap.add_argument("--frame-ms", type=int, choices=(5, 10, 20), default=10,
                    help="длина кадра: меньше кадр, меньше задержка и больше пакетов (по умолчанию 10)")
    ap.add_argument("--bitrate", type=int, default=128, help="битрейт музыки, кбит/с (по умолчанию 128)")
    ap.add_argument("--voice-bitrate", type=int, default=40, help="битрейт микрофона, кбит/с (по умолчанию 40)")
    ap.add_argument("--max-latency", type=int, default=250,
                    help="потолок jitter-буфера на ПК, мс (по умолчанию 250)")
    ap.add_argument("--mirror", action="store_true",
                    help="слать на телефон копию того, что играет на колонках ПК, вместо отдельного устройства")
    ap.add_argument("--set-default", action="store_true",
                    help="на время работы сделать виртуальные колонки устройством вывода по умолчанию")
    ap.add_argument("--mic-default", action="store_true",
                    help="на время работы сделать микрофон телефона устройством ввода по умолчанию")
    ap.add_argument("--play-to", metavar="SINK", help="куда играть звук телефона (имя из pactl list short sinks)")
    ap.add_argument("-v", "--verbose", action="store_true", help="раз в 5 секунд печатать статистику потоков")
    args = ap.parse_args()

    saved = load_config()
    pin = args.pin or (None if args.new_pin else saved.get("pin"))
    if not pin:
        pin = new_pin()
    port = args.port or saved.get("port") or proto.DEFAULT_PORT
    name = args.name or saved.get("name") or socket.gethostname()
    if (pin, port, name) != (saved.get("pin"), saved.get("port"), saved.get("name")):
        save_config({"pin": pin, "port": port, "name": name})

    cfg = Config(pin=pin, port=port, name=name, frame_ms=args.frame_ms, bitrate=args.bitrate * 1000,
                 voice_bitrate=args.voice_bitrate * 1000, mirror=args.mirror, play_to=args.play_to,
                 max_latency_ms=args.max_latency, verbose=args.verbose)

    devices = pulse.Devices()
    try:
        devices.setup(set_default_sink=args.set_default, set_default_source=args.mic_default)
    except pulse.AudioError as e:
        devices.cleanup()
        sys.exit(f"Не удалось создать виртуальные устройства: {e}")

    server = Server(cfg, devices)

    def on_signal(_signum, _frame):
        server.stop()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    print(f"AudioBridge запущен ({devices.server_name})")
    print(f"  Адрес:  {', '.join(local_ips()) or '?'}  порт {port}/udp")
    print(f"  PIN:    {pin}")
    if sys.platform == "win32":
        print("  Звук на телефон:   копия того, что играют колонки по умолчанию")
        print("  Микрофон телефона: «CABLE Output» (нужен VB-Cable, https://vb-audio.com/Cable/)")
    else:
        print("  Звук на телефон:   выбери в настройках звука вывод «Телефон (AudioBridge)»"
              if not args.mirror else "  Звук на телефон:   копия текущего вывода ПК (--mirror)")
        print("  Микрофон телефона: устройство ввода «Микрофон телефона (AudioBridge)»")
    print("  Остановка: Ctrl+C\n", flush=True)
    try:
        server.run()
    finally:
        devices.cleanup()
        log("виртуальные устройства убраны")


if __name__ == "__main__":
    main()
