"""fabricctl: tenant intent -> validated, allocated, rendered, pushed, verified.

  fabricctl validate            check the intent and show the allocated IDs
  fabricctl render [--leaf X]   print the generated switch config
  fabricctl plan                diff generated config against the running leaves
  fabricctl apply [--yes]       push it (one gNMI transaction per leaf), configure servers
  fabricctl verify              route tables and the allow/deny matrix, derived from intent
"""

from __future__ import annotations

import argparse
import difflib
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import device
from .model import Fabric, IntentError, load_inventory, load_tenants
from .render import fabric_ports, gateway_scripts, owned_paths, render_all, server_scripts
from .resolve import load_lock, resolve, save_lock
from .verify import run_verify

OWNED_PREFIXES = ("set / tunnel-interface vxlan1 ", "set / interface irb0 ", "set / network-instance vpc-",
                  "set / network-instance vnet-")

GREEN, RED, DIM, RESET = "\033[32m", "\033[31m", "\033[90m", "\033[0m"


def _load(args) -> tuple[Fabric, dict]:
    inv = load_inventory(Path(args.inventory))
    tenants = load_tenants([Path(t) for t in (args.tenants or ["intent/tenants"])])
    return resolve(inv, tenants, load_lock(Path(args.lock)))


def _owned_live(fab: Fabric, leaf: str, running: list[str], desired: list[str]) -> list[str]:
    """Running lines fabricctl owns. A port's admin-state belongs to the cabling, so it
    only counts on ports the intent uses."""
    ports = fabric_ports(fab, leaf)
    prefixes = OWNED_PREFIXES + tuple(f"set / interface {p} " for p in ports)
    want = set(desired)
    return [l for l in running if l.startswith(prefixes)
            and not (l.endswith(" admin-state enable") and l.count(" ") == 5 and l not in want)]


def cmd_validate(args) -> int:
    fab, _ = _load(args)
    print(f"{GREEN}intent OK{RESET}: {len(fab.vpcs)} VPCs, {sum(len(v.vnets) for v in fab.vpcs)} V-Nets")
    for v in fab.vpcs:
        peer = f"  peers: {', '.join(v.peers)} via {v.transit.gateway}" if v.peers else ""
        kind = f"  GPU cluster ({v.label})" if v.cluster else ""
        print(f"  vpc-{v.name:<10} L3VNI {v.l3vni}  RT {v.rt}  leaves {','.join(v.leaves)}{peer}{kind}")
        for vn in v.vnets:
            print(f"    {vn.name:<15} {str(vn.subnet):<16} VLAN {vn.vlan:<4} {vn.leaf}  "
                  + ", ".join(f"{a.label}={a.ip}" for a in vn.attachments))
        if v.internet:
            print(f"    internet via {v.transit.gateway}: SNAT {v.snat or '-'}"
                  + "".join(f", elastic IP {e.name} {e.public} -> {e.server} {e.private}" for e in v.eips))
    return 0


def cmd_render(args) -> int:
    fab, _ = _load(args)
    for leaf, lines in render_all(fab).items():
        if args.leaf and leaf != args.leaf:
            continue
        print(f"# ---- {leaf}: {len(lines)} lines")
        print("\n".join(lines))
    return 0


def _plan(fab: Fabric) -> dict[str, tuple[list[str], list[str]]]:
    """leaf -> (added lines, removed lines), against the running config."""
    out = {}
    desired = render_all(fab)
    for leaf, cfg in fab.inventory.leaves.items():
        live = _owned_live(fab, leaf, device.running_lines(cfg.jsonrpc), desired[leaf])
        diff = list(difflib.unified_diff(sorted(set(live)), sorted(set(desired[leaf])), lineterm="", n=0))
        add = [l[1:] for l in diff if l.startswith("+") and not l.startswith("+++")]
        rem = [l[1:] for l in diff if l.startswith("-") and not l.startswith("---")]
        out[leaf] = (add, rem)
    return out


def _print_plan(plan) -> int:
    total = 0
    for leaf, (add, rem) in plan.items():
        print(f"{leaf}: {GREEN}+{len(add)}{RESET} {RED}-{len(rem)}{RESET}")
        for l in rem:
            print(f"  {RED}- {l}{RESET}")
        for l in add:
            print(f"  {GREEN}+ {l}{RESET}")
        total += len(add) + len(rem)
    if total == 0:
        print("no changes: the leaves already match the intent")
    return total


def cmd_plan(args) -> int:
    fab, _ = _load(args)
    _print_plan(_plan(fab))
    return 0


def cmd_apply(args) -> int:
    fab, lock = _load(args)
    t0 = time.monotonic()
    if not args.yes:
        _print_plan(_plan(fab))
        if input("apply? [y/N] ").strip().lower() != "y":
            print("aborted")
            return 1
    t1 = time.monotonic()
    # Allocations are recorded before anything is pushed, so a half-finished apply can
    # never hand the same ID to someone else on the next run.
    save_lock(Path(args.lock), lock)
    desired = render_all(fab)

    def push_leaf(item):
        leaf, cfg = item
        paths = owned_paths(fab, leaf, device.live_instances(cfg.gnmi))
        device.push(cfg.gnmi, paths, desired[leaf])
        return leaf, len(desired[leaf])

    with ThreadPoolExecutor() as ex:
        for leaf, n in ex.map(push_leaf, fab.inventory.leaves.items()):
            print(f"  {leaf}: committed {n} lines in one gNMI transaction")
    t2 = time.monotonic()
    scripts = {**server_scripts(fab), **gateway_scripts(fab)}
    with ThreadPoolExecutor() as ex:
        results = dict(zip(scripts, ex.map(lambda kv: device.docker_exec(*kv), scripts.items())))
    bad = {n: r.stderr.strip() for n, r in results.items() if r.returncode != 0}
    for n, err in bad.items():
        print(f"  {RED}{n}: {err}{RESET}")
    print(f"  servers/gateways configured: {len(scripts) - len(bad)}/{len(scripts)}")
    t3 = time.monotonic()
    print(f"apply: switches {t2 - t1:.1f}s, servers {t3 - t2:.1f}s, total {t3 - t1:.1f}s"
          + (f" (plus {t1 - t0:.1f}s plan + confirmation)" if not args.yes else ""))
    return 1 if bad else 0


def cmd_verify(args) -> int:
    fab, _ = _load(args)
    return run_verify(fab, wait=args.wait, only_vpc=args.vpc)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="fabricctl", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inventory", default="intent/inventory.yaml")
    ap.add_argument("--tenants", action="append", help="tenant file or directory (repeatable; default intent/tenants)")
    ap.add_argument("--lock", default="intent/fabric.lock.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("validate").set_defaults(fn=cmd_validate)
    p = sub.add_parser("render")
    p.add_argument("--leaf")
    p.set_defaults(fn=cmd_render)
    sub.add_parser("plan").set_defaults(fn=cmd_plan)
    p = sub.add_parser("apply")
    p.add_argument("--yes", "-y", action="store_true", help="skip the plan and confirmation")
    p.set_defaults(fn=cmd_apply)
    p = sub.add_parser("verify")
    p.add_argument("--wait", type=int, default=180, help="seconds to wait for allowed paths to converge")
    p.add_argument("--vpc", help="only check paths that involve this VPC")
    p.set_defaults(fn=cmd_verify)
    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except IntentError as e:
        print(f"{RED}intent rejected, {len(e.errors)} problem(s):{RESET}")
        for err in e.errors:
            print(f"  - {err}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
