"""Демон AudioBridge: принимает телефон по UDP и гоняет звук в обе стороны."""
import hmac
import os
import socket
import struct
import threading
import time

from . import jitter, opus, proto
from . import backend as pulse

SESSION_TIMEOUT_S = 5.0
SILENCE_TAIL_FRAMES_MS = 500   # сколько тишины ещё отправить, прежде чем замолчать
MAX_AUTH_FAILURES = 5
LOCKOUT_S = 60.0


def now_ms() -> float:
    return time.monotonic() * 1000.0


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


class Worker(threading.Thread):
    def __init__(self, name: str):
        super().__init__(name=name, daemon=True)
        self.stop_flag = threading.Event()
        self.failed = False

    def stop(self) -> None:
        self.stop_flag.set()

    def run(self) -> None:
        try:
            self.work()
        except (pulse.AudioError, opus.OpusError) as e:
            self.failed = True
            log(f"[{self.name}] остановлен: {e}")
        except OSError as e:
            self.failed = True
            if not self.stop_flag.is_set():
                log(f"[{self.name}] сетевая ошибка: {e}")

    def work(self) -> None:
        raise NotImplementedError


class StreamOut(Worker):
    """Звук ПК -> телефон: захват, Opus, отправка."""

    def __init__(self, server, session, source: str):
        super().__init__("пк→телефон")
        self.server, self.session, self.source = server, session, source
        self.sent = 0

    def work(self) -> None:
        cfg = self.server.cfg
        frame = cfg.frame_samples
        cap = pulse.Capture(self.source, "AudioBridge: на телефон", proto.SAMPLE_RATE, 2, frame)
        enc = opus.Encoder(proto.SAMPLE_RATE, 2, frame, voice=False, bitrate=cfg.bitrate)
        zero = bytes(frame * 4)
        tail = max(1, int(SILENCE_TAIL_FRAMES_MS / cfg.frame_ms))
        silent = tail  # стартуем молча, пока не появится звук
        seq = 0
        index = 0      # номер захваченного кадра: из него получается медиа-время
        last = time.monotonic()
        sock, addr, sid = self.server.sock, self.session.addr, self.session.sid
        try:
            while not self.stop_flag.is_set():
                pcm = cap.read()
                t = time.monotonic()
                if t - last > 0.3:  # захват стоял (устройство засыпало): сдвигаем медиа-время
                    index += int((t - last) * 1000 / cfg.frame_ms)
                last = t
                index += 1
                if pcm == zero:
                    silent += 1
                    if silent > tail:
                        continue  # тишину не шлём: бережём батарею и Wi-Fi телефона
                else:
                    silent = 0
                payload = enc.encode(pcm)
                sock.sendto(proto.audio_packet(sid, proto.STREAM_PC_OUT, seq, int(index * cfg.frame_ms), payload), addr)
                seq += 1
                self.sent = seq
        finally:
            cap.close()
            enc.close()


class StreamIn(Worker):
    """Телефон -> ПК: jitter-буфер, Opus, вывод в устройство."""

    def __init__(self, server, stream: int, sink, title: str):
        super().__init__("медиа телефона→пк" if stream == proto.STREAM_PHONE_MEDIA else "микрофон→пк")
        self.server, self.stream, self.sink, self.title = server, stream, sink, title
        cfg = server.cfg
        self.channels = proto.STREAM_CHANNELS[stream]
        self.jb = jitter.JitterBuffer(cfg.frame_ms, cfg.frame_samples, max_ms=cfg.max_latency_ms)

    def work(self) -> None:
        cfg = self.server.cfg
        frame = cfg.frame_samples
        out = pulse.Playback(self.sink, self.title, proto.SAMPLE_RATE, self.channels, frame)
        dec = opus.Decoder(proto.SAMPLE_RATE, self.channels, frame)
        stretch = jitter.Stretcher(self.channels)
        silence = bytes(frame * self.channels * 2)
        try:
            while not self.stop_flag.is_set():
                kind, payload, delta = self.jb.pop(now_ms())
                if kind == jitter.SILENCE:
                    pcm = silence
                    stretch.reset()
                else:
                    try:
                        pcm = dec.decode(payload, fec=(kind == jitter.FEC))
                    except opus.OpusError:
                        pcm = dec.decode(None)  # битый пакет: считаем потерянным
                    pcm = stretch.process(pcm, delta)
                out.write(pcm)  # блокируется по часам устройства
        finally:
            out.close()
            dec.close()


class Session:
    def __init__(self, addr, sid: bytes, name: str, client_nonce: bytes, welcome: bytes):
        self.addr = addr
        self.sid = sid
        self.name = name
        self.client_nonce = client_nonce
        self.welcome = welcome
        self.last_seen = time.monotonic()
        self.mask = 0
        self.workers = {}  # stream -> Worker


class Config:
    def __init__(self, *, pin, port, name, frame_ms, bitrate, voice_bitrate, mirror, play_to, max_latency_ms, verbose):
        self.pin = pin
        self.port = port
        self.name = name
        self.frame_ms = frame_ms
        self.frame_samples = proto.SAMPLE_RATE * frame_ms // 1000
        self.bitrate = bitrate
        self.voice_bitrate = voice_bitrate
        self.mirror = mirror
        self.play_to = play_to
        self.max_latency_ms = max_latency_ms
        self.verbose = verbose


class Server:
    def __init__(self, cfg: Config, devices: pulse.Devices):
        self.cfg = cfg
        self.devices = devices
        self.sock = None
        self.session = None
        self.running = True
        self._pending = {}    # (addr, client_nonce) -> (server_nonce, время)
        self._failures = {}   # ip -> [число ошибок, заблокирован до]
        self._last_status = 0.0

    # ------------------------------------------------------------------ loop
    def run(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        # DSCP EF: роутеры с WMM отправляют такие пакеты в голосовую очередь Wi-Fi.
        try:
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xB8)
        except OSError:
            pass
        try:
            self.sock.bind(("0.0.0.0", self.cfg.port))
        except OSError as e:
            raise SystemExit(f"Порт {self.cfg.port}/udp занят ({e}). Демон уже запущен? Или выбери другой: --port")
        self.sock.settimeout(0.25)
        try:
            while self.running:
                try:
                    data, addr = self.sock.recvfrom(2048)
                except socket.timeout:
                    data = None
                except OSError:
                    if not self.running:
                        break
                    continue
                if data:
                    try:
                        self._handle(data, addr)
                    except (struct.error, IndexError, UnicodeDecodeError):
                        pass  # кривой пакет, игнорируем
                self._housekeeping()
        finally:
            self._end_session("демон остановлен", notify=True)
            self.sock.close()

    def stop(self) -> None:
        self.running = False

    def _send(self, ptype: int, body: bytes, addr) -> None:
        try:
            self.sock.sendto(proto.header(ptype) + body, addr)
        except OSError:
            pass

    # -------------------------------------------------------------- handlers
    def _handle(self, data: bytes, addr) -> None:
        ptype = proto.parse_header(data)
        if ptype is None:
            return
        body = data[4:]
        s = self.session

        if ptype == proto.T_AUDIO:
            if s is None or addr != s.addr or len(body) <= proto.AUDIO_HEADER.size:
                return
            sid, stream, seq, ts = proto.AUDIO_HEADER.unpack_from(body)
            if sid != s.sid:
                return
            w = s.workers.get(stream)
            if isinstance(w, StreamIn):
                w.jb.push(seq, ts, body[proto.AUDIO_HEADER.size:], now_ms())
            return

        if ptype == proto.T_PING:
            sid, t, mask = struct.unpack_from(">8sIB", body)
            if s is None or sid != s.sid or addr != s.addr:
                self._send(proto.T_NOSESSION, sid, addr)
                return
            s.last_seen = time.monotonic()
            if mask != s.mask:
                self._apply_mask(mask)
            active = sum(1 << st for st, w in s.workers.items() if w.is_alive())
            self._send(proto.T_PONG, struct.pack(">8sIB", sid, t, active), addr)
            return

        if ptype == proto.T_DISCOVER:
            name = self.cfg.name.encode()[:64]
            self._send(proto.T_ANNOUNCE, body[:4] + bytes((len(name),)) + name, addr)
            return

        if ptype == proto.T_HELLO:
            cn = body[:16]
            if len(cn) != 16:
                return
            if s and s.addr == addr and s.client_nonce == cn:
                return  # это запоздавший повтор, сессия уже есть
            self._prune_pending()
            entry = self._pending.get((addr, cn))
            if entry is None:
                if len(self._pending) >= 256:
                    return
                entry = (os.urandom(16), time.monotonic())
                self._pending[(addr, cn)] = entry
            self._send(proto.T_CHALLENGE, cn + entry[0], addr)
            return

        if ptype == proto.T_AUTH:
            self._handle_auth(body, addr)
            return

        if ptype == proto.T_BYE:
            if s and addr == s.addr and body[:8] == s.sid:
                self._end_session("телефон отключился", notify=False)

    def _handle_auth(self, body: bytes, addr) -> None:
        cn, sn, mac = body[:16], body[16:32], body[32:64]
        name_len = body[64]
        name = body[65:65 + name_len].decode("utf-8", "replace") or "телефон"
        s = self.session
        if s and s.addr == addr and s.client_nonce == cn:
            self._send(proto.T_WELCOME, s.welcome, addr)  # повтор AUTH: WELCOME потерялся
            return

        ip = addr[0]
        fail = self._failures.get(ip)
        if fail and fail[1] > time.monotonic():
            self._send(proto.T_DENY, cn + bytes((proto.DENY_LOCKED,)), addr)
            return
        entry = self._pending.get((addr, cn))
        if entry is None or entry[0] != sn:
            return
        if not hmac.compare_digest(mac, proto.client_mac(self.cfg.pin, cn, sn)):
            fail = self._failures.setdefault(ip, [0, 0.0])
            fail[0] += 1
            if fail[0] >= MAX_AUTH_FAILURES:
                fail[0] = 0
                fail[1] = time.monotonic() + LOCKOUT_S
                log(f"{ip}: слишком много неверных PIN, блокировка на {int(LOCKOUT_S)} с")
            else:
                log(f"{ip}: неверный PIN")
            self._send(proto.T_DENY, cn + bytes((proto.DENY_BAD_PIN,)), addr)
            return

        del self._pending[(addr, cn)]
        self._failures.pop(ip, None)
        if s:
            self._end_session("подключается другой клиент", notify=True)
        sid = os.urandom(8)
        cfg = self.cfg
        welcome = (cn + sid + struct.pack(">BIII", cfg.frame_ms, proto.SAMPLE_RATE, cfg.bitrate, cfg.voice_bitrate)
                   + proto.server_mac(cfg.pin, cn, sn, sid))
        self.session = Session(addr, sid, name, cn, welcome)
        self._send(proto.T_WELCOME, welcome, addr)
        log(f"подключён: {name} ({ip})")

    def _prune_pending(self) -> None:
        t = time.monotonic()
        for key in [k for k, v in self._pending.items() if t - v[1] > 10]:
            del self._pending[key]

    # --------------------------------------------------------------- streams
    def _apply_mask(self, mask: int) -> None:
        s = self.session
        s.mask = mask
        for stream in proto.STREAM_CHANNELS:
            want = bool(mask & (1 << stream))
            w = s.workers.get(stream)
            if want and w is None:
                w = self._make_worker(stream)
                if w:
                    s.workers[stream] = w
                    w.start()
                    log(f"поток включён: {w.name}")
            elif not want and w is not None:
                w.stop()
                del s.workers[stream]
                log(f"поток выключен: {w.name}")

    def _make_worker(self, stream: int):
        device, warning = self.devices.route(stream, self.cfg)
        if warning:
            log(warning)
        if device is None:
            return None
        if stream == proto.STREAM_PC_OUT:
            return StreamOut(self, self.session, device)
        if stream == proto.STREAM_PHONE_MEDIA:
            return StreamIn(self, stream, device, "AudioBridge: звук телефона")
        return StreamIn(self, stream, device, "AudioBridge: микрофон телефона")

    def _end_session(self, reason: str, notify: bool) -> None:
        s = self.session
        if s is None:
            return
        self.session = None
        for w in s.workers.values():
            w.stop()
        if notify:
            self._send(proto.T_BYE, s.sid, s.addr)
        log(f"отключён: {s.name} ({reason})")

    # ---------------------------------------------------------- housekeeping
    def _housekeeping(self) -> None:
        s = self.session
        if s is None:
            return
        t = time.monotonic()
        if t - s.last_seen > SESSION_TIMEOUT_S:
            self._end_session("связь потеряна", notify=False)
            return
        if self.cfg.verbose and t - self._last_status >= float(os.environ.get("AB_STATUS_EVERY", "5")):
            self._last_status = t
            parts = []
            for stream, w in sorted(s.workers.items()):
                if isinstance(w, StreamOut):
                    parts.append(f"{w.name}: отправлено {w.sent}")
                else:
                    st = w.jb.stats()
                    parts.append(f"{w.name}: буфер {st['depth_ms']:.0f}/{st['target_ms']:.0f} мс, "
                                 f"потери {st['loss_pct']:.1f}%, провалы {st['underruns']} "
                                 f"[сеть {st['net_ms']:.0f}, вывод {st['pop_ms']:.0f}, запас {st['boost']:.1f}]")
            if parts:
                log(" | ".join(parts))
