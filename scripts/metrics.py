"""Measure the milestone 3 figures (run with: make metrics [N=20]). Needs the lab running
with the milestone 2 tenants applied. Results are printed and written to metrics/m3.json.

All times come from ONE single-host container lab (containerlab + SR Linux containers on
Docker Desktop). They show what the automation does, not how a hardware fabric performs.

1. Configuration cost (deterministic): lines of intent a person writes vs lines of
   switch config generated, IDs allocated, devices touched.
2. Provisioning time for a new tenant (initech), N runs, p50 / p95 / min-max:
   - push:      fabricctl apply, start to finish (validate, allocate, render, two gNMI
                transactions, server config);
   - reachable: from the start of apply until host6 <-> host7 ping both ways (includes
                EVPN route propagation, which is the fabric, not the tool);
   - removal:   fabricctl apply without initech.
3. Hitless change: while initech is added and removed, existing tenants keep pinging
   (10 packets/s) across the fabric; every lost packet is counted, per run.
   p95 is nearest-rank. No p99: 20 samples can't support it.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fabricctl import device  # noqa: E402
from fabricctl.cli import main  # noqa: E402
from fabricctl.model import load_inventory, load_tenants  # noqa: E402
from fabricctl.render import render_all  # noqa: E402
from fabricctl.resolve import load_lock, resolve  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 20
INITECH = ROOT / "examples/tenant-initech.yaml"
BASE = ["--tenants", str(ROOT / "intent/tenants")]
ENVIRONMENT = "single-host container lab (containerlab, SR Linux 26.7.2 containers, Docker Desktop on WSL2)"

# Existing traffic that must not notice the change: within acme and globex across the
# fabric (VXLAN, L3VNI), and acme -> shared through the SoftGate peering.
STREAMS = [("host1", "10.10.2.11", "acme"), ("host2", "10.10.2.21", "globex"), ("host5", "10.10.1.11", "shared->acme")]
PPS = 10
ADD_WINDOW_S, REMOVE_WINDOW_S, LEAD_S = 20, 8, 1.0


def intent_lines(paths: list[Path]) -> int:
    n = 0
    for p in paths:
        for f in sorted(p.glob("*.yaml")) if p.is_dir() else [p]:
            n += sum(1 for l in f.read_text().splitlines() if l.strip() and not l.strip().startswith("#"))
    return n


def rendered(tenant_paths, lock):
    inv = load_inventory(ROOT / "intent/inventory.yaml")
    fab, _ = resolve(inv, load_tenants(tenant_paths), lock)
    return fab, render_all(fab)


def quiet(args) -> int:
    with redirect_stdout(StringIO()):
        return main(args)


def wait_reachable(pairs, timeout=120.0) -> float:
    t0 = time.monotonic()
    pending = list(pairs)
    while pending:
        pending = [(s, d) for s, d in pending if not device.ping(s, d)]
        if time.monotonic() - t0 > timeout:
            raise RuntimeError(f"not reachable after {timeout}s: {pending}")
    return time.monotonic()


def start_streams(seconds: int) -> list[subprocess.Popen]:
    """Fixed-count pings (no stop signal, so no packet is lost to the measurement itself)."""
    count = seconds * PPS
    return [
        subprocess.Popen(
            ["docker", "exec", f"{device.LAB}-{src}", "ping", "-q", "-i", str(1 / PPS), "-c", str(count), "-W", "1", dst],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        for src, dst, _ in STREAMS
    ]


def lost(procs) -> dict[str, int]:
    out = {}
    for p, (_, _, name) in zip(procs, STREAMS):
        text = p.communicate(timeout=60)[0]
        m = re.search(r"(\d+) packets transmitted, (\d+) received", text)
        if not m:
            raise RuntimeError(f"cannot parse ping output for {name}: {text!r}")
        out[name] = int(m.group(1)) - int(m.group(2))
    return out


def pct(values, q):
    """Nearest-rank percentile."""
    s = sorted(values)
    return s[max(0, math.ceil(q / 100 * len(s)) - 1)]


def summary(values):
    return {"p50": pct(values, 50), "p95": pct(values, 95), "min": min(values), "max": max(values)}


def main_metrics():
    tmp = Path(tempfile.mkdtemp())
    lock_file = tmp / "fabric.lock.yaml"
    shutil.copy(ROOT / "intent/fabric.lock.yaml", lock_file)
    lock_arg = ["--lock", str(lock_file)]
    lock = load_lock(lock_file)

    # ---- 1. configuration cost
    m2_paths = [ROOT / "intent/tenants"]
    _, base_cfg = rendered(m2_paths, lock)
    fab_i, with_cfg = rendered(m2_paths + [INITECH], lock)
    initech = fab_i.vpc("initech")
    added = {leaf: len(with_cfg[leaf]) - len(base_cfg[leaf]) for leaf in base_cfg}
    cost = {
        "m2_intent_lines": intent_lines(m2_paths),
        "m2_switch_lines": sum(len(v) for v in base_cfg.values()),
        "m2_switch_lines_by_leaf": {k: len(v) for k, v in base_cfg.items()},
        "new_tenant_intent_lines": intent_lines([INITECH]),
        "new_tenant_intent_files": 1,
        "new_tenant_switch_lines": sum(added.values()),
        "new_tenant_switch_lines_by_leaf": added,
        "new_tenant_switches_touched": sum(1 for v in added.values() if v),
        "new_tenant_ids_allocated": 2 + 2 * len(initech.vnets),  # L3VNI + RT; VLAN + IRB index per V-Net
        "new_tenant_ids_written_by_a_person": 0,
    }

    # ---- 2 + 3. provisioning time and hitless change
    with_args = BASE + ["--tenants", str(INITECH)] + lock_arg
    hosts = [(a.server, str(a.ip)) for vn in initech.vnets for a in vn.attachments]
    pairs = [(hosts[0][0], hosts[1][1]), (hosts[1][0], hosts[0][1])]
    assert quiet(BASE + lock_arg + ["apply", "-y"]) == 0  # start from the M2 state
    time.sleep(3)
    runs = []
    for i in range(N):
        procs = start_streams(ADD_WINDOW_S)
        time.sleep(LEAD_S)
        t0 = time.monotonic()
        assert quiet(with_args + ["apply", "-y"]) == 0
        t1 = time.monotonic()
        t2 = wait_reachable(pairs)
        lost_add = lost(procs)

        procs = start_streams(REMOVE_WINDOW_S)
        time.sleep(LEAD_S)
        t3 = time.monotonic()
        assert quiet(BASE + lock_arg + ["apply", "-y"]) == 0
        t4 = time.monotonic()
        lost_remove = lost(procs)

        run = {
            "push_s": round(t1 - t0, 2), "reachable_s": round(t2 - t0, 2), "removal_s": round(t4 - t3, 2),
            "lost_during_add": lost_add, "lost_during_removal": lost_remove,
        }
        runs.append(run)
        print(f"  run {i + 1:>2}/{N}: push {run['push_s']:.2f}s  reachable {run['reachable_s']:.2f}s  "
              f"removal {run['removal_s']:.2f}s  lost add {sum(lost_add.values())} / removal {sum(lost_remove.values())}")

    times = {k: summary([r[k] for r in runs]) for k in ("push_s", "reachable_s", "removal_s")}
    sent_add = len(STREAMS) * ADD_WINDOW_S * PPS * N
    sent_remove = len(STREAMS) * REMOVE_WINDOW_S * PPS * N
    hitless = {
        "streams": [f"{s} -> {d} ({n})" for s, d, n in STREAMS],
        "packets_per_second_per_stream": PPS,
        "packets_sent_during_add": sent_add,
        "packets_lost_during_add": sum(sum(r["lost_during_add"].values()) for r in runs),
        "packets_sent_during_removal": sent_remove,
        "packets_lost_during_removal": sum(sum(r["lost_during_removal"].values()) for r in runs),
        "runs_with_any_loss": sum(1 for r in runs if any(r["lost_during_add"].values()) or any(r["lost_during_removal"].values())),
    }
    result = {
        "measured_at": time.strftime("%Y-%m-%d %H:%M"),
        "environment": ENVIRONMENT,
        "runs": N,
        "percentiles": "nearest-rank; no p99 (sample too small)",
        "config_cost": cost,
        "provisioning_time_s": times,
        "hitless": hitless,
        "runs_detail": runs,
    }
    out = ROOT / "metrics/m3.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n")

    c = cost

    def line(k):
        t = times[k]
        return f"p50 {t['p50']:.2f}s  p95 {t['p95']:.2f}s  (min {t['min']:.2f}, max {t['max']:.2f})"

    print(f"""
Environment: {ENVIRONMENT}

Configuration cost (deterministic)
  M2 tenants (3 VPCs, 5 V-Nets, 1 peering): {c['m2_intent_lines']} intent lines -> {c['m2_switch_lines']} switch lines {c['m2_switch_lines_by_leaf']}
  New tenant (1 VPC, 2 V-Nets): {c['new_tenant_intent_lines']} intent lines in 1 file, 0 IDs written
                                -> {c['new_tenant_switch_lines']} switch lines on {c['new_tenant_switches_touched']} switches, {c['new_tenant_ids_allocated']} IDs allocated
Provisioning time, new tenant, n={N}
  push:      {line('push_s')}
  reachable: {line('reachable_s')}
  removal:   {line('removal_s')}
Hitless change, existing tenants at {PPS} pps x {len(STREAMS)} streams, n={N}
  during add:     {hitless['packets_lost_during_add']} lost of {sent_add}
  during removal: {hitless['packets_lost_during_removal']} lost of {sent_remove}
  runs with any loss: {hitless['runs_with_any_loss']}/{N}
written to {out.relative_to(ROOT)}""")


if __name__ == "__main__":
    main_metrics()
