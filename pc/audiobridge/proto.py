"""Протокол AudioBridge v1. UDP, один порт, все числа big-endian.

Заголовок любого пакета: 'A' 'B' <версия> <тип>.
Полное описание лежит в PROTOCOL.md в корне проекта.
"""
import hashlib
import hmac
import struct

MAGIC = b"AB"
VERSION = 1
DEFAULT_PORT = 48321
SAMPLE_RATE = 48000

T_DISCOVER = 0x01
T_ANNOUNCE = 0x02
T_HELLO = 0x10
T_CHALLENGE = 0x11
T_AUTH = 0x12
T_WELCOME = 0x13
T_DENY = 0x14
T_PING = 0x20
T_PONG = 0x21
T_AUDIO = 0x30
T_BYE = 0x40
T_NOSESSION = 0x41

DENY_BAD_PIN = 1
DENY_LOCKED = 2

# Потоки. Номер потока = номер бита в маске.
STREAM_PC_OUT = 0       # звук ПК -> телефон, стерео
STREAM_PHONE_MEDIA = 1  # звук приложений телефона -> ПК, стерео
STREAM_PHONE_MIC = 2    # микрофон телефона -> ПК, моно
STREAM_CHANNELS = {STREAM_PC_OUT: 2, STREAM_PHONE_MEDIA: 2, STREAM_PHONE_MIC: 1}

AUDIO_HEADER = struct.Struct(">8sBII")  # session, stream, seq, ts_ms


def header(ptype: int) -> bytes:
    return MAGIC + bytes((VERSION, ptype))


def parse_header(data: bytes):
    """Возвращает тип пакета или None, если это не наш пакет."""
    if len(data) < 4 or data[:2] != MAGIC or data[2] != VERSION:
        return None
    return data[3]


def client_mac(pin: str, client_nonce: bytes, server_nonce: bytes) -> bytes:
    return hmac.new(pin.encode(), b"AB1C" + client_nonce + server_nonce, hashlib.sha256).digest()


def server_mac(pin: str, client_nonce: bytes, server_nonce: bytes, session: bytes) -> bytes:
    return hmac.new(pin.encode(), b"AB1S" + client_nonce + server_nonce + session, hashlib.sha256).digest()


def audio_packet(session: bytes, stream: int, seq: int, ts_ms: int, payload: bytes) -> bytes:
    return header(T_AUDIO) + AUDIO_HEADER.pack(session, stream, seq & 0xFFFFFFFF, ts_ms & 0xFFFFFFFF) + payload
