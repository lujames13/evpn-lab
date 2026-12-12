"""Validation and allocation. Each rule here is a mistake that, by hand, produces a
broken or leaking tenant with no error from the switch."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from fabricctl.model import IntentError, Tenants

from .conftest import build, vnet, vpc


def errors_of(inv, data, lock=None) -> str:
    with pytest.raises(IntentError) as e:
        build(inv, data, lock)
    return "\n".join(e.value.errors)


def test_good_intent_resolves(inv, good):
    fab, lock = build(inv, good)
    assert [v.l3vni for v in fab.vpcs] == [50001, 50002]
    assert [v.rt for v in fab.vpcs] == ["target:65000:50001", "target:65000:50002"]
    assert lock["vlan"] == {"red-1": 100, "blue-1": 101}


# ---- the seven agreed validation rules -------------------------------------------------


def test_duplicate_l3vni(inv, good):
    good["vpcs"][0]["l3vni"] = 50010
    good["vpcs"][1]["l3vni"] = 50010
    assert "L3VNI 50010 is used more than once" in errors_of(inv, good)


def test_duplicate_vlan(inv, good):
    good["vpcs"][0]["vnets"][0]["vlan"] = 300
    good["vpcs"][1]["vnets"][0]["vlan"] = 300
    assert "VLAN 300 is used more than once" in errors_of(inv, good)


def test_overlapping_subnets_in_one_vpc(inv, good):
    good["vpcs"][0]["vnets"].append(vnet("red-2", "10.1.1.128/25", {"host2": "10.1.1.130"}))
    assert "subnets 10.1.1.0/24 and 10.1.1.128/25 overlap" in errors_of(inv, good)


def test_same_subnet_in_two_vpcs_is_fine(inv, good):
    """Overlap ACROSS tenants is the whole point of VPCs (milestone 2)."""
    good["vpcs"][1]["cidr"] = "10.1.0.0/16"
    good["vpcs"][1]["vnets"][0]["subnet"] = "10.1.1.0/24"
    good["vpcs"][1]["vnets"][0]["servers"] = {"host3": "10.1.1.10"}
    build(inv, good)


def test_server_port_claimed_twice(inv, good):
    good["vpcs"][1]["vnets"][0]["servers"] = {"host1": "10.2.1.10"}
    assert "server host1 (ethernet-1/1) is claimed by more than one V-Net" in errors_of(inv, good)


def test_unknown_server(inv, good):
    good["vpcs"][0]["vnets"][0]["servers"] = {"host99": "10.1.1.10"}
    assert "unknown server host99" in errors_of(inv, good)


def test_unknown_gateway_and_vpc_in_peering(inv, good):
    good["peerings"] = [{"vpcs": ["red", "green"], "gateway": "softgate9"}]
    errs = errors_of(inv, good)
    assert "unknown VPC green" in errs and "unknown gateway softgate9" in errs


def test_peering_overlapping_vpcs_needs_nat(inv, good):
    good["vpcs"][1]["cidr"] = "10.1.0.0/16"
    good["vpcs"][1]["vnets"][0]["subnet"] = "10.1.2.0/24"
    good["vpcs"][1]["vnets"][0]["servers"] = {"host3": "10.1.2.10"}
    good["peerings"] = [{"vpcs": ["red", "blue"], "gateway": "softgate1"}]
    assert "only be connected through NAT" in errors_of(inv, good)


def test_vnet_spanning_two_leaves(inv, good):
    good["vpcs"][0]["vnets"][0]["servers"] = {"host1": "10.1.1.10", "host3": "10.1.1.11"}
    assert "spans leaves ['leaf1', 'leaf2']" in errors_of(inv, good)


# ---- the rest of the safety net --------------------------------------------------------


def test_route_target_cannot_be_written(inv, good):
    """Milestone 2, Break it #1: one wrong RT merged two tenants. In the intent there is
    no field for it, and an unknown key is an error, not ignored."""
    good["vpcs"][1]["route_target"] = "target:65000:50001"
    with pytest.raises(ValidationError, match="route_target"):
        Tenants.model_validate(good)


@pytest.mark.parametrize(
    "ip, msg",
    [("10.1.1.1", "is the gateway address"), ("10.1.1.255", "is not a host address"),
     ("10.9.9.9", "is not a host address")],
)
def test_bad_server_address(inv, good, ip, msg):
    good["vpcs"][0]["vnets"][0]["servers"] = {"host1": ip}
    assert msg in errors_of(inv, good)


def test_subnet_outside_vpc_cidr(inv, good):
    good["vpcs"][0]["vnets"][0]["subnet"] = "10.7.1.0/24"
    good["vpcs"][0]["vnets"][0]["servers"] = {"host1": "10.7.1.10"}
    assert "outside VPC red cidr" in errors_of(inv, good)


def test_all_errors_reported_at_once(inv, good):
    good["vpcs"][0]["vnets"][0]["servers"] = {"host99": "10.1.1.10"}
    good["vpcs"][1]["vnets"][0]["servers"] = {"host3": "10.2.1.1"}
    assert len(errors_of(inv, good).splitlines()) == 2


# ---- allocation and the lock -----------------------------------------------------------


def test_lock_keeps_ids_when_a_tenant_is_inserted_before(inv, good):
    _, lock = build(inv, good)
    good["vpcs"].insert(0, vpc("aaa", "10.3.0.0/16", vnet("aaa-1", "10.3.1.0/24", {"host2": "10.3.1.10"})))
    fab, lock2 = build(inv, good, lock)
    ids = {v.name: v.l3vni for v in fab.vpcs}
    assert ids == {"aaa": 50003, "red": 50001, "blue": 50002}
    assert lock2["vlan"]["aaa-1"] == 102


def test_deleted_tenant_ids_are_not_reused(inv, good):
    _, lock = build(inv, good)
    del good["vpcs"][0]  # red goes away
    good["vpcs"].append(vpc("green", "10.4.0.0/16", vnet("green-1", "10.4.1.0/24", {"host2": "10.4.1.10"})))
    fab, lock2 = build(inv, good, lock)
    assert fab.vpc("green").l3vni == 50003  # not red's 50001
    assert lock2["l3vni"]["red"] == 50001   # red keeps its entry for when it comes back


def test_pin_cannot_steal_a_locked_id(inv, good):
    _, lock = build(inv, good)
    good["vpcs"].append(vpc("green", "10.4.0.0/16", vnet("green-1", "10.4.1.0/24", {"host2": "10.4.1.10"}),
                            l3vni=50001))
    assert "already allocated to red" in errors_of(inv, good, lock)


def test_pool_bounds(inv, good):
    good["vpcs"][0]["l3vni"] = 60000
    assert "outside the pool" in errors_of(inv, good)


def test_peering_derives_transit_from_l3vni(inv):
    data = {
        "vpcs": [
            vpc("red", "10.1.0.0/16", vnet("red-1", "10.1.1.0/24", {"host3": "10.1.1.10"}), l3vni=50007),
            vpc("blue", "10.2.0.0/16", vnet("blue-1", "10.2.1.0/24", {"host5": "10.2.1.10"}), l3vni=50042),
        ],
        "peerings": [{"vpcs": ["red", "blue"], "gateway": "softgate1"}],
    }
    fab, _ = build(inv, data)
    t = fab.vpc("red").transit
    assert (t.vlan, str(t.leaf_ip), str(t.gateway_ip), t.routes) == (1007, "10.255.7.0", "10.255.7.1",
                                                                       [fab.vpc("blue").cidr])
    assert fab.allowed("red", "blue") and fab.allowed("blue", "red")
