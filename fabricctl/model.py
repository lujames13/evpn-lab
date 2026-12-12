"""Intent schema (what people write) and the resolved fabric model (what gets rendered).

Two kinds of input:
  - inventory.yaml: leaves, servers and gateways, i.e. what is cabled where.
  - tenants/*.yaml: VPCs, V-Nets and peerings, i.e. what customers asked for.

People never write route targets, RDs, VXLAN interfaces, IRB indices, mac-vrf names or
transit addresses. Those are derived (see resolve()), so they can't be mistyped.
Unknown keys are rejected (extra="forbid"): a `route_target:` line is an error, not a
silent no-op.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

NAME = r"^[a-z][a-z0-9-]{0,30}$"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- inventory


class FabricSettings(Strict):
    rt_asn: int
    ecmp: int = 2
    l3vni_pool: tuple[int, int]
    vlan_pool: tuple[int, int]
    transit_vlan_base: int = 1000
    transit_supernet: ipaddress.IPv4Network
    host_route: ipaddress.IPv4Network


class Leaf(Strict):
    gnmi: str
    jsonrpc: str


class Server(Strict):
    leaf: str
    port: str


class Gateway(Strict):
    kind: str
    leaf: str
    port: str


class Inventory(Strict):
    fabric: FabricSettings
    leaves: dict[str, Leaf]
    servers: dict[str, Server]
    gateways: dict[str, Gateway] = {}


# --------------------------------------------------------------------------- tenant intent


class VNet(Strict):
    name: str = Field(pattern=NAME)
    subnet: ipaddress.IPv4Network
    vlan: int | None = None
    servers: dict[str, ipaddress.IPv4Address] = {}


class Vpc(Strict):
    name: str = Field(pattern=NAME)
    description: str | None = None
    cidr: ipaddress.IPv4Network
    l3vni: int | None = None
    vnets: list[VNet] = Field(min_length=1)


class Peering(Strict):
    vpcs: tuple[str, str]
    gateway: str


class Tenants(Strict):
    vpcs: list[Vpc] = []
    peerings: list[Peering] = []


class IntentError(Exception):
    """One or more problems in the intent. .errors holds one readable line per problem."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("\n".join(errors))


def _load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text()) or {}


def _parse(model, data, where: str):
    try:
        return model.model_validate(data)
    except ValidationError as e:
        raise IntentError(
            [f"{where}: {'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()]
        ) from None


def load_inventory(path: Path) -> Inventory:
    return _parse(Inventory, _load_yaml(path), str(path))


def load_tenants(paths: list[Path]) -> Tenants:
    """Merge every tenant file (a directory means all *.yaml in it, sorted)."""
    files: list[Path] = []
    for p in paths:
        files += sorted(p.glob("*.yaml")) if p.is_dir() else [p]
    merged = Tenants()
    for f in files:
        t = _parse(Tenants, _load_yaml(f), str(f))
        merged.vpcs += t.vpcs
        merged.peerings += t.peerings
    return merged


# --------------------------------------------------------------------------- resolved model


@dataclass
class Attachment:
    server: str
    port: str
    ip: ipaddress.IPv4Address


@dataclass
class RVNet:
    name: str
    vpc: str
    subnet: ipaddress.IPv4Network
    gateway: ipaddress.IPv4Address
    vlan: int
    leaf: str
    attachments: list[Attachment]

    @property
    def mac_vrf(self) -> str:
        return f"vnet-{self.name}"


@dataclass
class Transit:
    """A VPC's routed link to a peering gateway: one VLAN, one /31."""

    gateway: str
    kind: str
    leaf: str
    port: str
    vlan: int
    leaf_ip: ipaddress.IPv4Address
    gateway_ip: ipaddress.IPv4Address
    routes: list[ipaddress.IPv4Network]  # peer VPC CIDRs, reached through the gateway


@dataclass
class RVpc:
    name: str
    label: str
    cidr: ipaddress.IPv4Network
    l3vni: int
    rt: str
    vnets: list[RVNet]
    peers: list[str] = field(default_factory=list)
    transit: Transit | None = None

    @property
    def ip_vrf(self) -> str:
        return f"vpc-{self.name}"

    @property
    def leaves(self) -> list[str]:
        ls = {v.leaf for v in self.vnets}
        if self.transit:
            ls.add(self.transit.leaf)
        return sorted(ls)


@dataclass
class Fabric:
    inventory: Inventory
    vpcs: list[RVpc]

    def vpc(self, name: str) -> RVpc:
        return next(v for v in self.vpcs if v.name == name)

    def allowed(self, a: str, b: str) -> bool:
        """Should VPC a reach VPC b? Same VPC or directly peered."""
        return a == b or b in self.vpc(a).peers

    def servers(self) -> list[tuple[str, RVpc, RVNet, Attachment]]:
        return [
            (att.server, vpc, vn, att)
            for vpc in self.vpcs
            for vn in vpc.vnets
            for att in vn.attachments
        ]
