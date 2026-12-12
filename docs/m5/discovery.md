# Discovery: Tembusu Compute

> **Say it in 30 seconds.** Before I draw any network, I find out what is slowing
> down revenue. At a GPU cloud that is usually one of three things: GPUs sitting idle
> while a tenant waits for its network, an expansion that needs more engineers than
> can be hired, or a regulated customer whose isolation audit holds up the deal. Every
> question below is there because its answer changes a design decision. If an answer
> changes nothing, I don't ask the question.

**The customer.** Tembusu Compute is fictional. It is a Singapore neocloud with 1,024
H200 GPUs in one Singapore data center, and it plans a second site in Johor (Malaysia)
with 3,072 B200 GPUs.
- **Network today.** NVIDIA Spectrum-X Ethernet for the GPU backend, Cumulus Linux for
  the frontend, and a legacy 256-GPU InfiniBand island from the company's first
  cluster.
- **Operations.** Two network engineers, Ansible playbooks, and NetBox kept up to date
  by hand.
- **Onboarding.** Setting up a new tenant takes 5 to 10 days.
- **Tenants.** Regional AI start-ups (bare metal, self-service wanted), one bank
  (regulated by MAS, Singapore's financial regulator) and one university.

## 1. Questions by stakeholder

### CEO / CFO: the business case

| Question | Why I ask → which decision it changes |
|---|---|
| What is GPU utilisation today? How much of the idle time is *waiting for a tenant to be ready*, rather than having no customer? | If the GPUs are idle because demand is low, network automation won't fix it, and I should say so. If tenants are waiting on setup, time-to-tenant is the headline in the ROI. |
| When is Johor supposed to earn revenue, and what is the critical path to get there? | Decides whether the business case rests on opening the new site sooner (a one-off gain) or on running it with the same team (a yearly gain). |
| How do you price: reserved clusters, on-demand, or both? | On-demand needs onboarding in minutes and an API. Reserved clusters can live with a ticket. This sets how much self-service the design needs. |
| Is the bank deal signed, or does it depend on passing an audit? | If the audit gates the deal, the isolation evidence is a sales deliverable, not just an operational one (see feedback item 5). |

### Head of network: today's fabric and its pain

| Question | Why I ask → which decision it changes |
|---|---|
| Walk me through the last tenant onboarding. Who touched what, and where did it wait? | Separates the network delay from the rest (contracts, OS images, storage). The ROI may only claim the network share. |
| How many rails, how many GPUs per scalable unit, which NICs? Are there BlueField DPUs in the frontend? | Sets the cluster template, the leaf count and whether the server NICs can be configured at the same time as the switches. |
| Is the backend lossless (RoCEv2 with PFC/ECN) or does it rely on Spectrum-X adaptive routing? Who tunes it? | The platform must keep these settings consistent on every switch; I need to know the baseline before the PoC. |
| What broke in the last six months, and how was it found? | Cabling mistakes, a leaked VLAN and slow failover are the three I would expect. Each one maps to a PoC test. |
| How is the InfiniBand island partitioned today (UFM, PKeys by hand)? Will it stay? | Decides whether InfiniBand tenancy is in scope for the platform (through UFM) or left alone. |
| What is in NetBox, and who trusts it? | If NetBox is the source of truth, the platform syncs with it. If nobody trusts it, the platform's inventory becomes the source of truth. |

### Platform / DevOps: how tenants ask for networks

| Question | Why I ask → which decision it changes |
|---|---|
| Do tenants get bare metal, Kubernetes, or both? Do you run your own portal? | A portal or Kubernetes means API and Terraform integration are part of the proof of concept. A ticket queue means the GUI is enough to start. |
| Who allocates IP ranges, VLANs and public IPs today? | Each manual ID is a mistake class (milestone 3 removed 9 of them). It also says whether the platform's IPAM replaces something. |
| Do tenants need internet egress, elastic IPs, or load balancers? | Sizes SoftGate: how many gateways, NAT capacity, and whether elastic IPs have to move between servers. |
| Do tenants bring overlapping address ranges? | Requires a VRF per tenant all the way to the NAT gateway, with no shortcuts through a shared routing table. |

### Security / compliance: the bank

| Question | Why I ask → which decision it changes |
|---|---|
| Which controls does the bank's audit test (for example MAS Technology Risk Management guidelines, the bank's outsourcing rules)? Is separation on the network enough, or are separate switches required? | Logical isolation (VRF + VNI, which this lab shows) or physically separate switches. That doubles the switch count for that tenant. |
| What evidence does the auditor want, and how often? | A periodic, machine-readable isolation report (like `make verify`'s matrix) is cheaper than an engineer screenshotting configs. |
| Must the bank's traffic avoid a shared NAT gateway? | A dedicated SoftGate pair for the bank, or a shared one with a VRF and conntrack zone per tenant. |
| Who approves changes that touch the bank's network? | Change workflow: does the platform need approvals, or is an audit log enough? |

### Procurement / operations

| Question | Why I ask → which decision it changes |
|---|---|
| Which switch hardware is already bought for Johor? | Must be on the platform's supported list. Spectrum-X on Cumulus is the strongest fit. Check SONiC or EOS against the support matrix. |
| Can the controller run on-premises, and does any data have to stay in Singapore or Malaysia? | Controller placement: one per site or one for both. Remote access for vendor support. |
| What does "success" look like in 90 days, and who signs it off? | Becomes the PoC exit criteria, the owners and the go/no-go. |

## 2. Qualification: is this a good fit?

| Good fit | Poor fit, and I would say so |
|---|---|
| Tenants wait days for networks while GPUs sit idle | Idle GPUs are caused by demand, not by onboarding |
| Many tenants, regularly changing (start-ups, short reservations) | One tenant owns the whole cluster for years |
| Hard isolation is a sales requirement (bank, government) | Everything is single-tenant, so a VRF per tenant adds nothing |
| Growth that headcount cannot follow (Johor = 3× GPUs) | The fabric is static and the team is happy with it |
| Hardware on the supported list (Spectrum-X / Cumulus) | Unsupported hardware already bought for the new site |

## 3. What I would expect to hear, and the hypothesis I take into the HLD

1. About 3 of the 5–10 onboarding days are network work: VLANs, VRFs, IPs, firewall
   and NAT, all done by hand by two people.
2. Johor triples the GPU count and needs the same two engineers.
3. The bank wants proof of isolation that the team can't produce today, except by
   screenshots.
4. The InfiniBand island is partitioned by hand in UFM and gets a tenant change about
   once a month.

The [HLD](hld.md) is built on these four. The [PoC plan](poc-plan.md) checks each one.
