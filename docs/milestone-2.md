# Milestone 2 — L3 multi-tenancy: VPCs on an EVPN fabric

**Goal:** run several customers on one physical fabric with hard isolation, even
when they use the same IP addresses, and connect two of them on purpose through a
gateway (VPC peering).

**Business framing:** a GPU cloud makes money by renting the same hardware to many
tenants. Every tenant expects its own private network, the way an AWS or GCP VPC
works. If isolation is weak, the cloud can't sell to enterprises. If isolation needs a
new physical network per tenant, the cloud can't onboard tenants quickly. This
milestone builds that isolation on the fabric from M1.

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

---

## 1. Concepts

### VPC = ip-vrf + L3VNI
A **VRF** (on SR Linux, a network-instance of type `ip-vrf`) is a separate routing
table on the switch. An interface in VRF A can't reach a route in VRF B, because
the lookup happens in a different table. That's the isolation boundary.

Across the fabric, each VRF gets an **L3VNI**: a VXLAN network identifier that tags
routed traffic belonging to that VRF. When leaf1 sends acme traffic to leaf2, the
VXLAN header carries VNI 50001. leaf2 sees 50001, looks up `vpc-acme`, and never
touches globex's table.

In Netris terms this is exactly a **VPC**: "a logically isolated virtual network
that acts like a VRF", with one L3VNI per VPC.

### V-Net = subnet + gateway
A **V-Net** is one subnet attached to a VPC. Here it is a `mac-vrf` (bridge domain)
for the hosts' VLAN, plus an **IRB** interface (`irb0.<n>`) that is the subnet's
default gateway and sits inside the VPC's ip-vrf.

### EVPN Type-5 (IP Prefix route)
M1 used Type-2 (MAC/IP) and Type-3 (flood list) routes to stretch one L2 segment.
For routed tenants, a leaf advertises each local subnet as a **Type-5** route carrying:
- the prefix (`10.10.1.0/24`)
- a **route distinguisher** (RD, `10.0.1.1:50001`), which makes the same prefix from
  two VPCs unique inside BGP
- a **route target** (RT, `target:65000:50001`), which decides which VRFs import it
- the L3VNI (50001) to use in the data plane
- the router MAC of the advertising leaf, used as the inner destination MAC

**RD vs RT** is a common interview question: the RD keeps overlapping prefixes from
overwriting each other in BGP; the RT decides who gets the route. Isolation is enforced
by the RT.

### Symmetric routing
The ingress leaf routes the packet into the L3VNI, and the egress leaf routes it out
of the L3VNI into the destination subnet. Both leaves route. The benefit is that
a leaf only needs the subnets that have ports on it (no need to configure every
subnet everywhere), which is what lets this design scale to many tenants.

### Overlapping IPs
acme and globex both use `10.10.1.0/24` and `10.10.2.0/24`, and leaf1 has
**two interfaces with the same IP `10.10.1.1/24`**, one in each VRF. This is normal
in a real cloud: tenants pick their own addressing, and the platform must cope.

### VPC peering
Sometimes two VPCs *should* talk, for example a tenant and a shared storage or
image-registry service. This lab connects `vpc-acme` and `vpc-shared` through
**softgate1**, a Linux router with one VLAN into each VPC. Each VPC has a static
route to the peer's prefix via softgate1, and the static route is advertised as
Type-5 like any other VPC route. globex is not peered, and the checks prove it
can't reach shared services.

---

## 2. Design decisions

| Decision | Choice | Why |
|---|---|---|
| Tenant model | One ip-vrf per tenant (VPC), one mac-vrf + IRB per subnet (V-Net) | Mirrors the VPC/subnet model customers know from public clouds and from Netris |
| VNI plan | L3VNI `500xx` per VPC; RT `target:65000:<L3VNI>` | The RT is derived from the VNI, so it can't drift. Same convention Netris uses (`<prefix>:<L3VNI>`) |
| Where V-Nets live | Only on leaves with ports in them | Each leaf carries only the state it needs. `vpc-shared` exists only on leaf2 |
| Subnet stretching | None: each V-Net is local to one leaf; inter-leaf traffic is routed | Smaller failure domain, no flooding between racks. Stretched L2 was covered in M1 |
| Overlap | acme and globex use identical subnets on purpose | Proves isolation comes from the VRF, not from the addressing |
| Peering | Gateway (softgate1) with static routes, not route-target leaking | RT leaking did not forward on this platform (see Break it #3); a gateway is also where policy and NAT go in M4 |
| Same VLAN IDs across tenants? | No, but they could be: VLANs are port-local here | Kept distinct to make captures easy to read |

### Address and ID plan

| Host | Tenant | Leaf / port | V-Net | VLAN | Address | Gateway |
|---|---|---|---|---|---|---|
| host1 | acme | leaf1 e1-1 | acme-1 | 101 | 10.10.1.11/24 | 10.10.1.1 |
| host2 | globex | leaf1 e1-2 | globex-1 | 201 | 10.10.1.21/24 | 10.10.1.1 |
| host3 | acme | leaf2 e1-1 | acme-2 | 102 | 10.10.2.11/24 | 10.10.2.1 |
| host4 | globex | leaf2 e1-2 | globex-2 | 202 | 10.10.2.21/24 | 10.10.2.1 |
| host5 | shared | leaf2 e1-3 | shared-1 | 991 | 10.99.0.10/24 | 10.99.0.1 |
| softgate1 | (peering) | leaf2 e1-4 | transit | 1001 / 1099 | 10.255.1.1/31, 10.255.99.1/31 | — |

---

## 3. Walkthrough

### 3.1 Deploy and verify
```bash
make deploy        # or: make redeploy, if the M1 lab is still running
make verify
```
`make verify` now runs 52 checks in five layers and ends with the reachability matrix
(section 4.1). Allowed paths are retried until the fabric converges. Denied paths are
tested once, after every allowed path works, so a slow fabric can't fake a pass.

### 3.2 The overlap, on one switch
```bash
make cli NODE=leaf1
show interface irb0 brief
info from state network-instance vpc-acme route-table ipv4-unicast | grep "route 10"
info from state network-instance vpc-globex route-table ipv4-unicast | grep "route 10"
```
The same `10.10.1.0/24` is local in both VRFs, on the same box.

### 3.3 Type-5 routes: same prefix, different RD, different RT
```bash
show network-instance default protocols bgp routes evpn route-type 5 summary
show network-instance default protocols bgp routes evpn route-type 5 prefix 10.10.2.0/24 detail
```

### 3.4 Watch the L3VNI pick the tenant
```bash
docker exec clab-evpn-lab-leaf1 tcpdump -nni e1-49 udp port 4789     # try e1-50 too (ECMP)
docker exec clab-evpn-lab-host1 ping -c1 10.10.2.11    # acme
docker exec clab-evpn-lab-host2 ping -c1 10.10.2.21    # globex
```

### 3.5 Peering through softgate1
```bash
docker exec clab-evpn-lab-host1 traceroute -n 10.99.0.10   # acme -> shared: works, via 10.255.1.1
docker exec clab-evpn-lab-host2 ping -c2 10.99.0.10        # globex -> shared: no route
```
```
 1  10.10.1.1     acme-1 gateway on leaf1
 2  10.1.0.3      leaf2 (routed over VXLAN, L3VNI 50001)
 3  10.255.1.1    softgate1, acme side
 4  10.255.99.0   leaf2, now in vpc-shared
 5  10.99.0.10    host5
```

---

## 4. Expected output

### 4.1 Reachability matrix (end of `make verify`)
```
  src \ dst       host1(acme)     host2(globex)   host3(acme)     host4(globex)   host5(shared)
  host1(acme)     -               isolated        reach           isolated        reach
  host2(globex)   isolated        -               isolated        reach           isolated
  host3(acme)     reach           isolated        -               isolated        reach
  host4(globex)   isolated        reach           isolated        -               isolated
  host5(shared)   reach           isolated        reach           isolated        -

ALL CHECKS PASSED
```
8 allowed paths, 12 denied paths, 20/20 as designed. Note that `host1 -> 10.10.1.21`
is denied even though 10.10.1.21 is inside host1's own subnet: in acme's world that
address doesn't exist.

### 4.2 Type-5 routes on leaf2 (same prefix, two tenants)
```
| u*>  | 10.0.1.1:50001 | 0 | 10.10.1.0/24 | 10.0.0.1 | 0 | 10.0.1.1 | 50001 | 0.0.0.0 |
| u*>  | 10.0.1.1:50002 | 0 | 10.10.1.0/24 | 10.0.0.1 | 0 | 10.0.1.1 | 50002 | 0.0.0.0 |
```
Same prefix and next hop. The RD (`:50001` vs `:50002`) keeps them apart in BGP, and the
label (L3VNI) keeps them apart in the data plane.

### 4.3 VXLAN on the wire
```
IP 10.0.1.1.51131 > 10.0.1.2.4789: VXLAN, flags [I] (0x08), vni 50001
IP 10.10.1.11 > 10.10.2.11: ICMP echo request          <- acme
IP 10.0.1.1.62553 > 10.0.1.2.4789: VXLAN, flags [I] (0x08), vni 50002
IP 10.10.1.21 > 10.10.2.21: ICMP echo request          <- globex
```
Same two VTEPs, same uplink, same outer IPs. Only the VNI says which tenant a packet
belongs to.

### 4.4 Configuration cost (baseline for M3)

| What | Lines of switch config | Devices touched |
|---|---|---|
| One VPC with one V-Net, on one leaf | 25 | 1 |
| One tenant like acme (2 V-Nets on 2 leaves) | 50 | 2 |
| Peering acme <-> shared via softgate1 | 15 (leaf2) + 9 (softgate1) | 2 |
| All of M2 (3 VPCs, 5 V-Nets, 1 peering) | 146 (leaf1 51 + leaf2 95) | 3 |

Every tenant needs a set of IDs that must not collide: VLANs, an L3VNI, an RT, IRB
indices, a /31 for each peering. Allocating them by hand is where mistakes happen. M3
replaces this table with a few lines of YAML and measures the difference.

---

## 5. Break it on purpose

### Break it #1 — one wrong route target merges two tenants
On leaf2, make globex import acme's RT (a one-word typo in real life):
```bash
make cli NODE=leaf2
enter candidate
set / network-instance vpc-globex protocols bgp-vpn bgp-instance 1 route-target import-rt target:65000:50001
commit now
```
Observed:
- leaf2's `vpc-globex` now holds acme's `10.10.1.0/24` (label 50001) and has lost
  globex's own.
- host4 (globex) can no longer reach host2, a host *in its own tenant*: its packets
  are tunnelled with VNI 50001 and land in **acme's** routing table on leaf1.
- Nothing in BGP complains. Every session stays up.

So the RT is both the isolation boundary and a single point of failure. A wrong RT
doesn't produce a clean error; it misroutes one tenant's traffic into another's VRF.
That's the argument for generating RTs from intent (M3) and for checking isolation
continuously (section 4 of `verify.sh`).

Restore with `import-rt target:65000:50002`.

### Break it #2 — the config that silently didn't load
While building this milestone, leaf2 booted with the whole peering section missing,
and containerlab and SR Linux reported no error. The SR Linux CLI log
(`/var/log/srlinux/debug/ramdisk/sr_cli.log`) showed the cause: an apostrophe in a
*comment* (`the peer's prefixes`) opened a quoted string that swallowed every line
after it.

The lesson for a field engineer is to verify the *running* state, not the file you
pushed. `make verify` now starts with a lint check (section 0) for exactly this, and
the state checks in section 3 would have caught it anyway (`vpc-acme static route
10.99.0.0/24` fails).

### Break it #3 — route-target leaking: control plane right, data plane wrong
The first peering design used the textbook approach: both VPCs export and import an
extra "peering" RT (`target:65000:9001`), which is also how Netris describes VPC peering
on its Ethernet switches. Observed on this lab:

1. **Across leaves:** leaf1's `vpc-acme` imported `10.99.0.0/24` with VNI 50099, the
   route was active and FIB-programmed with no errors, and yet a capture on leaf1's
   uplinks showed **zero** VXLAN packets. leaf1 had no local VXLAN interface for VNI
   50099.
2. **Adding the peer VRF to leaf1** (Netris does instantiate a VPC's VRF on switches that
   take part in a peering) didn't help.
3. **Local leaking** with SR Linux `inter-instance-policies` installed the leaked routes
   on leaf2 (`leaked true`, active, FIB ok), but host3 → host5 on the *same leaf* still
   never left the switch.

Conclusion: the containerized SR Linux datapath in this lab didn't forward between VRFs,
even though every control-plane indicator said it should. I did not find a root
cause. It may well work on hardware. I switched to a gateway design that works on any
datapath. The general lesson: **"the route is installed" is not "traffic flows"**.
Always prove the data plane with a capture or a ping.

---

## 6. Netris mapping

| In this lab | Netris object | What Netris adds |
|---|---|---|
| `ip-vrf vpc-acme` + L3VNI 50001 + RT `65000:50001` | VPC | Allocates the L3VNI and RT; instantiates the VRF only where needed |
| `mac-vrf vnet-acme-1` + `irb0.101` + VLAN 101 | V-Net | Allocates VLAN/VNI and gateway from IPAM; tenant picks switch ports |
| softgate1 + static routes | VPC peering / SoftGate | Peering as one object, no transit /31s to plan |
| `verify.sh` section 4 | (no equivalent shown in docs) | — feedback idea: a built-in isolation test per VPC |
| Per-tenant ID table in 4.4 | IPAM + resource allocation | Collisions become impossible instead of "be careful" |

---

## 7. Interview talking points

- **"How do you give tenants overlapping IPs on one fabric?"** One VRF per tenant, an
  L3VNI per VRF, and Type-5 routes with a per-VRF RD. Show leaf1 holding `10.10.1.1/24`
  twice.
- **"RD vs RT?"** RD makes a prefix unique in BGP; RT decides which VRF imports it.
  Break it #1 shows a wrong RT misroutes one tenant's traffic into another tenant's VRF
  with no error.
- **"Why symmetric routing / why not stretch everything?"** Leaves only hold the subnets
  they serve, failure domains stay small, and there's no flooding between racks. Stretch
  only when a workload needs L2 adjacency.
- **"How would you connect two VPCs?"** RT import/export (pure control plane) or a gateway
  (adds policy and NAT). Overlapping tenants can only be connected through NAT, which
  is the M4 SoftGate.
- **"Tell me about a time the obvious design didn't work."** Break it #3: control plane
  correct, data plane dropping, proved with captures, changed the design, documented it.
- **Business angle:** isolation is what lets a GPU cloud sell the same hardware to
  multiple enterprise tenants. The manual cost (50 lines, 2 devices, 6+ IDs per tenant)
  is what makes tenant onboarding slow, and onboarding time is time-to-revenue.
