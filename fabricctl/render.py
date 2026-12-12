"""Render the resolved fabric into device configuration.

- Leaves: SR Linux flat CLI lines (Jinja2), pushed over gNMI.
- Servers and SoftGates: idempotent shell scripts, run with `docker exec`. On a real
  server this is the OS or cloud-init's job, so these lines are not counted as
  switch configuration.
"""

from __future__ import annotations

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


def owned_paths(fab: Fabric, leaf: str, live_instances: list[str] = ()) -> list[str]:
    """gNMI paths fabricctl owns on a leaf. apply deletes all of them and re-adds the
    desired config in the same transaction, which gives replace semantics: whatever is
    not in the intent any more disappears, and unchanged config is not disturbed."""
    inv = fab.inventory
    ports = sorted(
        {s.port for s in inv.servers.values() if s.leaf == leaf}
        | {g.port for g in inv.gateways.values() if g.leaf == leaf}
    )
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
for l in $(ip -o link show | awk -F': ' '{{print $2}}' | cut -d@ -f1 | grep '^eth1\\.'); do
  case " {keep} " in *" $l "*) ;; *) ip link del "$l" ;; esac
done
"""

_VLAN_IF = """\
ip link show {dev} >/dev/null 2>&1 || ip link add link eth1 name {dev} type vlan id {vlan}
ip -4 -o addr show dev {dev} | grep -q " {addr} " || {{ ip addr flush dev {dev}; ip addr add {addr} dev {dev}; }}
ip link set {dev} up
"""


def server_scripts(fab: Fabric) -> dict[str, str]:
    """One script per inventory server. Unclaimed servers get their tenant VLANs removed."""
    host_route = fab.inventory.fabric.host_route
    out = {name: "set -e\n" + _LINK_CLEANUP.format(keep="") for name in fab.inventory.servers}
    for name, _vpc, vn, att in fab.servers():
        dev = f"eth1.{vn.vlan}"
        out[name] = (
            "set -e\n"
            + _LINK_CLEANUP.format(keep=dev)
            + _VLAN_IF.format(dev=dev, vlan=vn.vlan, addr=f"{att.ip}/{vn.subnet.prefixlen}")
            + f"ip route replace {host_route} via {vn.gateway}\n"
        )
    return out


def gateway_scripts(fab: Fabric) -> dict[str, str]:
    """One script per gateway: a VLAN and /31 per attached VPC, and a route to each VPC's
    CIDR via that VPC's leaf. Forwarding between attached VPCs is the peering."""
    out = {}
    for gw in fab.inventory.gateways:
        transits = [v for v in fab.vpcs if v.transit and v.transit.gateway == gw]
        keep = " ".join(f"eth1.{v.transit.vlan}" for v in transits)
        s = "set -e\nsysctl -qw net.ipv4.ip_forward=1\n" + _LINK_CLEANUP.format(keep=keep)
        for v in transits:
            t = v.transit
            s += _VLAN_IF.format(dev=f"eth1.{t.vlan}", vlan=t.vlan, addr=f"{t.gateway_ip}/31")
            s += f"ip route replace {v.cidr} via {t.leaf_ip}\n"
        out[gw] = s
    return out
