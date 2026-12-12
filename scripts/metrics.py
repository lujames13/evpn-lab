"""Measure the milestone 3 figures (run with: make metrics). Needs the lab running with
the milestone 2 tenants applied. Results are printed and written to metrics/m3.json.

1. Configuration cost: lines of intent a person writes vs lines of switch config
   generated, for the milestone 2 tenants and for a new tenant (initech).
2. Provisioning time for initech, N runs, median:
   - push:      fabricctl apply, start to finish (validate, allocate, render, two gNMI
                transactions, server config);
   - reachable: from the start of apply until host6 <-> host7 ping both ways (includes
                EVPN route propagation, which is the fabric, not the tool);
   - removal:   fabricctl apply without initech.
"""

from __future__ import annotations

import json
import shutil
import statistics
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

N = int(sys.argv[1]) if len(sys.argv) > 1 else 5
INITECH = ROOT / "examples/tenant-initech.yaml"
BASE = ["--tenants", str(ROOT / "intent/tenants")]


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
    ids = 2 + 2 * len(initech.vnets)  # L3VNI + RT, and per V-Net a VLAN and an IRB index
    cost = {
        "m2_intent_lines": intent_lines(m2_paths),
        "m2_switch_lines": sum(len(v) for v in base_cfg.values()),
        "m2_switch_lines_by_leaf": {k: len(v) for k, v in base_cfg.items()},
        "initech_intent_lines": intent_lines([INITECH]),
        "initech_switch_lines": sum(added.values()),
        "initech_switch_lines_by_leaf": added,
        "initech_devices_touched": sum(1 for v in added.values() if v) + len(initech.vnets),
        "initech_ids_allocated": ids,
    }

    # ---- 2. provisioning time
    with_args = BASE + ["--tenants", str(INITECH)] + lock_arg
    hosts = [(a.server, str(a.ip)) for vn in initech.vnets for a in vn.attachments]
    pairs = [(hosts[0][0], hosts[1][1]), (hosts[1][0], hosts[0][1])]
    assert quiet(BASE + lock_arg + ["apply", "-y"]) == 0  # start from the M2 state
    runs = []
    for i in range(N):
        t0 = time.monotonic()
        assert quiet(with_args + ["apply", "-y"]) == 0
        t1 = time.monotonic()
        t2 = wait_reachable(pairs)
        t3 = time.monotonic()
        assert quiet(BASE + lock_arg + ["apply", "-y"]) == 0
        t4 = time.monotonic()
        runs.append({"push_s": round(t1 - t0, 2), "reachable_s": round(t2 - t0, 2), "removal_s": round(t4 - t3, 2)})
        print(f"  run {i + 1}/{N}: push {t1 - t0:.2f}s, reachable {t2 - t0:.2f}s, removal {t4 - t3:.2f}s")
        time.sleep(3)

    def med(k):
        return round(statistics.median(r[k] for r in runs), 2)

    result = {
        "measured_at": time.strftime("%Y-%m-%d %H:%M"),
        "runs": N,
        "config_cost": cost,
        "initech_runs": runs,
        "initech_median": {k: med(k) for k in ("push_s", "reachable_s", "removal_s")},
        "initech_range": {k: [min(r[k] for r in runs), max(r[k] for r in runs)] for k in runs[0]},
    }
    out = ROOT / "metrics/m3.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n")

    c = cost
    print(f"""
Configuration cost
  M2 tenants (3 VPCs, 5 V-Nets, 1 peering): {c['m2_intent_lines']} intent lines -> {c['m2_switch_lines']} switch lines {c['m2_switch_lines_by_leaf']}
  New tenant initech (1 VPC, 2 V-Nets):     {c['initech_intent_lines']} intent lines -> {c['initech_switch_lines']} switch lines {c['initech_switch_lines_by_leaf']}
                                            {c['initech_ids_allocated']} IDs allocated, {c['initech_devices_touched']} devices touched (2 leaves + 2 servers)
Provisioning time, initech, median of {N} (min-max)
  push:      {med('push_s')}s  {result['initech_range']['push_s']}
  reachable: {med('reachable_s')}s  {result['initech_range']['reachable_s']}
  removal:   {med('removal_s')}s  {result['initech_range']['removal_s']}
written to {out.relative_to(ROOT)}""")


if __name__ == "__main__":
    main_metrics()
