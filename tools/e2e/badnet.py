"""UDP-прокси, изображающий плохой Wi-Fi: badnet.py <слушать> <куда> <потери> <ср.джиттер_мс>"""
import heapq, random, socket, sys, threading, time
listen, target, loss, jit = int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]), float(sys.argv[4])
rng = random.Random(7)
front = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); front.bind(("127.0.0.1", listen))
back = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); back.bind(("127.0.0.1", 0))
client = None; q = []; lock = threading.Condition(); n = 0; last = {0: 0.0, 1: 0.0}
def schedule(data, sock, addr, d):
    global n
    if rng.random() < loss: return
    t = time.monotonic() + (2 + rng.expovariate(1 / jit) + (60 if rng.random() < 0.01 else 0)) / 1000
    t = last[d] = max(t, last[d])  # Wi-Fi не переставляет пакеты, а придерживает очередь
    with lock:
        heapq.heappush(q, (t, n, data, sock, addr)); n += 1; lock.notify()
def sender():
    while True:
        with lock:
            while not q: lock.wait()
            t, _, data, sock, addr = q[0]
            dt = t - time.monotonic()
            if dt > 0: lock.wait(dt); continue
            heapq.heappop(q)
        sock.sendto(data, addr)
def from_server():
    while True:
        data, _ = back.recvfrom(4096)
        if client: schedule(data, front, client, 1)
threading.Thread(target=sender, daemon=True).start()
threading.Thread(target=from_server, daemon=True).start()
while True:
    data, addr = front.recvfrom(4096); client = addr
    schedule(data, back, ("127.0.0.1", target), 0)
