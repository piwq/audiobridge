package dev.audiobridge.core

/**
 * Адаптивный jitter-буфер с компенсацией дрейфа часов.
 * Порт pc/audiobridge/jitter.py, там же подробное описание идеи. Правишь тут, правь и там.
 */
class JitterBuffer(
    private val frameMs: Double,
    private val frameSamples: Int,
    minMs: Double = 20.0,
    maxMs: Double = 250.0,
    startMs: Double = 60.0,
    windowS: Double = 8.0,
) {
    companion object {
        const val PLAY = 0     // обычный кадр
        const val FEC = 1      // кадр потерян, payload = следующий пакет
        const val PLC = 2      // кадр потерян или ещё не пришёл, декодер дорисовывает
        const val SILENCE = 3  // накопление, играть тишину

        private const val RESET_GAP = 3000L
        private const val GAIN_PER_MS = 0.0004
        private const val MAX_RATE = 0.005
        private const val PLC_LIMIT_MS = 60.0
        private const val MAX_BOOST_FRAMES = 12.0
    }

    class Pop {
        @JvmField var kind = SILENCE
        @JvmField var payload: ByteArray? = null
        /** Сколько сэмплов добавить (+) или убрать (-) из кадра перед выводом. */
        @JvmField var delta = 0
    }

    class Stats(
        val depthMs: Double, val targetMs: Double, val playing: Boolean,
        val received: Long, val lost: Long, val late: Long, val underruns: Long, val dropped: Long,
        val lossPct: Double,
    )

    private class Ring(private val cap: Int) {
        private val a = DoubleArray(cap)
        var size = 0
            private set
        private var head = 0
        fun add(v: Double) {
            a[head] = v
            head = (head + 1) % cap
            if (size < cap) size++
        }
        fun clear() { size = 0; head = 0 }
        fun sorted(): DoubleArray = a.copyOf(size).also { it.sort() }
    }

    private val minFrames = maxOf(2.0, minMs / frameMs)
    private val maxFrames = maxOf(minFrames + 1, maxMs / frameMs)
    private val startFrames = minOf(maxFrames, maxOf(minFrames, startMs / frameMs))
    private val windowLen = maxOf(50, (windowS * 1000 / frameMs).toInt())
    private val updateEvery = maxOf(5, (250 / frameMs).toInt())
    private val plcLimit = maxOf(2, (PLC_LIMIT_MS / frameMs).toInt())

    private var received = 0L
    private var lost = 0L
    private var late = 0L
    private var underruns = 0L
    private var dropped = 0L

    private val packets = HashMap<Long, ByteArray>()
    private var next = -1L          // seq следующего кадра, -1 пока ничего не приходило
    private var max = -1L
    private var maxTs = -1L
    private var pendingUnderrun = false
    private var playing = false
    private var ema = 0.0
    private var emptyRun = 0
    private var acc = 0.0
    private var target = startFrames
    private var boost = 0.0
    private var boostDecayMs = 30_000.0
    private var lastUnderrunMs = Double.NaN
    private var lastUpdateMs = Double.NaN
    private var sinceUpdate = 0
    private val arr = Ring(windowLen)
    private var arrRef = -1L
    private var arrWarmup = (1500 / frameMs).toInt()
    private val pops = Ring(windowLen)
    private var popRef = Double.NaN
    private var outSamples = 0L
    private var popWarmup = 0
    private var settle = 0

    private fun resetLocked() {
        packets.clear()
        next = -1; max = -1; maxTs = -1
        pendingUnderrun = false
        playing = false
        ema = 0.0; emptyRun = 0; acc = 0.0
        target = startFrames
        boost = 0.0; boostDecayMs = 30_000.0
        lastUnderrunMs = Double.NaN; lastUpdateMs = Double.NaN
        sinceUpdate = 0
        arr.clear(); arrRef = -1
        arrWarmup = (1500 / frameMs).toInt()
        pops.clear(); popRef = Double.NaN
        outSamples = 0
        popWarmup = 0
        settle = 0
    }

    @Synchronized
    fun reset() = resetLocked()

    /** [seq] и [tsMs] это беззнаковые 32-битные значения из пакета. */
    @Synchronized
    fun push(seq: Long, tsMs: Long, payload: ByteArray, nowMs: Double) {
        received++
        if (next >= 0 && (seq > max + RESET_GAP || seq < next - RESET_GAP)) resetLocked()

        // Первые полторы секунды отправитель прогревается и приходит пачками: не сеть, не считаем.
        if (arrWarmup > 0) {
            arrWarmup--
        } else {
            val raw = (nowMs.toLong() - tsMs) and 0xFFFFFFFFL
            if (arrRef < 0) arrRef = raw
            arr.add((((raw - arrRef + 0x80000000L) and 0xFFFFFFFFL) - 0x80000000L).toDouble())
        }
        if (++sinceUpdate >= updateEvery) {
            sinceUpdate = 0
            updateTarget(nowMs)
        }

        if (next < 0) next = seq
        if (seq < next) { late++; return }
        if (packets.containsKey(seq)) return
        packets[seq] = payload
        if (seq > max) {
            if (pendingUnderrun) {
                // Буфер пустел. Если отправитель сам молчал, это пауза, а не проблема сети.
                pendingUnderrun = false
                if (maxTs >= 0) {
                    val gap = ((tsMs - maxTs + 0x80000000L) and 0xFFFFFFFFL) - 0x80000000L
                    if (gap - (seq - max) * frameMs <= 1.5 * frameMs) onUnderrun(nowMs)
                }
            }
            max = seq
            maxTs = tsMs
        }

        val cap = (maxFrames * 2).toLong()
        if (max - next + 1 > cap) skipTo(max - target.toLong() + 1)
    }

    private fun skipTo(newNext: Long) {
        val it = packets.keys.iterator()
        while (it.hasNext()) {
            if (it.next() < newNext) { it.remove(); dropped++ }
        }
        next = newNext
    }

    private fun updateTarget(nowMs: Double) {
        if (!lastUpdateMs.isNaN() && boost > 0) {
            boost = maxOf(0.0, boost - (nowMs - lastUpdateMs) / boostDecayMs)
        }
        lastUpdateMs = nowMs

        val n = arr.size
        if (n < 20) return
        val s = arr.sorted()
        val netMs = s[minOf(n - 1, (n * 0.97).toInt())] - s.average()
        var popMs = 0.0
        val m = pops.size
        if (m >= 20) {
            val p = pops.sorted()
            popMs = p.average() - p[(m * 0.03).toInt()]
        }
        var want = (netMs + popMs) / frameMs + 1.5 + boost
        want = minOf(maxFrames, maxOf(minFrames, want))
        if (want >= target || settle > 0) target = want else target += (want - target) * 0.1
    }

    @Synchronized
    fun pop(nowMs: Double, out: Pop) {
        var depth = if (next >= 0 && packets.isNotEmpty()) max - next + 1 else 0L

        if (!playing) {
            val need = (target + 0.999).toLong()
            if (depth < need) {
                outSamples += frameSamples
                out.kind = SILENCE; out.payload = null; out.delta = 0
                return
            }
            if (depth > need + 1) {
                skipTo(max - need + 1)
                depth = need
            }
            playing = true
            ema = depth.toDouble()
            emptyRun = 0
            acc = 0.0
            // Разовый всплеск заполнения буфера устройства не считаем неравномерностью.
            pops.clear()
            popRef = Double.NaN
            outSamples = 0
            popWarmup = maxOf(5, (300 / frameMs).toInt())
            settle = (5000 / frameMs).toInt()
        }

        val raw = nowMs - outSamples * 1000.0 / Proto.SAMPLE_RATE
        if (popWarmup > 0) {
            popWarmup--
        } else {
            if (popRef.isNaN()) popRef = raw
            pops.add(raw - popRef)
        }

        ema += (depth - ema) * minOf(1.0, frameMs / 1000.0)
        var err = ema - target

        // Сильно отстали (после сетевого затыка): выкидываем лишнее разом.
        // Первые секунды после старта сбрасываем лишнее сразу: щелчок в начале не слышен.
        val hard = if (settle > 0) {
            settle--
            if (depth > target + 2) {
                ema = depth.toDouble()
                err = ema - target
            }
            2.0
        } else maxOf(60.0 / frameMs, 0.5 * target)
        if (err > hard && depth > target) {
            val n = minOf(err, depth - target).toLong()
            if (n > 0) {
                skipTo(next + n)
                ema -= n
                depth -= n
                err -= n
            }
        }

        val rate = (-GAIN_PER_MS * err * frameMs).coerceIn(-MAX_RATE, MAX_RATE)
        acc += frameSamples * rate
        var delta = acc.toInt()
        acc -= delta

        val payload = packets.remove(next)
        if (payload != null) {
            next++
            emptyRun = 0
            out.kind = PLAY; out.payload = payload
        } else if (depth > 0) {
            lost++
            val nextPayload = packets[next + 1]
            out.kind = if (nextPayload != null) FEC else PLC
            out.payload = nextPayload
            next++
            emptyRun = 0
        } else {
            // Пусто. seq не двигаем: опоздавший пакет ещё сыграет, задержка подрастёт сама.
            emptyRun++
            if (emptyRun == 1) pendingUnderrun = true
            if (emptyRun > plcLimit) {
                playing = false
                outSamples += frameSamples
                out.kind = SILENCE; out.payload = null; out.delta = 0
                return
            }
            out.kind = PLC; out.payload = null
            delta = 0
        }
        out.delta = delta
        outSamples += frameSamples + delta
    }

    private fun onUnderrun(nowMs: Double) {
        underruns++
        if (!lastUnderrunMs.isNaN() && boost > 0) boostDecayMs = minOf(1_800_000.0, boostDecayMs * 2)
        lastUnderrunMs = nowMs
        boost = minOf(MAX_BOOST_FRAMES, boost + 1.0)
        target = minOf(maxFrames, target + 1.0)
    }

    @Synchronized
    fun stats(): Stats {
        val expected = received + lost - late
        return Stats(
            depthMs = if (playing) ema * frameMs else 0.0,
            targetMs = target * frameMs,
            playing = playing,
            received = received, lost = lost, late = late, underruns = underruns, dropped = dropped,
            lossPct = if (expected > 0) 100.0 * lost / expected else 0.0,
        )
    }
}

/**
 * Меняет длину кадра на несколько сэмплов линейной интерполяцией.
 * Стык с предыдущим кадром непрерывный.
 */
class Stretcher(private val channels: Int) {
    private val prev = ShortArray(channels)

    fun reset() = prev.fill(0)

    /**
     * [input] содержит [frames] кадров (чередование каналов). Результат пишется в [out],
     * возвращается число кадров в нём. [out] должен вмещать frames + delta кадров.
     */
    fun process(input: ShortArray, frames: Int, delta: Int, out: ShortArray): Int {
        val ch = channels
        if (frames == 0) return 0
        val m = frames + delta
        if (delta == 0 || m < 1) {
            System.arraycopy(input, 0, out, 0, frames * ch)
            for (c in 0 until ch) prev[c] = input[(frames - 1) * ch + c]
            return frames
        }
        val step = frames.toDouble() / m
        val last = frames - 1
        for (c in 0 until ch) {
            val p = prev[c].toInt()
            for (j in 0 until m) {
                val pos = (j + 1) * step - 1.0
                val i = if (pos >= 0) pos.toInt() else -1
                val frac = pos - i
                val x0 = if (i < 0) p else input[i * ch + c].toInt()
                val x1 = input[(if (i < last) i + 1 else last) * ch + c].toInt()
                out[j * ch + c] = (x0 + (x1 - x0) * frac).toInt().toShort()
            }
        }
        for (c in 0 until ch) prev[c] = input[last * ch + c]
        return m
    }
}
