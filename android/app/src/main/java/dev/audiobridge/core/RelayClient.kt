package dev.audiobridge.core

import org.concentus.OpusApplication
import org.concentus.OpusDecoder
import org.concentus.OpusEncoder
import org.concentus.OpusSignal
import java.io.IOException
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.SocketTimeoutException
import java.nio.ByteBuffer
import java.security.MessageDigest
import java.security.SecureRandom

/**
 * Клиент AudioBridge: рукопожатие, удержание связи и три звуковых потока.
 * Чистый Kotlin без зависимостей от Android: звук приходит и уходит через [AudioIo].
 */
class RelayClient(
    private val host: String,
    private val port: Int,
    private val pin: String,
    private val deviceName: String,
    private val io: AudioIo,
    private val listener: Listener,
    private val maxLatencyMs: Int = 250,
    /** Привязать сокет к нужной сети (на Android: к Wi-Fi, а не к мобильному интернету). */
    private val bindSocket: (DatagramSocket) -> Unit = {},
) {
    enum class State { CONNECTING, CONNECTED, FAILED, STOPPED }

    interface Listener {
        fun onState(state: State, message: String)
        fun onStreamError(stream: Int, message: String)
    }

    /** Блокирующий вывод: write возвращается, когда устройство приняло данные. Это задаёт темп. */
    interface PcmSink {
        fun write(pcm: ShortArray, count: Int)
        fun close()
    }

    /** Блокирующий ввод: read заполняет ровно count значений. false означает, что источник закончился. */
    interface PcmSource {
        fun read(pcm: ShortArray, count: Int): Boolean
        fun close()
    }

    interface AudioIo {
        /** Вызывается в начале каждого звукового потока исполнения (поднять приоритет и т.п.). */
        fun onAudioThread() {}
        fun openSink(frameSamples: Int): PcmSink
        fun openSource(stream: Int, frameSamples: Int): PcmSource
    }

    class Snapshot(
        val state: State, val message: String, val rttMs: Int, val frameMs: Int,
        val wantMask: Int, val failedMask: Int, val serverMask: Int,
        val playback: JitterBuffer.Stats?, val sentPackets: LongArray,
    )

    /** Какие потоки нужны, биты по номерам потоков. Можно менять на лету. */
    @Volatile var wantMask = 0

    @Volatile private var running = false
    @Volatile private var state = State.STOPPED
    @Volatile private var message = ""
    @Volatile private var rttMs = -1
    @Volatile private var frameMs = 10
    @Volatile private var failedMask = 0
    @Volatile private var serverMask = 0
    @Volatile private var socket: DatagramSocket? = null
    @Volatile private var jitter: JitterBuffer? = null
    private val sent = LongArray(Proto.STREAM_COUNT)
    private var netThread: Thread? = null

    // состояние рукопожатия, трогает только сетевой поток
    private val random = SecureRandom()
    private var clientNonce = ByteArray(16)
    private var serverNonce = ByteArray(16)
    private var session = ByteArray(8)
    private var server: InetSocketAddress? = null
    private var musicBitrate = 128_000
    private var voiceBitrate = 40_000
    private val workers = arrayOfNulls<Worker>(Proto.STREAM_COUNT)

    fun start() {
        if (running) return
        running = true
        netThread = Thread({ netLoop() }, "ab-net").also { it.start() }
    }

    fun stop() {
        running = false
        val t = netThread ?: return
        netThread = null
        if (t === Thread.currentThread()) return
        t.join(1500)  // сетевой поток сам попрощается с ПК и закроет сокет
        if (t.isAlive) socket?.close()
    }

    fun snapshot() = Snapshot(
        state, message, rttMs, frameMs, wantMask, failedMask, serverMask,
        jitter?.stats(), synchronized(sent) { sent.clone() },
    )

    // ------------------------------------------------------------------ сеть
    private enum class Phase { HELLO, AUTH, ONLINE }

    private fun nowMs(): Double = System.nanoTime() / 1e6

    private fun setState(s: State, msg: String) {
        if (s == state && msg == message) return
        state = s
        message = msg
        listener.onState(s, msg)
    }

    private fun netLoop() {
        if (pin.isEmpty()) {
            running = false
            setState(State.FAILED, "Введи PIN")
            return
        }
        val sock = try {
            DatagramSocket().apply {
                soTimeout = 100
                receiveBufferSize = 1 shl 20
                trafficClass = 0xB8  // DSCP EF: роутеры с WMM пускают такие пакеты в голосовую очередь
                bindSocket(this)
            }
        } catch (e: IOException) {
            running = false
            setState(State.FAILED, "Не удалось открыть сокет: ${e.message}")
            return
        }
        socket = sock
        val buf = ByteArray(2048)
        val pkt = DatagramPacket(buf, buf.size)
        var phase = Phase.HELLO
        var phaseStart = 0.0
        var lastSend = -1e9
        var lastPong = 0.0
        var holdUntil = 0.0
        random.nextBytes(clientNonce)
        setState(State.CONNECTING, "Подключение к $host…")

        fun restart(msg: String, holdMs: Double = 0.0) {
            stopWorkers()
            phase = Phase.HELLO
            lastSend = -1e9
            holdUntil = nowMs() + holdMs
            random.nextBytes(clientNonce)
            rttMs = -1
            if (running) setState(State.CONNECTING, msg)
        }

        while (running) {
            val now = nowMs()
            try {
                when (phase) {
                    Phase.HELLO -> if (now >= holdUntil && now - lastSend >= 500) {
                        lastSend = now
                        server = InetSocketAddress(InetAddress.getByName(host), port)
                        val b = Proto.packet(Proto.T_HELLO, 16).put(clientNonce)
                        sock.send(DatagramPacket(b.array(), b.position(), server))
                    }
                    Phase.AUTH -> if (now - phaseStart > 3000) {
                        restart("Подключение к $host…")
                    } else if (now - lastSend >= 500) {
                        lastSend = now
                        sendAuth(sock)
                    }
                    Phase.ONLINE -> {
                        if (now - lastPong > 4000) {
                            restart("Связь потеряна, переподключение…")
                        } else {
                            if (now - lastSend >= 500) {
                                lastSend = now
                                val b = Proto.packet(Proto.T_PING, 13).put(session)
                                    .putInt(now.toLong().toInt()).put((wantMask and failedMask.inv()).toByte())
                                sock.send(DatagramPacket(b.array(), b.position(), server))
                            }
                            reconcileWorkers(sock)
                        }
                    }
                }

                pkt.length = buf.size
                sock.receive(pkt)
                val srv = server
                if (srv == null || pkt.address != srv.address || pkt.port != srv.port) continue
                val len = pkt.length
                val type = Proto.type(buf, len)
                if (type < 0) continue
                val body = ByteBuffer.wrap(buf, Proto.HEADER_SIZE, len - Proto.HEADER_SIZE)

                when (type) {
                    Proto.T_AUDIO -> if (phase == Phase.ONLINE && len > Proto.AUDIO_HEADER_SIZE && sessionMatches(body)) {
                        val stream = body.get().toInt()
                        val seq = body.int.toLong() and 0xFFFFFFFFL
                        val ts = body.int.toLong() and 0xFFFFFFFFL
                        if (stream == Proto.STREAM_PC_OUT) {
                            val payload = ByteArray(body.remaining())
                            body.get(payload)
                            jitter?.push(seq, ts, payload, nowMs())
                        }
                    }
                    Proto.T_PONG -> if (phase == Phase.ONLINE && body.remaining() >= 13 && sessionMatches(body)) {
                        val t = body.int
                        serverMask = body.get().toInt() and 0xFF
                        lastPong = now
                        rttMs = (now.toLong().toInt() - t).coerceIn(0, 9999)
                    }
                    Proto.T_CHALLENGE -> if (phase != Phase.ONLINE && body.remaining() >= 32 && nonceMatches(body)) {
                        body.get(serverNonce)
                        phase = Phase.AUTH
                        phaseStart = now
                        lastSend = now
                        sendAuth(sock)
                    }
                    Proto.T_WELCOME -> if (phase == Phase.AUTH && body.remaining() >= 16 + 8 + 13 + 32 && nonceMatches(body)) {
                        val sid = ByteArray(8)
                        body.get(sid)
                        val fm = body.get().toInt() and 0xFF
                        val rate = body.int
                        val music = body.int
                        val voice = body.int
                        val mac = ByteArray(32)
                        body.get(mac)
                        // ПК тоже доказывает, что знает PIN: чужому серверу микрофон не уйдёт.
                        if (!MessageDigest.isEqual(mac, Proto.serverMac(pin, clientNonce, serverNonce, sid))) continue
                        if (rate != Proto.SAMPLE_RATE || fm !in intArrayOf(5, 10, 20)) {
                            running = false
                            setState(State.FAILED, "ПК использует неподдерживаемые параметры звука")
                            continue
                        }
                        session = sid
                        frameMs = fm
                        musicBitrate = music.coerceIn(16_000, 320_000)
                        voiceBitrate = voice.coerceIn(8_000, 128_000)
                        failedMask = 0
                        serverMask = 0
                        synchronized(sent) { sent.fill(0) }
                        jitter = JitterBuffer(fm.toDouble(), Proto.SAMPLE_RATE * fm / 1000, maxMs = maxLatencyMs.toDouble())
                        phase = Phase.ONLINE
                        lastPong = now
                        lastSend = -1e9
                        setState(State.CONNECTED, "Подключено")
                    }
                    Proto.T_DENY -> if (phase != Phase.ONLINE && body.remaining() >= 17 && nonceMatches(body)) {
                        if (body.get().toInt() == Proto.DENY_BAD_PIN) {
                            running = false
                            setState(State.FAILED, "Неверный PIN")
                        } else {
                            restart("ПК временно не принимает попытки входа, ждём…", holdMs = 10_000.0)
                        }
                    }
                    Proto.T_BYE, Proto.T_NOSESSION -> if (phase == Phase.ONLINE && body.remaining() >= 8 && sessionMatches(body)) {
                        restart(if (type == Proto.T_BYE) "ПК закрыл соединение, переподключение…" else "Переподключение…",
                            holdMs = if (type == Proto.T_BYE) 1000.0 else 0.0)
                    }
                }
            } catch (_: SocketTimeoutException) {
            } catch (e: IOException) {
                if (!running) break
                // Нет сети, не резолвится имя и т.п.: ждём и пробуем снова.
                if (phase == Phase.ONLINE) restart("Нет сети, переподключение…") else setState(State.CONNECTING, "Нет связи с $host…")
                try { Thread.sleep(300) } catch (_: InterruptedException) {}
            }
        }

        stopWorkers()
        if (phase == Phase.ONLINE && !sock.isClosed) {
            try {
                val b = Proto.packet(Proto.T_BYE, 8).put(session)
                sock.send(DatagramPacket(b.array(), b.position(), server))
            } catch (_: IOException) {}
        }
        sock.close()
        socket = null
        if (state != State.FAILED) setState(State.STOPPED, "Остановлено")
    }

    private fun sessionMatches(body: ByteBuffer): Boolean {
        var ok = true
        for (i in 0 until 8) if (body.get() != session[i]) ok = false
        return ok
    }

    private fun nonceMatches(body: ByteBuffer): Boolean {
        var ok = true
        for (i in 0 until 16) if (body.get() != clientNonce[i]) ok = false
        return ok
    }

    private fun sendAuth(sock: DatagramSocket) {
        val name = deviceName.toByteArray(Charsets.UTF_8).let { if (it.size > 64) it.copyOf(64) else it }
        val b = Proto.packet(Proto.T_AUTH, 16 + 16 + 32 + 1 + name.size)
            .put(clientNonce).put(serverNonce).put(Proto.clientMac(pin, clientNonce, serverNonce))
            .put(name.size.toByte()).put(name)
        sock.send(DatagramPacket(b.array(), b.position(), server))
    }

    // ---------------------------------------------------------------- потоки
    private fun reconcileWorkers(sock: DatagramSocket) {
        val want = wantMask
        failedMask = failedMask and want  // выключил и включил заново: пробуем ещё раз
        for (stream in 0 until Proto.STREAM_COUNT) {
            val bit = 1 shl stream
            val w = workers[stream]
            if (w != null && !w.isAlive) {
                workers[stream] = null
                continue
            }
            val need = want and bit != 0 && failedMask and bit == 0
            if (need && w == null) {
                val nw = if (stream == Proto.STREAM_PC_OUT) PlayWorker() else CaptureWorker(stream, sock, server!!, session.clone())
                workers[stream] = nw
                nw.start()
            } else if (!need && w != null) {
                w.quit = true
                workers[stream] = null
            }
        }
    }

    private fun stopWorkers() {
        val old = workers.clone()
        for (i in workers.indices) {
            workers[i]?.quit = true
            workers[i] = null
        }
        for (w in old) {
            try { w?.join(500) } catch (_: InterruptedException) {}
        }
    }

    private abstract inner class Worker(name: String, val stream: Int) : Thread(name) {
        @Volatile var quit = false

        abstract fun work()

        override fun run() {
            try {
                io.onAudioThread()
                work()
            } catch (e: Exception) {
                if (!quit && running) {
                    failedMask = failedMask or (1 shl stream)
                    listener.onStreamError(stream, e.message ?: e.javaClass.simpleName)
                }
            }
        }
    }

    /** ПК -> телефон: jitter-буфер, Opus, вывод. */
    private inner class PlayWorker : Worker("ab-play", Proto.STREAM_PC_OUT) {
        override fun work() {
            val jb = jitter ?: return
            val frame = Proto.SAMPLE_RATE * frameMs / 1000
            val sink = io.openSink(frame)
            try {
                val dec = OpusDecoder(Proto.SAMPLE_RATE, 2)
                val stretch = Stretcher(2)
                val pcm = ShortArray(frame * 2)
                val out = ShortArray((frame + 64) * 2)
                val pop = JitterBuffer.Pop()
                while (!quit) {
                    jb.pop(nowMs(), pop)
                    if (pop.kind == JitterBuffer.SILENCE) {
                        pcm.fill(0)
                        stretch.reset()
                        sink.write(pcm, frame * 2)
                        continue
                    }
                    val p = pop.payload
                    try {
                        if (p == null) dec.decode(null, 0, 0, pcm, 0, frame, false)
                        else dec.decode(p, 0, p.size, pcm, 0, frame, pop.kind == JitterBuffer.FEC)
                    } catch (e: Exception) {
                        try { dec.decode(null, 0, 0, pcm, 0, frame, false) } catch (_: Exception) { pcm.fill(0) }
                    }
                    val n = stretch.process(pcm, frame, pop.delta, out)
                    sink.write(out, n * 2)
                }
            } finally {
                sink.close()
            }
        }
    }

    /** Телефон -> ПК: захват, Opus, отправка. */
    private inner class CaptureWorker(
        stream: Int, private val sock: DatagramSocket, private val dst: InetSocketAddress, private val sid: ByteArray,
    ) : Worker(if (stream == Proto.STREAM_PHONE_MIC) "ab-mic" else "ab-media", stream) {
        override fun work() {
            val voice = stream == Proto.STREAM_PHONE_MIC
            val ch = Proto.channels(stream)
            val frame = Proto.SAMPLE_RATE * frameMs / 1000
            val src = io.openSource(stream, frame)
            try {
                val enc = OpusEncoder(
                    Proto.SAMPLE_RATE, ch,
                    if (voice) OpusApplication.OPUS_APPLICATION_VOIP else OpusApplication.OPUS_APPLICATION_AUDIO,
                )
                enc.setBitrate(if (voice) voiceBitrate else musicBitrate)
                enc.setComplexity(5)
                enc.setSignalType(if (voice) OpusSignal.OPUS_SIGNAL_VOICE else OpusSignal.OPUS_SIGNAL_MUSIC)
                if (voice) {
                    enc.setUseInbandFEC(true)
                    enc.setPacketLossPercent(10)
                }
                val pcm = ShortArray(frame * ch)
                val out = ByteArray(Proto.AUDIO_HEADER_SIZE + 1400)
                val head = ByteBuffer.wrap(out)
                head.put(Proto.packet(Proto.T_AUDIO, 0).array()).put(sid).put(stream.toByte())
                val tail = maxOf(1, 500 / frameMs)
                var silent = tail
                var seq = 0L
                var index = 0L
                while (!quit) {
                    if (!src.read(pcm, pcm.size)) throw IOException("источник звука остановлен")
                    index++
                    var zero = true
                    for (v in pcm) if (v.toInt() != 0) { zero = false; break }
                    if (zero) {
                        if (++silent > tail) continue  // тишину не шлём
                    } else {
                        silent = 0
                    }
                    val n = enc.encode(pcm, 0, frame, out, Proto.AUDIO_HEADER_SIZE, 1400)
                    head.putInt(13, seq.toInt())
                    head.putInt(17, (index * frameMs).toInt())
                    try {
                        sock.send(DatagramPacket(out, Proto.AUDIO_HEADER_SIZE + n, dst))
                    } catch (e: IOException) {
                        if (quit || sock.isClosed) return
                        // сеть моргнула: кадр пропал, сетевой поток сам решит, переподключаться ли
                    }
                    seq++
                    synchronized(sent) { sent[stream] = seq }
                }
            } finally {
                src.close()
            }
        }
    }
}

/** Поиск ПК с запущенным демоном широковещательным запросом. */
object Discovery {
    class Found(val name: String, val address: String)

    fun find(
        port: Int = Proto.DEFAULT_PORT, timeoutMs: Int = 1200, bindSocket: (DatagramSocket) -> Unit = {},
    ): List<Found> {
        val found = LinkedHashMap<String, Found>()
        val nonce = ByteArray(4).also { SecureRandom().nextBytes(it) }
        DatagramSocket().use { sock ->
            bindSocket(sock)
            sock.broadcast = true
            sock.soTimeout = 150
            val req = Proto.packet(Proto.T_DISCOVER, 4).put(nonce).array()
            val targets = LinkedHashSet<InetAddress>()
            targets.add(InetAddress.getByName("255.255.255.255"))
            try {
                for (nif in java.net.NetworkInterface.getNetworkInterfaces()) {
                    if (!nif.isUp || nif.isLoopback) continue
                    for (ia in nif.interfaceAddresses) ia.broadcast?.let { targets.add(it) }
                }
            } catch (_: Exception) {}
            val buf = ByteArray(256)
            val deadline = System.nanoTime() + timeoutMs * 1_000_000L
            var round = 0
            while (System.nanoTime() < deadline) {
                if (round++ % 3 == 0) {
                    for (t in targets) try { sock.send(DatagramPacket(req, req.size, t, port)) } catch (_: IOException) {}
                }
                val pkt = DatagramPacket(buf, buf.size)
                try {
                    sock.receive(pkt)
                } catch (_: SocketTimeoutException) {
                    continue
                } catch (_: IOException) {
                    break
                }
                val len = pkt.length
                if (Proto.type(buf, len) != Proto.T_ANNOUNCE || len < Proto.HEADER_SIZE + 5) continue
                if ((0 until 4).any { buf[Proto.HEADER_SIZE + it] != nonce[it] }) continue
                val n = buf[Proto.HEADER_SIZE + 4].toInt() and 0xFF
                if (len < Proto.HEADER_SIZE + 5 + n) continue
                val addr = pkt.address.hostAddress ?: continue
                found[addr] = Found(String(buf, Proto.HEADER_SIZE + 5, n, Charsets.UTF_8), addr)
            }
        }
        return found.values.toList()
    }
}
