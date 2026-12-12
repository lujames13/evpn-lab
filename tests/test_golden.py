"""The milestone 2 intent must render to exactly the configuration that was written by
hand in milestone 2 (tests/golden/, copied from git tag m2). Line order and comments
don't matter; every line must match, nothing missing, nothing extra."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from fabricctl.model import load_inventory, load_tenants
from fabricctl.render import gateway_scripts, render_all
from fabricctl.resolve import resolve

from .conftest import EMPTY_LOCK, ROOT

GOLDEN = ROOT / "tests/golden"


def handwritten_tenant_lines(leaf: str) -> Counter:
    text = (GOLDEN / f"{leaf}-m2.cfg").read_text().split("# Milestone 2", 1)[1]
    return Counter(l for l in text.splitlines() if l.startswith("set "))


def m2_tenants():
    """intent/tenants as of milestone 2: milestone 4 added internet access to acme and
    globex and the GPU clusters; without them the rendering must not change."""
    t = load_tenants([ROOT / "intent/tenants"])
    for v in t.vpcs:
        v.internet = None
    t.clusters = []
    return t


@pytest.fixture(scope="module")
def rendered():
    inv = load_inventory(ROOT / "intent/inventory.yaml")
    # empty lock: the M2 tenants pin their IDs, so the result can't depend on lock history
    fab, _ = resolve(inv, m2_tenants(), {k: dict(v) for k, v in EMPTY_LOCK.items()})
    return fab, render_all(fab)


@pytest.mark.parametrize("leaf, lines", [("leaf1", 51), ("leaf2", 95)])
def test_matches_handwritten_m2(rendered, leaf, lines):
    _, out = rendered
    want, got = handwritten_tenant_lines(leaf), Counter(out[leaf])
    assert not (want - got), f"missing vs hand-written: {sorted((want - got).elements())}"
    assert not (got - want), f"extra vs hand-written: {sorted((got - want).elements())}"
    assert sum(got.values()) == lines


def test_softgate_matches_m2_topology(rendered):
    """The M2 topology configured softgate1 with these addresses and routes; fabricctl
    must produce the same ones (since milestone 4 each VPC's routes live in its own VRF)."""
    fab, _ = rendered
    s = gateway_scripts(fab)["softgate1"]
    for frag in ["vlan id 1001", "ip addr add 10.255.1.1/31 dev eth1.1001",
                 "vlan id 1099", "ip addr add 10.255.99.1/31 dev eth1.1099",
                 "ip route replace 10.10.0.0/16 via 10.255.1.0", "ip route replace 10.99.0.0/24 via 10.255.99.0"]:
        assert frag in s


def test_quote_free_comments_in_startup_configs():
    """Milestone 2, Break it #2: a quote in a comment silently truncates an SR Linux config."""
    for f in (ROOT / "configs").glob("*.cfg"):
        bad = [l for l in f.read_text().splitlines() if l.startswith("#") and ("'" in l or '"' in l)]
        assert not bad, f"{f.name}: {bad}"
