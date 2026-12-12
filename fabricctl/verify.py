"""Checks derived from the intent, so a new tenant gets its isolation tests for free.

1. VPC route tables (gNMI state): on every leaf, each VPC holds exactly the prefixes it
   should (its V-Nets, its peering routes, its transit link), learned the right way, and
   nothing else. A VPC is not instantiated on leaves where it has no ports.
2. Reachability matrix (ping from every server to every other server): same VPC or a
   peered VPC must reach, anything else must not. Allowed paths retry until the fabric
   converges; denied paths are tested once, after every allowed path works, so a slow
   fabric can't fake a pass.
"""

from __future__ import annotations

import ipaddress
import time
from concurrent.futures import ThreadPoolExecutor

from . import device
from .model import Fabric

GREEN, RED, DIM, RESET = "\033[32m", "\033[31m", "\033[90m", "\033[0m"


def expected_routes(fab: Fabric, leaf: str) -> dict[str, dict[str, str]]:
    """vpc -> {prefix: route-type} for every VPC present on this leaf (host routes ignored)."""
    out = {}
    for vpc in fab.vpcs:
        if leaf not in vpc.leaves:
            continue
        r = {str(vn.subnet): "local" if vn.leaf == leaf else "bgp-evpn" for vn in vpc.vnets}
        if t := vpc.transit:
            here = t.leaf == leaf
            r[str(ipaddress.ip_network(f"{t.leaf_ip}/31"))] = "local" if here else "bgp-evpn"
            for cidr in t.routes:
                r[str(cidr)] = "static" if here else "bgp-evpn"
        out[vpc.ip_vrf] = r
    return out


def live_routes(addr: str, vrf: str) -> dict[str, str]:
    routes = {}
    for u in device.get(addr, f"/network-instance[name={vrf}]/route-table/ipv4-unicast/route", "state"):
        for r in (u.get("val") or {}).get("route", []):
            if r.get("active") and not r["ipv4-prefix"].endswith("/32"):
                routes[r["ipv4-prefix"]] = r["route-type"].split(":")[-1]
    return routes


class Checker:
    def __init__(self, wait: int):
        self.wait, self.fails, self.passes = wait, 0, 0

    def ok(self, desc):
        self.passes += 1
        print(f"  {GREEN}PASS{RESET}  {desc}")

    def bad(self, desc, why=""):
        self.fails += 1
        print(f"  {RED}FAIL{RESET}  {desc}" + (f"  ({why})" if why else ""))

    def retry(self, desc, fn, deadline):
        """fn() -> (ok, why). Retries until the deadline."""
        while True:
            good, why = fn()
            if good:
                return self.ok(desc)
            if time.monotonic() >= deadline:
                return self.bad(desc, why)
            time.sleep(2)


def run_verify(fab: Fabric, wait: int = 180, only_vpc: str | None = None) -> int:
    c = Checker(wait)
    deadline = time.monotonic() + wait
    inv = fab.inventory

    print("== VPC route tables (gNMI state, derived from intent)")
    for leaf, cfg in inv.leaves.items():
        exp = expected_routes(fab, leaf)
        live_vrfs = {n for n in device.live_instances(cfg.gnmi) if n.startswith("vpc-")}
        for vpc in fab.vpcs:
            if only_vpc and vpc.name != only_vpc:
                continue
            if vpc.ip_vrf not in exp:
                if vpc.ip_vrf in live_vrfs:
                    c.bad(f"{leaf}: {vpc.ip_vrf} must not exist here (no ports in it)")
                else:
                    c.ok(f"{leaf}: {vpc.ip_vrf} not instantiated (no ports here)")
                continue
            want = exp[vpc.ip_vrf]

            def check(addr=cfg.gnmi, vrf=vpc.ip_vrf, want=want):
                got = live_routes(addr, vrf)
                missing = {p: t for p, t in want.items() if got.get(p) != t}
                extra = sorted(set(got) - set(want))
                why = (f"missing/wrong {missing}" if missing else "") + (f" unexpected {extra}" if extra else "")
                return not missing and not extra, why.strip()

            desc = f"{leaf}: {vpc.ip_vrf} has exactly " + ", ".join(f"{p} ({t})" for p, t in sorted(want.items()))
            c.retry(desc, check, deadline)

    print("== Reachability matrix (allow = same VPC or peered VPC)")
    servers = fab.servers()
    pairs = [(s, d) for s in servers for d in servers if s[0] != d[0]]
    if only_vpc:
        pairs = [(s, d) for s, d in pairs if only_vpc in (s[1].name, d[1].name)]
    allow = [(s, d) for s, d in pairs if fab.allowed(s[1].name, d[1].name)]
    deny = [(s, d) for s, d in pairs if not fab.allowed(s[1].name, d[1].name)]

    def label(x):
        return f"{x[0]}({x[1].name})"

    def until_reach(pair):
        s, d = pair
        while not device.ping(s[0], d[3].ip):
            if time.monotonic() >= deadline:
                return pair, False
            time.sleep(1)
        return pair, True

    reached_map: dict[tuple[str, str], bool] = {}
    with ThreadPoolExecutor(max_workers=16) as ex:
        for (s, d), good in ex.map(until_reach, allow):
            reached_map[(s[0], d[0])] = good
            desc = f"allow  {label(s):<18} -> {label(d):<18} {d[3].ip}"
            c.ok(desc) if good else c.bad(desc, "no reply")
        for (s, d), reached in ex.map(lambda p: (p, device.ping(p[0][0], p[1][3].ip)), deny):
            reached_map[(s[0], d[0])] = reached
            desc = f"deny   {label(s):<18} -> {label(d):<18} {d[3].ip}"
            c.bad(desc, "LEAK: got a reply") if reached else c.ok(desc)

    if not only_vpc:
        names = [label(x) for x in servers]
        print(f"\n  {'src \\ dst':<18}" + "".join(f"{n:<18}" for n in names))
        for s in servers:
            row = f"  {label(s):<18}"
            for d in servers:
                if s[0] == d[0]:
                    row += f"{'-':<18}"
                elif reached_map[(s[0], d[0])]:
                    row += f"{GREEN}{'reach':<18}{RESET}"
                else:
                    row += f"{DIM}{'isolated':<18}{RESET}"
            print(row)
        print(f"  ({len(allow)} allowed paths, {len(deny)} denied paths; cells show what the pings saw)")

    print()
    if c.fails:
        print(f"{RED}{c.fails} CHECK(S) FAILED{RESET} ({c.passes} passed)")
        return 1
    print(f"{GREEN}ALL {c.passes} TENANT CHECKS PASSED{RESET}")
    return 0
