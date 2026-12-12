"""Milestone 4: GPU server clusters (rail-optimized backend) and internet access through
the SoftGate (SNAT, elastic IPs). As in milestone 3, each validation rule is a mistake
that, made by hand, gives a broken or leaking tenant with no error from the switch."""

from __future__ import annotations

import copy

import pytest

from fabricctl.model import IntentError
from fabricctl.render import gateway_scripts, nft_ruleset, render_all, server_scripts

from .conftest import EMPTY_LOCK, build, vnet, vpc

LOCK = {**EMPTY_LOCK, "host": {}, "public": {}}


def cluster(name="train", servers=("gpu1", "gpu2"), cidr="172.16.0.0/16", **kw):
    return {"name": name, "tenant": "acme", "template": "gpu-2rail", "cidr": cidr, "servers": list(servers), **kw}


def errors_of(inv, data, lock=None) -> str:
    with pytest.raises(IntentError) as e:
        build(inv, data, lock or LOCK)
    return "\n".join(e.value.errors)


@pytest.fixture
def web():
    """acme-like VPC with internet access and one elastic IP."""
    return {
        "vpcs": [vpc("web", "10.10.0.0/16",
                     vnet("web-1", "10.10.1.0/24", {"host1": "10.10.1.11"}),
                     vnet("web-2", "10.10.2.0/24", {"host3": "10.10.2.11"}),
                     internet={"gateway": "softgate1", "elastic_ips": [{"name": "web-ip", "server": "host1"}]})],
    }


# ---- server clusters ---------------------------------------------------------------------


def test_cluster_expands_to_one_vnet_per_rail(inv):
    fab, lock = build(inv, {"clusters": [cluster()]}, LOCK)
    (v,) = fab.vpcs
    assert v.cluster == "train" and v.leaves == ["rail1", "rail2"]
    r1, r2 = v.vnets
    assert (r1.name, str(r1.subnet), r1.leaf, str(r1.gateway)) == ("train-rail1", "172.16.1.0/24", "rail1", "172.16.1.1")
    assert (r2.name, str(r2.subnet), r2.leaf) == ("train-rail2", "172.16.2.0/24", "rail2")
    assert [(a.label, str(a.ip)) for a in r2.attachments] == [("gpu1/eth2", "172.16.2.11"), ("gpu2/eth2", "172.16.2.12")]
    assert lock["host"] == {"train/gpu1": 11, "train/gpu2": 12}


def test_cluster_only_touches_rail_leaves(inv):
    fab, _ = build(inv, {"clusters": [cluster()]}, LOCK)
    cfg = render_all(fab)
    assert cfg["leaf1"] == [] and cfg["leaf2"] == []
    assert len(cfg["rail1"]) == len(cfg["rail2"]) > 0


def test_unknown_template(inv):
    assert "unknown template gpu-8rail" in errors_of(inv, {"clusters": [cluster(template="gpu-8rail")]})


def test_miscabled_server_is_rejected(inv):
    """The rail-optimized rule: NIC 1 of every server on rail 1. A server whose cables
    are swapped would put rail-1 traffic on rail 2 and through the spines."""
    bad = copy.deepcopy(inv)
    n = bad.servers["gpu2"].nics
    n["eth1"], n["eth2"] = n["eth2"], n["eth1"]
    msg = errors_of(bad, {"clusters": [cluster()]})
    assert "rail 1 (eth1) is not on one leaf (gpu1 on rail1, gpu2 on rail2)" in msg


def test_server_without_the_template_nics(inv):
    assert "server host1 has no NIC eth2" in errors_of(inv, {"clusters": [cluster(servers=["gpu1", "host1"])]})


def test_gpu_in_two_clusters(inv):
    data = {"clusters": [cluster("a", ["gpu1", "gpu2"]), cluster("b", ["gpu2", "gpu3"], cidr="172.17.0.0/16")]}
    assert "server gpu2/eth1 (ethernet-1/2) is claimed by more than one V-Net: ['a-rail1', 'b-rail1']" in errors_of(inv, data)


def test_cluster_cidr_too_small(inv):
    assert "too small for 2 rails" in errors_of(inv, {"clusters": [cluster(cidr="172.16.0.0/24")]})


def test_adding_a_server_does_not_renumber_the_others(inv):
    _, lock = build(inv, {"clusters": [cluster(servers=["gpu2", "gpu3"])]}, LOCK)
    fab, lock2 = build(inv, {"clusters": [cluster(servers=["gpu1", "gpu2", "gpu3"])]}, lock)
    ips = {a.label: str(a.ip) for a in fab.vpcs[0].vnets[0].attachments}
    assert ips == {"gpu2/eth1": "172.16.1.11", "gpu3/eth1": "172.16.1.12", "gpu1/eth1": "172.16.1.13"}


def test_gpu_server_routes_by_source(inv):
    """Multi-NIC servers: rail-1 traffic must leave through the rail-1 NIC even to a
    rail-2 address (one routing table per NIC)."""
    fab, _ = build(inv, {"clusters": [cluster()]}, LOCK)
    s = server_scripts(fab)["gpu1"]
    vlan1 = fab.vpcs[0].vnets[0].vlan
    assert f"ip rule add pref 100 from 172.16.1.11 table {vlan1}" in s
    assert f"ip route replace 172.16.0.0/16 via 172.16.1.1 dev eth1.{vlan1} table {vlan1}" in s


# ---- internet access: SNAT and elastic IPs ------------------------------------------------


def test_internet_allocates_snat_and_elastic_ip(inv, web):
    fab, lock = build(inv, web, LOCK)
    v = fab.vpcs[0]
    assert str(v.snat) == "203.0.113.10"
    assert [(e.name, str(e.public), e.server, str(e.private)) for e in v.eips] == [
        ("web-ip", "203.0.113.11", "host1", "10.10.1.11")]
    assert lock["public"] == {"snat:web": 10, "eip:web-ip": 11}
    assert "0.0.0.0/0" in [str(r) for r in v.transit.routes]


def test_elastic_ip_keeps_its_address_when_moved(inv, web):
    _, lock = build(inv, web, LOCK)
    web["vpcs"][0]["internet"]["elastic_ips"][0]["server"] = "host3"
    fab, _ = build(inv, web, lock)
    (e,) = fab.vpcs[0].eips
    assert (str(e.public), e.server, str(e.private)) == ("203.0.113.11", "host3", "10.10.2.11")


def test_deleted_elastic_ip_is_not_handed_out_again(inv, web):
    _, lock = build(inv, web, LOCK)
    web["vpcs"][0]["internet"]["elastic_ips"] = [{"name": "other", "server": "host3"}]
    fab, _ = build(inv, web, lock)
    assert str(fab.vpcs[0].eips[0].public) == "203.0.113.12"


def test_elastic_ip_for_a_server_outside_the_vpc(inv, web):
    web["vpcs"][0]["internet"]["elastic_ips"][0]["server"] = "host2"
    assert "elastic IP web-ip: server host2 is not in VPC web" in errors_of(inv, web)


def test_two_elastic_ips_on_one_server(inv, web):
    web["vpcs"][0]["internet"]["elastic_ips"].append({"name": "web-ip2", "server": "host1"})
    assert "server host1 has more than one elastic IP" in errors_of(inv, web)


def test_internet_through_a_gateway_without_uplink(inv, web):
    bad = copy.deepcopy(inv)
    bad.gateways["softgate1"].uplink = None
    assert "gateway softgate1 has no internet uplink" in errors_of(bad, web)


def test_overlapping_vpcs_get_separate_nat_state(inv, web):
    """acme and globex use the same private addresses. Each gets its own VRF, conntrack
    zone and public SNAT address on the gateway, so their NAT state can't collide."""
    web["vpcs"].append(vpc("web2", "10.10.0.0/16", vnet("web2-1", "10.10.1.0/24", {"host2": "10.10.1.11"}),
                           internet={"gateway": "softgate1"}))
    fab, _ = build(inv, web, LOCK)
    a, b = fab.vpcs
    nft = nft_ruleset(fab, "softgate1")
    assert a.transit.vlan != b.transit.vlan and a.snat != b.snat
    for v in (a, b):
        assert f'iifname "eth1.{v.transit.vlan}" ct zone set {v.transit.vlan}' in nft
        assert f'ct zone {v.transit.vlan} oifname "eth2" snat to {v.snat}' in nft
    assert 'iifname "eth2" oifname "eth2" drop' in nft
    s = gateway_scripts(fab)["softgate1"]
    assert f"ip link add vrf-web type vrf table {a.transit.vlan}" in s
    assert f"ip link add vrf-web2 type vrf table {b.transit.vlan}" in s


def test_udp_mapping_timeout_meets_rfc4787(inv, web):
    """RFC 4787 REQ-5: a UDP mapping must not expire in less than 2 minutes."""
    fab, _ = build(inv, web, LOCK)
    assert "nf_conntrack_udp_timeout=300" in gateway_scripts(fab)["softgate1"]


def test_moved_elastic_ip_flushes_only_its_own_conntrack_entries(inv, web):
    """Without this, existing flows keep going to the old server after a move."""
    fab, _ = build(inv, web, LOCK)
    s = gateway_scripts(fab)["softgate1"]
    zone = fab.vpcs[0].transit.vlan
    assert f"203.0.113.11 10.10.1.11 {zone}\n" in s  # the mapping the gateway remembers
    assert 'conntrack -D -w "$zone" --orig-dst "$pub"' in s
    assert "grep -vxF -f /run/fabricctl/eips.new /run/fabricctl/eips" in s
