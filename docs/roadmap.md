# Roadmap

The lab grows one fabric, milestone by milestone, from hand-written EVPN config to an
automated, multi-tenant AI-cloud fabric. The milestones follow the three things a
network automation platform for GPU clouds has to deliver: **multi-tenancy,
abstraction and automation**. Each milestone also answers a business question, not
only a technical one.

| # | Milestone | Business question it answers | Key measurement |
|---|---|---|---|
| 1 | [L2 EVPN/VXLAN over eBGP](milestone-1.md) | Can the fabric carry tenant traffic between racks and survive a failed link? | Verification checks, failover behaviour |
| 2 | [L3 multi-tenancy (VPCs)](milestone-2.md) | Can several customers share one physical fabric with **hard isolation**, even if they use the same IP ranges? | Isolation matrix pass rate, config lines per tenant |
| 3 | [Abstraction & automation (`fabricctl`)](milestone-3.md) | How fast can a new tenant go live, and how much can go wrong when people configure it? | Mistake classes prevented; intent lines vs config lines; automated provisioning time (p50/p95) and packet loss for existing tenants during changes |
| 4 | [AI fabric & north-south services](milestone-4.md) | How does a GPU cluster's backend (east-west) and frontend (north-south, NAT, elastic IPs) fit on the same automation? | Convergence and loss on link failure; GPU-pair reachability |
| 5 | [Solutions-architect package](milestone-5.md) | How would I take this to a customer? | Discovery questionnaire, HLD, PoC plan, ROI one-pager (break-even), product feedback |

## Design rules

- **One growing topology.** `make deploy && make verify` works at every milestone.
  The state at the end of each milestone is tagged (`git checkout m1`).
- **One vendor in the build (Nokia SR Linux).** How the same intent would render on
  SONiC or Cumulus is written down, not built.
- **Every number is measured.** `make metrics` produces the figures quoted in the docs.
- **Netris vocabulary is used where it fits.** The lab is not Netris. It is the
  hand-built version of what such a platform automates, so a VPC, a V-Net or a
  SoftGate in this repo is my own implementation of the idea.

## Out of scope (next steps)

- A Kubernetes operator that wraps `fabricctl` in CRDs.
- Real multi-vendor interop (a SONiC-VS leaf).
- RoCEv2 / lossless Ethernet (PFC, ECN) and InfiniBand: these are covered as design
  notes only, because a container lab cannot reproduce them meaningfully.
