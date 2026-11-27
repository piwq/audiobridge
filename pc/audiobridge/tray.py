"""Значок AudioBridge в трее (GTK 3 + AppIndicator). Запуск: python3 -m audiobridge.tray

Демон работает в соседнем потоке, интерфейс раз в секунду смотрит на его состояние.
Нужны пакеты: python3-gi, gir1.2-ayatanaappindicator3-0.1 (на Ubuntu с GNOME обычно уже стоят).
"""
import shutil
import signal
import socket
import subprocess
import sys
import threading

import gi

gi.require_version("Gtk", "3.0")
try:
    gi.require_version("AyatanaAppIndicator3", "0.1")
    from gi.repository import AyatanaAppIndicator3 as AppIndicator
except (ValueError, ImportError):
    try:
        gi.require_version("AppIndicator3", "0.1")
        from gi.repository import AppIndicator3 as AppIndicator
    except (ValueError, ImportError):
        sys.exit("Нет AppIndicator. Установи: sudo apt install gir1.2-ayatanaappindicator3-0.1")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from . import proto, pulse  # noqa: E402
from .__main__ import load_config, local_ips, new_pin, save_config  # noqa: E402
from .server import Config, Server, log  # noqa: E402

ICON_IDLE = "audio-speakers-symbolic"
ICON_CONNECTED = "audio-volume-high-symbolic"
ICON_ERROR = "dialog-warning-symbolic"

STREAM_NAMES = {
    proto.STREAM_PC_OUT: "звук ПК → телефон",
    proto.STREAM_PHONE_MIC: "микрофон → ПК",
    proto.STREAM_PHONE_MEDIA: "звук телефона → ПК",
}


def notify(title: str, body: str = "") -> None:
    if shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-a", "AudioBridge", "-i", ICON_CONNECTED, title, body],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


_VIRTUAL = ("lo", "docker", "br-", "veth", "virbr", "lxcbr", "tun", "tap", "ppp", "wg", "tailscale", "zt")


def lan_ips() -> list:
    """Адреса домашней сети (Wi-Fi/Ethernet), без VPN и docker-мостов: их и вводить на телефоне."""
    ips = []
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"],
                             capture_output=True, text=True, timeout=3).stdout
        for line in out.splitlines():
            parts = line.split()
            dev, ip = parts[1], parts[3].split("/")[0]
            if not dev.startswith(_VIRTUAL):
                ips.append(ip)
    except (OSError, subprocess.TimeoutExpired, IndexError):
        pass
    return ips or local_ips()[:1] or ["?"]


class Tray:
    def __init__(self):
        saved = load_config()
        pin = saved.get("pin") or new_pin()
        port = saved.get("port") or proto.DEFAULT_PORT
        name = saved.get("name") or socket.gethostname()
        save_config({**saved, "pin": pin, "port": port, "name": name})
        self.cfg = Config(pin=pin, port=port, name=name, frame_ms=10, bitrate=128_000, voice_bitrate=40_000,
                          mirror=False, play_to=None, max_latency_ms=250, verbose=False)
        self.ip = ", ".join(lan_ips())

        self.devices = pulse.Devices()
        try:
            self.devices.setup()
        except pulse.AudioError as e:
            self.devices.cleanup()
            self.fatal(f"Не удалось создать виртуальные устройства:\n{e}")
        self.server = Server(self.cfg, self.devices)
        self.error = None
        self.thread = threading.Thread(target=self._run_server, name="server", daemon=True)

        self.ind = AppIndicator.Indicator.new("audiobridge", ICON_IDLE,
                                              AppIndicator.IndicatorCategory.APPLICATION_STATUS)
        self.ind.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.ind.set_title("AudioBridge")
        self._build_menu()
        self._last_conn = None
        self._updating = False
        self.exit_code = 0

    # ------------------------------------------------------------------ menu
    def _build_menu(self) -> None:
        m = Gtk.Menu()

        def info(text=""):
            it = Gtk.MenuItem(label=text)
            it.set_sensitive(False)
            m.append(it)
            return it

        self.mi_status = info("Ожидание телефона…")
        self.mi_streams = info()
        m.append(Gtk.SeparatorMenuItem())
        self.mi_addr = Gtk.MenuItem(label="")
        self.mi_addr.connect("activate", lambda _: self._copy(self.ip.split(",")[0]))
        m.append(self.mi_addr)
        self.mi_pin = Gtk.MenuItem(label="")
        self.mi_pin.connect("activate", lambda _: self._copy(self.cfg.pin))
        m.append(self.mi_pin)
        m.append(Gtk.SeparatorMenuItem())

        self.mi_out = Gtk.CheckMenuItem(label="Звук ПК играет на телефоне")
        self.mi_out.connect("toggled", self._on_out)
        m.append(self.mi_out)
        self.mi_mic = Gtk.CheckMenuItem(label="Микрофон телефона по умолчанию")
        self.mi_mic.connect("toggled", self._on_mic)
        m.append(self.mi_mic)
        m.append(Gtk.SeparatorMenuItem())

        it = Gtk.MenuItem(label="Новый PIN")
        it.connect("activate", self._on_new_pin)
        m.append(it)
        it = Gtk.MenuItem(label="Настройки звука")
        it.connect("activate", self._on_sound_settings)
        m.append(it)
        it = Gtk.MenuItem(label="Выход")
        it.connect("activate", lambda _: self.quit())
        m.append(it)

        m.show_all()
        self.ind.set_menu(m)
        self._update_labels()

    def _update_labels(self) -> None:
        self.mi_addr.set_label(f"Адрес: {self.ip}   (копировать)")
        self.mi_pin.set_label(f"PIN: {self.cfg.pin}   (копировать)")

    def _copy(self, text: str) -> None:
        cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        cb.set_text(text, -1)
        cb.store()

    # --------------------------------------------------------------- actions
    def _on_out(self, item) -> None:
        if not self._updating:
            self.devices.set_output_to_phone(item.get_active())

    def _on_mic(self, item) -> None:
        if not self._updating:
            self.devices.set_mic_default(item.get_active())

    def _on_new_pin(self, _item) -> None:
        self.cfg.pin = new_pin()  # сервер читает PIN при каждой авторизации, текущая сессия не рвётся
        save_config({**load_config(), "pin": self.cfg.pin})
        self._update_labels()
        notify("Новый PIN", self.cfg.pin)

    def _on_sound_settings(self, _item) -> None:
        for cmd in (["gnome-control-center", "sound"], ["pavucontrol"]):
            if shutil.which(cmd[0]):
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return

    # ----------------------------------------------------------------- state
    def _run_server(self) -> None:
        try:
            self.server.run()
        except SystemExit as e:  # порт занят и т.п.
            self.error = str(e)
        except Exception as e:  # noqa: BLE001
            self.error = f"Демон упал: {e}"

    def _poll(self) -> bool:
        if self.error:
            self.ind.set_icon_full(ICON_ERROR, "ошибка")
            self.mi_status.set_label("Ошибка, см. уведомление")
            notify("AudioBridge не работает", self.error)
            self.fatal(self.error)
            return False

        s = self.server.session
        conn = s.name if s else None
        if conn != self._last_conn:
            if conn:
                notify("Телефон подключён", conn)
            elif self._last_conn:
                notify("Телефон отключён", self._last_conn)
            self._last_conn = conn
        if s:
            self.ind.set_icon_full(ICON_CONNECTED, "подключён")
            self.mi_status.set_label(f"Подключён: {s.name}")
            active = [STREAM_NAMES.get(st, str(st)) for st, w in sorted(s.workers.items()) if w.is_alive()]
            self.mi_streams.set_label("Потоки: " + (", ".join(active) if active else "нет"))
        else:
            self.ind.set_icon_full(ICON_IDLE, "ожидание")
            self.mi_status.set_label("Ожидание телефона…")
            self.mi_streams.set_label("Потоки: нет")

        # Пользователь мог переключить вывод в настройках звука: показываем как есть.
        self._updating = True
        try:
            self.mi_out.set_active(self.devices.default_sink() == pulse.SPEAKER_SINK)
            self.mi_mic.set_active(self.devices.default_source() == pulse.MIC_SOURCE)
        except pulse.AudioError:
            pass
        finally:
            self._updating = False
        return True

    def fatal(self, msg: str) -> None:
        d = Gtk.MessageDialog(message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.CLOSE,
                              text="AudioBridge", secondary_text=msg)
        d.run()
        d.destroy()
        self.quit(code=1)

    def run(self) -> None:
        self.thread.start()
        GLib.timeout_add(1000, self._poll)
        try:
            from gi.repository import GLibUnix
            add_signal = GLibUnix.signal_add
        except ImportError:
            add_signal = GLib.unix_signal_add
        for sig in (signal.SIGINT, signal.SIGTERM):
            add_signal(GLib.PRIORITY_DEFAULT, sig, self.quit)
        log(f"AudioBridge в трее: {self.ip}, порт {self.cfg.port}/udp, PIN {self.cfg.pin}")
        Gtk.main()
        sys.exit(self.exit_code)

    def quit(self, *_args, code: int = 0) -> bool:
        if getattr(self, "_quitting", False):
            return False
        self._quitting = True
        self.exit_code = code
        server = getattr(self, "server", None)
        if server:
            server.stop()
            if self.thread.is_alive():
                self.thread.join(timeout=3)
        self.devices.cleanup()
        log("виртуальные устройства убраны")
        if Gtk.main_level():
            Gtk.main_quit()
        else:
            sys.exit(code)
        return False


def main() -> None:
    Tray().run()


if __name__ == "__main__":
    main()
