package dev.audiobridge.core

import java.nio.ByteBuffer
import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec

/** Протокол AudioBridge v1, см. PROTOCOL.md. Зеркало pc/audiobridge/proto.py. */
object Proto {
    const val VERSION = 1
    const val DEFAULT_PORT = 48321
    const val SAMPLE_RATE = 48000

    const val T_DISCOVER = 0x01
    const val T_ANNOUNCE = 0x02
    const val T_HELLO = 0x10
    const val T_CHALLENGE = 0x11
    const val T_AUTH = 0x12
    const val T_WELCOME = 0x13
    const val T_DENY = 0x14
    const val T_PING = 0x20
    const val T_PONG = 0x21
    const val T_AUDIO = 0x30
    const val T_BYE = 0x40
    const val T_NOSESSION = 0x41

    const val DENY_BAD_PIN = 1
    const val DENY_LOCKED = 2

    /** Номер потока = номер бита в маске. */
    const val STREAM_PC_OUT = 0
    const val STREAM_PHONE_MEDIA = 1
    const val STREAM_PHONE_MIC = 2
    const val STREAM_COUNT = 3

    const val HEADER_SIZE = 4
    /** заголовок + session(8) + stream(1) + seq(4) + ts(4) */
    const val AUDIO_HEADER_SIZE = HEADER_SIZE + 8 + 1 + 4 + 4

    fun channels(stream: Int): Int = if (stream == STREAM_PHONE_MIC) 1 else 2

    /** Буфер под пакет: заголовок уже записан, позиция стоит на теле. */
    fun packet(type: Int, bodySize: Int): ByteBuffer {
        val b = ByteBuffer.allocate(HEADER_SIZE + bodySize)
        b.put('A'.code.toByte()).put('B'.code.toByte()).put(VERSION.toByte()).put(type.toByte())
        return b
    }

    /** Тип пакета или -1, если пакет не наш. */
    fun type(data: ByteArray, len: Int): Int {
        if (len < HEADER_SIZE || data[0] != 'A'.code.toByte() || data[1] != 'B'.code.toByte() ||
            data[2].toInt() != VERSION
        ) return -1
        return data[3].toInt() and 0xFF
    }

    private fun hmac(pin: String, vararg parts: ByteArray): ByteArray {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(pin.toByteArray(Charsets.UTF_8), "HmacSHA256"))
        for (p in parts) mac.update(p)
        return mac.doFinal()
    }

    fun clientMac(pin: String, clientNonce: ByteArray, serverNonce: ByteArray): ByteArray =
        hmac(pin, "AB1C".toByteArray(Charsets.US_ASCII), clientNonce, serverNonce)

    fun serverMac(pin: String, clientNonce: ByteArray, serverNonce: ByteArray, session: ByteArray): ByteArray =
        hmac(pin, "AB1S".toByteArray(Charsets.US_ASCII), clientNonce, serverNonce, session)
}
