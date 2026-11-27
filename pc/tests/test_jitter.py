"""Симуляция сети для jitter-буфера. Запуск: python3 -m unittest discover -s tests (из каталога pc)."""
import heapq
import os
import random
import sys
import unittest
from array import array

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from audiobridge import jitter  # noqa: E402

FRAME_MS = 10
FRAME = 480


def simulate(seconds, *, drift_ppm=0.0, jitter_fn=lambda rng: 0.0, loss=0.0, device_period_ms=0.0,
             pauses=(), stall=None, in_order=True, seed=1):
    """Гоняет буфер в виртуальном времени.

    drift_ppm > 0: часы устройства вывода быстрее часов отправителя.
    device_period_ms: устройство забирает данные пачками с таким периодом.
    pauses: [(с, по)] в секундах, когда отправитель молчит (не шлёт пакеты).
    stall: (момент_с, длительность_мс), сеть замирает и потом отдаёт всё пачкой.
    in_order: задержанный пакет держит за собой следующие (как в реальном Wi-Fi).
    Возвращает (буфер, журнал [(t_ms, kind, глубина_мс)]).
    """
    rng = random.Random(seed)
    jb = jitter.JitterBuffer(FRAME_MS, FRAME)
    events = []  # (t, порядок, тип, данные)
    order = 0
    seq = 0
    t = 0.0
    end = seconds * 1000.0
    frame_index = 0
    last_arrive = 0.0
    while t < end:
        paused = any(a * 1000 <= t < b * 1000 for a, b in pauses)
        if not paused:
            if rng.random() >= loss:
                arrive = t + 2.0 + jitter_fn(rng)
                if stall and stall[0] * 1000 <= arrive < stall[0] * 1000 + stall[1]:
                    arrive = stall[0] * 1000 + stall[1]
                if in_order:
                    arrive = last_arrive = max(arrive, last_arrive)
                heapq.heappush(events, (arrive, order, "pkt", (seq, frame_index * FRAME_MS)))
                order += 1
            seq += 1
        frame_index += 1
        t += FRAME_MS

    log = []
    out_ms = 0.0
    speed = 1.0 + drift_ppm * 1e-6
    next_pop = 0.0
    while next_pop < end:
        while events and events[0][0] <= next_pop:
            at, _, _, (s, ts) = heapq.heappop(events)
            jb.push(s, ts, b"x", at)
        kind, _payload, delta = jb.pop(next_pop)
        log.append((next_pop, kind, jb.stats()["depth_ms"]))
        out_ms += (FRAME + delta) * 1000.0 / 48000.0
        ideal = out_ms / speed
        if device_period_ms:
            # устройство просит данные раз в период, проигрыватель просыпается пачками
            next_pop = max(next_pop, (ideal // device_period_ms) * device_period_ms)
        else:
            next_pop = ideal
    return jb, log


def count(log, kind, after_s=0.0, before_s=1e9):
    return sum(1 for t, k, _ in log if k == kind and after_s * 1000 <= t < before_s * 1000)


class JitterBufferTest(unittest.TestCase):
    def test_clean_network_settles_low(self):
        jb, log = simulate(60)
        st = jb.stats()
        self.assertEqual(count(log, jitter.PLC, after_s=1), 0)
        self.assertEqual(count(log, jitter.SILENCE, after_s=1), 0)
        self.assertLessEqual(st["target_ms"], 25)
        self.assertLess(abs(st["depth_ms"] - st["target_ms"]), 6)

    def test_clock_drift_is_absorbed(self):
        for ppm in (300, -300):
            jb, log = simulate(600, drift_ppm=ppm)
            st = jb.stats()
            # 300 ppm за 10 минут это 180 мс: без компенсации буфер бы лопнул или опустел
            self.assertEqual(count(log, jitter.SILENCE, after_s=2), 0, ppm)
            self.assertEqual(count(log, jitter.PLC, after_s=2), 0, ppm)
            self.assertLessEqual(st["dropped"], 6, ppm)  # только разовая подстройка на старте
            self.assertLess(abs(st["depth_ms"] - st["target_ms"]), 8, ppm)

    def test_wifi_jitter_raises_target(self):
        def wifi(rng):
            return rng.expovariate(1 / 6.0) + (40.0 if rng.random() < 0.03 else 0.0)
        jb, log = simulate(120, jitter_fn=wifi)
        st = jb.stats()
        self.assertGreater(st["target_ms"], 35)
        self.assertLess(st["target_ms"], 140)
        bad = count(log, jitter.PLC, after_s=20) + count(log, jitter.SILENCE, after_s=20)
        self.assertLess(bad / (100 * 100), 0.01)  # меньше 1% кадров после прогрева

    def test_packet_loss_is_concealed_not_stalled(self):
        jb, log = simulate(60, loss=0.05)
        concealed = count(log, jitter.PLC, after_s=1) + count(log, jitter.FEC, after_s=1)
        self.assertGreater(concealed, 200)
        self.assertLess(concealed, 400)
        self.assertEqual(count(log, jitter.SILENCE, after_s=1), 0)
        self.assertLess(jb.stats()["target_ms"], 45)

    def test_bursty_device_gets_extra_margin(self):
        jb, log = simulate(60, device_period_ms=21.3)
        self.assertEqual(count(log, jitter.SILENCE, after_s=15), 0)
        self.assertLessEqual(count(log, jitter.PLC, after_s=15), 2)
        self.assertLess(jb.stats()["target_ms"], 70)

    def test_sender_pause_does_not_inflate_target(self):
        pauses = [(5 + i * 4, 7 + i * 4) for i in range(12)]
        jb, log = simulate(60, pauses=pauses)
        st = jb.stats()
        self.assertEqual(st["underruns"], 0)
        self.assertLessEqual(st["target_ms"], 25)
        self.assertLessEqual(st["dropped"], 6)  # только разовая подстройка на старте

    def test_network_stall_recovers(self):
        jb, log = simulate(60, stall=(20, 300))
        st = jb.stats()
        self.assertGreaterEqual(st["underruns"], 1)
        # через полминуты после затыка задержка снова около целевой
        tail = [d for t, k, d in log if t > 50_000]
        self.assertLess(max(tail) - st["target_ms"], 15)
        self.assertEqual(count(log, jitter.SILENCE, after_s=22), 0)

    def test_cold_start_burst_does_not_inflate_target(self):
        # отправитель первые полсекунды тормозит (JIT, открытие устройства), потом догоняет пачкой
        jb, log = simulate(15, stall=(0, 500))
        late = [d for t, k, d in log if t > 5_000]
        self.assertLessEqual(jb.stats()["target_ms"], 25)
        self.assertLess(max(late), 35)


class StretcherTest(unittest.TestCase):
    def test_length_and_continuity(self):
        import math
        st = jitter.Stretcher(2)
        phase = 0.0
        prev_last = None
        for delta in (0, 2, -2, 1, -1, 0, 3, -3):
            a = array("h")
            for _ in range(FRAME):
                v = int(12000 * math.sin(phase))
                phase += 2 * math.pi * 440 / 48000
                a.extend((v, v))
            out = array("h")
            out.frombytes(st.process(a.tobytes(), delta))
            self.assertEqual(len(out), (FRAME + delta) * 2)
            if prev_last is not None:
                self.assertLess(abs(out[0] - prev_last), 900)  # стык без щелчка
            for j in range(2, len(out), 2):
                self.assertLess(abs(out[j] - out[j - 2]), 900)
            prev_last = out[-2]


if __name__ == "__main__":
    unittest.main()
