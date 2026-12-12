# High-level design: Tembusu Compute multi-tenant GPU fabric

> **Say it in 30 seconds.** There are three networks. The GPU backend is
> rail-optimised Spectrum-X Ethernet, where most training traffic stays on one rail
> leaf. The frontend handles storage, management and the internet, with SoftGate for
> NAT and elastic IPs. The legacy InfiniBand island is partitioned through UFM. One
> platform turns a tenant request into a VPC across all three, so a tenant is a few
> lines of intent rather than a five-day ticket. The bank gets the same design, plus
> its own gateway pair and an isolation report its auditor can read.

This design is based on the four hypotheses from [discovery](discovery.md). Sizes are
**indicative**: they show the arithmetic, not a bill of materials.

## 1. Requirements carried from discovery

| # | Requirement | Source |
|---|---|---|
| R1 | A tenant's network is ready in minutes, not days | CEO: idle GPUs waiting on onboarding |
| R2 | Johor (3× GPUs) is run by the same team | CFO / head of network |
| R3 | Hard isolation with audit evidence for the bank | Compliance |
| R4 | Overlapping tenant IP ranges, internet egress, elastic IPs | Platform team |
| R5 | A link failure costs a training job nothing, or close to nothing | Head of network |
| R6 | The InfiniBand island is included in tenant changes, or explicitly left out | Head of network |

## 2. Architecture

```
                    Internet / transit / bank private link
                               │
                     SoftGate pair(s) ── NAT, elastic IPs, per-VPC VRF
                               │
   ┌───────────── frontend fabric (Cumulus, EVPN/VXLAN) ─────────────┐
   │ storage, management, tenant north-south, BlueField DPUs          │
   └───────────────────────────┬─────────────────────────────────────┘
                     GPU servers (8 GPUs each)
               NIC1..NIC8 ─────┴─────── one NIC per rail
   ┌───────────── backend fabric (Spectrum-X, rail-optimised) ────────┐
   │ rail leaves 1..8 per scalable unit, spines                       │
   └──────────────────────────────────────────────────────────────────┘
   InfiniBand island (256 GPUs, Quantum) ── partitions (PKeys) via UFM

   Network automation platform: one controller per site, API + GUI
     intent: VPC, V-Net, Server Cluster (template), NAT / elastic IP
     pushes switch config, SoftGate config, UFM partitions
```

### Tenant model (the same vocabulary as milestones 2–4)

| Tenant need | Construct | Lab equivalent |
|---|---|---|
| Isolated network | **VPC** = VRF + L3 VNI on every leaf it touches | `vpc-acme`, `vpc-globex` (milestone 2) |
| A subnet for servers | **V-Net** inside a VPC | M2 V-Nets |
| A GPU cluster | **Server Cluster** from a **template** (NIC-to-rail mapping) → a backend VPC with one V-Net per rail | `train-a`, 5 lines (milestone 4) |
| Internet, elastic IPs | SoftGate: SNAT and 1:1 NAT, a VRF and conntrack zone per VPC | softgate1 (milestone 4) |
| InfiniBand tenancy | UFM partition (PKey) per tenant, driven by the same tenant object | not built: on paper only |

Tenant types:
- **Start-ups:** shared SoftGate, SNAT and elastic IPs, self-service through the API.
- **University:** the same as the start-ups, plus peering to its campus VPN.
- **Bank:**
  - its own VPCs, and its own SoftGate pair so its NAT state shares nothing with
    other tenants;
  - a private link instead of the internet;
  - a scheduled isolation report (R3).

## 3. Indicative sizing

**Singapore backend, 1,024 H200 GPUs.**
- There are 128 servers, each with 8 × 400G NICs, one per rail.
- A scalable unit (SU) is 32 servers and 8 rail leaves, one per rail, so 4 SUs give
  **32 rail leaves**.
- Each leaf has 32 × 400G down and 32 × 400G up (1:1, non-blocking).
- Uplinks: 32 leaves × 32 = 1,024 × 400G. On a spine with 128 × 400G ports (a
  64 × 800G switch broken out), that needs **8 spines**, each linked to every leaf
  with 4 × 400G.
- The backend is therefore 40 switches. Server links and fabric links come to about
  1,024 each.
- Using the full leaf port count instead (64 down) halves the number of leaves. But a
  failed leaf then takes out 64 servers' rail instead of 32. That is a
  failure-domain question for the head of network, not mine to decide.

**Johor backend, 3,072 B200 GPUs.**
- 384 servers make 12 SUs, so **96 rail leaves**.
- Uplinks: 96 × 32 = 3,072 × 400G, which needs 24 spines of the same size. It still
  fits in two tiers, because the spine port count of 128 is above 96 leaves.
- If the B200 servers use 800G NICs, the port numbers change. That gets confirmed in
  procurement, not assumed here.

**Automation scale** (measured in the lab, offline). Rendering 1,024 servers took
640 intent lines and 68,864 switch lines, in 0.43 s
([milestone 4 §4.5](../milestone-4.md)). The lab also found a scale limit: fabric-wide
unique VLANs cap it at 112 eight-rail clusters. The design question for the platform
is whether VLANs are unique per leaf or per fabric; see
[product feedback](product-feedback.md) item 3.

## 4. Key design decisions

| Decision | Choice | Why | Evidence |
|---|---|---|---|
| Backend topology | Rail-optimised, two tiers | Collectives stay on one rail leaf; a spine failure does not touch same-rail traffic | Lab: 0 of 8.27 M same-rail packets lost across 165 link failures |
| Failure detection | BFD plus immediate BGP withdrawal; check the NOS defaults | Default timers turn a silent failure into a 71 s outage; batched withdrawals into seconds | Lab: silent 2.6 s (BFD at 1 s) vs 71 s; carrier 22 ms vs 2.8 s batched |
| Maintenance | Drain with graceful shutdown (RFC 8326) before taking a link down | Planned work should cost zero | Lab: drain ≈ 6 ms; GSHUT not built |
| Overlapping tenants | VRF per VPC all the way to SoftGate, conntrack zone per VPC | Two tenants with 10.10.0.0/16 share one gateway safely | Lab: acme and globex, RFC 4787 mapping, hairpinning and timers pass |
| Elastic IP moves | Flush NAT state for moved addresses | Otherwise existing flows stay on the old server | Lab: found and fixed; 4.7 s p50, 0 loss for others |
| Miscabling | Validate cabling against the cluster template before pushing | A swapped cable breaks the rail model silently | Lab: rejected at validation |
| Bank | Logical isolation and a dedicated SoftGate pair, plus an isolation report | Physical separation doubles the switch count; to be confirmed with the auditor | Lab: isolation matrix in `make verify` (184 tenant checks) |
| InfiniBand | Partitions through UFM, driven from the same tenant object | One tenant view across fabrics; no hand-made PKeys | Not built: confirm in the PoC |

## 5. Alternatives considered

| Option | Strength | Why not the first choice here |
|---|---|---|
| **Do it yourself**: Ansible, NetBox, CLI (today) | No licence; full control | This lab *is* that option. It took four milestones to reach VPCs, clusters and NAT, and measuring still found two defects. Two engineers can't build and maintain it while tripling the fleet. |
| Juniper Apstra | Mature intent-based data center fabric management | Strongest with its own switches. Check its tenant/VPC model, SoftGate-like NAT and InfiniBand coverage against R1–R6 before comparing. |
| Arista CloudVision | Strong operations and telemetry for Arista fleets | The fleet is NVIDIA Spectrum-X. It would mean a hardware change. |
| NVIDIA tools only (NetQ, Air, UFM) | Native to the hardware; Air for a digital twin | Monitoring, simulation and InfiniBand management, not a multi-tenant cloud network controller. They complement a platform; they don't replace one. |
| Netris-style platform (proposed) | VPC / V-Net / Server Cluster / SoftGate model matches R1–R4; supports Spectrum-X on Cumulus, with InfiniBand through UFM and NVLink through NMX-C (vendor documentation) | To be proven in the PoC: push time at scale, InfiniBand integration, audit evidence. |

Competitor claims here are deliberately limited to what is generally known. A real
proposal would check each one against current documentation.

## 6. Proven in the lab, must prove on hardware

| Topic | The lab shows | The PoC must show |
|---|---|---|
| Tenant onboarding | 10 lines of intent → 50 switch lines, reachable in 13 s p50; 0 loss for others | The same on Spectrum-X and SoftGate HS, through the platform's API |
| Mistakes prevented | 9 classes rejected before push, including miscabling | The platform rejects the same 9 (PoC test list) |
| Convergence | Method and *relative* results (22 ms / 2.6 s / 71 s) | Absolute values with hardware BFD and a line-rate traffic generator |
| Same-rail isolation from spine failures | 0 of 8.27 M lost | The same, with NCCL running (busbw before, during and after) |
| NAT behaviour | RFC 4787 pass; elastic IP move 4.7 s, 0 loss | The same on SoftGate HS, plus throughput and conntrack capacity |
| Lossless RoCE, JCT, busbw, incast | **Nothing**: see [milestone 4 §4.6](../milestone-4.md) | All of it |
