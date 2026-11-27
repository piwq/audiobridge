"""Звуковой бэкенд для Linux: PipeWire (через pipewire-pulse) или PulseAudio.

Виртуальные устройства создаются через pactl, потоки идут через libpulse-simple.
Для Windows позже появится соседний модуль с тем же набором функций
(setup / open_capture / open_playback / cleanup) поверх WASAPI.
"""
import ctypes
import ctypes.util
import shutil
import subprocess

from . import proto

SPEAKER_SINK = "ab_speaker"      # сюда ПК играет то, что должно уйти на телефон
MIC_FEED_SINK = "ab_mic_sink"    # сюда демон льёт микрофон телефона
MIC_SOURCE = "ab_mic"            # а это приложения видят как микрофон
_OURS = (SPEAKER_SINK, MIC_FEED_SINK, MIC_SOURCE,
         SPEAKER_SINK + ".monitor", MIC_FEED_SINK + ".monitor")

_PA_STREAM_PLAYBACK = 1
_PA_STREAM_RECORD = 2
_PA_SAMPLE_S16LE = 3


class _SampleSpec(ctypes.Structure):
    _fields_ = [("format", ctypes.c_int), ("rate", ctypes.c_uint32), ("channels", ctypes.c_uint8)]


class _BufferAttr(ctypes.Structure):
    _fields_ = [("maxlength", ctypes.c_uint32), ("tlength", ctypes.c_uint32), ("prebuf", ctypes.c_uint32),
                ("minreq", ctypes.c_uint32), ("fragsize", ctypes.c_uint32)]


def _load(name: str, fallback: str):
    try:
        return ctypes.CDLL(ctypes.util.find_library(name) or fallback)
    except OSError as e:
        raise SystemExit(f"Не найдена библиотека {fallback}. Установи: sudo apt install libpulse0") from e


_simple = _load("pulse-simple", "libpulse-simple.so.0")
_pulse = _load("pulse", "libpulse.so.0")

_simple.pa_simple_new.restype = ctypes.c_void_p
_simple.pa_simple_new.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p,
                                  ctypes.POINTER(_SampleSpec), ctypes.c_void_p, ctypes.POINTER(_BufferAttr),
                                  ctypes.POINTER(ctypes.c_int)]
_simple.pa_simple_free.argtypes = [ctypes.c_void_p]
_simple.pa_simple_write.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_int)]
_simple.pa_simple_read.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_int)]
_pulse.pa_strerror.restype = ctypes.c_char_p
_pulse.pa_strerror.argtypes = [ctypes.c_int]

_UNSET = 0xFFFFFFFF


class AudioError(RuntimeError):
    pass


class _Stream:
    def __init__(self, direction: int, device, name: str, rate: int, channels: int, attr: _BufferAttr):
        spec = _SampleSpec(_PA_SAMPLE_S16LE, rate, channels)
        err = ctypes.c_int(0)
        self._s = ctypes.c_void_p(_simple.pa_simple_new(
            None, b"AudioBridge", direction, device.encode() if device else None, name.encode(),
            ctypes.byref(spec), None, ctypes.byref(attr), ctypes.byref(err)))
        if not self._s:
            raise AudioError(f"не удалось открыть {device or 'устройство по умолчанию'}: "
                             f"{_pulse.pa_strerror(err.value).decode()}")
        self._err = ctypes.c_int(0)

    def _fail(self, what: str):
        raise AudioError(f"{what}: {_pulse.pa_strerror(self._err.value).decode()}")

    def close(self) -> None:
        if self._s:
            _simple.pa_simple_free(self._s)
            self._s = None


class Capture(_Stream):
    def __init__(self, source: str, name: str, rate: int, channels: int, frame_samples: int):
        self._nbytes = frame_samples * channels * 2
        attr = _BufferAttr(_UNSET, _UNSET, _UNSET, _UNSET, self._nbytes)
        super().__init__(_PA_STREAM_RECORD, source, name, rate, channels, attr)
        self._buf = ctypes.create_string_buffer(self._nbytes)

    def read(self) -> bytes:
        """Блокируется, пока не наберётся ровно один кадр."""
        if _simple.pa_simple_read(self._s, self._buf, self._nbytes, ctypes.byref(self._err)) < 0:
            self._fail("ошибка чтения")
        return self._buf.raw


class Playback(_Stream):
    def __init__(self, sink, name: str, rate: int, channels: int, frame_samples: int, buffer_ms: int = 40):
        nbytes = frame_samples * channels * 2
        tlength = rate * channels * 2 * buffer_ms // 1000
        attr = _BufferAttr(_UNSET, max(tlength, nbytes * 2), 0, nbytes, _UNSET)
        super().__init__(_PA_STREAM_PLAYBACK, sink, name, rate, channels, attr)

    def write(self, pcm: bytes) -> None:
        """Блокируется, когда буфер устройства полон: это и задаёт темп проигрывания."""
        if _simple.pa_simple_write(self._s, pcm, len(pcm), ctypes.byref(self._err)) < 0:
            self._fail("ошибка записи")


# --------------------------------------------------------------------- pactl
def _pactl(*args: str, check: bool = True) -> str:
    try:
        r = subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        raise SystemExit("Не найден pactl. Установи: sudo apt install pulseaudio-utils")
    except subprocess.TimeoutExpired:
        raise AudioError("pactl не отвечает: звуковой сервер завис?")
    if check and r.returncode != 0:
        raise AudioError(f"pactl {' '.join(args)}: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout.strip()


class Devices:
    """Создаёт и убирает виртуальные устройства."""

    def __init__(self):
        self._modules = []
        self._saved_default_sink = None
        self._saved_default_source = None

    def setup(self, *, set_default_sink: bool = False, set_default_source: bool = False) -> None:
        if not shutil.which("pactl"):
            raise SystemExit("Не найден pactl. Установи: sudo apt install pulseaudio-utils")
        info = _pactl("info")
        self.server_name = next((l.split(":", 1)[1].strip() for l in info.splitlines()
                                 if l.startswith("Server Name")), "?")
        self._unload_stale()
        before_sink = self.default_sink()
        before_source = _pactl("get-default-source", check=False) or None
        self._load("module-null-sink", f"sink_name={SPEAKER_SINK}",
                   "sink_properties='device.description=\"Телефон (AudioBridge)\"'")
        self._load("module-null-sink", f"sink_name={MIC_FEED_SINK}",
                   "sink_properties='device.description=\"AudioBridge: подача микрофона\"'")
        self._load("module-remap-source", f"master={MIC_FEED_SINK}.monitor", f"source_name={MIC_SOURCE}",
                   "source_properties='device.description=\"Микрофон телефона (AudioBridge)\"'")
        self._saved_default_sink = before_sink if before_sink not in _OURS else None
        self._saved_default_source = before_source if before_source not in _OURS else None
        # PipeWire любит делать новое устройство устройством по умолчанию, если настоящих мало.
        # Тогда всё, что играет ПК, молча уехало бы на телефон. Возвращаем как было.
        if set_default_sink:
            _pactl("set-default-sink", SPEAKER_SINK)
        elif self.default_sink() in _OURS and self._saved_default_sink:
            _pactl("set-default-sink", self._saved_default_sink, check=False)
        if set_default_source:
            _pactl("set-default-source", MIC_SOURCE)
        elif _pactl("get-default-source", check=False) in _OURS and self._saved_default_source:
            _pactl("set-default-source", self._saved_default_source, check=False)

    def _load(self, module: str, *args: str) -> None:
        out = _pactl("load-module", module, *args)
        self._modules.append(out.split()[-1])

    def _unload_stale(self) -> None:
        """Убирает устройства, оставшиеся от прошлого запуска, который не завершился чисто."""
        for line in _pactl("list", "short", "modules").splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and any(f"{k}={n}" in parts[2] for k, n in (
                    ("sink_name", SPEAKER_SINK), ("sink_name", MIC_FEED_SINK), ("source_name", MIC_SOURCE))):
                _pactl("unload-module", parts[0], check=False)

    @staticmethod
    def default_sink():
        return _pactl("get-default-sink", check=False) or None

    @staticmethod
    def default_source():
        return _pactl("get-default-source", check=False) or None

    def set_output_to_phone(self, on: bool) -> None:
        """Переключает вывод по умолчанию на телефон и обратно на настоящие колонки."""
        cur = self.default_sink()
        if on:
            if cur not in _OURS and cur:
                self._saved_default_sink = cur
            _pactl("set-default-sink", SPEAKER_SINK, check=False)
        elif cur in _OURS:
            target = self.real_output_sink()
            if target:
                _pactl("set-default-sink", target, check=False)

    def set_mic_default(self, on: bool) -> None:
        cur = self.default_source()
        if on:
            if cur not in _OURS and cur:
                self._saved_default_source = cur
            _pactl("set-default-source", MIC_SOURCE, check=False)
        elif cur in _OURS and self._saved_default_source:
            _pactl("set-default-source", self._saved_default_source, check=False)

    def real_output_sink(self):
        """Куда играть звук телефона: текущий вывод по умолчанию, но не наши виртуальные устройства.
        None, если настоящих устройств вывода нет (играть в своё же устройство нельзя: будет петля)."""
        candidates = [self.default_sink(), self._saved_default_sink]
        for line in _pactl("list", "short", "sinks", check=False).splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                candidates.append(parts[1])
        for name in candidates:
            if name and name not in _OURS:
                return name
        return None

    def route(self, stream: int, cfg):
        """Куда подключить поток: (устройство или None, предупреждение или None)."""
        real = cfg.play_to or self.real_output_sink()
        warning = None
        if real in (SPEAKER_SINK, MIC_FEED_SINK):
            warning = f"--play-to {real}: это виртуальное устройство AudioBridge, получится петля"
            real = None
        if stream == proto.STREAM_PC_OUT:
            if not cfg.mirror:
                return SPEAKER_SINK + ".monitor", warning
            if not real:
                return None, "режим --mirror: не найдено устройство вывода"
            return real + ".monitor", warning
        if stream == proto.STREAM_PHONE_MEDIA:
            if cfg.mirror:
                warning = "внимание: в режиме --mirror звук телефона вернётся на телефон эхом (он играет в те же колонки)"
            if not real:
                return None, "звук телефона: не найдено настоящее устройство вывода (колонки/наушники), поток не включён"
            return real, warning
        return MIC_FEED_SINK, warning

    def cleanup(self) -> None:
        try:
            if self._saved_default_sink and self.default_sink() in _OURS:
                _pactl("set-default-sink", self._saved_default_sink, check=False)
            if self._saved_default_source and _pactl("get-default-source", check=False) in _OURS:
                _pactl("set-default-source", self._saved_default_source, check=False)
            for m in reversed(self._modules):
                _pactl("unload-module", m, check=False)
        except AudioError:
            pass
        self._modules = []
