# evpn-lab — a multi-tenant AI-cloud fabric, built by hand, then automated

A hands-on EVPN/VXLAN data center fabric built with [containerlab](https://containerlab.dev)
and Nokia SR Linux. It grows milestone by milestone from a hand-configured fabric into an
automated, multi-tenant fabric modeled on how GPU clouds isolate and onboard tenants.

**What it demonstrates**
- Data center fabric design: eBGP underlay (RFC 7938), iBGP EVPN overlay with route reflectors, VXLAN, ECMP.
- Hard multi-tenancy: per-tenant VPCs (VRF + L3VNI), overlapping tenant IPs, EVPN Type-5, VPC peering through a gateway.
- Intent-based automation: `fabricctl` (Python, pydantic, Jinja2, gNMI) turns a 10-line tenant file into 50 lines of switch config, pushed in one transaction per switch; 9 classes of configuration mistakes rejected before they reach a switch, and 0 packets lost by existing tenants across 20 add/remove cycles.
- Proof over claims: every milestone ships `make verify` (46 checks today, including a tenant isolation matrix generated from intent), a golden test that reproduces the hand-built config line for line, and "break it on purpose" experiments.
- Field-engineering habits: root-causing a silent config-load failure; proving with packet captures that a route-leaking peering design dropped traffic despite a correct control plane (root cause not found), then switching to a gateway design and documenting both.

```
        spine1 (RR)             spine2 (RR)                    VPC        L3VNI   V-Nets
              │  ╲            ╱  │                             vpc-acme   50001   10.10.1.0/24, 10.10.2.0/24
              │   ╲──────────╱   │                             vpc-globex 50002   10.10.1.0/24, 10.10.2.0/24  ← same IPs
              │   ╱──────────╲   │                             vpc-shared 50099   10.99.0.0/24
        leaf1               leaf2
       │     │            │     │     │       │
     host1 host2        host3 host4 host5  softgate1
     acme  globex       acme  globex shared  (acme <-> shared peering)
```

## Quick start

Requirements: Docker (Docker Desktop with WSL integration, or native Docker on Linux), ~8 GB RAM, `make`, [uv](https://docs.astral.sh/uv/).

```bash
make deploy    # start 4 SR Linux switches + 8 Linux containers, then push tenants with fabricctl (~1 min)
make verify    # underlay, overlay, VPC route tables, tenant isolation matrix (~1-2 min on fresh deploy)
make test      # fabricctl unit + golden tests (no lab needed)
make cli NODE=leaf1
make destroy
```

containerlab itself runs in a container ([`scripts/clab`](scripts/clab)), so nothing
needs to be installed on the host besides Docker.

## Milestones

| # | Topic | Status |
|---|---|---|
| 1 | [L2 EVPN/VXLAN over an eBGP fabric](docs/milestone-1.md): eBGP underlay (RFC 7938) with ECMP, iBGP EVPN overlay via spine route reflectors, VLAN→VNI L2 segment, automated verification, failure experiments | ✅ |
| 2 | [L3 multi-tenancy (VPCs)](docs/milestone-2.md): VRF + L3VNI per tenant, EVPN Type-5, overlapping IPs, VPC peering via a Linux gateway, isolation matrix | ✅ |
| 3 | [Abstraction & automation (`fabricctl`)](docs/milestone-3.md): tenant YAML intent → validation + ID allocation → generated config (146/146 lines identical to the hand-built M2) → one gNMI transaction per leaf → intent-derived verification; hitless for existing tenants (0 of 16,800 probe packets lost) | ✅ |
| 4 | **AI fabric**: rail-optimized GPU backend (east-west), frontend with SoftGate NAT / elastic IPs (north-south), server-cluster templates | planned |
| 5 | **Solutions-architect package**: discovery questionnaire, HLD, PoC plan, ROI one-pager, product feedback | planned |

See the [roadmap](docs/roadmap.md) for the business question behind each milestone.
`git checkout m1` (or `m2`, ...) gives the exact state at the end of that milestone.

Each milestone doc follows the same structure: **Concepts → Design decisions →
Walkthrough → Expected output → Break it on purpose → Talking points**.

## Design at a glance

| | |
|---|---|
| Underlay | eBGP, spines AS65100, leaves AS65101/65102, /31 links, only /32 loopbacks advertised |
| Overlay | iBGP AS65000 (`local-as`), spines as EVPN route reflectors |
| Tenants (M2) | One `ip-vrf` per VPC, L3VNI `500xx`, RT `target:65000:<L3VNI>`, V-Net = mac-vrf + IRB gateway, Type-5 routes |
| Peering (M2) | softgate1 (Linux) with one VLAN per VPC; static routes exported as Type-5 |
| Automation (M3) | `fabricctl`: intent in `intent/`, IDs in `fabric.lock.yaml`, gNMI Set (CLI origin) per leaf, JSON-RPC for `plan` |
| Data plane | VXLAN, VTEP = leaf loopback |
| Platform | Nokia SR Linux 26.7.2, containerlab 0.83.0 |

## Repository layout

```
topology/evpn-lab.clab.yml   containerlab topology
configs/<node>.cfg           SR Linux startup config: underlay only (tenants come from fabricctl)
intent/                      inventory.yaml, tenants/*.yaml, fabric.lock.yaml
fabricctl/                   the intent tool (model, allocation, Jinja2 templates, gNMI, verify)
tests/                       pytest: validation, allocation, golden (vs M2), lab end-to-end
examples/                    a new tenant (initech) used in the walkthrough and metrics
scripts/metrics.py           make metrics: the numbers quoted in the docs
scripts/clab                 containerlab-in-a-container wrapper
scripts/verify.sh            layered fabric checks
docs/milestone-N.md          learning walkthrough per milestone
Makefile                     deploy / destroy / redeploy / verify / plan / apply / test / metrics / cli
```
