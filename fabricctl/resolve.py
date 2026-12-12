"""Validate the intent, allocate IDs, and build the resolved Fabric.

Allocation rules (fabric.lock.yaml is the memory between runs):
  - a pinned value in the intent wins (milestone 2 tenants pin theirs);
  - otherwise the value already in the lock is kept, so adding or reordering tenants
    never renumbers a live tenant;
  - otherwise the lowest free value in the pool is taken.
Lock entries are never removed: a deleted tenant's IDs are not handed to someone else,
and a tenant re-created under the same name gets its old IDs back.
"""

from __future__ import annotations

import ipaddress
from collections import defaultdict
from pathlib import Path

import yaml

from .model import (
    Attachment,
    Fabric,
    IntentError,
    Inventory,
    RVNet,
    RVpc,
    Tenants,
    Transit,
)

Lock = dict[str, dict[str, int]]


def load_lock(path: Path) -> Lock:
    data = yaml.safe_load(path.read_text()) if path.exists() else None
    data = data or {}
    return {"l3vni": dict(data.get("l3vni") or {}), "vlan": dict(data.get("vlan") or {})}


def save_lock(path: Path, lock: Lock) -> None:
    header = (
        "# Written by fabricctl apply. IDs allocated to VPCs (L3VNI) and V-Nets (VLAN).\n"
        "# Entries are kept after a tenant is deleted, so an ID is never reused.\n"
    )
    body = {k: dict(sorted(v.items())) for k, v in lock.items()}
    path.write_text(header + yaml.safe_dump(body, sort_keys=False))


def _dupes(items):
    seen, dup = set(), set()
    for i in items:
        (dup if i in seen else seen).add(i)
    return sorted(dup)


def _allocate(kind, wanted, pinned, lock_map, pool, errors) -> dict[str, int]:
    """wanted: names in intent order. pinned: name -> value. Returns name -> value."""
    lo, hi = pool
    out: dict[str, int] = {}
    # pins first; a pin may not take a value the lock holds for another name
    owner = {v: n for n, v in lock_map.items()}
    for n in wanted:
        if n in pinned:
            v = pinned[n]
            if not lo <= v <= hi:
                errors.append(f"{kind} {v} of {n} is outside the pool {lo}-{hi}")
            other = owner.get(v)
            if other and other != n:
                errors.append(f"{kind} {v} pinned by {n} is already allocated to {other} (fabric.lock.yaml)")
            out[n] = v
    for v in _dupes(out.values()):
        errors.append(f"{kind} {v} is used more than once: {sorted(n for n in out if out[n] == v)}")
    taken = set(out.values()) | set(lock_map.values())
    for n in wanted:
        if n in out:
            continue
        if n in lock_map and lock_map[n] not in out.values():
            out[n] = lock_map[n]
            continue
        free = next((v for v in range(lo, hi + 1) if v not in taken), None)
        if free is None:
            errors.append(f"{kind} pool {lo}-{hi} is exhausted, cannot allocate for {n}")
            continue
        out[n] = free
        taken.add(free)
    return out


def resolve(inv: Inventory, tenants: Tenants, lock: Lock) -> tuple[Fabric, Lock]:
    """Return the resolved fabric and the updated lock, or raise IntentError with every problem."""
    errors: list[str] = []
    fs = inv.fabric

    # ---- names and references
    vpc_names = [v.name for v in tenants.vpcs]
    vnet_names = [n.name for v in tenants.vpcs for n in v.vnets]
    for n in _dupes(vpc_names):
        errors.append(f"VPC name {n} is used more than once")
    for n in _dupes(vnet_names):
        errors.append(f"V-Net name {n} is used more than once")

    claimed: dict[str, list[str]] = defaultdict(list)  # server -> V-Nets claiming it
    for vpc in tenants.vpcs:
        subnets = [vn.subnet for vn in vpc.vnets]
        for vn in vpc.vnets:
            if not vn.subnet.subnet_of(vpc.cidr):
                errors.append(f"V-Net {vn.name}: subnet {vn.subnet} is outside VPC {vpc.name} cidr {vpc.cidr}")
            if vn.subnet.prefixlen > 29:
                errors.append(f"V-Net {vn.name}: subnet {vn.subnet} is too small (max /29)")
            leaves = set()
            for srv, ip in vn.servers.items():
                claimed[srv].append(vn.name)
                if srv not in inv.servers:
                    errors.append(f"V-Net {vn.name}: unknown server {srv} (not in inventory)")
                    continue
                leaves.add(inv.servers[srv].leaf)
                hosts = list(vn.subnet.hosts())
                if ip not in vn.subnet or ip in (vn.subnet.network_address, vn.subnet.broadcast_address):
                    errors.append(f"V-Net {vn.name}: {srv} address {ip} is not a host address in {vn.subnet}")
                elif hosts and ip == hosts[0]:
                    errors.append(f"V-Net {vn.name}: {srv} address {ip} is the gateway address")
            if len(leaves) > 1:
                errors.append(
                    f"V-Net {vn.name} spans leaves {sorted(leaves)}: V-Nets are leaf-local in this design "
                    "(no L2 stretching); split it into one V-Net per leaf"
                )
        for i, a in enumerate(subnets):
            for b in subnets[i + 1 :]:
                if a.overlaps(b):
                    errors.append(f"VPC {vpc.name}: subnets {a} and {b} overlap")
    for srv, vns in claimed.items():
        if len(vns) > 1:
            port = inv.servers[srv].port if srv in inv.servers else "?"
            errors.append(f"server {srv} ({port}) is claimed by more than one V-Net: {vns}")

    # ---- peerings
    by_name = {v.name: v for v in tenants.vpcs}
    gw_of: dict[str, str] = {}
    peers: dict[str, list[str]] = defaultdict(list)
    for p in tenants.peerings:
        a, b = p.vpcs
        bad = [x for x in (a, b) if x not in by_name]
        for x in bad:
            errors.append(f"peering {a}<->{b}: unknown VPC {x}")
        if p.gateway not in inv.gateways:
            errors.append(f"peering {a}<->{b}: unknown gateway {p.gateway}")
        if bad or a == b:
            if a == b:
                errors.append(f"peering {a}<->{b}: a VPC cannot peer with itself")
            continue
        if by_name[a].cidr.overlaps(by_name[b].cidr):
            errors.append(
                f"peering {a}<->{b}: VPC CIDRs {by_name[a].cidr} and {by_name[b].cidr} overlap; "
                "overlapping VPCs can only be connected through NAT (milestone 4)"
            )
        for x in (a, b):
            if gw_of.setdefault(x, p.gateway) != p.gateway:
                errors.append(f"VPC {x} peers through two gateways ({gw_of[x]}, {p.gateway}); one per VPC")
        peers[a].append(b)
        peers[b].append(a)

    # ---- allocation
    new_lock: Lock = {"l3vni": dict(lock["l3vni"]), "vlan": dict(lock["vlan"])}
    vnis = _allocate(
        "L3VNI", vpc_names, {v.name: v.l3vni for v in tenants.vpcs if v.l3vni is not None},
        lock["l3vni"], fs.l3vni_pool, errors,
    )
    vlans = _allocate(
        "VLAN", vnet_names, {n.name: n.vlan for v in tenants.vpcs for n in v.vnets if n.vlan is not None},
        lock["vlan"], fs.vlan_pool, errors,
    )
    if errors:
        raise IntentError(errors)
    new_lock["l3vni"].update(vnis)
    new_lock["vlan"].update(vlans)

    # ---- build the resolved model
    vpcs: list[RVpc] = []
    for v in tenants.vpcs:
        rv = []
        for vn in v.vnets:
            atts = [Attachment(s, inv.servers[s].port, ip) for s, ip in vn.servers.items()]
            leaf = inv.servers[next(iter(vn.servers))].leaf if vn.servers else None
            if leaf is None:
                errors.append(f"V-Net {vn.name} has no servers, so it has no leaf to live on")
                continue
            rv.append(RVNet(vn.name, v.name, vn.subnet, next(vn.subnet.hosts()), vlans[vn.name], leaf, atts))
        vpc = RVpc(v.name, v.description or v.name, v.cidr, vnis[v.name], f"target:{fs.rt_asn}:{vnis[v.name]}", rv,
                   sorted(peers.get(v.name, [])))
        if v.name in gw_of:
            gw = inv.gateways[gw_of[v.name]]
            offset = vnis[v.name] - 50000
            if not 0 < offset < 256:
                errors.append(f"VPC {v.name}: L3VNI {vnis[v.name]} has no transit /31 (needs 50001-50255)")
                continue
            base = fs.transit_supernet.network_address + offset * 256
            vpc.transit = Transit(
                gw_of[v.name], gw.kind, gw.leaf, gw.port, fs.transit_vlan_base + offset,
                ipaddress.IPv4Address(base), ipaddress.IPv4Address(base + 1),
                [by_name[p].cidr for p in vpc.peers],
            )
        vpcs.append(vpc)
    if errors:
        raise IntentError(errors)
    return Fabric(inv, vpcs), new_lock
