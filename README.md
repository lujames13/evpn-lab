# evpn-lab

A hands-on EVPN/VXLAN data center fabric lab built with [containerlab](https://containerlab.dev)
and Nokia SR Linux, growing milestone by milestone from a hand-configured fabric to an
automated, multi-tenant one modeled on how AI/GPU cloud networks are built.

```
        spine1 (AS65100, RR)      spine2 (AS65100, RR)
              │      ╲          ╱      │
              │       ╲────────╱       │
              │       ╱────────╲       │
              │      ╱          ╲      │
        leaf1 (AS65101)           leaf2 (AS65102)
         VTEP 10.0.1.1             VTEP 10.0.1.2
          │      │                  │      │
        host1  host2              host3  host4      ← one L2 segment: VLAN 10 ↔ VNI 10010
```

## Quick start

Requirements: Docker (Docker Desktop with WSL integration, or native Docker on Linux), ~8 GB RAM, `make`.

```bash
make deploy    # start 4 SR Linux switches + 4 Linux hosts (~1 min)
make verify    # check underlay, overlay, EVPN and data plane (~1-2 min on fresh deploy)
make cli NODE=leaf1
make destroy
```

containerlab itself runs in a container ([`scripts/clab`](scripts/clab)), so nothing
needs to be installed on the host besides Docker.

## Milestones

| # | Topic | Status |
|---|---|---|
| 1 | [L2 EVPN/VXLAN over an eBGP fabric](docs/milestone-1.md): eBGP underlay (RFC 7938) with ECMP, iBGP EVPN overlay via spine route reflectors, VLAN→VNI L2 segment, automated verification, failure experiments | ✅ |
| 2 | **Automation**: YAML intent → generated config → push & verify over gNMI, pytest fabric tests | planned |
| 3 | **L3 multi-tenancy**: per-tenant VRFs, symmetric IRB, EVPN Type-5. Two isolated "GPU tenants" | planned |
| 4 | **Multi-vendor & AI fabric**: FRR/SONiC leaf interop, notes on rail-optimized GPU fabrics, RoCEv2, ECMP & elephant flows | planned |

Each milestone doc follows the same structure: **Concepts → Design decisions →
Walkthrough → Expected output → Break it on purpose → Talking points**.

## Design at a glance

| | |
|---|---|
| Underlay | eBGP, spines AS65100, leaves AS65101/65102, /31 links, only /32 loopbacks advertised |
| Overlay | iBGP AS65000 (`local-as`), spines as EVPN route reflectors |
| Data plane | VXLAN, VTEP = leaf loopback, VNI 10010, RT `target:65000:10010` |
| Platform | Nokia SR Linux 26.7.2, containerlab 0.83.0 |

## Repository layout

```
topology/evpn-lab.clab.yml   containerlab topology
configs/<node>.cfg           SR Linux startup config (hand-written in M1)
scripts/clab                 containerlab-in-a-container wrapper
scripts/verify.sh            layered fabric checks
docs/milestone-N.md          learning walkthrough per milestone
Makefile                     deploy / destroy / redeploy / verify / cli
```
