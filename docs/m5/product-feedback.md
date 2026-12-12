# Product feedback: from the field to product management

> **Say it in 30 seconds.** These are six requests, ordered by what they cost a
> customer. Four come from defects and limits I measured while building the platform
> idea by hand. Two come from what a customer like Tembusu would ask for. Each one
> says what the customer sees, the evidence, and how to check whether the product
> already handles it. I haven't run the product, so every item is a question to
> verify, not a bug report.

**Caveat.** Nothing here has been checked against the Netris product. "How to verify"
is the first step for each item. If the product already does it, the item becomes a
talking point for the field, which is still useful.

**Format.** Each item gives priority, customer impact, evidence, the ask, and how to
verify. Priority is P1 (blocks a deal or causes an outage) to P3 (efficiency).

---

### 1. Pin the BGP withdrawal behaviour on every supported NOS — P1

- **Customer impact:** a failed fabric link blackholes cross-rail traffic for
  seconds, not milliseconds. A training job can stall or time out.
- **Evidence:** SR Linux batches eBGP withdrawals by default. In the lab that made a
  carrier failure cost 2.8 s p50 and 4.6 s max. With rapid withdrawal it costs 22 ms.
  It was invisible to "does it ping" tests (`metrics/m4.json`, cells `carrier/bfd` vs
  `carrier/bfd-batched`).
- **The ask:** the platform sets the advertisement or withdrawal timers explicitly on
  every NOS it supports (Cumulus, SONiC, EOS), rather than relying on vendor
  defaults. A fabric health check flags drift.
- **How to verify:** look at the rendered config for each NOS in the support matrix,
  then run a link failure with a sequenced probe in Air or a lab pod.

### 2. Flush NAT state when an elastic IP moves — P1

- **Customer impact:** a tenant moves an elastic IP to a new server, and existing
  clients keep reaching the old one. It looks like the move "didn't work".
- **Evidence:** in the lab, stale conntrack entries kept flows on the old server
  indefinitely. After flushing the entries of the moved address, the new server
  received traffic in 4.7 s p50, with 0 loss for other tenants (milestone 4 break-it #2).
- **The ask:** SoftGate clears connection state for a moved elastic IP, or documents
  the behaviour and offers it as an option per move.
- **How to verify:** on SoftGate HS, keep a long-lived UDP flow to an elastic IP, move
  the IP, and see which server gets the flow.

### 3. V-Net VLAN significance: per fabric or per leaf? — P2

- **Customer impact:** a fabric with many 8-rail clusters runs out of VLAN IDs long
  before it runs out of ports.
- **Evidence:** with fabric-unique VLANs (a pool of 900), the lab's model caps out at
  112 eight-rail clusters, whatever their size (milestone 4 §4.5). Each cluster uses
  8 VLANs, however few servers it has. If Johor's 384 servers are rented as 2-server
  clusters, that is 192 clusters: past the cap with ports to spare.
- **The ask:** make the VNI the global ID and the VLAN only leaf-local or port-local,
  and show the remaining capacity in the GUI.
- **How to verify:** read how the controller allocates VLANs to V-Nets. Create
  synthetic clusters until allocation fails, in Air.

### 4. Graceful-shutdown drain as a first-class maintenance action — P2

- **Customer impact:** planned maintenance on a spine or link should cost zero
  packets. It is the most common "failure" an operator causes.
- **Evidence:** the lab's drain (shutting the BGP session) costs about 6 ms. Doing it
  in two steps, GSHUT first (RFC 8326) and then shutdown, should make it zero. That
  was not built (milestone 4 §8).
- **The ask:** one "drain" action per switch or link that tags graceful shutdown,
  waits for traffic to leave, then shuts. The same action in reverse to undrain.
- **How to verify:** look for a maintenance mode in the GUI and API. Measure loss
  during a drain with a sequenced probe.

### 5. An exportable isolation report for auditors — P1 for regulated tenants

- **Customer impact:** a bank (MAS TRM) or a government tenant cannot sign until an
  auditor sees evidence of isolation. Screenshots don't scale and don't repeat.
- **Evidence:** from discovery with Tembusu (fictional), where the bank deal depends
  on the audit. In the lab, `make verify` already generates an isolation matrix from
  intent (184 checks), so the idea is cheap to automate.
- **The ask:** a scheduled, signed report per tenant covering:
  - which VPCs, VNIs and route targets the tenant has;
  - which leaves and SoftGates carry them;
  - a reachability test showing other tenants can't reach them;
  - the change history.

  Export as PDF for the auditor and JSON for their tools.
- **How to verify:** check what the API exposes per tenant today, then ask what other
  regulated customers have asked for.

### 6. One tenant object across Ethernet, InfiniBand and NVLink — P2

- **Customer impact:** Tembusu's InfiniBand island is partitioned by hand in UFM. A
  tenant that spans both fabrics is two tickets, and they can drift apart.
- **Evidence:** discovery (fictional). Netris documentation says it integrates with
  UFM and NMX-C for partitions. The question is whether that is the *same* tenant
  object and lifecycle as the Ethernet VPC.
- **The ask:** deleting a tenant removes its VPCs, elastic IPs, InfiniBand partitions
  and NVLink partitions in one action. The audit report (item 5) covers all of them.
- **How to verify:** in a PoC with UFM, create and delete a tenant through the API and
  check the UFM log for anything left behind.

---

## How I would hand these to product management

1. **Merge with other field reports first.** One customer asking is an anecdote. Three
   asking is a roadmap item, so I would check the CRM or other SAs before filing.
2. **Bring the evidence, not the solution.** The measurement and the customer impact
   are mine. How to build it belongs to the engineers.
3. **Separate deal-blockers from improvements.** Items 1, 2 and 5 can lose a deal or
   cause an outage. Items 3, 4 and 6 make the product better.
