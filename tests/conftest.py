from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from fabricctl.model import Inventory, Tenants, load_inventory
from fabricctl.resolve import resolve

ROOT = Path(__file__).resolve().parent.parent
EMPTY_LOCK = {"l3vni": {}, "vlan": {}}


@pytest.fixture
def inv() -> Inventory:
    return load_inventory(ROOT / "intent/inventory.yaml")


def tenants(data: dict) -> Tenants:
    return Tenants.model_validate(data)


def vpc(name, cidr, *vnets, **kw):
    return {"name": name, "cidr": cidr, "vnets": list(vnets), **kw}


def vnet(name, subnet, servers, **kw):
    return {"name": name, "subnet": subnet, "servers": servers, **kw}


@pytest.fixture
def good() -> dict:
    """A small valid intent: two tenants, one V-Net each, on different leaves."""
    return copy.deepcopy({
        "vpcs": [
            vpc("red", "10.1.0.0/16", vnet("red-1", "10.1.1.0/24", {"host1": "10.1.1.10"})),
            vpc("blue", "10.2.0.0/16", vnet("blue-1", "10.2.1.0/24", {"host3": "10.2.1.10"})),
        ],
        "peerings": [],
    })


def build(inv, data, lock=None):
    return resolve(inv, tenants(data), copy.deepcopy(lock or EMPTY_LOCK))


def load_yaml(p: Path):
    return yaml.safe_load(p.read_text())
