"""Тонкая обёртка над системным libopus через ctypes (без pip-зависимостей)."""
import ctypes
import ctypes.util

import os
import sys

if sys.platform == "win32":
    # opus.dll лежит рядом с пакетом (так собирает windows/build.sh)
    _here = os.path.dirname(os.path.abspath(__file__))
    _cands = [os.path.join(d, "opus.dll") for d in (os.path.dirname(_here), _here)] + ["opus.dll", "libopus-0.dll"]
    _lib = None
    for _p in _cands:
        try:
            _lib = ctypes.CDLL(_p)
            break
        except OSError:
            continue
    if _lib is None:  # pragma: no cover
        raise SystemExit("Не найден opus.dll (должен лежать рядом с папкой audiobridge)")
else:
    _path = ctypes.util.find_library("opus") or "libopus.so.0"
    try:
        _lib = ctypes.CDLL(_path)
    except OSError as e:  # pragma: no cover
        raise SystemExit("Не найден libopus. Установи: sudo apt install libopus0") from e

APP_VOIP = 2048
APP_AUDIO = 2049

_SET_BITRATE = 4002
_SET_COMPLEXITY = 4010
_SET_INBAND_FEC = 4012
_SET_PACKET_LOSS_PERC = 4014
_SET_SIGNAL = 4024
_SIGNAL_VOICE = 3001
_SIGNAL_MUSIC = 3002

_lib.opus_encoder_create.restype = ctypes.c_void_p
_lib.opus_encoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
_lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]
_lib.opus_encode.restype = ctypes.c_int32
_lib.opus_encode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int32]
_lib.opus_decoder_create.restype = ctypes.c_void_p
_lib.opus_decoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
_lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
_lib.opus_decode.restype = ctypes.c_int
_lib.opus_decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32, ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
_lib.opus_strerror.restype = ctypes.c_char_p
_lib.opus_strerror.argtypes = [ctypes.c_int]


class OpusError(RuntimeError):
    pass


def _check(code: int) -> int:
    if code < 0:
        raise OpusError(_lib.opus_strerror(code).decode())
    return code


class Encoder:
    def __init__(self, rate: int, channels: int, frame_samples: int, *, voice: bool, bitrate: int):
        err = ctypes.c_int(0)
        self._enc = ctypes.c_void_p(
            _lib.opus_encoder_create(rate, channels, APP_VOIP if voice else APP_AUDIO, ctypes.byref(err)))
        _check(err.value)
        self._frame = frame_samples
        self._out = ctypes.create_string_buffer(1500)
        self._ctl(_SET_BITRATE, bitrate)
        self._ctl(_SET_COMPLEXITY, 10)
        self._ctl(_SET_SIGNAL, _SIGNAL_VOICE if voice else _SIGNAL_MUSIC)
        if voice:
            self._ctl(_SET_INBAND_FEC, 1)
            self._ctl(_SET_PACKET_LOSS_PERC, 10)

    def _ctl(self, request: int, value: int) -> None:
        _check(_lib.opus_encoder_ctl(self._enc, ctypes.c_int(request), ctypes.c_int(value)))

    def encode(self, pcm: bytes) -> bytes:
        n = _check(_lib.opus_encode(self._enc, pcm, self._frame, self._out, 1400))
        return self._out.raw[:n]

    def close(self) -> None:
        if self._enc:
            _lib.opus_encoder_destroy(self._enc)
            self._enc = None


class Decoder:
    def __init__(self, rate: int, channels: int, frame_samples: int):
        err = ctypes.c_int(0)
        self._dec = ctypes.c_void_p(_lib.opus_decoder_create(rate, channels, ctypes.byref(err)))
        _check(err.value)
        self._frame = frame_samples
        self._bytes_per_sample = 2 * channels
        self._out = ctypes.create_string_buffer(frame_samples * self._bytes_per_sample)

    def decode(self, payload, fec: bool = False) -> bytes:
        """payload=None означает потерю: декодер сам дорисует кадр (PLC).

        fec=True: payload это СЛЕДУЮЩИЙ пакет, из него достаётся копия потерянного кадра.
        """
        if payload is None:
            n = _lib.opus_decode(self._dec, None, 0, self._out, self._frame, 0)
        else:
            n = _lib.opus_decode(self._dec, payload, len(payload), self._out, self._frame, 1 if fec else 0)
        _check(n)
        return self._out.raw[: n * self._bytes_per_sample]

    def close(self) -> None:
        if self._dec:
            _lib.opus_decoder_destroy(self._dec)
            self._dec = None
