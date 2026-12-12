# evpn-lab — a multi-tenant AI-cloud fabric, built by hand, then automated

A hands-on EVPN/VXLAN data center fabric built with [containerlab](https://containerlab.dev)
and Nokia SR Linux. It grows milestone by milestone from a hand-configured fabric into an
automated, multi-tenant fabric modeled on how GPU clouds isolate and onboard tenants.

**What it demonstrates**
- Data center fabric design: eBGP underlay (RFC 7938), iBGP EVPN overlay with route reflectors, VXLAN, ECMP.
- Hard multi-tenancy: per-tenant VPCs (VRF + L3VNI), overlapping tenant IPs, EVPN Type-5, VPC peering through a gateway.
- Intent-based automation: `fabricctl` (Python, pydantic, Jinja2, gNMI) turns a 10-line tenant file into 50 lines of switch config, pushed in one transaction per switch; 9 classes of configuration mistakes rejected before they reach a switch, and 0 packets lost by existing tenants across 20 add/remove cycles.
- AI fabric: a rail-optimized GPU backend from 5-line server-cluster templates (miscabled servers rejected before anything is pushed), and SoftGate-style SNAT / elastic IPs for tenants with overlapping addresses (a Linux VRF and a conntrack zone per VPC).
- Measured like a network test lab, not with ping: link-failure convergence per RFC 6412/6413 (sequenced probe, n = 20, no-failure baseline 0 of 149,050 lost). Carrier loss costs 22 ms, silent loss 2.6 s with BFD vs 71 s with BGP defaults, and same-rail GPU traffic lost 0 of 8.27 million packets across 165 failures. NAT is checked against RFC 4787 (mapping, hairpinning and timers pass), and an elastic IP moves in 4.7 s (p50) with 0 packets lost by other tenants.
- Found by measuring: SR Linux batches BGP withdrawals by default (failures cost up to 4.5 s; 22 ms after enabling rapid withdrawal), and moving an elastic IP left existing flows on the old server through stale conntrack state. Both are fixed and kept as before/after results. The docs also list what a container lab cannot prove (throughput, NCCL busbw, PFC/ECN, JCT) and how each is measured on real hardware.
- Proof over claims: every milestone ships `make verify` (48 fabric checks and 184 tenant checks today, including an isolation matrix over every server and GPU NIC generated from intent), a golden test that reproduces the hand-built config line for line, and "break it on purpose" experiments.
- Field-engineering habits: root-causing a silent config-load failure; proving with packet captures that a route-leaking peering design dropped traffic despite a correct control plane (root cause not found), then switching to a gateway design and documenting both.

```
        spine1 (RR)        spine2 (RR)        every leaf has one uplink to each spine;
             └──────┬───────────┘             rail1-spine1 runs through patch1, a patch
     ┌────────┬─────┴─────┬─────────┐         panel used to fail that link on purpose
   leaf1    leaf2       rail1     rail2
   │ │ │    │ │ │ │     │ │ │ │   │ │ │ │
 host1,2,6  host3,4,5,7  gpu1..4   gpu1..4     GPU servers: eth1 -> rail1, eth2 -> rail2
            softgate1 ── internet              (SNAT and elastic IPs for tenant VPCs)

 VPC        L3VNI  what                               VPC        L3VNI  what
 vpc-acme   50001  10.10.0.0/16, SNAT + elastic IP    vpc-train-a 50004 GPU cluster (acme), gpu1+gpu2, 172.16/16
 vpc-globex 50002  10.10.0.0/16 (same IPs), SNAT      vpc-train-b 50005 GPU cluster (globex), gpu3+gpu4, 172.17/16
 vpc-shared 50099  10.99.0.0/24, peered with acme
```

## Quick start

Requirements: Docker (Docker Desktop with WSL integration, or native Docker on Linux), ~14 GB RAM for the lab, `make`, [uv](https://docs.astral.sh/uv/).

```bash
make deploy    # build the softgate image, start 6 SR Linux switches + 14 Linux containers, push intent (~2 min)
make verify    # underlay + BFD, overlay, VPC route tables, isolation matrix, NAT (~2 min on fresh deploy)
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
| 4 | [AI fabric](docs/milestone-4.md): rail-optimized GPU backend from 5-line server-cluster templates, SoftGate SNAT / elastic IPs for overlapping tenants (VRF + conntrack zone per VPC), link-failure convergence measured per RFC 6412 (carrier, silent and drain x BFD and BGP timers), NAT behaviour per RFC 4787 | ✅ |
| 5 | [Solutions-architect package](docs/milestone-5.md) for a fictional Singapore neocloud: discovery by stakeholder, HLD with indicative sizing and alternatives, 4-week PoC with 10 numeric success criteria, ROI as a break-even (no invented prices), 6 product-feedback items backed by lab measurements | ✅ |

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
| AI fabric (M4) | 2 rail leaves, GPU servers with one NIC per rail (source routing per NIC), backend VPC per cluster; BFD + rapid withdrawal on every fabric link |
| North-south (M4) | softgate1: Linux VRF + conntrack zone per VPC, nftables SNAT / 1:1 elastic IPs, public pool `203.0.113.0/24` |
| Data plane | VXLAN, VTEP = leaf loopback |
| Platform | Nokia SR Linux 26.7.2, containerlab 0.83.0 |

## Repository layout

```
topology/evpn-lab.clab.yml   containerlab topology
configs/<node>.cfg           SR Linux startup config: underlay only (tenants come from fabricctl)
images/softgate/             softgate image (Linux + nftables + conntrack), make image
intent/                      inventory.yaml, tenants/*.yaml (incl. GPU clusters), fabric.lock.yaml
fabricctl/                   the intent tool (model, allocation, Jinja2 templates, gNMI, verify)
tests/                       pytest: validation, allocation, golden (vs M2), lab end-to-end
examples/                    a new tenant (initech) used in the walkthrough and metrics
scripts/metrics.py           make metrics-m3: the milestone 3 numbers
scripts/metrics_m4.py        make metrics-m4: convergence, ECMP, NAT, cluster cost and scale
scripts/probe.py             sequenced UDP probe used by the measurements
scripts/clab                 containerlab-in-a-container wrapper
scripts/verify.sh            layered fabric checks
docs/milestone-N.md          learning walkthrough per milestone
Makefile                     image / deploy / destroy / redeploy / verify / plan / apply / test / metrics / cli
```
