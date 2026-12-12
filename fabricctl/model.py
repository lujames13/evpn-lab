"""Intent schema (what people write) and the resolved fabric model (what gets rendered).

Two kinds of input:
  - inventory.yaml: leaves, servers, gateways and server-cluster templates, i.e. what is
    cabled where and what kinds of servers exist.
  - tenants/*.yaml: VPCs, V-Nets, peerings, internet access (SNAT, elastic IPs) and GPU
    server clusters, i.e. what customers asked for.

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
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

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
    host_routes: list[ipaddress.IPv4Network]
    public_pool: ipaddress.IPv4Network | None = None  # elastic IPs and per-VPC SNAT addresses


class Leaf(Strict):
    gnmi: str
    jsonrpc: str
    role: str = "frontend"  # frontend | rail


class Nic(Strict):
    leaf: str
    port: str


class Server(Strict):
    """A server with one tenant-facing NIC (leaf + port, Linux name eth1) or several
    (nics: {eth1: {leaf, port}, eth2: ...}), e.g. a GPU server with one NIC per rail."""

    leaf: str | None = None
    port: str | None = None
    nics: dict[str, Nic] = {}

    @model_validator(mode="after")
    def _one_form(self):
        if bool(self.leaf and self.port) == bool(self.nics):
            raise ValueError("give either leaf + port, or nics")
        if not self.nics:
            self.nics = {"eth1": Nic(leaf=self.leaf, port=self.port)}
        return self


class Uplink(Strict):
    dev: str
    address: ipaddress.IPv4Interface
    next_hop: ipaddress.IPv4Address
    test_node: str | None = None  # lab container on the far side, used by verify


class Gateway(Strict):
    kind: str
    leaf: str
    port: str
    uplink: Uplink | None = None  # internet side, needed for SNAT and elastic IPs


class ClusterTemplate(Strict):
    """A kind of GPU server: which NIC is cabled to which rail (rail i = rails[i-1])."""

    description: str | None = None
    rails: list[str] = Field(min_length=1)


class Inventory(Strict):
    fabric: FabricSettings
    leaves: dict[str, Leaf]
    servers: dict[str, Server]
    gateways: dict[str, Gateway] = {}
    templates: dict[str, ClusterTemplate] = {}


# --------------------------------------------------------------------------- tenant intent


class VNet(Strict):
    name: str = Field(pattern=NAME)
    subnet: ipaddress.IPv4Network
    vlan: int | None = None
    servers: dict[str, ipaddress.IPv4Address] = {}


class ElasticIp(Strict):
    """A public address that belongs to the VPC, not to a server: moving it to another
    server keeps the address (it is allocated once and kept in fabric.lock.yaml)."""

    name: str = Field(pattern=NAME)
    server: str


class Internet(Strict):
    gateway: str
    snat: bool = True  # outbound for every server, behind one public address per VPC
    elastic_ips: list[ElasticIp] = []


class Vpc(Strict):
    name: str = Field(pattern=NAME)
    description: str | None = None
    cidr: ipaddress.IPv4Network
    l3vni: int | None = None
    vnets: list[VNet] = Field(min_length=1)
    internet: Internet | None = None


class Peering(Strict):
    vpcs: tuple[str, str]
    gateway: str


class Cluster(Strict):
    """A GPU server cluster (backend network). Expands to one VPC with one V-Net per rail;
    NIC i of every server joins the rail-i V-Net. Addresses are derived: rail i gets the
    i-th /24 of cidr, each server a host number kept in fabric.lock.yaml."""

    name: str = Field(pattern=NAME)
    tenant: str
    template: str
    cidr: ipaddress.IPv4Network
    servers: list[str] = Field(min_length=1)
    l3vni: int | None = None


class Tenants(Strict):
    vpcs: list[Vpc] = []
    peerings: list[Peering] = []
    clusters: list[Cluster] = []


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
        merged.clusters += t.clusters
    return merged


# --------------------------------------------------------------------------- resolved model


@dataclass
class Attachment:
    server: str
    nic: str  # Linux interface on the server (eth1, eth2, ...)
    port: str  # leaf port it is cabled to
    ip: ipaddress.IPv4Address
    multi_nic: bool = False

    @property
    def label(self) -> str:
        return f"{self.server}/{self.nic}" if self.multi_nic else self.server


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
class REip:
    name: str
    public: ipaddress.IPv4Address
    server: str
    private: ipaddress.IPv4Address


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
    cluster: str | None = None  # set when the VPC is a GPU cluster backend
    snat: ipaddress.IPv4Address | None = None  # public address for outbound SNAT
    eips: list[REip] = field(default_factory=list)
    uplink: Uplink | None = None  # the gateway's internet side, if this VPC uses it

    @property
    def internet(self) -> bool:
        return self.snat is not None or bool(self.eips)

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
