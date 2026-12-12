"""Validate the intent, allocate IDs, and build the resolved Fabric.

Allocation rules (fabric.lock.yaml is the memory between runs):
  - a pinned value in the intent wins (milestone 2 tenants pin theirs);
  - otherwise the value already in the lock is kept, so adding or reordering tenants
    never renumbers a live tenant;
  - otherwise the lowest free value in the pool is taken.
Lock entries are never removed: a deleted tenant's IDs are not handed to someone else,
and a tenant re-created under the same name gets its old IDs back.

The same rules allocate GPU-cluster host numbers (so adding a server to a cluster never
renumbers the others) and public addresses (an elastic IP keeps its address when it is
moved to another server; a deleted one is not handed to the next customer).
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
    REip,
    RVNet,
    RVpc,
    Tenants,
    Transit,
    VNet,
    Vpc,
)

Lock = dict[str, dict[str, int]]
LOCK_KEYS = ("l3vni", "vlan", "host", "public")
HOST_POOL = (11, 250)  # host numbers inside a /24 rail subnet (.1 is the gateway)
PUBLIC_POOL_FIRST = 10  # first usable offset in the public pool


def load_lock(path: Path) -> Lock:
    data = yaml.safe_load(path.read_text()) if path.exists() else None
    data = data or {}
    return {k: dict(data.get(k) or {}) for k in LOCK_KEYS}


def save_lock(path: Path, lock: Lock) -> None:
    header = (
        "# Written by fabricctl apply. Allocated IDs: L3VNI per VPC, VLAN per V-Net, host\n"
        "# number per GPU-cluster server, public-pool offset per SNAT address and elastic IP.\n"
        "# Entries are kept after a tenant is deleted, so an ID or address is never reused.\n"
    )
    body = {k: dict(sorted(lock[k].items())) for k in LOCK_KEYS if lock.get(k)}
    path.write_text(header + yaml.safe_dump(body, sort_keys=False))


def split_server(key: str) -> tuple[str, str]:
    """'gpu1/eth2' -> ('gpu1', 'eth2'); 'host1' -> ('host1', 'eth1')."""
    srv, _, nic = key.partition("/")
    return srv, nic or "eth1"


def expand_clusters(inv: Inventory, tenants: Tenants, lock: Lock, errors: list[str]) -> tuple[list[Vpc], dict]:
    """Turn each GPU cluster into a VPC with one V-Net per rail. Returns the VPCs and the
    host numbers allocated (key 'cluster/server')."""
    vpcs, hosts = [], {}
    for c in tenants.clusters:
        tpl = inv.templates.get(c.template)
        if tpl is None:
            errors.append(f"cluster {c.name}: unknown template {c.template}")
            continue
        for s in sorted({s for s in c.servers if c.servers.count(s) > 1}):
            errors.append(f"cluster {c.name}: server {s} is listed more than once")
        n_24 = 2 ** max(0, 24 - c.cidr.prefixlen)
        if c.cidr.prefixlen > 24 or n_24 <= len(tpl.rails):
            errors.append(f"cluster {c.name}: cidr {c.cidr} is too small for {len(tpl.rails)} rails "
                          f"(rail i uses the i-th /24)")
            continue
        ok = True
        for s in c.servers:
            srv = inv.servers.get(s)
            if srv is None:
                errors.append(f"cluster {c.name}: unknown server {s} (not in inventory)")
                ok = False
            elif missing := [n for n in tpl.rails if n not in srv.nics]:
                errors.append(f"cluster {c.name}: server {s} has no NIC {', '.join(missing)} "
                              f"required by template {c.template}")
                ok = False
        if not ok:
            continue
        # rail-optimized cabling: NIC i of every server must land on the same leaf
        for i, nic in enumerate(tpl.rails, 1):
            on = defaultdict(list)
            for s in c.servers:
                on[inv.servers[s].nics[nic].leaf].append(s)
            if len(on) > 1:
                where = ", ".join(f"{', '.join(v)} on {k}" for k, v in sorted(on.items()))
                errors.append(f"cluster {c.name}: rail {i} ({nic}) is not on one leaf ({where}); "
                              "check the cabling against the template")
        prefix = f"{c.name}/"
        got = _allocate("host number", [prefix + s for s in c.servers], {},
                        {k: v for k, v in lock["host"].items() if k.startswith(prefix)}, HOST_POOL, errors)
        hosts.update(got)
        subnets = list(c.cidr.subnets(new_prefix=24))
        vnets = []
        for i, nic in enumerate(tpl.rails, 1):
            sub = subnets[i]
            vnets.append(VNet(name=f"{c.name}-rail{i}", subnet=sub,
                              servers={f"{s}/{nic}": sub.network_address + got[prefix + s]
                                       for s in c.servers if prefix + s in got}))
        vpcs.append(Vpc(name=c.name, description=f"{c.tenant} GPU backend", cidr=c.cidr,
                        l3vni=c.l3vni, vnets=vnets))
    return vpcs, hosts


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
    lock = {k: dict(lock.get(k) or {}) for k in LOCK_KEYS}

    cluster_vpcs, hosts = expand_clusters(inv, tenants, lock, errors)
    cluster_of = {c.name: c.name for c in tenants.clusters}
    all_vpcs = list(tenants.vpcs) + cluster_vpcs

    # ---- names and references
    vpc_names = [v.name for v in all_vpcs]
    vnet_names = [n.name for v in all_vpcs for n in v.vnets]
    for n in _dupes(vpc_names):
        errors.append(f"VPC name {n} is used more than once")
    for n in _dupes(vnet_names):
        errors.append(f"V-Net name {n} is used more than once")

    claimed: dict[tuple[str, str], list[str]] = defaultdict(list)  # (server, nic) -> V-Nets
    for vpc in all_vpcs:
        subnets = [vn.subnet for vn in vpc.vnets]
        for vn in vpc.vnets:
            if not vn.subnet.subnet_of(vpc.cidr):
                errors.append(f"V-Net {vn.name}: subnet {vn.subnet} is outside VPC {vpc.name} cidr {vpc.cidr}")
            if vn.subnet.prefixlen > 29:
                errors.append(f"V-Net {vn.name}: subnet {vn.subnet} is too small (max /29)")
            leaves = set()
            for key, ip in vn.servers.items():
                srv, nic = split_server(key)
                claimed[(srv, nic)].append(vn.name)
                if srv not in inv.servers:
                    errors.append(f"V-Net {vn.name}: unknown server {srv} (not in inventory)")
                    continue
                if nic not in inv.servers[srv].nics:
                    errors.append(f"V-Net {vn.name}: server {srv} has no NIC {nic}")
                    continue
                leaves.add(inv.servers[srv].nics[nic].leaf)
                hosts_ = list(vn.subnet.hosts())
                if ip not in vn.subnet or ip in (vn.subnet.network_address, vn.subnet.broadcast_address):
                    errors.append(f"V-Net {vn.name}: {srv} address {ip} is not a host address in {vn.subnet}")
                elif hosts_ and ip == hosts_[0]:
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
    for (srv, nic), vns in claimed.items():
        if len(vns) > 1:
            port = inv.servers[srv].nics[nic].port if srv in inv.servers and nic in inv.servers[srv].nics else "?"
            multi = srv in inv.servers and len(inv.servers[srv].nics) > 1
            name = f"{srv}/{nic}" if multi else srv
            errors.append(f"server {name} ({port}) is claimed by more than one V-Net: {vns}")

    # ---- gateways: peerings and internet access
    by_name = {v.name: v for v in all_vpcs}
    gw_of: dict[str, str] = {}
    peers: dict[str, list[str]] = defaultdict(list)

    def use_gateway(vpc: str, gw: str, why: str):
        if gw_of.setdefault(vpc, gw) != gw:
            errors.append(f"VPC {vpc} uses two gateways ({gw_of[vpc]}, {gw}) for {why}; one per VPC")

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
                "overlapping VPCs can only be connected through NAT"
            )
        for x in (a, b):
            use_gateway(x, p.gateway, "peering")
        peers[a].append(b)
        peers[b].append(a)

    public_wanted: list[str] = []
    for v in tenants.vpcs:
        if not (net := v.internet):
            continue
        gw = inv.gateways.get(net.gateway)
        if gw is None:
            errors.append(f"VPC {v.name}: unknown gateway {net.gateway}")
            continue
        if gw.uplink is None:
            errors.append(f"VPC {v.name}: gateway {net.gateway} has no internet uplink")
        if fs.public_pool is None:
            errors.append(f"VPC {v.name}: internet access needs fabric.public_pool in the inventory")
        use_gateway(v.name, net.gateway, "internet access")
        if net.snat:
            public_wanted.append(f"snat:{v.name}")
        in_vpc = {split_server(k)[0] for vn in v.vnets for k in vn.servers}
        for e in net.elastic_ips:
            public_wanted.append(f"eip:{e.name}")
            if e.server not in in_vpc:
                errors.append(f"elastic IP {e.name}: server {e.server} is not in VPC {v.name}")
    for n in _dupes(public_wanted):
        errors.append(f"elastic IP name {n.split(':', 1)[1]} is used more than once")
    public_wanted = list(dict.fromkeys(public_wanted))
    eip_servers = [e.server for v in tenants.vpcs if v.internet for e in v.internet.elastic_ips]
    for s in _dupes(eip_servers):
        errors.append(f"server {s} has more than one elastic IP (1:1 NAT allows one)")

    # ---- allocation
    vnis = _allocate(
        "L3VNI", vpc_names, {v.name: v.l3vni for v in all_vpcs if v.l3vni is not None},
        lock["l3vni"], fs.l3vni_pool, errors,
    )
    vlans = _allocate(
        "VLAN", vnet_names, {n.name: n.vlan for v in all_vpcs for n in v.vnets if n.vlan is not None},
        lock["vlan"], fs.vlan_pool, errors,
    )
    public = {}
    if public_wanted and fs.public_pool is not None:
        last = fs.public_pool.num_addresses - 2
        public = _allocate("public address", public_wanted, {}, lock["public"], (PUBLIC_POOL_FIRST, last), errors)
    if errors:
        raise IntentError(errors)
    new_lock = {k: dict(lock[k]) for k in LOCK_KEYS}
    new_lock["l3vni"].update(vnis)
    new_lock["vlan"].update(vlans)
    new_lock["host"].update(hosts)
    new_lock["public"].update(public)

    def pub(key):
        return fs.public_pool.network_address + public[key]

    # ---- build the resolved model
    vpcs: list[RVpc] = []
    for v in all_vpcs:
        rv = []
        for vn in v.vnets:
            atts = []
            for key, ip in vn.servers.items():
                srv, nic = split_server(key)
                atts.append(Attachment(srv, nic, inv.servers[srv].nics[nic].port, ip, len(inv.servers[srv].nics) > 1))
            if not atts:
                errors.append(f"V-Net {vn.name} has no servers, so it has no leaf to live on")
                continue
            srv, nic = split_server(next(iter(vn.servers)))
            leaf = inv.servers[srv].nics[nic].leaf
            rv.append(RVNet(vn.name, v.name, vn.subnet, next(vn.subnet.hosts()), vlans[vn.name], leaf, atts))
        vpc = RVpc(v.name, v.description or v.name, v.cidr, vnis[v.name], f"target:{fs.rt_asn}:{vnis[v.name]}", rv,
                   sorted(peers.get(v.name, [])), cluster=cluster_of.get(v.name))
        if net := v.internet:
            vpc.uplink = inv.gateways[net.gateway].uplink
            vpc.snat = pub(f"snat:{v.name}") if net.snat else None
            ip_of = {split_server(k)[0]: ip for vn in v.vnets for k, ip in vn.servers.items()}
            vpc.eips = [REip(e.name, pub(f"eip:{e.name}"), e.server, ip_of[e.server]) for e in net.elastic_ips]
        if v.name in gw_of:
            gw = inv.gateways[gw_of[v.name]]
            offset = vnis[v.name] - 50000
            if not 0 < offset < 256:
                errors.append(f"VPC {v.name}: L3VNI {vnis[v.name]} has no transit /31 (needs 50001-50255)")
                continue
            base = fs.transit_supernet.network_address + offset * 256
            routes = [by_name[p].cidr for p in vpc.peers]
            if vpc.internet:
                routes.append(ipaddress.IPv4Network("0.0.0.0/0"))
            vpc.transit = Transit(
                gw_of[v.name], gw.kind, gw.leaf, gw.port, fs.transit_vlan_base + offset,
                ipaddress.IPv4Address(base), ipaddress.IPv4Address(base + 1), routes,
            )
        vpcs.append(vpc)
    if errors:
        raise IntentError(errors)
    return Fabric(inv, vpcs), new_lock
