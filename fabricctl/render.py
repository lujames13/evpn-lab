"""Render the resolved fabric into device configuration.

- Leaves: SR Linux flat CLI lines (Jinja2), pushed over gNMI.
- Servers and SoftGates: idempotent shell scripts, run with `docker exec`. On a real
  server this is the OS or cloud-init's job, so these lines are not counted as
  switch configuration.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .model import Fabric

_env = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "templates"),
    undefined=StrictUndefined,
    keep_trailing_newline=True,
)


def leaf_lines(fab: Fabric, leaf: str) -> list[str]:
    vpcs = [v for v in fab.vpcs if leaf in v.leaves]
    vnets = [vn for v in vpcs for vn in v.vnets if vn.leaf == leaf]
    gateway_ports = {
        v.transit.port: v.transit.gateway for v in vpcs if v.transit and v.transit.leaf == leaf
    }
    text = _env.get_template("leaf.j2").render(
        leaf=leaf,
        vpcs=vpcs,
        vnets=vnets,
        labels={v.name: v.label for v in fab.vpcs},
        gateway_ports=gateway_ports,
        ecmp=fab.inventory.fabric.ecmp,
    )
    return [line for line in text.splitlines() if line.strip()]


def render_all(fab: Fabric) -> dict[str, list[str]]:
    return {leaf: leaf_lines(fab, leaf) for leaf in fab.inventory.leaves}


def fabric_ports(fab: Fabric, leaf: str) -> set[str]:
    """Server- and gateway-facing ports of a leaf (from the inventory)."""
    inv = fab.inventory
    return ({n.port for s in inv.servers.values() for n in s.nics.values() if n.leaf == leaf}
            | {g.port for g in inv.gateways.values() if g.leaf == leaf})


def owned_paths(fab: Fabric, leaf: str, live_instances: list[str] = ()) -> list[str]:
    """gNMI paths fabricctl owns on a leaf. apply deletes all of them and re-adds the
    desired config in the same transaction, which gives replace semantics: whatever is
    not in the intent any more disappears, and unchanged config is not disturbed."""
    ports = sorted(fabric_ports(fab, leaf))
    instances = {f"vpc-{v.name}" for v in fab.vpcs if leaf in v.leaves}
    instances |= {vn.mac_vrf for v in fab.vpcs for vn in v.vnets if vn.leaf == leaf}
    instances |= {n for n in live_instances if n.startswith(("vpc-", "vnet-"))}
    return (
        ["/tunnel-interface[name=vxlan1]", "/interface[name=irb0]"]
        # ports: only what fabricctl sets; admin-state belongs to the cabling (containerlab)
        + [f"/interface[name={p}]/{leaf_}" for p in ports for leaf_ in ("subinterface", "description", "vlan-tagging")]
        + [f"/network-instance[name={n}]" for n in sorted(instances)]
    )


# --------------------------------------------------------------------------- servers


_LINK_CLEANUP = """\
for l in $(ip -o link show | awk -F': ' '{{print $2}}' | cut -d@ -f1 | grep -E '^eth[1-9][0-9]*\\.'); do
  case " {keep} " in *" $l "*) ;; *) ip link del "$l" ;; esac
done
"""

_VLAN_IF = """\
ip link show {dev} >/dev/null 2>&1 || ip link add link {parent} name {dev} type vlan id {vlan}
{master}ip -4 -o addr show dev {dev} | grep -q " {addr} " || {{ ip addr flush dev {dev}; ip addr add {addr} dev {dev}; }}
ip link set {dev} up
"""

# ip rules fabricctl owns, by preference: 100 = per-NIC source routing on multi-NIC
# servers, 90 = return traffic of NAT (fwmark) on gateways. Stale ones are removed.
_RULE_CLEANUP = """\
ip rule show pref {pref} | while read -r line; do
  key=$(echo "$line" | sed -E 's/^[0-9]+:[[:space:]]+//')
  case "|{keep}|" in *"|$key|"*) ;; *) ip rule del pref {pref} $(echo "$key" | sed 's/lookup/table/') ;; esac
done
"""


def _vlan_if(parent: str, vlan: int, addr: str, vrf: str | None = None) -> str:
    dev = f"{parent}.{vlan}"
    master = f"ip link set {dev} master {vrf}\n" if vrf else ""
    return _VLAN_IF.format(dev=dev, parent=parent, vlan=vlan, addr=addr, master=master)


def server_scripts(fab: Fabric) -> dict[str, str]:
    """One script per inventory server. Unclaimed servers get their tenant VLANs removed.

    Single-NIC servers route the fabric prefixes (fabric.host_routes) to their V-Net
    gateway. Multi-NIC (GPU) servers get source routing instead: traffic from a NIC's
    address leaves through that NIC (one routing table per NIC), as on real multi-rail
    GPU hosts. Without it, Linux would send rail-1 traffic for a rail-2 address out of
    the local rail-2 NIC, and cross-rail paths would never be exercised."""
    inv = fab.inventory
    by_server = defaultdict(list)
    for name, vpc, vn, att in fab.servers():
        by_server[name].append((vpc, vn, att))
    out = {}
    for name, srv in inv.servers.items():
        atts = by_server.get(name, [])
        multi = len(srv.nics) > 1
        s = "set -e\n" + _LINK_CLEANUP.format(keep=" ".join(f"{a.nic}.{vn.vlan}" for _, vn, a in atts))
        if multi:
            s += ("sysctl -qw net.ipv4.conf.all.arp_ignore=1 net.ipv4.conf.all.arp_announce=2 "
                  "net.ipv4.conf.all.rp_filter=0 net.ipv4.conf.default.rp_filter=0\n")
            keep = "|".join(f"from {a.ip} lookup {vn.vlan}" for _, vn, a in atts)
            s += _RULE_CLEANUP.format(pref=100, keep=keep)
        for vpc, vn, a in atts:
            dev = f"{a.nic}.{vn.vlan}"
            s += _vlan_if(a.nic, vn.vlan, f"{a.ip}/{vn.subnet.prefixlen}")
            if not multi:
                for r in inv.fabric.host_routes:
                    s += f"ip route replace {r} via {vn.gateway}\n"
                continue
            s += f"ip route replace {vn.subnet} dev {dev} src {a.ip} table {vn.vlan}\n"
            s += f"ip route replace {vpc.cidr} via {vn.gateway} dev {dev} table {vn.vlan}\n"
            s += (f"ip rule show pref 100 | grep -q 'from {a.ip} lookup {vn.vlan}$' "
                  f"|| ip rule add pref 100 from {a.ip} table {vn.vlan}\n")
        out[name] = s
    return out


def gateway_scripts(fab: Fabric) -> dict[str, str]:
    """One script per gateway (SoftGate).

    Each attached VPC gets a Linux VRF (routing table = its transit VLAN), so VPCs with
    the same addresses can share one gateway. Peering = a route in each VRF that points
    into the other VPC's VRF. Internet = a default route out of the uplink, plus nftables:
    one conntrack zone per VPC (overlapping addresses never share NAT state), SNAT to the
    VPC's public address, 1:1 NAT for elastic IPs, hairpinning, and a fwmark so return
    traffic is routed back into the right VRF."""
    out = {}
    for gw_name, gw in fab.inventory.gateways.items():
        vpcs = [v for v in fab.vpcs if v.transit and v.transit.gateway == gw_name]
        transit_of = {v.name: v.transit for v in vpcs}
        s = "set -e\nsysctl -qw net.ipv4.ip_forward=1 net.ipv4.conf.all.rp_filter=0 net.ipv4.conf.default.rp_filter=0\n"
        s += _LINK_CLEANUP.format(keep=" ".join(f"eth1.{t.vlan}" for t in transit_of.values()))
        s += (
            "for l in $(ip -o link show type vrf | awk -F': ' '{print $2}' | cut -d@ -f1); do\n"
            f"  case \" {' '.join(f'vrf-{v.name}' for v in vpcs)} \" in *\" $l \"*) ;; *) ip link del \"$l\" ;; esac\n"
            "done\n"
        )
        nat = [v for v in vpcs if v.internet]
        s += _RULE_CLEANUP.format(pref=90, keep="|".join(f"from all fwmark {hex(v.transit.vlan)} lookup {v.transit.vlan}" for v in nat))
        if nat and gw.uplink:
            u = gw.uplink
            # RFC 4787 REQ-5: a UDP mapping must not expire in less than 2 minutes (5 minutes
            # recommended). The Linux default for a flow without replies is 30 s.
            s += (f"sysctl -qw net.netfilter.nf_conntrack_udp_timeout={RFC4787_UDP_TIMEOUT_S} "
                  f"net.netfilter.nf_conntrack_udp_timeout_stream={RFC4787_UDP_TIMEOUT_S}\n")
            s += (f"ip -4 -o addr show dev {u.dev} | grep -q ' {u.address} ' || ip addr add {u.address} dev {u.dev}\n"
                  f"ip link set {u.dev} up\n")
        for v in vpcs:
            t = v.transit
            vrf = f"vrf-{v.name}"
            s += (f"ip link show {vrf} >/dev/null 2>&1 || ip link add {vrf} type vrf table {t.vlan}\n"
                  f"ip link set {vrf} up\n")
            s += _vlan_if("eth1", t.vlan, f"{t.gateway_ip}/31", vrf)
        for v in vpcs:  # routes after every VRF exists: peering routes point into other VRFs
            t = v.transit
            s += f"ip route replace {v.cidr} via {t.leaf_ip} dev eth1.{t.vlan} table {t.vlan}\n"
            for p in v.peers:
                pt = transit_of[p]
                s += f"ip route replace {fab.vpc(p).cidr} via {pt.leaf_ip} dev eth1.{pt.vlan} table {t.vlan}\n"
            if v.internet and gw.uplink:
                s += f"ip route replace default via {gw.uplink.next_hop} dev {gw.uplink.dev} table {t.vlan}\n"
                s += (f"ip rule show pref 90 | grep -q 'fwmark {hex(t.vlan)} lookup {t.vlan}$' "
                      f"|| ip rule add pref 90 fwmark {t.vlan} table {t.vlan}\n")
        s += "nft -f - <<'NFT'\n" + nft_ruleset(fab, gw_name) + "NFT\n"
        s += _eip_conntrack_flush(fab, gw_name)
        out[gw_name] = s
    return out


def _eip_conntrack_flush(fab: Fabric, gw_name: str) -> str:
    """Moving an elastic IP changes the NAT rule, but conntrack keeps translating flows
    that already exist to the old server (for UDP until the entry times out: 300 s here).
    Measured before this fix: after a move, an active flow to the elastic IP never reached
    the new server. The gateway remembers the last applied mapping; entries of elastic IPs
    whose mapping changed or that were removed are deleted, nothing else is touched."""
    rows = [f"{e.public} {e.private} {v.transit.vlan}" for v in fab.vpcs
            if v.transit and v.transit.gateway == gw_name for e in v.eips]
    return (
        "mkdir -p /run/fabricctl && touch /run/fabricctl/eips\n"
        "cat > /run/fabricctl/eips.new <<'EIPS'\n" + "".join(r + "\n" for r in rows) + "EIPS\n"
        "grep -vxF -f /run/fabricctl/eips.new /run/fabricctl/eips | while read -r pub priv zone; do\n"
        "  conntrack -D -w \"$zone\" --orig-dst \"$pub\" >/dev/null 2>&1 || true\n"
        "  conntrack -D -w \"$zone\" --reply-dst \"$pub\" >/dev/null 2>&1 || true\n"
        "done\n"
        "mv /run/fabricctl/eips.new /run/fabricctl/eips\n"
    )


RFC4787_UDP_TIMEOUT_S = 300  # REQ-5: at least 120 s; 300 s (5 minutes) recommended


def nft_ruleset(fab: Fabric, gw_name: str) -> str:
    """The gateway's whole nftables table, replaced atomically on every apply."""
    gw = fab.inventory.gateways[gw_name]
    vpcs = [v for v in fab.vpcs if v.transit and v.transit.gateway == gw_name]
    zone, dnat, snat = [], [], []
    for v in vpcs:
        z, ifc = v.transit.vlan, f"eth1.{v.transit.vlan}"
        zone.append(f'    iifname "{ifc}" ct zone set {z}')
        if not (v.internet and gw.uplink):
            continue
        up = gw.uplink.dev
        publics = [str(e.public) for e in v.eips] + ([str(v.snat)] if v.snat else [])
        zone.append(f'    iifname "{up}" ip daddr {{ {", ".join(publics)} }} ct zone set {z} meta mark set {z}')
        hairpin_default = v.snat or v.transit.gateway_ip
        for e in v.eips:
            # from outside, or from inside the same VPC (hairpinning); other VPCs reach an
            # elastic IP the long way, through the uplink, like any internet client
            dnat.append(f'    iifname {{ "{up}", "{ifc}" }} ip daddr {e.public} dnat to {e.private}')
            snat.append(f'    ct zone {z} oifname "{up}" ip saddr {e.private} snat to {e.public}')
            snat.append(f'    ct zone {z} oifname "{ifc}" ct status dnat ip saddr {e.private} snat to {e.public}')
        if v.snat:
            snat.append(f'    ct zone {z} oifname "{up}" snat to {v.snat}')
        if v.eips:
            snat.append(f'    ct zone {z} oifname "{ifc}" ct status dnat snat to {hairpin_default}')
    lines = ["table ip fabricctl", "delete table ip fabricctl", "table ip fabricctl {",
             "  chain zone {", "    type filter hook prerouting priority raw; policy accept;", *zone, "  }"]
    if gw.uplink:
        # Nothing that arrives from the internet goes back out to it. Without this, a probe
        # to a SNAT address (which has no inbound mapping) would loop between the gateway
        # and its upstream until the TTL runs out.
        lines += ["  chain forward {", "    type filter hook forward priority filter; policy accept;",
                  f'    iifname "{gw.uplink.dev}" oifname "{gw.uplink.dev}" drop', "  }"]
    if dnat:
        lines += ["  chain dst_nat {", "    type nat hook prerouting priority dstnat; policy accept;", *dnat, "  }"]
    if snat:
        lines += ["  chain src_nat {", "    type nat hook postrouting priority srcnat; policy accept;", *snat, "  }"]
    lines.append("}")
    return "\n".join(lines) + "\n"
