"""Адаптивный jitter-буфер с компенсацией дрейфа часов.

Логика один в один повторена в Android-клиенте (core/JitterBuffer.kt),
правишь тут, правь и там.

Идея:
  * Пакеты складываются по номеру seq. Проигрыватель раз в кадр вызывает pop().
  * Целевая глубина считается из статистики: насколько "поздние" пакеты опаздывают
    относительно среднего (сеть) плюс насколько неравномерно сам проигрыватель
    забирает кадры (звуковая карта тянет данные пачками).
  * Фактическая глубина сглаживается и подгоняется к целевой микроскопическим
    изменением скорости (до 0.5%): pop() возвращает, сколько сэмплов добавить
    или убрать из кадра. Это же лечит расхождение кварцев ПК и телефона.
  * Опустел буфер: несколько кадров дорисовывает декодер (PLC), дальше тишина
    и повторное накопление. Каждое опустошение поднимает запас на кадр,
    запас потом медленно стекает обратно.
"""
import threading
from collections import deque

PLAY = 0     # обычный кадр, payload = пакет
FEC = 1      # кадр потерян, payload = СЛЕДУЮЩИЙ пакет (из него достаётся копия)
PLC = 2      # кадр потерян или ещё не пришёл, декодер дорисовывает
SILENCE = 3  # накопление, играть тишину

_RESET_GAP = 3000          # скачок seq, после которого считаем, что отправитель перезапустился
_GAIN_PER_MS = 0.0004      # пропорциональный коэффициент регулятора скорости
_MAX_RATE = 0.005          # максимум 0.5% изменения скорости
_PLC_LIMIT_MS = 60         # сколько дорисовывать, прежде чем уйти в тишину
_MAX_BOOST_FRAMES = 12


class JitterBuffer:
    def __init__(self, frame_ms: float, frame_samples: int, *, min_ms: float = 20.0,
                 max_ms: float = 500.0, start_ms: float = 60.0, window_s: float = 8.0):
        self.frame_ms = float(frame_ms)
        self.frame_samples = frame_samples
        self.min_frames = max(2.0, min_ms / frame_ms)
        self.max_frames = max(self.min_frames + 1, max_ms / frame_ms)
        self.start_frames = min(self.max_frames, max(self.min_frames, start_ms / frame_ms))
        self._wlen = max(50, int(window_s * 1000 / frame_ms))
        self._update_every = max(5, int(250 / frame_ms))
        self._plc_limit = max(2, int(_PLC_LIMIT_MS / frame_ms))
        self._lock = threading.Lock()
        # счётчики за всё время жизни буфера
        self.received = 0
        self.lost = 0
        self.late = 0
        self.underruns = 0
        self.dropped = 0
        self._reset()

    # ------------------------------------------------------------------ state
    def _reset(self) -> None:
        self._packets = {}
        self._next = None            # seq следующего кадра на проигрывание
        self._max = -1               # наибольший принятый seq
        self._max_ts = None          # его медиа-время
        self._pending_underrun = False
        self._playing = False
        self._ema = 0.0              # сглаженная глубина в кадрах
        self._empty_run = 0
        self._acc = 0.0              # дробный остаток коррекции в сэмплах
        self._target = self.start_frames
        self._boost = 0.0
        self._boost_decay_ms = 30_000.0
        self._last_underrun_ms = None
        self._last_update_ms = None
        self._since_update = 0
        self._arr = deque(maxlen=self._wlen)   # отклонения прихода пакетов, мс
        self._arr_ref = None
        self._arr_warmup = int(1500 / self.frame_ms)
        self._pops = deque(maxlen=self._wlen)  # отклонения моментов pop, мс
        self._pop_ref = None
        self._out_samples = 0
        self._pop_warmup = 0
        self._settle = 0
        self._net_ms = 0.0
        self._pop_ms = 0.0

    def reset(self) -> None:
        with self._lock:
            self._reset()

    # ------------------------------------------------------------------- push
    def push(self, seq: int, ts_ms: int, payload: bytes, now_ms: float) -> None:
        with self._lock:
            self.received += 1
            if self._next is not None and (seq > self._max + _RESET_GAP or seq < self._next - _RESET_GAP):
                self._reset()

            # Относительная задержка: время прихода минус медиа-время отправителя.
            # Первые полторы секунды не считаем: отправитель прогревается (JIT, открытие
            # микрофона) и сначала отстаёт, потом догоняет пачкой. Это не свойство сети.
            if self._arr_warmup > 0:
                self._arr_warmup -= 1
            else:
                raw = (int(now_ms) - ts_ms) & 0xFFFFFFFF
                if self._arr_ref is None:
                    self._arr_ref = raw
                self._arr.append(((raw - self._arr_ref + 0x80000000) & 0xFFFFFFFF) - 0x80000000)
            self._since_update += 1
            if self._since_update >= self._update_every:
                self._since_update = 0
                self._update_target(now_ms)

            if self._next is None:
                self._next = seq
            if seq < self._next:
                self.late += 1
                return
            if seq in self._packets:
                return
            self._packets[seq] = payload
            if seq > self._max:
                if self._pending_underrun:
                    # Буфер пустел. Если отправитель сам молчал (медиа-время убежало
                    # вперёд сильнее, чем seq), это пауза, а не проблема сети.
                    self._pending_underrun = False
                    if self._max_ts is not None:
                        gap = ((ts_ms - self._max_ts + 0x80000000) & 0xFFFFFFFF) - 0x80000000
                        if gap - (seq - self._max) * self.frame_ms <= 1.5 * self.frame_ms:
                            self._on_underrun(now_ms)
                self._max = seq
                self._max_ts = ts_ms

            # Защита от разрастания (например, проигрыватель завис).
            cap = int(self.max_frames * 2)
            if self._max - self._next + 1 > cap:
                self._skip_to(self._max - int(self._target) + 1)

    def _skip_to(self, new_next: int) -> None:
        for s in [s for s in self._packets if s < new_next]:
            del self._packets[s]
            self.dropped += 1
        self._next = new_next

    def _update_target(self, now_ms: float) -> None:
        # Запас после опустошений стекает со временем.
        if self._last_update_ms is not None and self._boost > 0:
            self._boost = max(0.0, self._boost - (now_ms - self._last_update_ms) / self._boost_decay_ms)
        self._last_update_ms = now_ms

        n = len(self._arr)
        if n < 20:
            return
        s = sorted(self._arr)
        net_ms = s[min(n - 1, int(n * 0.97))] - sum(s) / n
        pop_ms = 0.0
        m = len(self._pops)
        if m >= 20:
            p = sorted(self._pops)
            pop_ms = sum(p) / m - p[int(m * 0.03)]
        self._net_ms, self._pop_ms = net_ms, pop_ms
        want = (net_ms + pop_ms) / self.frame_ms + 1.5 + self._boost
        want = min(self.max_frames, max(self.min_frames, want))
        if want >= self._target or self._settle > 0:
            self._target = want                      # вверх сразу (и в начале в любую сторону)
        else:
            self._target += (want - self._target) * 0.1  # вниз плавно

    # -------------------------------------------------------------------- pop
    def pop(self, now_ms: float):
        """Возвращает (kind, payload, delta): delta это сколько сэмплов добавить (+)
        или убрать (-) из этого кадра перед выводом."""
        with self._lock:
            depth = self._max - self._next + 1 if (self._next is not None and self._packets) else 0

            if not self._playing:
                need = int(self._target + 0.999)
                if depth < need:
                    self._out_samples += self.frame_samples
                    return SILENCE, None, 0
                if depth > need + 1:
                    self._skip_to(self._max - need + 1)
                    depth = need
                self._playing = True
                self._ema = float(depth)
                self._empty_run = 0
                self._acc = 0.0
                # Пока шла тишина, устройство вывода разом заглатывало свой буфер:
                # это разовый всплеск, а не неравномерность. Меряем заново с этого момента.
                self._pops.clear()
                self._pop_ref = None
                self._out_samples = 0
                self._pop_warmup = max(5, int(300 / self.frame_ms))
                self._settle = int(5000 / self.frame_ms)

            # Неравномерность потребления: отклонение момента pop от "идеальных часов"
            # устройства вывода (их задаёт число уже отданных сэмплов).
            raw = now_ms - self._out_samples * 1000.0 / 48000.0
            if self._pop_warmup > 0:
                self._pop_warmup -= 1
            else:
                if self._pop_ref is None:
                    self._pop_ref = raw
                self._pops.append(raw - self._pop_ref)

            self._ema += (depth - self._ema) * min(1.0, self.frame_ms / 1000.0)
            err = self._ema - self._target

            # Сильно отстали (после сетевого затыка): выкидываем лишнее разом.
            # Первые секунды после старта сбрасываем лишнее сразу: щелчок в самом начале
            # не слышен, а плавное сползание заняло бы секунды со сдвигом высоты тона.
            if self._settle > 0:
                self._settle -= 1
                if depth > self._target + 2:
                    self._ema = float(depth)
                    err = self._ema - self._target
                hard = 2.0
            else:
                hard = max(60.0 / self.frame_ms, 0.5 * self._target)
            if err > hard and depth > self._target:
                n = int(min(err, depth - self._target))
                if n > 0:
                    self._skip_to(self._next + n)
                    self._ema -= n
                    depth -= n
                    err -= n

            rate = max(-_MAX_RATE, min(_MAX_RATE, -_GAIN_PER_MS * err * self.frame_ms))
            self._acc += self.frame_samples * rate
            delta = int(self._acc)
            self._acc -= delta

            if self._next in self._packets:
                payload = self._packets.pop(self._next)
                self._next += 1
                self._empty_run = 0
                kind = PLAY
            elif depth > 0:
                # Дыра: более новые пакеты есть, этого нет.
                self.lost += 1
                payload = self._packets.get(self._next + 1)
                kind = FEC if payload is not None else PLC
                self._next += 1
                self._empty_run = 0
            else:
                # Пусто. seq не двигаем: опоздавший пакет ещё сыграет, задержка подрастёт сама.
                payload = None
                self._empty_run += 1
                if self._empty_run == 1:
                    self._pending_underrun = True  # разберёмся, когда придёт следующий пакет
                if self._empty_run > self._plc_limit:
                    self._playing = False
                    self._out_samples += self.frame_samples
                    return SILENCE, None, 0
                kind = PLC
                delta = 0

            self._out_samples += self.frame_samples + delta
            return kind, payload, delta

    def _on_underrun(self, now_ms: float) -> None:
        self.underruns += 1
        # Повторное опустошение, пока запас ещё не стёк: значит стекал слишком быстро.
        if self._last_underrun_ms is not None and self._boost > 0:
            self._boost_decay_ms = min(1_800_000.0, self._boost_decay_ms * 2)
        self._last_underrun_ms = now_ms
        self._boost = min(_MAX_BOOST_FRAMES, self._boost + 1.0)
        self._target = min(self.max_frames, self._target + 1.0)

    # ------------------------------------------------------------------ stats
    def stats(self) -> dict:
        with self._lock:
            expected = self.received + self.lost - self.late  # опоздавшие посчитаны и там, и там
            return {
                "depth_ms": self._ema * self.frame_ms if self._playing else 0.0,
                "target_ms": self._target * self.frame_ms,
                "playing": self._playing,
                "received": self.received,
                "lost": self.lost,
                "late": self.late,
                "underruns": self.underruns,
                "dropped": self.dropped,
                "net_ms": self._net_ms,
                "pop_ms": self._pop_ms,
                "boost": self._boost,
                "loss_pct": 100.0 * self.lost / expected if expected > 0 else 0.0,
            }


class Stretcher:
    """Меняет длину кадра на несколько сэмплов линейной интерполяцией.

    Стык с предыдущим кадром непрерывный: первый выходной сэмпл интерполируется
    от последнего сэмпла прошлого кадра.
    """

    def __init__(self, channels: int):
        self.ch = channels
        self._prev = [0] * channels

    def reset(self) -> None:
        self._prev = [0] * self.ch

    def process(self, pcm: bytes, delta: int) -> bytes:
        from array import array
        a = array("h")
        a.frombytes(pcm)
        ch = self.ch
        n = len(a) // ch
        if n == 0:
            return pcm
        if delta == 0 or n + delta < 1:
            self._prev = list(a[-ch:])
            return pcm
        m = n + delta
        out = array("h", bytes(m * ch * 2))
        step = n / m
        last = n - 1
        for c in range(ch):
            prev = self._prev[c]
            for j in range(m):
                pos = (j + 1) * step - 1.0
                i = int(pos) if pos >= 0 else -1
                frac = pos - i
                x0 = prev if i < 0 else a[i * ch + c]
                x1 = a[(i + 1 if i < last else last) * ch + c]
                out[j * ch + c] = int(x0 + (x1 - x0) * frac)
        self._prev = list(a[-ch:])
        return out.tobytes()
