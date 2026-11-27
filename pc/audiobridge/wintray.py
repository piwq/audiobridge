"""Значок AudioBridge в трее Windows. Запуск: pythonw -m audiobridge.wintray (или AudioBridge.exe).

Демон работает в соседнем потоке, раз в секунду значок смотрит на его состояние.
Журнал пишется в %APPDATA%\\AudioBridge\\log.txt (у pythonw нет консоли).
"""
import ctypes
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser

from .__main__ import CONFIG_DIR, load_config, local_ips, new_pin, save_config

os.makedirs(CONFIG_DIR, exist_ok=True)
LOG_PATH = os.path.join(CONFIG_DIR, "log.txt")
if sys.stdout is None or not sys.stdout.isatty():
    _log_file = open(LOG_PATH, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    sys.stdout = sys.stderr = _log_file

import pystray  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from . import proto, winaudio  # noqa: E402
from .server import Config, Server, log  # noqa: E402

APP = "AudioBridge"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
CREATE_NO_WINDOW = 0x08000000

STREAM_NAMES = {
    proto.STREAM_PC_OUT: "звук ПК → телефон",
    proto.STREAM_PHONE_MIC: "микрофон → ПК",
    proto.STREAM_PHONE_MEDIA: "звук телефона → ПК",
}


def message_box(text: str, error: bool = True) -> None:
    ctypes.windll.user32.MessageBoxW(None, text, APP, 0x10 if error else 0x40)


def make_icon(color) -> Image.Image:
    """Динамик с волнами: серый ждёт, зелёный подключён, красный ошибка."""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rectangle((8, 24, 20, 40), fill=color)
    d.polygon([(20, 24), (34, 10), (34, 54), (20, 40)], fill=color)
    for r in (12, 22):
        d.arc((34 - r, 32 - r, 34 + r, 32 + r), -50, 50, fill=color, width=5)
    return img


ICONS = {
    "idle": make_icon((150, 150, 150, 255)),
    "connected": make_icon((46, 180, 90, 255)),
    "error": make_icon((220, 60, 60, 255)),
}


def primary_ip() -> str:
    """Адрес, через который ПК ходит в сеть, его и вводить на телефоне."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        ips = local_ips()
        return ips[0] if ips else "?"


def exe_path() -> str:
    """AudioBridge.exe из сборки (лежит на два уровня выше python\\pythonw.exe)."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(sys.executable)))
    exe = os.path.join(root, "AudioBridge.exe")
    if os.path.exists(exe):
        return f'"{exe}"'
    return f'"{sys.executable}" -m audiobridge.wintray'


def autostart_enabled() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP)
            return True
    except OSError:
        return False


def set_autostart(on: bool) -> None:
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, exe_path())
        else:
            try:
                winreg.DeleteValue(k, APP)
            except OSError:
                pass


def copy(text: str) -> None:
    subprocess.run(["clip"], input=text.encode("ascii", "ignore"), creationflags=CREATE_NO_WINDOW, check=False)


class Tray:
    def __init__(self):
        saved = load_config()
        pin = saved.get("pin") or new_pin()
        port = saved.get("port") or proto.DEFAULT_PORT
        name = saved.get("name") or socket.gethostname()
        save_config({**saved, "pin": pin, "port": port, "name": name})
        self.cfg = Config(pin=pin, port=port, name=name, frame_ms=10, bitrate=128_000, voice_bitrate=40_000,
                          mirror=False, play_to=None, max_latency_ms=250, verbose=False)
        self.ip = primary_ip()
        self.devices = winaudio.Devices()
        try:
            self.devices.setup()
        except winaudio.AudioError as e:
            message_box(f"Не удалось открыть звук Windows:\n{e}")
            sys.exit(1)
        self.has_cable = winaudio.find_cable() is not None
        self.server = Server(self.cfg, self.devices)
        self.error = None
        self.state = "idle"
        self._last_conn = None
        self._stop = threading.Event()

        self.icon = pystray.Icon(APP, ICONS["idle"], APP, menu=self._menu())

    # ------------------------------------------------------------------ menu
    def _menu(self) -> pystray.Menu:
        Item, Sep = pystray.MenuItem, pystray.Menu.SEPARATOR
        return pystray.Menu(
            Item(lambda _: self._status_text(), None, enabled=False),
            Item(lambda _: self._streams_text(), None, enabled=False),
            Sep,
            Item(lambda _: f"Адрес: {self.ip}   (копировать)", lambda: copy(self.ip), default=True),
            Item(lambda _: f"PIN: {self.cfg.pin}   (копировать)", lambda: copy(self.cfg.pin)),
            Sep,
            Item("Микрофон телефона в программах: «CABLE Output»", None, enabled=False,
                 visible=lambda _: self.has_cable),
            Item("Микрофон телефона: установить VB-Cable…", lambda: webbrowser.open(winaudio.VBCABLE_URL),
                 visible=lambda _: not self.has_cable),
            Item("Настройки звука Windows", lambda: os.startfile("ms-settings:sound")),
            Item("Разрешить в брандмауэре…", self._on_firewall),
            Sep,
            Item("Запускать при входе в Windows", self._on_autostart, checked=lambda _: autostart_enabled()),
            Item("Новый PIN", self._on_new_pin),
            Item("Открыть журнал", lambda: os.startfile(LOG_PATH)),
            Item("Выход", self._on_quit),
        )

    def _status_text(self) -> str:
        if self.error:
            return "Ошибка: " + self.error.splitlines()[0][:60]
        s = self.server.session
        return f"Подключён: {s.name}" if s else "Ожидание телефона…"

    def _streams_text(self) -> str:
        s = self.server.session
        if not s:
            return "Потоки: нет"
        active = [STREAM_NAMES.get(st, str(st)) for st, w in sorted(s.workers.items()) if w.is_alive()]
        return "Потоки: " + (", ".join(active) if active else "нет")

    # --------------------------------------------------------------- actions
    def _on_new_pin(self) -> None:
        self.cfg.pin = new_pin()  # сервер читает PIN при каждой авторизации, текущая сессия не рвётся
        save_config({**load_config(), "pin": self.cfg.pin})
        self.icon.update_menu()
        self.icon.notify(f"Новый PIN: {self.cfg.pin}", APP)

    def _on_autostart(self) -> None:
        set_autostart(not autostart_enabled())
        self.icon.update_menu()

    def _on_firewall(self) -> None:
        args = (f'advfirewall firewall add rule name="{APP}" dir=in action=allow protocol=UDP '
                f'localport={self.cfg.port}')
        # runas: Windows спросит разрешение администратора
        ctypes.windll.shell32.ShellExecuteW(None, "runas", "netsh", args, None, 0)

    def _on_quit(self) -> None:
        self._stop.set()
        self.server.stop()
        self.icon.stop()

    # ----------------------------------------------------------------- state
    def _run_server(self) -> None:
        try:
            self.server.run()
        except SystemExit as e:  # порт занят и т.п.
            self.error = str(e)
        except Exception as e:  # noqa: BLE001
            self.error = f"Демон упал: {e}"

    def _poll(self) -> None:
        while not self._stop.wait(1.0):
            if self.error:
                self.icon.icon = ICONS["error"]
                self.icon.update_menu()
                message_box(self.error)
                self._on_quit()
                return
            s = self.server.session
            conn = s.name if s else None
            if conn != self._last_conn:
                if conn:
                    self.icon.notify(f"Телефон подключён: {conn}", APP)
                elif self._last_conn:
                    self.icon.notify(f"Телефон отключён: {self._last_conn}", APP)
                self._last_conn = conn
            state = "connected" if s else "idle"
            if state != self.state:
                self.state = state
                self.icon.icon = ICONS[state]
            self.icon.title = f"{APP}: {self._status_text()}"
            self.icon.update_menu()

    def _setup(self, icon) -> None:
        icon.visible = True
        threading.Thread(target=self._run_server, name="server", daemon=True).start()
        threading.Thread(target=self._poll, name="poll", daemon=True).start()
        log(f"AudioBridge в трее: {self.ip}, порт {self.cfg.port}/udp, PIN {self.cfg.pin}, "
            f"{self.devices.server_name}, VB-Cable: {'есть' if self.has_cable else 'нет'}")

    def run(self) -> None:
        self.icon.run(setup=self._setup)
        time.sleep(0.3)  # сервер шлёт телефону BYE и закрывает сокет
        log("выход")


def main() -> None:
    Tray().run()


if __name__ == "__main__":
    main()
