"""Measure the milestone 4 figures (make metrics-m4 [N=20], make metrics-quick for N=3).
Needs the lab running with intent/ applied. Results go to metrics/m4.json.

Everything comes from ONE single-host container lab. The SR Linux datapath here is
software, shared with 11 other containers: it shows protocol behaviour (failure
detection, convergence, NAT semantics), never hardware forwarding performance. The
'cannot prove' list in docs/milestone-4.md is part of these results.

Sections (python scripts/metrics_m4.py N [section ...]; default: all):
  cost         config cost of a GPU cluster and of internet access (deterministic)
  scale        offline scale curve: validate + allocate + render for 8..1024 GPU servers
  convergence  rail1-spine1 link failure: 3 failure modes x 3 detection settings,
               loss-derived outage per RFC 6412/6413, failure and restore
  ecmp         how 64 cross-rail flows spread over rail1's two uplinks
  nat          RFC 4787 behaviour, elastic IP move time, hitless during NAT changes
"""

from __future__ import annotations

import copy
import json
import os
import math
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fabricctl import device  # noqa: E402
from fabricctl.cli import main as fabricctl  # noqa: E402
from fabricctl.model import Inventory, Tenants, load_inventory, load_tenants  # noqa: E402
from fabricctl.render import gateway_scripts, render_all  # noqa: E402
from fabricctl.resolve import load_lock, resolve  # noqa: E402

LAB = device.LAB
PROBE = (ROOT / "scripts/probe.py").read_text()
OUT = ROOT / "metrics/m4.json"
ENVIRONMENT = ("single-host container lab: containerlab 0.83.0, 6 SR Linux 26.7.2 containers (software "
               "datapath), 14 Linux containers, Docker Desktop on WSL2, 16 vCPU / 23 GB")

# Probe rate. 1000 pps per flow was the target (1 ms resolution). In this lab the SR Linux
# software datapath drops packets above roughly 6,000 pps in total (measured: 8,000 pps
# lost packets with no failure, 6,000 pps lost none), so the 10 GPU flows run at 500 pps
# each = 5,000 pps total, verified loss-free with no failure (3 x 30 s). Resolution: 2 ms.
RATE = 500
RESOLUTION_MS = 1000 / RATE

# The link that fails: rail1 e1-49 <-> patch1 <-> spine1 e1-3.
RAIL1_TO_SPINE1, SPINE1_TO_RAIL1 = "10.1.0.8", "10.1.0.9"  # neighbor address seen from each end


# --------------------------------------------------------------------------- helpers


def sh(node: str, cmd: str, check=True) -> str:
    r = subprocess.run(["docker", "exec", f"{LAB}-{node}", "sh", "-c", cmd], capture_output=True, text=True, timeout=60)
    if check and r.returncode:
        raise RuntimeError(f"{node}: {cmd}: {r.stderr.strip()}")
    return r.stdout


def sr(node: str, cmd: str) -> str:
    return subprocess.run(["docker", "exec", f"{LAB}-{node}", "sr_cli", cmd], capture_output=True, text=True,
                          timeout=60).stdout


def sr_cfg(node: str, lines: list[str]) -> None:
    script = "enter candidate private name metrics\n" + "\n".join(lines) + "\ncommit now\n"
    r = subprocess.run(["docker", "exec", "-i", f"{LAB}-{node}", "sr_cli"], input=script, capture_output=True,
                       text=True, timeout=60)
    if "All changes have been committed" not in r.stdout:
        raise RuntimeError(f"{node}: commit failed: {r.stdout[-500:]} {r.stderr[-500:]}")


def pct(values, q):
    """Nearest-rank percentile."""
    s = sorted(values)
    return s[max(0, math.ceil(q / 100 * len(s)) - 1)]


def summary(values, digits=1):
    if not values:
        return None
    return {"p50": round(pct(values, 50), digits), "p95": round(pct(values, 95), digits),
            "min": round(min(values), digits), "max": round(max(values), digits), "n": len(values)}


def quiet(args) -> int:
    with redirect_stdout(StringIO()):
        return fabricctl(args)


def wait_for(cond, timeout: float, what: str, every: float = 0.5) -> float:
    t0 = time.monotonic()
    while not cond():
        if time.monotonic() - t0 > timeout:
            raise RuntimeError(f"timed out after {timeout:.0f}s waiting for {what}")
        time.sleep(every)
    return time.monotonic() - t0


# --------------------------------------------------------------------------- traffic


@dataclass
class Flow:
    name: str
    kind: str  # e.g. cross-rail, same-rail, eip, hitless
    src_node: str
    src_ip: str
    dst_node: str
    dst_ip: str
    port: int

    @property
    def spec(self) -> str:
        return f"{self.src_ip}:{40000 + self.port % 20000}>{self.dst_ip}:{self.port}"


class Traffic:
    """Start receivers, then senders; stop() ends them cleanly (stdin EOF) and returns
    per-flow results. Every flow sends RATE packets/s with sequence numbers."""

    def __init__(self, flows: list[Flow], rate: int = RATE, max_s: int = 400, also_listen: list[Flow] = ()):
        """also_listen: flows nobody sends, only received (e.g. the elastic IP's next owner,
        listening on the same port as the current one)."""
        self.flows, self.rate, self.max_s, self.also_listen = flows, rate, max_s, list(also_listen)

    def _start(self, node, args):
        p = subprocess.Popen(["docker", "exec", "-i", f"{LAB}-{node}", "python3", "-c", PROBE, "--stdin-stop", *args],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return p

    def start(self):
        by_dst, by_src = {}, {}
        for f in self.flows + self.also_listen:
            by_dst.setdefault(f.dst_node, []).append(f)
        for f in self.flows:
            by_src.setdefault(f.src_node, []).append(f)
        self.recv = {n: self._start(n, ["recv", ",".join(str(f.port) for f in fl), str(self.max_s + 10)])
                     for n, fl in by_dst.items()}
        for n, p in self.recv.items():
            line = p.stderr.readline().strip()
            if line != "READY":
                raise RuntimeError(f"receiver on {n} failed: {line} {p.stderr.read()}")
        self.send = {n: self._start(n, ["send", str(self.rate), str(self.max_s), *(f.spec for f in fl)])
                     for n, fl in by_src.items()}
        self.by_src = by_src
        return self

    def stop(self) -> dict[str, dict]:
        sent = {}
        for n, p in self.send.items():
            out, err = p.communicate(timeout=30)
            if p.returncode:
                raise RuntimeError(f"sender on {n} failed: {err}")
            s = json.loads(out)
            for f in self.by_src[n]:
                sent[f.name] = s
        time.sleep(0.5)
        got = {}
        for n, p in self.recv.items():
            out, err = p.communicate(timeout=30)
            got[n] = json.loads(out)
        res = {}
        for f in self.flows + self.also_listen:
            r = got[f.dst_node][str(f.port)]
            twin = next(x for x in self.flows if x.port == f.port and x.src_node == f.src_node)
            n_sent = sent[twin.name]["sent_per_flow"]
            res[f.name] = analyse(f, r, n_sent, self.rate) | {"worst_send_late_ms": sent[twin.name]["worst_late_ms"]}
        return res


def analyse(f: Flow, r: dict, sent: int, rate: int) -> dict:
    """Loss-derived outage (RFC 6412: lost packets / offered rate) and, as a cross-check,
    the longest run of consecutive missing sequence numbers."""
    ranges = [x for x in r["ranges"] if x[0] < sent]
    received = sum(min(e, sent - 1) - s + 1 for s, e in ranges)
    gaps, prev = [], -1
    for s, e in ranges:
        if s - prev - 1 > 0:
            gaps.append(s - prev - 1)
        prev = max(prev, e)
    if sent - 1 - prev > 0:
        gaps.append(sent - 1 - prev)
    lost = sent - received
    return {"kind": f.kind, "sent": sent, "lost": lost, "outage_ms": lost * 1000 / rate,
            "longest_gap_ms": (max(gaps) if gaps else 0) * 1000 / rate, "out_of_order": r["out_of_order"],
            "duplicates": r["duplicates"], "first": r["first"], "last": r["last"], "source": r["source"]}


# --------------------------------------------------------------------------- fabric model


def current_fabric():
    inv = load_inventory(ROOT / "intent/inventory.yaml")
    fab, _ = resolve(inv, load_tenants([ROOT / "intent/tenants"]), load_lock(ROOT / "intent/fabric.lock.yaml"))
    return fab


def gpu_flows(fab) -> list[Flow]:
    """train-a: gpu1 and gpu2. Cross-rail = rail1 NIC of one server to the rail2 NIC of the
    other (through the spines); same-rail = rail1 NIC to rail1 NIC (rail1 only)."""
    v = fab.vpc("train-a")
    ip = {a.label: str(a.ip) for vn in v.vnets for a in vn.attachments}
    g1r1, g2r1, g2r2 = ip["gpu1/eth1"], ip["gpu2/eth1"], ip["gpu2/eth2"]
    flows = [Flow(f"cross-fwd-{i}", "cross-rail", "gpu1", g1r1, "gpu2", g2r2, 6000 + i) for i in range(4)]
    flows += [Flow(f"cross-rev-{i}", "cross-rail", "gpu2", g2r2, "gpu1", g1r1, 6200 + i) for i in range(4)]
    flows += [Flow("same-fwd", "same-rail", "gpu1", g1r1, "gpu2", g2r1, 6100),
              Flow("same-rev", "same-rail", "gpu2", g2r1, "gpu1", g1r1, 6300)]
    return flows


# --------------------------------------------------------------------------- 1. cost


def dump(data) -> str:
    """YAML as the intent files are written: short lists inline."""
    return yaml.safe_dump(data, sort_keys=False, default_flow_style=None)


def block_lines(path: Path, key: str) -> int:
    """Non-comment lines of the YAML block that starts with key (as written in the file)."""
    lines = path.read_text().splitlines()
    start = next(i for i, l in enumerate(lines) if l.split("#")[0].strip() == key)
    indent = len(lines[start]) - len(lines[start].lstrip())
    n = 1
    for l in lines[start + 1:]:
        if l.strip() and len(l) - len(l.lstrip()) <= indent:
            break
        n += bool(l.strip()) and not l.strip().startswith("#")
    return n


def intent_lines(text: str) -> int:
    return sum(1 for l in text.splitlines() if l.strip() and not l.strip().startswith("#"))


def section_cost() -> dict:
    inv = load_inventory(ROOT / "intent/inventory.yaml")
    lock = load_lock(ROOT / "intent/fabric.lock.yaml")
    full = load_tenants([ROOT / "intent/tenants"])

    def render(t: Tenants):
        fab, _ = resolve(inv, t, copy.deepcopy(lock))
        return fab, render_all(fab), gateway_scripts(fab)

    # one GPU cluster
    no_a = copy.deepcopy(full)
    no_a.clusters = [c for c in no_a.clusters if c.name != "train-a"]
    fab, with_cfg, _ = render(full)
    _, without_cfg, _ = render(no_a)
    a = fab.vpc("train-a")
    cluster_yaml = dump({"clusters": [next(c for c in full.model_dump(mode="json", exclude_defaults=True)["clusters"]
                                           if c["name"] == "train-a")]})
    switch = {k: len(with_cfg[k]) - len(without_cfg[k]) for k in with_cfg}
    n_srv = len(a.vnets[0].attachments)
    cluster = {
        "servers": n_srv, "rails": len(a.vnets),
        "intent_lines": intent_lines(cluster_yaml) - 1,  # minus the "clusters:" key
        "switch_lines": sum(switch.values()), "switch_lines_by_leaf": {k: v for k, v in switch.items() if v},
        "switches_touched": sum(1 for v in switch.values() if v),
        "ids_allocated": 2 + 2 * len(a.vnets) + n_srv,  # L3VNI + RT; VLAN + IRB per rail; host number per server
        "server_nics_configured": n_srv * len(a.vnets),
        "ids_written_by_a_person": 0,
    }

    # internet access: acme (SNAT + 1 elastic IP; already peered, so it has a gateway
    # link) and globex (SNAT only; its first service through the gateway)
    def internet_cost(name):
        without = copy.deepcopy(full)
        for v in without.vpcs:
            if v.name == name:
                v.internet = None
        fab_n, with_cfg, with_gw = render(full)
        _, without_cfg, without_gw = render(without)
        gw_lines = lambda s: sum(1 for l in s.splitlines() if l.strip())  # noqa: E731
        v = fab_n.vpc(name)
        return {
            "intent_lines": block_lines(ROOT / f"intent/tenants/{name}.yaml", "internet:"),
            "switch_lines": sum(len(with_cfg[k]) - len(without_cfg[k]) for k in with_cfg),
            "gateway_lines": gw_lines(with_gw["softgate1"]) - gw_lines(without_gw["softgate1"]),
            "public_addresses_allocated": (1 if v.snat else 0) + len(v.eips),
        }

    internet = {"acme (SNAT + 1 elastic IP, VPC already on the gateway for peering)": internet_cost("acme"),
                "globex (SNAT, first service on the gateway)": internet_cost("globex")}
    return {"gpu_cluster": cluster, "internet_access": internet}


# --------------------------------------------------------------------------- 2. scale curve


def synthetic(n_servers: int, rails: int = 8, su: int = 32, cluster_size: int = 8):
    """A GPU fabric built from scalable units: su servers x rails rail leaves per unit (the
    shape of an 8-GPU-per-server, rail-optimized pod), one cluster per cluster_size servers."""
    units = math.ceil(n_servers / su)
    leaves = {f"su{u}-rail{r}": {"gnmi": "x:1", "jsonrpc": "x:1", "role": "rail"}
              for u in range(units) for r in range(1, rails + 1)}
    servers = {}
    for i in range(n_servers):
        u, slot = divmod(i, su)
        servers[f"gpu{i}"] = {"nics": {f"eth{r}": {"leaf": f"su{u}-rail{r}", "port": f"ethernet-1/{slot + 1}"}
                                       for r in range(1, rails + 1)}}
    inv = Inventory.model_validate({
        "fabric": {"rt_asn": 65000, "l3vni_pool": [50001, 59999], "vlan_pool": [100, 3999],
                   "transit_supernet": "10.255.0.0/16", "host_routes": ["10.0.0.0/8"]},
        "leaves": leaves, "servers": servers,
        "templates": {"gpu-8rail": {"rails": [f"eth{r}" for r in range(1, rails + 1)]}},
    })
    clusters = [{"name": f"c{c}", "tenant": f"t{c}", "template": "gpu-8rail", "cidr": f"172.{16 + c // 16}.{(c % 16) * 16}.0/20",
                 "servers": [f"gpu{i}" for i in range(c * cluster_size, min(n_servers, (c + 1) * cluster_size))]}
                for c in range(math.ceil(n_servers / cluster_size))]
    tenants = Tenants.model_validate({"clusters": clusters})
    return inv, tenants, clusters


def section_scale() -> dict:
    points = []
    for n in (8, 64, 256, 1024):
        inv, tenants, clusters = synthetic(n)
        times = []
        for _ in range(5):
            t0 = time.perf_counter()
            fab, _ = resolve(inv, tenants, {})
            cfg = render_all(fab)
            times.append(time.perf_counter() - t0)
        intent = intent_lines(dump({"clusters": clusters})) - 1
        points.append({
            "gpu_servers": n, "rail_leaves": len(inv.leaves), "clusters": len(clusters),
            "intent_lines": intent, "switch_lines": sum(len(v) for v in cfg.values()),
            "vlans_used": len(clusters) * 8,
            "validate_allocate_render_s": round(statistics.median(times), 3),
        })
        print(f"  scale {n:>5} servers: {points[-1]}")
    return {"shape": "8 rails per server, 32 servers per scalable unit (8 rail leaves), clusters of 8 servers",
            "repeats": 5, "statistic": "median", "points": points,
            "vlan_pool_note": "the lab's fabric-unique VLAN pool (100-999 = 900 V-Nets) holds 112 such clusters "
                              "(896 GPU servers); the synthetic run widens it to 100-3999"}


# --------------------------------------------------------------------------- 3. convergence


def bgp_up(node: str, nbr: str) -> bool:
    out = sr(node, f"info from state network-instance default protocols bgp neighbor {nbr} session-state")
    return "established" in out


def ecmp_paths(node: str, prefix: str) -> int:
    out = sr(node, "show network-instance default protocols bgp routes ipv4 summary")
    return sum(1 for l in out.splitlines() if prefix in l and "u*>" in l)


def fabric_ready() -> bool:
    return (bgp_up("rail1", RAIL1_TO_SPINE1) and bgp_up("spine1", SPINE1_TO_RAIL1)
            and bgp_up("rail1", "10.0.0.1") and bgp_up("rail1", "10.0.0.2")
            and ecmp_paths("rail1", "10.0.1.4/32") == 2 and ecmp_paths("rail2", "10.0.1.3/32") == 2)


def link_down_both_ends() -> bool:
    return not bgp_up("rail1", RAIL1_TO_SPINE1) and not bgp_up("spine1", SPINE1_TO_RAIL1)


DETECTION = {
    # neighbor-level overrides on both ends of rail1-spine1 only; every other link keeps BFD.
    # All of them run with rapid-withdrawal on (configs/), except bfd-batched.
    "bfd": {"desc": "BFD (configs/: 100 ms x 3; the container runs it at 1 s x 3) + rapid withdrawal",
            "bfd": True, "timers": None},
    "bfd-batched": {"desc": "as bfd, but SR Linux default withdrawal batching (rapid-withdrawal off, eBGP "
                            "minimum advertisement interval 5 s): the setting before this milestone's fix",
                    "bfd": True, "timers": None, "batched": True},
    "bgp-3-9": {"desc": "no BFD, BGP keepalive 3 s / hold 9 s", "bfd": False, "timers": (3, 9)},
    "bgp-default": {"desc": "no BFD, BGP defaults (keepalive 30 s / hold 90 s)", "bfd": False, "timers": None},
}

MODES = {
    "carrier": "carrier loss: both ports go down (fibre cut, both ends see it)",
    "silent": "silent loss: link stays up, every frame dropped in the middle (bad optic, transport fault)",
    "drain": "planned maintenance: BGP session to spine1 shut on rail1 first (sends a NOTIFICATION)",
}


def set_detection(name: str) -> dict:
    d = DETECTION[name]
    for node, nbr in (("rail1", RAIL1_TO_SPINE1), ("spine1", SPINE1_TO_RAIL1)):
        base = f"/ network-instance default protocols bgp neighbor {nbr}"
        lines = [f"set {base} failure-detection enable-bfd {'true' if d['bfd'] else 'false'}"]
        lines.append(f"set {base} timers keepalive-interval {d['timers'][0]} hold-time {d['timers'][1]}"
                     if d["timers"] else f"delete {base} timers")
        sr_cfg(node, lines)
    for node in ("spine1", "spine2", "rail1", "rail2"):
        sr_cfg(node, ["set / network-instance default protocols bgp route-advertisement rapid-withdrawal "
                      + ("false" if d.get("batched") else "true")])
    # timers are negotiated in the OPEN message: restart the session to apply them
    sr_cfg("rail1", [f"set / network-instance default protocols bgp neighbor {RAIL1_TO_SPINE1} admin-state disable"])
    sr_cfg("rail1", [f"set / network-instance default protocols bgp neighbor {RAIL1_TO_SPINE1} admin-state enable"])
    wait_for(fabric_ready, 300, "rail1-spine1 session after detection change", 1)
    if d["bfd"]:
        wait_for(bfd_up, 60, "BFD rail1-spine1 up", 1)
    hold = sr("rail1", f"info from state network-instance default protocols bgp neighbor {RAIL1_TO_SPINE1} timers "
                       "negotiated-hold-time")
    return {"negotiated_hold_time": hold.split()[-1] if hold.split() else None,
            "bfd_session_to_spine1": "UP" if d["bfd"] and bfd_up() else "off",
            "bfd_active_transmit_interval_us": bfd_interval() if d["bfd"] else None,
            "rapid_withdrawal": not d.get("batched")}


def _bfd_peer() -> str:
    out = sr("rail1", "info from state bfd network-instance default peer *")
    for block in out.split("peer ")[1:]:
        if f"remote-address {RAIL1_TO_SPINE1}" in block:
            return block
    return ""


def bfd_up() -> bool:
    return "session-state UP" in _bfd_peer()


def bfd_interval() -> int | None:
    for l in _bfd_peer().splitlines():
        if "active-transmit-interval" in l:
            return int(l.split()[-1])
    return None


def fail(mode: str):
    if mode == "carrier":
        sh("patch1", "ip link set eth1 down && ip link set eth2 down")
    elif mode == "silent":
        sh("patch1", "tc qdisc replace dev eth1 root netem loss 100% && tc qdisc replace dev eth2 root netem loss 100%")
    elif mode == "drain":
        sr_cfg("rail1", [f"set / network-instance default protocols bgp neighbor {RAIL1_TO_SPINE1} admin-state disable"])


def restore(mode: str):
    if mode == "carrier":
        sh("patch1", "ip link set eth1 up && ip link set eth2 up")
    elif mode == "silent":
        sh("patch1", "tc qdisc del dev eth1 root; tc qdisc del dev eth2 root", check=False)
    elif mode == "drain":
        sr_cfg("rail1", [f"set / network-instance default protocols bgp neighbor {RAIL1_TO_SPINE1} admin-state enable"])


def event_summary(res: dict, detect_s: float) -> dict:
    cross = {k: v for k, v in res.items() if v["kind"] == "cross-rail"}
    same = {k: v for k, v in res.items() if v["kind"] == "same-rail"}
    return {
        "worst_flow_outage_ms": max(v["outage_ms"] for v in cross.values()),
        "worst_flow_longest_gap_ms": max(v["longest_gap_ms"] for v in cross.values()),
        "cross_rail_flows_affected": sum(1 for v in cross.values() if v["lost"]),
        "cross_rail_flows": len(cross),
        "cross_rail_lost": sum(v["lost"] for v in cross.values()),
        "cross_rail_sent": sum(v["sent"] for v in cross.values()),
        "same_rail_lost": sum(v["lost"] for v in same.values()),
        "same_rail_sent": sum(v["sent"] for v in same.values()),
        "out_of_order": sum(v["out_of_order"] for v in res.values()),
        "duplicates": sum(v["duplicates"] for v in res.values()),
        "control_plane_settled_s": round(detect_s, 2),
        "per_flow_lost": {k: v["lost"] for k, v in res.items()},
    }


def one_event(flows, action, settle, settle_timeout) -> dict:
    tr = Traffic(flows).start()
    time.sleep(2.0)  # traffic flowing before the event
    action()
    t = wait_for(settle, settle_timeout, "the fabric to settle", 0.25)
    time.sleep(3.0)  # and some traffic after it
    return event_summary(tr.stop(), t)


def section_baseline(flows, seconds=30) -> dict:
    tr = Traffic(flows).start()
    time.sleep(seconds)
    s = event_summary(tr.stop(), 0)
    print(f"  baseline {seconds}s: cross lost {s['cross_rail_lost']}/{s['cross_rail_sent']}, "
          f"same lost {s['same_rail_lost']}/{s['same_rail_sent']}")
    return s


def section_convergence(n: int) -> dict:
    flows = gpu_flows(current_fabric())
    out = {"failed_link": "rail1 e1-49 <-> spine1 e1-3 (through patch1)", "rate_pps_per_flow": RATE,
           "resolution_ms": RESOLUTION_MS, "flows": {f.name: f"{f.src_node} {f.src_ip} -> {f.dst_node} {f.dst_ip} "
                                                            f"({f.kind})" for f in flows},
           "method": "loss-derived convergence time (RFC 6412 / 6413): lost packets / offered rate, per flow; "
                     "an event's figure is its worst cross-rail flow. Longest gap = longest run of consecutive "
                     "missing sequence numbers (cross-check).",
           "baseline": section_baseline(flows), "modes": MODES, "detection": {}, "cells": {}}
    cells = [("bfd", m) for m in ("carrier", "silent", "drain")]
    cells += [("bfd-batched", m) for m in ("carrier", "drain")]
    cells += [("bgp-3-9", m) for m in ("carrier", "silent")] + [("bgp-default", m) for m in ("carrier", "silent")]
    if only := os.environ.get("M4_CELLS"):  # e.g. M4_CELLS=bfd/carrier,bfd/drain (for development)
        cells = [c for c in cells if f"{c[0]}/{c[1]}" in only.split(",")]
    try:
        for det, mode in cells:
            if det not in out["detection"]:
                out["detection"][det] = {"desc": DETECTION[det]["desc"]} | set_detection(det)
            runs_n = min(n, 5) if (det, mode) == ("bgp-default", "silent") else n
            runs = []
            for i in range(runs_n):
                wait_for(fabric_ready, 300, "fabric ready", 1)
                if DETECTION[det]["bfd"]:
                    wait_for(bfd_up, 60, "BFD rail1-spine1 up", 1)
                time.sleep(2)
                f_ev = one_event(flows, lambda: fail(mode), link_down_both_ends, 200)
                r_ev = one_event(flows, lambda: restore(mode), fabric_ready, 300)
                runs.append({"failure": f_ev, "restore": r_ev})
                print(f"  {det:<11} {mode:<7} run {i + 1:>2}/{runs_n}: failure {f_ev['worst_flow_outage_ms']:>8.1f} ms "
                      f"({f_ev['cross_rail_flows_affected']}/{f_ev['cross_rail_flows']} flows hit, same-rail lost "
                      f"{f_ev['same_rail_lost']})  restore {r_ev['worst_flow_outage_ms']:.1f} ms", flush=True)
            key = f"{mode}/{det}"
            valid = [r for r in runs if r["failure"]["cross_rail_flows_affected"]]
            out["cells"][key] = {
                "runs": runs_n,
                "runs_where_no_flow_used_the_failed_link": runs_n - len(valid),
                "failure_outage_ms": summary([r["failure"]["worst_flow_outage_ms"] for r in valid]),
                "failure_longest_gap_ms": summary([r["failure"]["worst_flow_longest_gap_ms"] for r in valid]),
                "restore_outage_ms": summary([r["restore"]["worst_flow_outage_ms"] for r in runs]),
                "same_rail_lost": sum(r["failure"]["same_rail_lost"] + r["restore"]["same_rail_lost"] for r in runs),
                "same_rail_sent": sum(r["failure"]["same_rail_sent"] + r["restore"]["same_rail_sent"] for r in runs),
                "out_of_order": sum(r["failure"]["out_of_order"] + r["restore"]["out_of_order"] for r in runs),
                "duplicates": sum(r["failure"]["duplicates"] + r["restore"]["duplicates"] for r in runs),
                "runs_detail": runs,
            }
    finally:
        for mode in MODES:
            restore(mode)
        set_detection("bfd")
    return out


# --------------------------------------------------------------------------- 4. ECMP


def out_packets(node: str, port: str) -> int:
    out = sr(node, f"info from state interface {port} statistics out-unicast-packets")
    return int(out.split()[-1])


def section_ecmp() -> dict:
    fab = current_fabric()
    v = fab.vpc("train-a")
    ip = {a.label: str(a.ip) for vn in v.vnets for a in vn.attachments}
    flows = [Flow(f"e{i}", "ecmp", "gpu1", ip["gpu1/eth1"], "gpu2", ip["gpu2/eth2"], 7000 + i) for i in range(64)]
    rate, secs = 40, 15  # 64 x 40 = 2,560 pps, well under the datapath limit

    def counters():
        return {p: out_packets("rail1", p) for p in ("ethernet-1/49", "ethernet-1/50")}

    c0 = counters()
    time.sleep(secs)
    c1 = counters()
    background = {p: c1[p] - c0[p] for p in c0}  # BFD and BGP keepalives
    tr = Traffic(flows, rate=rate).start()
    c2 = counters()
    time.sleep(secs)
    c3 = counters()
    res = tr.stop()
    delta = {p: (c3[p] - c2[p]) - background[p] for p in c2}
    mean = sum(delta.values()) / len(delta)
    lost = sum(r["lost"] for r in res.values())
    print(f"  ecmp: {delta}, max/mean {max(delta.values()) / mean:.2f}, lost {lost}")
    return {"flows": len(flows), "rate_pps_per_flow": rate, "window_s": secs, "uplink_packets": delta,
            "control_plane_packets_subtracted": background,
            "share_per_uplink": {p: round(d / sum(delta.values()), 3) for p, d in delta.items()},
            "max_over_mean": round(max(delta.values()) / mean, 3), "lost": lost,
            "note": "packet counts, equal-rate flows: shows how flows hash onto uplinks, not bandwidth"}


# --------------------------------------------------------------------------- 5. NAT


NAT_CLIENT = r'''
import json, socket, sys, time
src, port, dsts, hairpin = sys.argv[1], int(sys.argv[2]), sys.argv[3].split(","), sys.argv[4]
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind((src, port)); s.settimeout(0.2)
for _ in range(3):
    for d in dsts:
        h, p = d.rsplit(":", 1); s.sendto(b"eim", (h, int(p)))
    time.sleep(0.2)
got, end = [], time.time() + 6
while time.time() < end:
    try:
        data, addr = s.recvfrom(100); got.append([data.decode(), f"{addr[0]}:{addr[1]}"])
    except socket.timeout:
        pass
h, p = hairpin.rsplit(":", 1)
for _ in range(3):
    s.sendto(b"hairpin", (h, int(p))); time.sleep(0.1)
print(json.dumps(got))
'''

NAT_SERVER = r'''
import json, socket, sys, time
binds, probes, timeout = sys.argv[1].split(","), sys.argv[2].split(","), float(sys.argv[3])
socks = {}
for b in binds:
    h, p = b.rsplit(":", 1); s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind((h, int(p)))
    s.settimeout(0.1); socks[b] = s
print("READY", file=sys.stderr, flush=True)
seen, end = {}, time.time() + timeout
while time.time() < end and len(seen) < len(binds):
    for b, s in socks.items():
        try:
            data, addr = s.recvfrom(100); seen.setdefault(b, f"{addr[0]}:{addr[1]}")
        except socket.timeout:
            pass
mapping = next(iter(seen.values()), None)
if mapping and probes != [""]:
    mh, mp = mapping.rsplit(":", 1)
    for pr in probes:  # name@bind: send from this local address to the mapping
        name, b = pr.split("@"); h, p = b.rsplit(":", 1)
        s = socks.get(b) or socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if b not in socks:
            s.bind((h, int(p)))
        for _ in range(3):
            s.sendto(name.encode(), (mh, int(mp))); time.sleep(0.05)
print(json.dumps(seen))
'''


def py(node: str, code: str, args: list[str], stdin=False):
    return subprocess.Popen(["docker", "exec", f"{LAB}-{node}", "python3", "-c", code, *args],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def rfc4787(fab) -> dict:
    acme = fab.vpc("acme")
    host3 = next(a for vn in acme.vnets for a in vn.attachments if a.server == "host3")
    eip = acme.eips[0]
    sh("internet", "for a in 198.51.100.3 198.51.100.4; do ip -o addr show dev eth1 | grep -q \" $a/\" "
                   "|| ip addr add $a/24 dev eth1; done")
    # internet: two endpoints host3 talks to, then three replies to the mapping it saw:
    # from a contacted endpoint (control), same address/other port, other address
    server = py("internet", NAT_SERVER, ["198.51.100.2:7001,198.51.100.3:7001",
                                         "control@198.51.100.2:7001,other-port@198.51.100.2:7002,"
                                         "other-address@198.51.100.4:7001", "10"])
    assert server.stderr.readline().strip() == "READY"
    hp = py(eip.server, NAT_SERVER, [f"{eip.private}:7100", "", "15"])
    assert hp.stderr.readline().strip() == "READY"
    client = py("host3", NAT_CLIENT, [str(host3.ip), "5000", "198.51.100.2:7001,198.51.100.3:7001",
                                      f"{eip.public}:7100"])
    got = json.loads(client.communicate(timeout=30)[0])
    seen = json.loads(server.communicate(timeout=30)[0])
    hairpin = json.loads(hp.communicate(timeout=30)[0])
    maps = list(seen.values())
    received = {name for name, _ in got}
    if {"other-port", "other-address"} <= received:
        filtering = "endpoint-independent"
    elif "other-port" in received:
        filtering = "address-dependent"
    else:
        filtering = "address-and-port-dependent"
    hp_src = next(iter(hairpin.values()), None)
    return {
        "internal_endpoint": f"{host3.ip}:5000 (host3, acme)",
        "mappings_seen": seen,
        "REQ-1_endpoint_independent_mapping": {"pass": len(maps) == 2 and len(set(maps)) == 1, "observed": maps},
        "port_preserved": bool(maps) and maps[0].endswith(":5000"),
        "filtering_observed": {"behaviour": filtering, "control_reply_received": "control" in received,
                               "note": "RFC 4787 REQ-8 recommends endpoint-independent filtering for transparency or "
                                       "address-dependent for security; Linux conntrack gives address-and-port-"
                                       "dependent. Reported, not graded."},
        "REQ-9_hairpinning": {"pass": hp_src is not None and maps != [] and hp_src == maps[0],
                              "observed_source": hp_src, "expected": maps[0] if maps else None,
                              "path": f"host3 -> elastic IP {eip.public} -> {eip.server}"},
    }


def udp_mapping_timer(fab, wait_s: int = 125) -> dict:
    """REQ-5: a UDP mapping must not expire in less than 2 minutes. One outbound packet,
    silence for wait_s, then the external endpoint sends back to the mapping."""
    host3 = next(a for vn in fab.vpc("acme").vnets for a in vn.attachments if a.server == "host3")
    server = py("internet", NAT_SERVER, ["198.51.100.2:7011", "", "10"])
    assert server.stderr.readline().strip() == "READY"
    client = subprocess.Popen(["docker", "exec", f"{LAB}-host3", "python3", "-c", r'''
import socket, sys, time
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind((sys.argv[1], 5011)); s.settimeout(1)
s.sendto(b"x", ("198.51.100.2", 7011))
end = time.time() + float(sys.argv[2]) + 15
while time.time() < end:
    try:
        d, a = s.recvfrom(100); print("got", a[0], a[1]); break
    except socket.timeout:
        pass
else:
    print("nothing")
''', str(host3.ip), str(wait_s)], stdout=subprocess.PIPE, text=True)
    mapping = next(iter(json.loads(server.communicate(timeout=30)[0]).values()))
    time.sleep(wait_s)
    late = subprocess.run(["docker", "exec", f"{LAB}-internet", "python3", "-c", r'''
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("198.51.100.2", 7011))
h, p = sys.argv[1].rsplit(":", 1)
for _ in range(3): s.sendto(b"late", (h, int(p)))
''', mapping], capture_output=True, text=True)
    out = client.communicate(timeout=60)[0].strip()
    timeout_cfg = sh("softgate1", "sysctl -n net.netfilter.nf_conntrack_udp_timeout").strip()
    return {"REQ-5_mapping_kept_2_minutes": {"pass": out.startswith("got"), "silence_s": wait_s,
                                             "result": out, "conntrack_udp_timeout_s": int(timeout_cfg)}}


def apply_with(tenants_dir: Path, lock: Path) -> float:
    t0 = time.monotonic()
    assert quiet(["--tenants", str(tenants_dir), "--lock", str(lock), "apply", "-y"]) == 0
    return time.monotonic() - t0


def section_nat(n: int, timer: bool) -> dict:
    fab = current_fabric()
    out = {"rfc4787": rfc4787(fab)}
    print(f"  rfc4787: {json.dumps(out['rfc4787'])[:300]}")
    if timer:
        out["rfc4787"] |= udp_mapping_timer(fab)
        print(f"  udp timer: {out['rfc4787']['REQ-5_mapping_kept_2_minutes']}")

    # elastic IP move: host1 <-> host3, alternating, while existing traffic keeps flowing
    acme = fab.vpc("acme")
    eip = acme.eips[0]
    ip = {a.server: str(a.ip) for v in fab.vpcs for vn in v.vnets for a in vn.attachments}
    tmp = Path(tempfile.mkdtemp())
    lock = tmp / "fabric.lock.yaml"
    shutil.copy(ROOT / "intent/fabric.lock.yaml", lock)
    variants = {}
    for srv in ("host1", "host3"):
        d = tmp / srv
        shutil.copytree(ROOT / "intent/tenants", d)
        y = (d / "acme.yaml").read_text().replace(f"server: {eip.server}", f"server: {srv}")
        (d / "acme.yaml").write_text(y)
        variants[srv] = d
    flows = [
        Flow("eip-to-host1", "eip", "internet", "198.51.100.2", "host1", str(eip.public), 7200),
        Flow("eip-to-host3", "eip", "internet", "198.51.100.2", "host3", str(eip.public), 7200),
        Flow("acme east-west host1->host3", "hitless", "host1", ip["host1"], "host3", ip["host3"], 7301),
        Flow("globex SNAT host2->internet", "hitless", "host2", ip["host2"], "internet", "198.51.100.2", 7302),
        Flow("shared->acme peering host5->host1", "hitless", "host5", ip["host5"], "host1", ip["host1"], 7303),
    ]
    runs = []
    owner = eip.server
    try:
        apply_with(variants[owner], lock)
        for i in range(n):
            new = "host3" if owner == "host1" else "host1"
            # one sender for the EIP flow (both receivers listen on the same port)
            tr = Traffic([f for f in flows if f.name != f"eip-to-{new}"], max_s=60,
                         also_listen=[f for f in flows if f.name == f"eip-to-{new}"]).start()
            time.sleep(2.0)
            t0 = time.time()
            apply_s = apply_with(variants[new], lock)
            time.sleep(6.0)
            res = tr.stop()
            old_r, new_r = res[f"eip-to-{owner}"], res[f"eip-to-{new}"]
            eip_sent = old_r["sent"]
            eip_lost = eip_sent - (old_r["sent"] - old_r["lost"]) - (new_r["sent"] - new_r["lost"])
            run = {
                "from": owner, "to": new, "apply_s": round(apply_s, 2),
                "first_packet_at_new_server_s": round(new_r["first"] - t0, 2) if new_r["first"] else None,
                "eip_outage_ms_loss_derived": eip_lost * 1000 / RATE,
                "eip_gap_ms_old_last_to_new_first": round((new_r["first"] - old_r["last"]) * 1000, 1)
                if new_r["first"] and old_r["last"] else None,
                "hitless_lost": {f.name: res[f.name]["lost"] for f in flows if f.kind == "hitless"},
                "hitless_sent": {f.name: res[f.name]["sent"] for f in flows if f.kind == "hitless"},
            }
            runs.append(run)
            print(f"  eip move {i + 1:>2}/{n} {owner}->{new}: apply {run['apply_s']}s, new server after "
                  f"{run['first_packet_at_new_server_s']}s, outage {run['eip_outage_ms_loss_derived']:.0f} ms, "
                  f"hitless lost {sum(run['hitless_lost'].values())}", flush=True)
            owner = new
    finally:
        apply_with(ROOT / "intent/tenants", lock)
    ok = [r for r in runs if r["first_packet_at_new_server_s"] is not None]
    out["elastic_ip_move"] = {
        "runs": n, "runs_where_new_server_got_traffic": len(ok), "rate_pps": RATE,
        "time_to_new_server_s": summary([r["first_packet_at_new_server_s"] for r in ok], 2),
        "apply_s": summary([r["apply_s"] for r in runs], 2),
        "outage_ms": summary([r["eip_outage_ms_loss_derived"] for r in ok]),
        "runs_detail": runs,
    }
    out["hitless_during_nat_changes"] = {
        "flows": [f.name for f in flows if f.kind == "hitless"], "rate_pps_per_flow": RATE,
        "packets_sent": sum(sum(r["hitless_sent"].values()) for r in runs),
        "packets_lost": sum(sum(r["hitless_lost"].values()) for r in runs),
        "runs_with_any_loss": sum(1 for r in runs if any(r["hitless_lost"].values())),
    }
    return out


# --------------------------------------------------------------------------- main


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    sections = sys.argv[2:] or ["cost", "scale", "convergence", "ecmp", "nat"]
    result = json.loads(OUT.read_text()) if OUT.exists() else {}
    result |= {"environment": ENVIRONMENT, "percentiles": "nearest-rank; no p99 (samples too small)"}
    t0 = time.monotonic()
    for s in sections:
        print(f"== {s}", flush=True)
        if s == "cost":
            result["config_cost"] = section_cost()
        elif s == "scale":
            result["scale_curve"] = section_scale()
        elif s == "convergence":
            result["convergence"] = section_convergence(n)
        elif s == "ecmp":
            result["ecmp"] = section_ecmp()
        elif s == "nat":
            result["nat"] = section_nat(n, timer=n >= 5)
        result.setdefault("measured_at", {})[s] = time.strftime("%Y-%m-%d %H:%M") + f" (n={n})"
        OUT.parent.mkdir(exist_ok=True)
        OUT.write_text(json.dumps(result, indent=2) + "\n")
    print(f"written to {OUT.relative_to(ROOT)} in {(time.monotonic() - t0) / 60:.1f} min")


if __name__ == "__main__":
    main()
