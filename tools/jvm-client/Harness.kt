import dev.audiobridge.core.Discovery
import dev.audiobridge.core.Proto
import dev.audiobridge.core.RelayClient
import java.io.BufferedOutputStream
import java.io.FileOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.PI
import kotlin.math.sin

/**
 * Клиент AudioBridge для обычной JVM: то же ядро, что в Android-приложении, но вместо
 * динамика и микрофона файлы и генераторы тона. Нужен для сквозных тестов без телефона.
 *
 *   harness <host> <port> <pin> <секунд> <маска> [дрейф_ppm] [файл_вывода]
 *
 * Звук с ПК пишется в файл (s16le, 48 кГц, стерео). "Медиа" это тон 440 Гц, "микрофон" 1000 Гц.
 * Дрейф имитирует расхождение кварцев: виртуальные устройства идут быстрее реального времени.
 */
fun main(args: Array<String>) {
    if (args.isNotEmpty() && args[0] == "discover") {
        val found = Discovery.find()
        println(if (found.isEmpty()) "никого не найдено" else found.joinToString("\n") { "${it.name} @ ${it.address}" })
        return
    }
    val host = args[0]
    val port = args[1].toInt()
    val pin = args[2]
    val seconds = args[3].toInt()
    val mask = args[4].toInt()
    val speed = 1.0 + (args.getOrNull(5)?.toDouble() ?: 0.0) * 1e-6
    val outPath = args.getOrNull(6) ?: "from_pc.raw"

    /** Часы виртуального устройства: блокируют, пока устройство не "проиграет" нужное число кадров. */
    class DeviceClock(val bufferFrames: Int) {
        val start = System.nanoTime()
        var frames = 0L
        fun advance(n: Int) {
            frames += n
            val due = start + ((frames - bufferFrames) / (Proto.SAMPLE_RATE * speed) * 1e9).toLong()
            val wait = due - System.nanoTime()
            if (wait > 0) Thread.sleep(wait / 1_000_000, (wait % 1_000_000).toInt())
        }
    }

    val io = object : RelayClient.AudioIo {
        override fun openSink(frameSamples: Int) = object : RelayClient.PcmSink {
            val file = BufferedOutputStream(FileOutputStream(outPath))
            val clock = DeviceClock(Proto.SAMPLE_RATE * 40 / 1000)
            val bytes = ByteBuffer.allocate(8192).order(ByteOrder.LITTLE_ENDIAN)
            override fun write(pcm: ShortArray, count: Int) {
                bytes.clear()
                bytes.asShortBuffer().put(pcm, 0, count)
                file.write(bytes.array(), 0, count * 2)
                clock.advance(count / 2)
            }
            override fun close() = file.close()
        }

        override fun openSource(stream: Int, frameSamples: Int) = object : RelayClient.PcmSource {
            val ch = Proto.channels(stream)
            val freq = if (stream == Proto.STREAM_PHONE_MIC) 1000.0 else 440.0
            val clock = DeviceClock(0)
            var phase = 0.0
            override fun read(pcm: ShortArray, count: Int): Boolean {
                val n = count / ch
                clock.advance(n)
                for (i in 0 until n) {
                    val v = (9000 * sin(phase)).toInt().toShort()
                    phase += 2 * PI * freq / Proto.SAMPLE_RATE
                    for (c in 0 until ch) pcm[i * ch + c] = v
                }
                return true
            }
            override fun close() {}
        }
    }

    val client = RelayClient(host, port, pin, "jvm-harness", io, object : RelayClient.Listener {
        override fun onState(state: RelayClient.State, message: String) = println("state: $state ($message)")
        override fun onStreamError(stream: Int, message: String) = println("stream $stream error: $message")
    })
    client.wantMask = mask
    client.start()
    for (s in 1..seconds) {
        Thread.sleep(1000)
        val snap = client.snapshot()
        if (snap.state == RelayClient.State.FAILED) break
        if (s % 5 == 0 || s == seconds) {
            val jb = snap.playback
            println(
                "t=%3d rtt=%d мс | с ПК: буфер %.0f/%.0f мс, принято %d, потери %.2f%%, провалы %d | отправлено медиа %d, мик %d | активно на ПК: %d".format(
                    s, snap.rttMs, jb?.depthMs ?: 0.0, jb?.targetMs ?: 0.0, jb?.received ?: 0, jb?.lossPct ?: 0.0,
                    jb?.underruns ?: 0, snap.sentPackets[1], snap.sentPackets[2], snap.serverMask,
                )
            )
        }
    }
    client.stop()
}
