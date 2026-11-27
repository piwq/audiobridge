"""Звуковой бэкенд для Windows: WASAPI через библиотеку soundcard.

Чем отличается от Linux:
- Виртуальных колонок нет: на телефон уходит копия того, что играет вывод по умолчанию
  (WASAPI loopback). Это как --mirror на Linux.
- Виртуального микрофона Windows создать не даёт без драйвера, поэтому микрофон телефона
  играется в VB-Cable («CABLE Input»), а программы выбирают микрофон «CABLE Output».
- Звук телефона играет в вывод по умолчанию.
"""
import ctypes
import threading

import numpy as np
import soundcard as sc

from . import proto

CABLE_HINT = "CABLE Input"   # VB-Audio Virtual Cable: сюда пишем, программы слушают «CABLE Output»
VBCABLE_URL = "https://vb-audio.com/Cable/"

# Без этого time.sleep(0.001) внутри soundcard спит 15 мс, и вывод идёт рывками.
try:
    ctypes.windll.winmm.timeBeginPeriod(1)
except (AttributeError, OSError):
    pass

_com_ready = threading.local()


def _com_init() -> None:
    """COM нужен в каждом потоке, который трогает WASAPI."""
    if not getattr(_com_ready, "done", False):
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        except (AttributeError, OSError):
            pass
        _com_ready.done = True


class AudioError(RuntimeError):
    pass


def _speaker(device):
    """device: id или имя колонок, None: по умолчанию."""
    _com_init()
    try:
        return sc.get_speaker(device) if device else sc.default_speaker()
    except Exception as e:  # noqa: BLE001  soundcard кидает что попало
        raise AudioError(f"нет устройства вывода {device or 'по умолчанию'}: {e}") from e


class Capture:
    """Loopback-захват: то, что играет указанное устройство вывода."""

    def __init__(self, source, name: str, rate: int, channels: int, frame_samples: int):
        _com_init()
        self._frame = frame_samples
        try:
            spk = _speaker(source)
            mic = sc.get_microphone(spk.id, include_loopback=True)
            self._rec = mic.recorder(samplerate=rate, channels=channels, blocksize=frame_samples)
            self._rec.__enter__()
        except AudioError:
            raise
        except Exception as e:  # noqa: BLE001
            raise AudioError(f"не удалось захватить звук {source or 'вывода по умолчанию'}: {e}") from e

    def read(self) -> bytes:
        """Блокируется, пока не наберётся ровно один кадр (в тишине soundcard отдаёт нули)."""
        try:
            data = self._rec.record(numframes=self._frame)
        except Exception as e:  # noqa: BLE001
            raise AudioError(f"ошибка захвата: {e}") from e
        return (np.clip(data, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()

    def close(self) -> None:
        if self._rec is not None:
            try:
                self._rec.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            self._rec = None


class Playback:
    def __init__(self, sink, name: str, rate: int, channels: int, frame_samples: int, buffer_ms: int = 40):
        _com_init()
        self._ch = channels
        try:
            spk = _speaker(sink)
            # blocksize задаёт размер буфера WASAPI: play() ждёт, пока в нём освободится место,
            # и это задаёт темп проигрывания, как pa_simple_write на Linux.
            block = max(frame_samples * 2, rate * buffer_ms // 1000)
            self._p = spk.player(samplerate=rate, channels=channels, blocksize=block)
            self._p.__enter__()
        except AudioError:
            raise
        except Exception as e:  # noqa: BLE001
            raise AudioError(f"не удалось открыть {sink or 'вывод по умолчанию'}: {e}") from e

    def write(self, pcm: bytes) -> None:
        data = np.frombuffer(pcm, dtype="<i2").astype(np.float32).reshape(-1, self._ch) / 32768.0
        try:
            self._p.play(data)
        except Exception as e:  # noqa: BLE001
            raise AudioError(f"ошибка вывода: {e}") from e

    def close(self) -> None:
        if self._p is not None:
            try:
                self._p.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            self._p = None


def find_cable():
    """Колонки VB-Cable или None, если драйвер не установлен."""
    _com_init()
    try:
        for spk in sc.all_speakers():
            if CABLE_HINT.lower() in spk.name.lower():
                return spk
    except Exception:  # noqa: BLE001
        pass
    return None


class Devices:
    """На Windows создавать нечего: только выбираем, куда что подключить."""

    server_name = "Windows WASAPI"

    def setup(self, *, set_default_sink: bool = False, set_default_source: bool = False) -> None:
        _com_init()
        try:
            spk = sc.default_speaker()
            self.server_name = f"Windows WASAPI, вывод: {spk.name}"
        except Exception as e:  # noqa: BLE001
            raise AudioError(f"WASAPI недоступен: {e}") from e

    def real_output_sink(self):
        """Вывод по умолчанию, если это не VB-Cable (иначе звук телефона ушёл бы в микрофон)."""
        _com_init()
        try:
            default = sc.default_speaker()
            if CABLE_HINT.lower() not in default.name.lower():
                return default.id
            for spk in sc.all_speakers():
                if CABLE_HINT.lower() not in spk.name.lower():
                    return spk.id
        except Exception:  # noqa: BLE001
            pass
        return None

    def route(self, stream: int, cfg):
        if stream == proto.STREAM_PC_OUT:
            real = self.real_output_sink()
            if not real:
                return None, "звук на телефон: не найдено устройство вывода"
            return real, None
        if stream == proto.STREAM_PHONE_MEDIA:
            real = cfg.play_to or self.real_output_sink()
            if not real:
                return None, "звук телефона: не найдено устройство вывода, поток не включён"
            return real, ("внимание: звук телефона играет в те же колонки, что уходят на телефон, "
                          "телефон услышит его эхом")
        cable = find_cable()
        if cable is None:
            return None, f"микрофон телефона: не установлен VB-Cable ({VBCABLE_URL})"
        return cable.id, None

    def cleanup(self) -> None:
        pass
