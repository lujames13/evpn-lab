# Milestone 4 — AI fabric: rail-optimized backend and SoftGate NAT

**Goal:** put GPU servers on the same intent tool as everything else. A GPU cluster's
backend (east-west, rail-optimized) and its frontend services (north-south: SNAT,
elastic IPs) should both come from a few lines of intent. Then measure what an
operator of a GPU cloud would ask about first: what happens to training traffic when a
fabric link fails, and what a customer sees when their public address moves.

**Business framing:** a training job is a single collective that is only as fast as its
slowest link. A link that fails silently (still up, forwarding nothing) can stall every
GPU in a job until the fabric notices. On the north-south side, NAT is where
multi-tenancy usually leaks or breaks: overlapping customer addresses, stale state after
a change, and NAT behaviour that breaks applications. This milestone builds both sides,
then measures them with methods taken from the standards: RFC 6412/6413 for convergence
and RFC 4787 for NAT behaviour. It also says plainly which numbers a container lab
cannot produce (section 4.6).

```
        spine1 (RR)        spine2 (RR)        every leaf has one uplink to each spine;
             └──────┬───────────┘             rail1-spine1 runs through patch1, a patch
     ┌────────┬─────┴─────┬─────────┐         panel used to fail that link on purpose
   leaf1    leaf2       rail1     rail2
   │ │ │    │ │ │ │     │ │ │ │   │ │ │ │
 host1,2,6  host3,4,5,7  gpu1..4   gpu1..4     backend (M4): NIC i of every GPU server -> rail i
            softgate1 ── internet              train-a (acme): gpu1, gpu2      172.16.0.0/16
   frontend VPCs (M2/M3); softgate1:          train-b (globex): gpu3, gpu4    172.17.0.0/16
   SNAT + elastic IPs from 203.0.113.0/24     internet stand-in: 198.51.100.0/24
```

---

## 1. Concepts

### Backend vs frontend, and why rails
A GPU server has two kinds of network. The **frontend** carries storage, management and
user traffic through ordinary leaves, plus internet access. The **backend** carries only
GPU-to-GPU collective traffic (all-reduce, all-to-all). Each server has one backend NIC
per GPU (8 on a typical HGX server, 2 in this lab). **Rail-optimized** cabling connects
NIC *i* of every server to rail leaf *i*. Collective libraries talk mostly between
same-numbered GPUs, so most backend traffic stays on one rail leaf and never touches
a spine. Only cross-rail traffic uses the spines.

The design claim this milestone tests: **a spine-side failure does not touch same-rail
traffic at all**, and cross-rail traffic recovers as fast as the fabric can detect the
failure.

### How a fabric notices a failed link
| Failure | What the two ends see | Who notices, how fast |
|---|---|---|
| **Carrier loss** (fibre cut, port down) | Link goes down on both ends | Each switch at once (interface down) |
| **Silent loss** (bad optic, fault in the transport between the two ends) | Link stays **up**, frames vanish | Only a liveness protocol: BGP keepalives (hold time: 90 s by default) or BFD (milliseconds) |
| **Planned maintenance** | Nothing, if the operator drains first | Drain = shut the BGP session first, so traffic moves before the link is touched |

Silent loss is the one that hurts, and the reason BFD exists. Both ends notice only
after their detection timer expires. Until then they keep hashing flows onto a link
that drops everything.

### Loss-derived convergence time (RFC 6412 / RFC 6413)
Convergence is measured on the data plane: send a sequenced stream at a known rate
through the fabric, cause the event, and count the lost packets. **Outage = lost packets
/ offered rate.** With 500 packets/s, every lost packet is 2 ms of outage. A second
figure is computed as a cross-check: the longest run of consecutive missing sequence
numbers. Neither figure depends on timestamps from the switches, on reading logs, or on
anyone watching `ping`.

### SoftGate: VRFs, conntrack zones, NAT
softgate1 (Linux) carries peering, SNAT and elastic IPs for every VPC that uses it. Each
VPC gets:
- a **Linux VRF**, so two VPCs with the same addresses (acme and globex are both
  10.10.0.0/16) never share a routing table;
- a **conntrack zone**, so their NAT state can't collide either. The same 5-tuple can
  exist once per zone;
- a **public SNAT address** and its **elastic IPs** (1:1 NAT) from the public pool,
  allocated by fabricctl and kept in `fabric.lock.yaml`. An elastic IP belongs to the
  VPC, not to a server, so moving it keeps the address.

### Server cluster templates
A **template** describes a kind of server: which NIC is cabled to which rail
(`gpu-2rail: rails [eth1, eth2]`). A **cluster** is a template plus a list of servers.
fabricctl expands it into a backend VPC with one V-Net per rail, rail subnets, host
addresses and IDs. Nobody writes VLANs, VNIs or addresses. Cabling mistakes are caught
before anything is pushed: if NIC 1 of every server is not on the same leaf, the
cluster is rejected.

## 2. Design decisions

| Decision | Why |
|---|---|
| Rails share the spines with the frontend leaves | A lab-sized fabric. Large GPU clouds build a separate backend fabric; the automation and the measurements are the same. |
| A backend VPC per cluster (ip-vrf + L3VNI), one V-Net per rail | Tenant isolation on the backend comes from the same mechanism as on the frontend, and is verified the same way. |
| GPU servers route by source address (one routing table per NIC) | This is how multi-rail hosts are set up. Without it, Linux sends rail-1 traffic for a rail-2 address out of the local rail-2 NIC, so cross-rail paths are never used. |
| **BFD on every fabric link, in the startup configs** | Silent loss is otherwise detected only by the BGP hold timer. |
| **`rapid-withdrawal` on every switch** (added after measuring, section 4.3) | SR Linux batches eBGP withdrawals by default, which left the far side sending into a dead link for up to several seconds. |
| A Linux bridge container (`patch1`) in the middle of rail1–spine1 | A plain veth can only fail by carrier loss. `tc netem` on an SR Linux port took down BGP and BFD, yet probe flows through that port lost nothing: it reaches the switch's own traffic, not the datapath. The patch panel makes a real silent failure possible. |
| Softgate: VRF + conntrack zone per VPC, nftables table replaced atomically | Overlapping tenants on one gateway. One `nft -f` transaction per apply, so the ruleset is never half-applied. |
| Gateway flushes conntrack for an elastic IP whose mapping changed (section 5, Break it #2) | Measured: without it, a moved EIP keeps sending existing flows to the old server. |
| UDP NAT mapping timeout 300 s | RFC 4787 REQ-5 (at least 2 min, 5 min recommended). The Linux default for a flow without replies is 30 s. |
| Custom softgate image (`make image`) | Deploys don't depend on a package mirror. |

### What changed in the repository
```
configs/rail1.cfg, rail2.cfg  new rail leaves; every switch config: BFD + rapid-withdrawal
topology/evpn-lab.clab.yml    rails, gpu1-4 (2 NICs each), patch1, internet
images/softgate/Dockerfile    softgate image (nftables, conntrack)
intent/inventory.yaml         rail leaves, multi-NIC servers, softgate uplink, public pool, templates
intent/tenants/clusters.yaml  two GPU clusters (5 lines each)
intent/tenants/acme.yaml ...  internet: SNAT + an elastic IP (acme), SNAT (globex)
fabricctl/                    clusters, multi-NIC servers, VRF/NAT gateway rendering, north-south verify
scripts/probe.py              sequenced UDP probe (runs inside the containers)
scripts/metrics_m4.py         make metrics-m4 -> metrics/m4.json
tests/test_m4.py              18 tests: clusters, cabling, EIP allocation, NAT rendering
```

## 3. Walkthrough

### 3.1 Deploy and verify
```bash
make deploy     # builds the softgate image, 6 switches + 14 Linux containers, pushes intent
make verify     # 48 config/underlay/overlay checks incl. BFD, then 184 tenant checks
make test       # 43 unit + golden tests
```

### 3.2 A GPU cluster is five lines
```yaml
clusters:
  - name: train-a
    tenant: acme
    template: gpu-2rail
    cidr: 172.16.0.0/16
    servers: [gpu1, gpu2]
```
```
$ uv run fabricctl validate
  vpc-train-a    L3VNI 50004  RT target:65000:50004  leaves rail1,rail2  GPU cluster (acme GPU backend)
    train-a-rail1   172.16.1.0/24    VLAN 104  rail1  gpu1/eth1=172.16.1.11, gpu2/eth1=172.16.1.12
    train-a-rail2   172.16.2.0/24    VLAN 105  rail2  gpu1/eth2=172.16.2.11, gpu2/eth2=172.16.2.12
```

### 3.3 Internet access is three to five lines
```yaml
    internet:
      gateway: softgate1
      snat: true                 # every acme server can reach the internet
      elastic_ips:
        - {name: acme-web, server: host1}
```
```
    internet via softgate1: SNAT 203.0.113.10, elastic IP acme-web 203.0.113.11 -> host1 10.10.1.11
```
To move the elastic IP, change `server: host1` to `server: host3` and run `fabricctl apply`.

### 3.4 Measure
```bash
make metrics-m4        # N=20, about 3 h (mostly waiting for BGP); writes metrics/m4.json
make metrics-quick     # N=3, for development
```

## 4. Expected output

### 4.1 Verify
```
== 1. Underlay (eBGP, loopbacks, ECMP)
  PASS  spine1: 4/4 underlay eBGP sessions established
  PASS  spine1: 4/4 BFD sessions up
  ...
== Reachability matrix (allow = same VPC or peered VPC)
  (24 allowed paths, 124 denied paths; cells show what the pings saw)
== North-south (SNAT, elastic IPs) through the gateways
  PASS  allow  host1(acme) -> internet 198.51.100.2
  PASS  deny   gpu1/eth1(train-a) -> internet 198.51.100.2 (no internet access)
  PASS  allow  internet -> elastic IP 203.0.113.11 (acme-web -> host1)
  PASS  deny   internet -> 203.0.113.10 (SNAT address of acme: no inbound mapping)
ALL 184 TENANT CHECKS PASSED
```
Every GPU NIC is its own row in the matrix. That makes three properties testable:
backend isolated from frontend, train-a isolated from train-b, and cross-rail reachable
inside a cluster.

### 4.2 Methodology

Every figure below comes from `make metrics-m4` (`scripts/metrics_m4.py`, written to
`metrics/m4.json`). Same rules as milestone 3: n = 20 per cell unless stated,
nearest-rank p50 / p95, no p99 (20 samples can't support it), min–max shown.

| What | Method | Standard |
|---|---|---|
| Link-failure convergence | Sequenced UDP probe (`scripts/probe.py`), fixed rate; outage = lost packets / rate, per flow; an event's figure is its worst cross-rail flow; longest run of missing sequence numbers as a cross-check | Loss-derived convergence time, RFC 6412 (terminology) / RFC 6413 (methodology); BGP terms per RFC 4098 |
| Failure detection settings | BFD (RFC 5880/5881) vs BGP keepalive/hold timers (RFC 4271), set on both ends of the failed link only | |
| Withdrawal behaviour | Measured with SR Linux's default batching and with `rapid-withdrawal` | RFC 7938 (BGP in the data center) |
| NAT behaviour | Pass/fail tests from inside a VPC to two outside endpoints | RFC 4787 REQ-1, REQ-5, REQ-9; REQ-8 reported |
| Elastic IP move | Probe to the elastic IP at 500 packets/s; time from `apply` start to the first packet at the new server; packets lost | |
| Hitless | Existing east-west, SNAT and peering flows at 500 packets/s during every NAT change; every lost packet counted | |
| Load spread | 64 cross-rail flows; packet counters on rail1's two uplinks, minus a 15 s idle baseline (BFD, keepalives) | |

**Probe rate and resolution.** The target was 1,000 packets/s per flow (1 ms
resolution). The SR Linux datapath in this lab is software, and it starts dropping
packets with no failure at all at about 6,000–8,000 packets/s in total (measured:
8,000 lost packets, 6,000 lost none). So 10 flows run at **500 packets/s each (2 ms
resolution)**. A **baseline with no failure lost 0 of 149,050 packets**, so loss in the
runs below is the failure, not the probe.

**The flows** (train-a, both directions):

| Flow | Path | Count |
|---|---|---|
| cross-rail | gpu1 rail-1 NIC ↔ gpu2 rail-2 NIC: rail1 → spine1 or spine2 → rail2 | 4 each way, different source ports so ECMP hashes them onto both spines |
| same-rail | gpu1 rail-1 NIC ↔ gpu2 rail-1 NIC: inside rail1 | 1 each way |

**The failed link** is rail1 e1-49 ↔ spine1 e1-3, through `patch1`:
- carrier loss = both patch ports down;
- silent loss = both patch ports drop every frame (`tc netem loss 100%`), links stay up;
- drain = rail1 shuts its BGP session to spine1 (a NOTIFICATION goes out), then the
  measurement runs.

Each run measures the failure and then the restore, waiting until BGP, BFD and ECMP
are back before the next run.

### 4.3 Link failure: convergence

| Failure | Detection on the failed link | n | Outage p50 | p95 | min–max | Restore (worst) | Same-rail packets lost |
|---|---|---|---|---|---|---|---|
| carrier | **BFD + rapid withdrawal (configs/)** | 20 | **22 ms** | 24 ms | 20–24 ms | 0 ms | 0 of 1,220,290 |
| silent | **BFD + rapid withdrawal** | 20 | **2.60 s** | 2.99 s | 2.27–3.02 s | 0 ms | 0 of 510,607 |
| drain | **BFD + rapid withdrawal** | 20 | **6 ms** | 8 ms | 4–10 ms | 0 ms | 0 of 858,133 |
| carrier | BFD, SR Linux default withdrawal batching | 20 | 2.84 s | 4.55 s | 1.06–4.56 s | 0 ms | 0 of 1,248,155 |
| drain | BFD, SR Linux default withdrawal batching | 20 | 2.57 s | 4.14 s | 0.004–4.77 s | 0 ms | 0 of 849,956 |
| carrier | no BFD, BGP 3 s / 9 s | 20 | 22 ms | 22 ms | 18–22 ms | 0 ms | 0 of 1,235,864 |
| silent | no BFD, BGP 3 s / 9 s | 20 | 7.57 s | 8.73 s | 6.34–8.81 s | 0 ms | 0 of 617,196 |
| carrier | no BFD, BGP defaults 30 s / 90 s | 20 | 22 ms | 32 ms | 16–42 ms | 0 ms | 0 of 1,252,211 |
| silent | no BFD, BGP defaults 30 s / 90 s | 5 | **70.98 s** | 77.59 s | 68.30–77.59 s | 0 ms | 0 of 478,192 |

The silent / BGP-defaults cell has n = 5 because each run takes up to 90 s plus the
restore; its p95 is the maximum of 5. In every run, at least one probe flow was hashed
onto the failed link (no runs excluded). 10 packets arrived out of order across all 165
runs; none were duplicated.

**What it shows**

1. **Rail-optimized design: same-rail traffic never noticed.** 0 of 8,270,604
   same-rail packets were lost across 165 failures and 165 restores, including 78 s
   blackholes. Same-rail traffic never touches a spine. This is a design property,
   measured.
2. **Silent failure is what detection timers are for.** The same link failure costs
   22 ms when the ports go down, 7.6 s with tuned BGP timers, 71 s with BGP defaults,
   and 2.6 s with BFD. The BFD figure is not 300 ms because **the containerized SR
   Linux negotiates BFD at 1 s whatever is configured** (configured 100 ms; state shows
   `active-transmit-interval 1000000` on both ends). Detection is 3 × 1 s, and the
   measured 2.27–3.02 s fits. On hardware with 100 ms × 3, the same method would
   expect about 300 ms plus withdrawal time. That has to be measured on the PoC
   hardware, not assumed.
3. **A finding: SR Linux batches withdrawals by default.** The first runs showed carrier
   loss costing 22 ms in one direction and up to 4.5 s in the other. rail1 saw its own
   port go down at once. rail2 learned about it only when spine1's withdrawal arrived,
   and SR Linux batches eBGP advertisements, withdrawals included, with a 5 s minimum
   advertisement interval (`rapid-withdrawal false`). With `rapid-withdrawal true` on
   every switch, carrier loss went from **p50 2.84 s / max 4.56 s to p50 22 ms / max
   24 ms**, and a planned drain from **p50 2.57 s to 6 ms**. The `bfd-batched` rows are
   kept as the before case.
4. **Drain before maintenance.** With rapid withdrawal, shutting the BGP session before
   touching the link costs 6 ms (p50) instead of a carrier-loss event. The remaining
   milliseconds are the drain itself; graceful shutdown (RFC 8326) would move traffic
   before the session closes (section 8).
5. **Restore is hitless.** No run lost a packet when the link came back (BGP brings the
   path back only after the session is up and routes are installed).

**Load spread (ECMP).** 64 cross-rail flows split **50.0 % / 50.0 %** over rail1's two
uplinks (19,773 vs 19,771 packets after subtracting control traffic; max/mean 1.00),
with 0 lost. This shows how flows hash onto uplinks, not bandwidth. With few, large
flows (real AI traffic), hash collisions matter far more than with 64 small ones. That
is why AI fabrics add adaptive routing or packet spraying, which a container can't
show.

### 4.4 North-south: NAT behaviour and elastic IPs

| RFC 4787 requirement | Result | Observed |
|---|---|---|
| REQ-1 endpoint-independent mapping | **PASS** | host3 (acme, 10.10.2.11:5000) gets the same mapping, 203.0.113.10:5000, towards two different outside endpoints |
| REQ-5 UDP mapping lasts at least 2 minutes | **PASS** | one packet out, 125 s of silence, the outside reply still delivered (timeout set to 300 s; the Linux default for such a flow is 30 s, which would fail) |
| REQ-9 hairpinning | **PASS** | host3 → acme's elastic IP 203.0.113.11 → host1; host1 sees the source as 203.0.113.10:5000, host3's external mapping |
| Port preservation | yes | (informational) |
| REQ-8 filtering | reported | address-and-port-dependent: only the endpoint host3 contacted can reply. RFC 4787 recommends endpoint-independent filtering for application transparency, or address-dependent for more security. This is the Linux conntrack behaviour, kept on purpose and documented. |

**Elastic IP move** (host1 ↔ host3, alternating, n = 20, while the internet sent to the
elastic IP at 500 packets/s):

| | p50 | p95 | min–max |
|---|---|---|---|
| `fabricctl apply` (4 switches, 12 servers and gateways) | 4.72 s | 4.96 s | 4.65–4.97 s |
| Until the first packet reaches the new server | 4.71 s | 5.50 s | 4.62–5.74 s |
| Packets to the elastic IP lost | 0 | 0 | 0 |

The new server takes over as soon as `apply` reaches the gateway, and no packet is lost.
Until then the old server keeps receiving. That holds only because of the conntrack
fix in Break it #2: before it, an active flow never moved at all.

**Hitless.** During the 20 moves, three existing flows ran at 500 packets/s: acme
east-west (host1 → host3), globex's SNAT to the internet (host2 → internet, sharing
acme's addresses and gateway), and shared → acme through the peering. **0 of 378,701
packets were lost.** The ruleset is replaced in one nftables transaction, and
conntrack entries are flushed only for the elastic IP that moved.

### 4.5 What a person writes, and how it scales

**What a person writes** (deterministic, from the intent files):

| Change | Intent lines | Generated | IDs chosen by a person |
|---|---|---|---|
| A GPU cluster (2 servers × 2 rails) | **5** | 62 switch lines on 2 rail leaves (31 each), 4 server NICs | **0** (8 allocated: L3VNI, RT, 2 VLANs, 2 IRB indices, 2 host numbers) |
| Internet for a VPC already on the gateway (acme: SNAT + 1 elastic IP) | 5 | 1 switch line (default route), 12 gateway lines | 0 (2 public addresses allocated) |
| Internet for a VPC new to the gateway (globex: SNAT) | 3 | 8 switch lines (transit link + default route), 12 gateway lines | 0 (1 public address) |

**Scale curve** (offline: validate, allocate and render only; nothing pushed). Synthetic
fabric shaped like a rail-optimized GPU pod: 8 rails per server, 32 servers per
scalable unit (8 rail leaves), clusters of 8 servers. Median of 5 runs on this laptop:

| GPU servers | Rail leaves | Clusters | Intent lines | Switch lines generated | validate + allocate + render |
|---|---|---|---|---|---|
| 8 | 8 | 1 | 5 | 544 | 0.003 s |
| 64 | 16 | 8 | 40 | 4,304 | 0.023 s |
| 256 | 64 | 32 | 160 | 17,216 | 0.095 s |
| 1,024 | 256 | 128 | 640 | 68,864 | 0.433 s |

Linear in every column: about 67 switch lines per GPU server, 5 intent lines per
cluster, under half a second for 1,024 servers. The curve also found a limit. The lab's
V-Net VLANs are unique across the fabric (pool of 900), which caps it at **112 such
clusters (896 GPU servers)**. The synthetic run widens the pool, and section 8 has the
fix. Push time at this scale is not measured: one gNMI transaction per switch runs in
parallel, so it should depend more on the slowest switch than on the count. That is a
PoC question.

### 4.6 What this lab can prove, and what it can't

It **can** show, with standard methods:
- protocol behaviour under failure: which failures are detected by what, the order of
  magnitude of each (22 ms vs 2.6 s vs 7.6 s vs 71 s), and that same-rail traffic is
  untouched;
- configuration defects with real impact, found by measuring: withdrawal batching
  (2.84 s → 22 ms) and stale conntrack after an elastic IP move;
- NAT semantics (RFC 4787) and isolation of overlapping tenants on one gateway;
- that the automation produces all of it from a few lines of intent, scales linearly,
  and changes NAT without touching other tenants' traffic.

It **can't** show (no number in this repository should be read as one of these):

| What AI-fabric operators measure | Why this lab can't | How it is measured on real hardware |
|---|---|---|
| Throughput, line rate (400/800G) | Software datapath, about 6k packets/s in total | RFC 2544 / RFC 2889 with a hardware traffic generator |
| Latency, jitter (µs, p99) | Container scheduling noise is bigger than the quantity | Hardware timestamps (generator, PTP-synced NICs) |
| Collective bandwidth (NCCL `all_reduce_perf` busbw) | No GPUs, no RDMA | nccl-tests across the cluster; compare busbw to the theoretical maximum |
| RoCEv2 losslessness: PFC pause, ECN marks, DCQCN | No PFC/ECN in veth; no RDMA NICs | Switch counters (pause frames, ECN-marked packets, drops per queue) under incast load |
| Job completion time impact of a link flap | No training job | Run a reference job, fail a link, compare JCT and NCCL timeouts |
| Real BFD timers | Container negotiates 1 s | Same probe and failure matrix on PoC switches at 100 ms or hardware-offloaded BFD |
| Hash polarization with elephant flows, adaptive routing | 64 small, equal flows | Few large flows; per-link utilisation; adaptive routing or packet spraying on vs off |
| Buffer and incast behaviour | Software queues | Many-to-one tests; queue depth and drop counters |

All timings include Docker and WSL overhead on one laptop (16 vCPU, 23 GB). The
convergence results are valid as *relative* comparisons between detection settings on
the same lab, and as *method*. The absolute numbers belong to this lab.

## 5. Break it on purpose

### Break it #1 — swap a GPU server's cables
In `intent/inventory.yaml`, swap gpu2's `eth1` and `eth2` (as if the two backend cables
were plugged into the wrong rails), then:
```
$ uv run fabricctl validate
intent rejected, 2 problem(s):
  - cluster train-a: rail 1 (eth1) is not on one leaf (gpu1 on rail1, gpu2 on rail2); check the cabling against the template
  - cluster train-a: rail 2 (eth2) is not on one leaf (gpu2 on rail1, gpu1 on rail2); check the cabling against the template
```
On a real fabric this mistake doesn't break connectivity. Rail-1 traffic of that one
server silently crosses the spines, and the job runs slower with no error anywhere. The
template turns a performance mystery into a validation error.

### Break it #2 — move an elastic IP without flushing conntrack
An elastic IP move is a rule change on the gateway. But conntrack keeps translating a
flow that already exists the way it was set up, so existing flows still go to the old
server. For UDP that lasts until the entry times out, 300 s here. Measured before the
fix, with the internet sending to the elastic IP while it moved from host1 to host3:
```
  eip move  1/2 host1->host3: apply 5.26s, new server after Nones, outage 0 ms, hitless lost 0
```
`new server after None`: host3 never received a packet; host1 kept getting all of them
even though the rule pointed to host3. The gateway now remembers the last applied
mapping (`/run/fabricctl/eips`) and, after loading the new ruleset, deletes the
conntrack entries of each elastic IP whose mapping changed. Every other entry stays,
which is why the hitless flows above lost nothing. Test:
`test_moved_elastic_ip_flushes_only_its_own_conntrack_entries`.

### Break it #3 — SR Linux's default withdrawal batching
Set `rapid-withdrawal false` on the spines (the SR Linux default) and fail rail1–spine1.
The rail1 → spine1 direction recovers in about 20 ms, because rail1 sees its own port
go down. The rail2 → spine1 → rail1 direction keeps losing packets until spine1's
withdrawal reaches rail2, and spine1 batches withdrawals with a 5 s minimum
advertisement interval. The `bfd-batched` rows in section 4.3 measure exactly this.

## 6. Netris mapping

| This lab | Netris |
|---|---|
| `clusters:` + `templates:` | Server Cluster + Server Cluster Template |
| Backend VPC per cluster, V-Net per rail | VPC / V-Net on the backend fabric |
| softgate1: VRF per VPC, SNAT, 1:1 NAT | SoftGate: NAT, elastic IPs (SoftGate is a DPDK data plane; this one is the Linux kernel) |
| Public pool + lock file | IPAM allocation of public addresses |
| `fabricctl verify` north-south section | Netris's per-service health checks |

## 7. Interview talking points

- **"How do you measure convergence?"** — On the data plane, not from logs: a
  sequenced stream at a known rate, loss-derived per RFC 6412/6413, both directions,
  n = 20, plus a no-failure baseline (0 of 149,050 lost) so the probe itself is ruled
  out. The rate is the highest the lab carries without loss, and the resolution is
  stated (2 ms).
- **"What did measuring find?"** — Two defects that a "does it ping" test would never
  show. SR Linux batches eBGP withdrawals by default, so one direction of a failed link
  blackholed for up to 4.5 s; with rapid withdrawal it is 22 ms. And moving an elastic
  IP left existing flows on the old server indefinitely, because of conntrack. Both
  are now fixed, tested and kept as before/after rows.
- **"Why rails?"** — 0 of 8.27 million same-rail packets lost across 165 link failures.
  Most collective traffic never sees a spine problem; cabling errors are what break
  that, so the cluster template rejects a miscabled server before anything is pushed.
- **"BFD at 100 ms?"** — Configured, yes. The container runs it at 1 s, and the state
  shows it. I report the 2.6 s I measured, not the 300 ms I configured, and the PoC
  plan re-runs the same matrix on hardware.
- **"Overlapping tenants and NAT?"** — A VRF and a conntrack zone per VPC on the
  gateway: acme and globex share 10.10.0.0/16 and a gateway, with separate public
  addresses and NAT state. RFC 4787 mapping, hairpinning and timer pass; filtering is
  stricter than recommended, which is a choice I can explain.
- **"What would you measure at a customer?"** — Section 4.6 is the list. Busbw,
  PFC/ECN counters and JCT under failure, with the same failure matrix.

## 8. Limits and next steps
- **The numbers are the lab's, not a hardware fabric's** (section 4.6). The method
  carries over unchanged: run the same probe and failure matrix on PoC hardware with a
  hardware traffic generator, at line rate, with BFD at the interval the platform supports.
- **Drain with GSHUT.** A drain here shuts the BGP session. On a production fabric,
  first tag routes with the graceful-shutdown community (RFC 8326), so peers move
  traffic before the session drops.
- **VLAN scale.** V-Net VLANs are fabric-unique (900 in the pool), which caps the
  fabric at 112 eight-rail clusters. Next step: leaf-local VLAN significance (the VNI
  is the global ID; the VLAN only has to be unique per port).
- **Overlapping-VPC peering through NAT (netmap)** was planned for this milestone and
  cut for time. The VRF and conntrack-zone design is what it needs; the rendering is
  not written.
- **The backend is not lossless.** RoCEv2 needs PFC/ECN tuning and DCQCN on real
  NICs. Nothing in a container lab can show it.
