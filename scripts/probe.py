"""Sequenced UDP probe for loss-derived convergence measurement (RFC 6412 / 6413 style).

Runs inside the lab containers (Python stdlib only), piped in with `docker exec -i ... python3 -`.

  [--stdin-stop] recv PORT[,PORT...] SECONDS
      Listen on the ports for SECONDS (or until SIGTERM, then 1 s more to drain), then
      print one JSON object: per port, the
      sequence numbers seen (as run-length ranges), duplicates, out-of-order arrivals,
      and the arrival time (time.time()) of the first and last packet. Prints READY on
      stderr once the sockets are bound.
  [--stdin-stop] send RATE SECONDS SRC:SPORT>DST:DPORT [...]
      Send RATE packets/s on every flow for SECONDS, or until SIGTERM. Packet k of every
      flow is due at t0 + k/RATE (absolute schedule: a late wake-up is caught up, the rate
      doesn't drift). Prints JSON: packets sent per flow and the worst lateness.

Both also stop when their stdin reaches end-of-file (run with `docker exec -i` and close
it), so the caller can end a measurement when the fabric has settled instead of guessing
a window long enough for the slowest case (a 90 s BGP hold timer).

The analysis (loss, outage, longest gap) is done by the caller from the ranges, so the
probe stays small.
"""

import json
import select
import signal
import socket
import struct
import sys
import threading
import time

PAYLOAD = 64  # bytes, small packets: the measurement is about loss, not bandwidth
HDR = struct.Struct("!IQ")  # flow id, sequence number
STOP = []
signal.signal(signal.SIGTERM, lambda *_: STOP.append(time.monotonic()))


def _stop_on_eof():
    sys.stdin.read()
    STOP.append(time.monotonic())


def recv(ports, seconds):
    socks = {}
    for p in ports:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
        s.bind(("0.0.0.0", p))
        s.setblocking(False)
        socks[s] = p
    seen = {p: [] for p in ports}
    first, last, src = {}, {}, {}
    print("READY", file=sys.stderr, flush=True)
    end = time.monotonic() + seconds
    while (left := min(end, STOP[0] + 1.0 if STOP else end) - time.monotonic()) > 0:
        r, _, _ = select.select(list(socks), [], [], min(left, 0.2))
        for s in r:
            while True:
                try:
                    data, addr = s.recvfrom(2048)
                except BlockingIOError:
                    break
                p = socks[s]
                now = time.time()
                seen[p].append(HDR.unpack_from(data)[1])
                first.setdefault(p, now)
                last[p] = now
                src.setdefault(p, f"{addr[0]}:{addr[1]}")
    out = {}
    for p, seqs in seen.items():
        uniq = sorted(set(seqs))
        ooo, hi = 0, -1
        for q in seqs:
            if q < hi:
                ooo += 1
            hi = max(hi, q)
        ranges, start = [], None
        for i, q in enumerate(uniq):
            if start is None:
                start = q
            if i + 1 == len(uniq) or uniq[i + 1] != q + 1:
                ranges.append([start, q])
                start = None
        out[p] = {"received": len(uniq), "duplicates": len(seqs) - len(uniq), "out_of_order": ooo,
                  "ranges": ranges, "first": first.get(p), "last": last.get(p), "source": src.get(p)}
    print(json.dumps(out))


def send(rate, seconds, flows):
    socks = []
    for i, f in enumerate(flows):
        a, b = f.split(">")
        sip, sport = a.rsplit(":", 1)
        dip, dport = b.rsplit(":", 1)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind((sip, int(sport)))
        socks.append((s, (dip, int(dport)), i))
    pad = b"\0" * (PAYLOAD - HDR.size)
    n = int(rate * seconds)
    t0 = time.perf_counter() + 0.05
    worst_late = 0.0
    errors = 0
    k = 0
    for k in range(n):
        if STOP:
            break
        due = t0 + k / rate
        while (d := due - time.perf_counter()) > 0:
            if d > 0.0015:
                time.sleep(d - 0.001)
        worst_late = max(worst_late, time.perf_counter() - due)
        for s, dst, i in socks:
            try:
                s.sendto(HDR.pack(i, k) + pad, dst)
            except OSError:  # e.g. no route while the fabric reconverges: counts as lost
                errors += 1
    else:
        k = n
    print(json.dumps({"sent_per_flow": k, "rate": rate, "worst_late_ms": round(worst_late * 1000, 2),
                      "send_errors": errors}))


if __name__ == "__main__":
    if "--stdin-stop" in sys.argv:
        sys.argv.remove("--stdin-stop")
        threading.Thread(target=_stop_on_eof, daemon=True).start()
    cmd = sys.argv[1]
    if cmd == "recv":
        recv([int(p) for p in sys.argv[2].split(",")], float(sys.argv[3]))
    elif cmd == "send":
        send(float(sys.argv[2]), float(sys.argv[3]), sys.argv[4:])
