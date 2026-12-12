# Milestone 1 — L2 EVPN/VXLAN over an eBGP fabric

> **Following along?** From milestone 2 on, the configs on `main` carry tenants instead of
> the VLAN 10 segment. Run `git checkout m1` to get the exact lab this walkthrough uses.

**Goal:** Build a 2-spine / 2-leaf data center fabric and stretch one Layer-2 segment
(VLAN 10 ↔ VNI 10010) across both leaves, so hosts on different racks talk as if they
were plugged into the same switch.

**Done when:** `make verify` is all green: underlay up, overlay up, EVPN routes exchanged,
host full mesh pings over VXLAN.

**Time:** ~2 min to deploy and converge, about 1–2 hours to work through this doc.

---

## 1. Concepts

Each concept comes with a cloud/Kubernetes analogy, since that's the background this lab builds on.

### Spine-leaf (Clos) fabric
Every leaf connects to every spine, and spines don't connect to each other. Any
host-to-host path is at most `leaf → spine → leaf`: same hop count, predictable latency,
and you scale bandwidth by adding spines. This is the physical shape of virtually every
modern DC, and of GPU clusters in particular.
> 中文：Clos 架構 — 所有 leaf 都連到所有 spine，任何兩台主機之間都是固定 3 跳。

### Underlay vs overlay
| Layer | What it does | K8s analogy |
|---|---|---|
| **Underlay** | Plain IP routing between switches. Only job: make every switch's loopback reachable. | The node network your VPC gives you |
| **Overlay** | Virtual networks (tenants, segments) tunnelled *over* the underlay | The pod network (Flannel VXLAN, Calico) |

### eBGP underlay (RFC 7938)
BGP is usually thought of as "the Internet's routing protocol", but modern DCs also use it *inside* the
fabric instead of OSPF/IS-IS, because it scales well, gives per-hop policy control, and
is one protocol to operate. Design used here:
- spines share **AS65100**, each leaf has its own AS (**65101**, **65102**)
- links are **/31** point-to-point subnets (2 addresses, no waste)
- only **/32 loopbacks** are advertised (enforced by the `underlay` routing policy)

Why do the spines share an AS? Because of **AS-path loop prevention**: a route that already contains
AS65100 is rejected by any spine. That means traffic can never go `spine → leaf → spine`, so
no spine-to-spine detours. You'll watch this in action in [Break it #1](#break-it-1--lose-an-uplink).
> 中文：eBGP 收到 AS-path 裡已經有自己 AS 的路由就丟掉 —— 這就是天然的防環機制。

### ECMP (Equal-Cost Multi-Path)
leaf1 learns leaf2's loopback from *both* spines with identical AS paths
(`65100 65102`), and installs both paths. Flows are hashed across them. That gives 2× the bandwidth
and instant failover. In K8s terms: it's like a Service load-balancing over two
endpoints, but per-flow in hardware.

### VXLAN (the data plane)
VXLAN wraps the host's original Ethernet frame inside UDP/IP:
```
[ outer IP 10.0.1.1 → 10.0.1.2 | UDP dst 4789 | VXLAN VNI 10010 | original frame: host1 → host3 ]
```
- **VTEP** (VXLAN Tunnel End Point): the leaf doing the encap/decap. Here the VTEP IP = the leaf's loopback.
- **VNI** (VXLAN Network Identifier): a 24-bit segment ID (16M segments, vs 4094 VLANs).
  VLAN 10 on the access port is mapped to VNI 10010 in the fabric.

This is exactly what Flannel's `vxlan` backend does between K8s nodes.

### EVPN (the control plane)
VXLAN alone doesn't tell a leaf *which VTEPs exist* or *which MAC lives behind which VTEP*.
Old-school VXLAN used flood-and-learn (multicast). **EVPN** (BGP address family
`l2vpn evpn`) distributes that state via BGP instead:

| Route type | Says | Used for |
|---|---|---|
| **Type-3 IMET** (Inclusive Multicast Ethernet Tag) | "I'm VTEP 10.0.1.2 and I participate in VNI 10010" | Building the flood list for broadcast/unknown/multicast (BUM) traffic, e.g. ARP |
| **Type-2 MAC/IP** | "MAC aa:c1:… is behind VTEP 10.0.1.2, VNI 10010" | Unicast forwarding without flooding |

> 中文：EVPN = 用 BGP 同步「哪個 MAC 在哪個 VTEP 後面」。類比 K8s：API server 負責同步狀態，kubelet 不用自己猜。

**Route Distinguisher (RD)** makes routes unique (`10.0.1.2:10`).
**Route Target (RT)** decides *who imports* a route (`target:65000:10010`). Same RT on both
leaves = same L2 segment. Different RT = invisible to each other (see [Break it #2](#break-it-2--route-target-mismatch)).

### iBGP + route reflectors
The overlay runs **iBGP in AS65000** between loopbacks. iBGP normally needs a full mesh
(every leaf peers with every leaf). That's O(n²) sessions. Instead, the spines act as **route
reflectors (RR)**: leaves peer only with the spines, which reflect EVPN routes to the other
leaves. Two RRs for redundancy.

In SR Linux, one BGP process serves both roles: global AS 65101 for the eBGP underlay
group, and `local-as 65000` on the `overlay` group.

### mac-vrf
SR Linux's "virtual switch" instance. `mac-vrf-10` bundles the access sub-interfaces
(`ethernet-1/1.10`, `ethernet-1/2.10`), the VXLAN interface (`vxlan1.10` → VNI 10010), and
the EVPN settings (EVI, RD/RT). One mac-vrf = one L2 broadcast domain.

---

## 2. Topology & design decisions

```
           spine1 (AS65100)            spine2 (AS65100)
           lo 10.0.0.1 / RR            lo 10.0.0.2 / RR
            e1-1     e1-2               e1-1     e1-2
              │         ╲             ╱           │
              │          ╲───────────╱            │
              │          ╱───────────╲            │
              │         ╱             ╲           │
            e1-49    e1-50            e1-49    e1-50
           leaf1 (AS65101)            leaf2 (AS65102)
           lo/VTEP 10.0.1.1           lo/VTEP 10.0.1.2
            e1-1     e1-2              e1-1     e1-2
              │        │                 │        │
            host1    host2             host3    host4
            .11      .12               .13      .14      (192.168.10.0/24, VLAN 10)
```

| Item | Value |
|---|---|
| Spine loopbacks | 10.0.0.1, 10.0.0.2 |
| Leaf loopbacks (= VTEP) | 10.0.1.1, 10.0.1.2 |
| Fabric links | spine1–leaf1 10.1.0.0/31 · spine1–leaf2 10.1.0.2/31 · spine2–leaf1 10.1.0.4/31 · spine2–leaf2 10.1.0.6/31 (spine gets the even address) |
| Underlay | eBGP, spine AS65100, leaf AS65101/65102 |
| Overlay | iBGP AS65000, spines = route reflectors |
| L2 segment | VLAN 10 → VNI 10010, EVI 10, RT `target:65000:10010` |

| Decision | Why | Alternative |
|---|---|---|
| eBGP underlay, no OSPF | Industry standard for DC/AI fabrics (RFC 7938); one protocol | OSPF/IS-IS underlay + iBGP overlay (older enterprise style) |
| Numbered /31 links | Explicit, easy to debug, easy to explain | BGP unnumbered (IPv6 link-local), less config, more magic |
| Spines as RR, iBGP overlay | Leaves only need 2 overlay sessions regardless of fabric size | eBGP overlay (EVPN over the same eBGP sessions); also common |
| Hosts send tagged VLAN 10 | Shows the VLAN → VNI mapping explicitly | Untagged access ports |
| Nokia SR Linux | Free, no registration, full EVPN + gNMI/YANG (good for M2 automation) | Arista cEOS (needs account), SONiC-VS (EVPN is fiddly) |

---

## 3. Walkthrough

### 3.0 Prerequisites
- Docker Desktop with WSL integration enabled for your distro (or native Docker on Linux)
- ~8 GB free RAM

containerlab runs *inside a container* via [`scripts/clab`](../scripts/clab). With
Docker Desktop, containers live in Docker Desktop's VM, and containerlab must run there
to wire veth pairs between the nodes' network namespaces.

### 3.1 Deploy
```bash
make deploy
```
You'll see links being created (`spine1:e1-1 ▪┄┄▪ leaf1:e1-49`) and a table of 8 nodes.
`WARN Unable to open /etc/hosts` is expected with Docker Desktop and harmless.

### 3.2 Verify everything at once
```bash
make verify
```
Takes ~1–2 min on a fresh deploy (BGP sessions retry before they come up), then prints
`ALL CHECKS PASSED`. Now walk through the layers by hand to *see* what it checked.

### 3.3 Underlay: are the eBGP sessions up?
```bash
make cli NODE=leaf1
```
```
show network-instance default protocols bgp neighbor
```

### 3.4 Underlay: loopbacks and ECMP
```
show network-instance default protocols bgp routes ipv4 summary
```

### 3.5 Overlay: EVPN routes
```
show network-instance default protocols bgp routes evpn route-type summary
```

### 3.6 The MAC table: local vs EVPN-learned
```
show network-instance mac-vrf-10 bridge-table mac-table all
```

### 3.7 Data plane: ping across racks
Exit the CLI (`quit`), then:
```bash
docker exec clab-evpn-lab-host1 ping -c3 192.168.10.13
```

### 3.8 See the VXLAN packets on the wire
In one terminal, capture on leaf1's uplinks:
```bash
docker exec clab-evpn-lab-leaf1 tcpdump -nni e1-49 udp port 4789
```
In another terminal, ping across racks:
```bash
docker exec clab-evpn-lab-host1 ping -c4 192.168.10.13
```
(Flows are ECMP-hashed. If e1-49 shows nothing, try `e1-50`.)

### 3.9 Tear down
```bash
make destroy
```

---

## 4. Expected output

### 3.3 BGP neighbors on leaf1
```
| Net-Inst | Peer     | Group    | Peer-AS | State       | AFI/SAFI [Rx/Active/Tx] |
| default  | 10.0.0.1 | overlay  | 65000   | established | evpn [3/3/3]            |
| default  | 10.0.0.2 | overlay  | 65000   | established | evpn [3/0/3]            |
| default  | 10.1.0.0 | underlay | 65100   | established | ipv4-unicast [2/2/2]    |
| default  | 10.1.0.4 | underlay | 65100   | established | ipv4-unicast [2/2/3]    |
```
- Two **underlay** peers are the spines' /31 addresses, and two **overlay** peers are the spines' loopbacks.
- `evpn [3/3/3]` vs `[3/0/3]`: leaf1 *receives* the same 3 EVPN routes from both RRs but
  only one copy is *active* (best path). The other is a hot standby.
- Right after deploy you may see `active` / `connect` for up to a minute. That's normal:
  the underlay must come up before the overlay can reach the loopbacks.

### 3.4 IPv4 BGP routes on leaf1
```
| u*> | 10.0.0.1/32 | 10.1.0.0 | i[65100]        |
| u*> | 10.0.0.2/32 | 10.1.0.4 | i[65100]        |
| u*> | 10.0.1.1/32 | 0.0.0.0  | i               |   ← its own loopback
| u*> | 10.0.1.2/32 | 10.1.0.0 | i[65100, 65102] |   ← leaf2, via spine1
| u*> | 10.0.1.2/32 | 10.1.0.4 | i[65100, 65102] |   ← leaf2, via spine2  (ECMP)
```
- Only /32 loopbacks are in BGP, because the `underlay` policy filters everything else.
- **leaf2's loopback appears twice, both `u` (used): that's ECMP.**
- Each spine loopback has only *one* path. The path via the other spine would be
  `65100 65102 65100`, which loop prevention rejects.

### 3.5 EVPN routes on leaf1
```
Type 2 MAC-IP Advertisement Routes
| u*> | 10.0.1.2:10 | AA:C1:AB:1E:5B:72 | 0.0.0.0 | 10.0.0.1 | 10.0.1.2 | 10010 |
| *   | 10.0.1.2:10 | AA:C1:AB:1E:5B:72 | 0.0.0.0 | 10.0.0.2 | 10.0.1.2 | 10010 |
...
Type 3 Inclusive Multicast Ethernet Tag Routes
| u*> | 10.0.1.2:10 | 0 | 10.0.1.2 | 10.0.0.1 | 10.0.1.2 |
| *   | 10.0.1.2:10 | 0 | 10.0.1.2 | 10.0.0.2 | 10.0.1.2 |
```
- Read the Type-2 row as: *"MAC AA:C1:AB:1E:5B:72 lives behind VTEP **10.0.1.2**, VNI **10010**,
  told to me by RR 10.0.0.1"*.
- **IP-address 0.0.0.0** is because this is a pure L2 segment with no gateway (IRB) on the leaf,
  so only the MAC is advertised. MAC+IP routes show up in Milestone 3.
- Each route appears twice, once per RR. The **next hop is always leaf2 (10.0.1.2)**,
  not the spine: route reflectors reflect routes but stay out of the data path.
- MAC addresses are random per deploy.

### 3.6 MAC table on leaf1
```
| Address           | Destination                                         | Type   |
| AA:C1:AB:1E:5B:72 | vxlan-interface:vxlan1.10 vtep:10.0.1.2 vni:10010   | evpn   |  ← host behind leaf2
| AA:C1:AB:47:DD:0C | ethernet-1/2.10                                     | learnt |  ← host2, local
| AA:C1:AB:4E:60:D1 | vxlan-interface:vxlan1.10 vtep:10.0.1.2 vni:10010   | evpn   |  ← host behind leaf2
| AA:C1:AB:77:EE:5D | ethernet-1/1.10                                     | learnt |  ← host1, local
```
`learnt` = classic switch learning from a local port. `evpn` = programmed from a BGP route,
with no flooding needed. This table is where control plane meets data plane.

### 3.8 VXLAN on the wire
```
IP 10.0.1.1.53200 > 10.0.1.2.4789: VXLAN, flags [I] (0x08), vni 10010
IP 192.168.10.11 > 192.168.10.13: ICMP echo request, id 58178, seq 1, length 64
IP 10.0.1.2.51664 > 10.0.1.1.4789: VXLAN, flags [I] (0x08), vni 10010
IP 192.168.10.13 > 192.168.10.11: ICMP echo reply, id 58178, seq 1, length 64
```
Two IP headers per packet: the **outer** one (VTEP → VTEP, UDP 4789, VNI 10010) is all the spines
ever look at; the **inner** one is the hosts' original traffic. The spines know nothing
about 192.168.10.0/24. That's the point of an overlay.

---

## 5. Break it on purpose

Make config changes from the SR Linux CLI (`make cli NODE=…`):
```
enter candidate
set / ...
commit now
```
After each experiment, put it back (or `make redeploy`) and run `make verify`.

### Break it #1 — lose an uplink
On leaf1, shut the link to spine1:
```
enter candidate
set / interface ethernet-1/49 admin-state disable
commit now
show network-instance default protocols bgp neighbor
show network-instance default protocols bgp routes ipv4 summary
```
Ping from a host in another terminal: `docker exec clab-evpn-lab-host1 ping 192.168.10.13`

**What happens (observed):**
| Time | Underlay 10.1.0.0 | Overlay 10.0.0.1 | Route to 10.0.1.2 | Ping |
|---|---|---|---|---|
| 0 s | `active` (down immediately; link is down) | `established` (!) | 1 path, via spine2 only | ✅ no loss |
| ~60 s | `active` | `connect` — closed by **HOLDTIME** | 1 path | ✅ |

**Lessons:**
1. **ECMP gives instant failover.** leaf1 drops the dead path and keeps forwarding via spine2.
2. **Loop prevention in action.** The route to spine1's loopback (10.0.0.1) disappears
   completely. It *could* be reached via spine2 → leaf2 → spine1, but that path contains
   AS65100 twice, so it's rejected.
3. **The overlay session doesn't notice for ~60–90 s.** Its TCP session goes to a loopback,
   not across the dead link, so BGP only notices when the hold timer (default 90 s) expires.
   During that time spine1 is still "up" as an RR. It's harmless here because spine2 also
   reflects everything. In production you add **BFD** (sub-second failure detection) so
   sessions drop in milliseconds. That would be a good first M2 automation exercise.

Restore: `set / interface ethernet-1/49 admin-state enable` → `commit now`.

### Break it #2 — route-target mismatch
On leaf2, import the wrong RT:
```
enter candidate
set / network-instance mac-vrf-10 protocols bgp-vpn bgp-instance 1 route-target import-rt target:65000:99999
commit now
show network-instance default protocols bgp routes evpn route-type summary
show network-instance mac-vrf-10 bridge-table mac-table all
```
**What happens (observed):**
- leaf2's EVPN table shrinks to only its **own** routes (2 MAC-IP + 1 IMET). leaf1's
  routes still arrive from the RRs but match no local import RT, so they're discarded.
- leaf2's MAC table only has its `learnt` local hosts, with no `evpn` entries.
- `host3 → host1` ping: **100% loss**. The BGP sessions are all still `established`.

**Lesson:** "BGP is up" ≠ "the service works". RT is the knob that decides which segments
see each other. It's also how multi-tenancy works (tenant A and tenant B just use different
RTs). Mis-typed RTs are a classic real-world outage; this is why M2 generates config
from a single source of truth instead of hand-editing.

Restore: `import-rt target:65000:10010` → `commit now`. Traffic recovers within ~1 s.

### Break it #3 — VNI mismatch (predict before you run it!)
On leaf2, change the VNI so the two leaves disagree:
```
enter candidate
set / tunnel-interface vxlan1 vxlan-interface 10 ingress vni 10099
commit now
```
**Predict first:** leaf1 says VNI 10010, leaf2 says VNI 10099. Does `host1 → host3` still work?

Then test, capturing on leaf1 at the same time:
```bash
docker exec clab-evpn-lab-leaf1 tcpdump -nni any udp port 4789
```
```bash
docker exec clab-evpn-lab-host1 ping -c3 192.168.10.13
```

**What happens (observed):** ping **still works**, with 0% loss. The capture shows why:
```
e1-49 Out IP 10.0.1.1 > 10.0.1.2.4789: VXLAN, vni 10099   ← leaf1 → leaf2 uses leaf2's VNI
e1-49 P   IP 10.0.1.2 > 10.0.1.1.4789: VXLAN, vni 10010   ← leaf2 → leaf1 uses leaf1's VNI
```
**Lesson:** in EVPN the VNI is **downstream-assigned**: each leaf advertises (in the Type-2/3
route's `Label` field) *which VNI it wants to receive*, and senders use that value. The VNI
doesn't have to match on both ends; **the RT is what defines the segment**. (Many vendors
still recommend symmetric VNIs for operational sanity, and some platforms require them.)
> 中文：VNI 是「接收端說了算」—— 寫在 EVPN 路由的 Label 欄位。真正決定「誰跟誰同一個 segment」的是 RT，不是 VNI。

Restore: `set / tunnel-interface vxlan1 vxlan-interface 10 ingress vni 10010` → `commit now`.
Expect a few seconds of loss while the routes are re-advertised with the new label.

---

## 6. Interview talking points

**"Walk me through your lab."**
> "A 2-spine 2-leaf Clos fabric on Nokia SR Linux in containerlab. Underlay is eBGP per
> RFC 7938: spines share an AS, each leaf has its own, and only loopbacks are advertised, with
> ECMP across both spines. On top of that, an iBGP EVPN overlay with the spines as
> route reflectors, and a VXLAN L2 segment mapping VLAN 10 to VNI 10010. Hosts on
> different leaves are in the same subnet; I verified it end to end with an automated check script
> and by capturing the VXLAN encapsulation on the wire."

**"Why eBGP for the underlay rather than OSPF?"**
> One protocol for underlay and overlay; policy at every hop; it scales to thousands of
> switches; AS-path gives loop prevention for free (spines sharing an AS means no
> valley paths). It's also what large DC and AI fabrics standardize on.

**"Why EVPN instead of flood-and-learn VXLAN?"**
> Control-plane learning: MAC/VTEP state is distributed via BGP (Type-2/Type-3), so there's no
> multicast underlay requirement and much less flooding. It also enables multi-tenancy via
> RT/VRF, active-active multihoming (ESI), and integrated L3 routing (Type-5). Those are next on my
> roadmap.

**"What did you learn by breaking it?"**
> Three things. A loopback-based overlay session survives a link failure until the hold
> timer expires, so BFD matters. An RT mismatch kills a segment while every BGP
> session still shows established, which is why I want intent-based, generated config
> plus state verification rather than hand-typed CLI. And a VNI mismatch *doesn't* break
> anything, because EVPN VNIs are downstream-assigned. I predicted wrong on that one, and
> the packet capture showed me why.

**Connecting to AI infrastructure (good to raise proactively):**
- GPU clusters usually have **separate fabrics**. The **backend / compute fabric** (GPU-to-GPU,
  RoCEv2) is typically a pure L3 eBGP Clos, often rail-optimized, with no VXLAN, because
  lowest latency and lossless behaviour are what matter there. The **frontend fabric** (tenant
  access, storage, management) is where **EVPN/VXLAN multi-tenancy** lives.
- For a GPU *cloud* provider, each customer is a tenant: VNI/VRF per tenant, automated
  onboarding, and isolation guarantees. Doing that by hand doesn't scale, which is exactly the
  problem a network automation platform solves. (Milestones 2 & 3.)
- The eBGP underlay you built here is the same design used for the backend GPU fabric. ECMP
  hashing quality (elephant flows, polarization) becomes a first-class concern there.

> 中文提醒：面試時先講「做了什麼、怎麼驗證」，再講「故意弄壞學到什麼」—— 後者最能展現實戰理解。
