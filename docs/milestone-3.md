# Milestone 3 — Abstraction and automation: `fabricctl`

**Goal:** put a new tenant on the fabric by writing ten lines of intent instead of
fifty lines of switch config, and make the mistakes from milestone 2 impossible to
make, or caught before they reach a switch.

**Business framing:** for a GPU cloud, tenant onboarding time is time to revenue, and
every manual step is a chance to leak one customer's traffic into another's. Milestone 2
showed what a tenant costs by hand: 50 lines on two switches, six IDs that must not
collide, and one wrong route target that merges two tenants without any error. This
milestone replaces that with a small intent-based tool and measures the difference.

```
 intent/                      fabricctl                                       fabric
 ├─ inventory.yaml   ─┐   validate ─ allocate ─ render ─┬─ plan  (JSON-RPC: running config as set-lines, diff)
 └─ tenants/*.yaml   ─┴─▶ (pydantic)  (lock)   (Jinja2) ├─ apply (gNMI Set: 1 transaction per leaf; docker exec for servers)
                              │                         └─ verify (gNMI route tables + ping matrix, from intent)
                       fabric.lock.yaml
```

---

## 1. Concepts

### Intent vs configuration
**Intent** is what the customer asked for: "a VPC called initech with these two
subnets on these two servers". **Configuration** is what the switches need to make it
so: VXLAN interfaces, IRB subinterfaces, mac-vrfs, ip-vrfs, route targets. The intent
here contains no route targets, RDs, VXLAN indices, IRB indices or instance names.
They are all derived, so they can't be mistyped. That is the idea behind every
network automation platform, Netris included: the user describes the VPC, the platform
owns the IDs.

### Inventory vs tenants
`intent/inventory.yaml` describes the hardware: which leaf, which port, which server or
gateway. It changes when someone cables something. `intent/tenants/*.yaml` describes
customers, one file per tenant. It changes when a customer signs up. Keeping them
apart is what lets a new tenant be a new file and nothing else.

### Allocation and the lock file
L3VNIs (from 50001–50999) and VLANs (100–999, unique across the fabric) are allocated
by fabricctl unless the intent pins them. `intent/fabric.lock.yaml` remembers every
allocation, for the same reason Terraform keeps state: without it, adding a tenant at
the top of the list would renumber every tenant below it. A deleted tenant's IDs are
never handed to another tenant.

### Declarative apply in one transaction
`apply` doesn't send "add these lines". For each leaf it sends **one gNMI Set** that
deletes every object fabricctl owns (VPC and V-Net instances, `vxlan1`, `irb0`, and the
tenant settings on server and gateway ports) and re-adds the full desired config.
SR Linux applies a Set as one commit, so the switch only ever sees the net difference:
objects that are no longer in the intent disappear, and unchanged tenants are not
touched. Measured with a ping running through acme during an apply of the full
config: 75 of 75 packets delivered.

---

## 2. Design decisions

| Decision | Choice | Why |
|---|---|---|
| Scope | Tenant layer only (VPC, V-Net, peering). The underlay stays a hand-written startup config | The underlay is built once; tenants change every day. That is where automation pays back |
| Intent format | YAML validated by pydantic, unknown keys rejected | A typo like `route_target:` must be an error, not silently ignored |
| Derived, never written | RT = `target:65000:<L3VNI>`, instance names, VXLAN/IRB indices, peering transit VLAN `1000+(L3VNI-50000)` and /31 `10.255.<L3VNI-50000>.0/31` | Each derived value removes a way to get two tenants mixed up |
| Allocation memory | `fabric.lock.yaml` in git: pins win, then the lock, then lowest free; never reuse | Stable IDs for live tenants; history in the git log |
| Rendering | Jinja2 to SR Linux flat CLI (`set / ...`) | Same format as the hand-written milestone 2 configs, so the two can be compared line by line (golden test) |
| Push | One gNMI Set per leaf: delete owned objects + CLI-origin update | Transactional, declarative (deletes work), one template for test and push. Verified: about 1 s per leaf, no loss for untouched tenants |
| Read for `plan` | JSON-RPC `info flat from running /` | Gives the running config in exactly the rendered format, so `plan` is a real line diff against the switch, not against a cached state |
| Servers and SoftGate | Idempotent shell (`ip link/addr/route`) via `docker exec` | On real servers this is the OS or cloud-init's job, so these lines aren't counted as switch config |
| Where fabricctl runs | In WSL with `uv`; leaves publish gNMI/JSON-RPC to `localhost:5740x/840x` | With Docker Desktop the lab management network isn't reachable from WSL; published ports are (tested both) |
| Verification | Derived from intent: per-VPC route tables (gNMI state) and the full allow/deny ping matrix | A new tenant gets its isolation tests automatically |

### What changed in the repository
- `configs/leaf*.cfg` now hold the underlay only (37 `set` lines each). The tenant
  section is generated.
- The topology no longer configures servers. It only cables them, and adds two
  unassigned servers, **host6** (leaf1 e1-3) and **host7** (leaf2 e1-5), like GPU
  servers waiting for the next customer.
- `make deploy` / `make redeploy` end with `fabricctl apply`. `make verify` runs the
  underlay and overlay checks and then `fabricctl verify`.

---

## 3. Walkthrough

### 3.1 Deploy, verify, test
```bash
make deploy        # containerlab, then fabricctl apply (milestone 2 tenants)
make verify        # 46 checks: 20 underlay/overlay + 26 tenant checks from intent
make test          # 25 unit and golden tests, no lab needed (0.4 s)
make test-lab      # adds, verifies and removes a tenant on the running lab (~30 s)
```

### 3.2 See what the intent becomes
```bash
uv run fabricctl validate                 # allocated IDs per VPC and V-Net
uv run fabricctl render --leaf leaf2      # the generated config
uv run fabricctl plan                     # diff against the running switches
```

### 3.3 Onboard a new tenant
[`examples/tenant-initech.yaml`](../examples/tenant-initech.yaml) is the whole request:
```yaml
vpcs:
  - name: initech
    cidr: 10.20.0.0/16
    vnets:
      - name: initech-1
        subnet: 10.20.1.0/24
        servers: {host6: 10.20.1.11}
      - name: initech-2
        subnet: 10.20.2.0/24
        servers: {host7: 10.20.2.11}
```
```bash
F="--tenants intent/tenants --tenants examples/tenant-initech.yaml"
uv run fabricctl $F plan                  # leaf1 +24, leaf2 +24
uv run fabricctl $F apply -y
uv run fabricctl $F verify --vpc initech  # 24 checks: its routes, its 2 paths, 20 denied paths
uv run fabricctl apply -y                 # remove it again
```
In production the file would go in `intent/tenants/` through a pull request, so the
review, the history and the rollback are git's.

---

## 4. Expected output

### 4.1 Golden test: the generated config is the hand-written one
`tests/test_golden.py` renders the milestone 2 intent and compares it with the
hand-written configs from tag `m2`: **146 of 146 lines identical** (leaf1 51, leaf2 95),
nothing missing, nothing extra. The SoftGate commands match the milestone 2 topology.
The fabric deployed this way passed all 52 checks of the milestone 2 `verify.sh`
before it was replaced by the intent-driven checks.

### 4.2 Apply
```
  leaf1: committed 51 lines in one gNMI transaction
  leaf2: committed 95 lines in one gNMI transaction
  servers/gateways configured: 8/8
apply: switches 2.0s, servers 1.3s, total 3.3s
```

### 4.3 Measurements (`make metrics`, 5 runs, written to `metrics/m3.json`)

| What | By hand (milestone 2) | With fabricctl |
|---|---|---|
| All milestone 2 tenants (3 VPCs, 5 V-Nets, 1 peering) | 146 switch lines + 9 SoftGate lines | **39 lines of intent** |
| One new tenant (1 VPC, 2 V-Nets, 2 leaves) | 50 switch lines, 6 IDs to choose, 2 switches + 2 servers | **10 lines of intent**, 0 IDs to choose |
| Push time, new tenant | — | **3.4 s** median (3.1–3.5) |
| Time until the new tenant's servers reach each other | _manual run pending, see [procedure](m3-manual-timing.md)_ | **12.3 s** median (11.2–12.8) |
| Remove a tenant | delete by hand, object by object | **2.8 s** median (2.7–2.9) |
| Mistakes caught before the switch | none (the switch accepts a wrong RT) | 7 rule classes + unknown keys, each with a test |

The gap between push (3.4 s) and reachable (12.3 s) is the fabric, not the tool:
Type-5 routes travelling leaf → route reflector → leaf, then ARP. Reporting the two
separately keeps the tool's number honest.

### 4.4 Rejected intent
```
intent rejected, 2 problem(s):
  - V-Net hooli-1: host1 address 10.30.1.1 is the gateway address
  - server host1 (ethernet-1/1) is claimed by more than one V-Net: ['acme-1', 'hooli-1']
```
All problems are reported at once, and nothing is pushed.

---

## 5. Break it on purpose

### Break it #1 — the milestone 2 route-target typo, again
Repeat milestone 2's Break it #1 by hand on leaf2 (globex imports acme's RT), then ask fabricctl:
```
$ uv run fabricctl plan
leaf1: +0 -0
leaf2: +1 -1
  - set / network-instance vpc-globex protocols bgp-vpn bgp-instance 1 route-target import-rt target:65000:50001
  + set / network-instance vpc-globex protocols bgp-vpn bgp-instance 1 route-target import-rt target:65000:50002
```
`plan` points at the exact line. `fabricctl verify` fails the two globex paths
(`host2 <-> host4: no reply`), and one `apply -y` (2.7 s) puts it back.

Honest gap: the **route-table** check still passed, because globex on leaf2 holds
acme's `10.10.1.0/24` with the same prefix and the same route type. Only the ping matrix
caught it. A stricter check would compare the EVPN label (L3VNI) of each route with
the VPC's own. This is the milestone 2 lesson again: control-plane checks are not
enough on their own, so the data-plane matrix stays.

### Break it #2 — try to write a route target
```
intent rejected, 1 problem(s):
  - bad.yaml: vpcs.0.route_target: Extra inputs are not permitted
```
There is no field for it. The class of mistake from milestone 2 can't be expressed.

### Break it #3 — overlapping VPCs can't be peered (yet)
Peering acme with globex (both `10.10.0.0/16`) is rejected: *"overlapping VPCs can
only be connected through NAT (milestone 4)"*. Without the check, the SoftGate would
get two routes for the same prefix and silently send one tenant's traffic to the other.

---

## 6. Netris mapping

| In this lab | Netris | Notes |
|---|---|---|
| `tenants/*.yaml` VPC / V-Net | VPC / V-Net objects (web console, API, Terraform provider, Kubernetes CRDs) | Same abstraction level: the user gives names, subnets and ports |
| `fabric.lock.yaml` | Netris controller database / IPAM | Netris allocates VNIs and VLANs centrally; the lock is the file-based version |
| `plan` / `apply` | Terraform provider plan/apply; the controller pushing to switch agents | Netris pushes through an agent on each switch, not gNMI |
| `verify` matrix | (no built-in equivalent seen in the docs) | Product feedback idea: a per-VPC isolation test in the controller |
| `inventory.yaml` | Inventory (switches, links, servers) | Netris discovers much of it; here it is written down |

---

## 7. Interview talking points

- **"Why intent-based?"** The milestone 2 RT typo merged two tenants without any error
  from the switch. In the intent, RTs aren't a field, so that mistake can't be made.
  10 lines instead of 50 is the convenience; removing whole classes of error is the reason.
- **"How do you make config push safe?"** One gNMI Set per device is one transaction.
  Delete-everything-owned plus re-add, inside that transaction, gives declarative
  replace semantics, and I measured that it doesn't disturb untouched tenants (75/75
  pings during a full re-apply).
- **"How do you know the generated config is right?"** The golden test: the generator
  reproduces 146 of 146 lines of a hand-built, verified config. Then the same 52 checks
  passed on the generated fabric.
- **"Why a lock file?"** Allocation must be stable: adding a tenant must not renumber
  a live one, and a deleted tenant's VNI must not be handed to a new customer while
  stale routes might still exist somewhere.
- **"What did you measure?"** Push 3.4 s, reachable 12.3 s, both medians of 5, reported
  separately because the second includes EVPN convergence.
- **Business angle:** onboarding drops from "an engineer, two switches and a checklist"
  to a reviewed ten-line file, and the isolation test for the new customer comes free.
  That is the pitch of a network automation platform for GPU clouds, built small.

## 8. Limits and next steps

- The SoftGate forwards between all VPCs attached to it. With one peering that is
  correct; with several, it needs a forwarding policy (only listed pairs).
- Transit /31s are derived from the L3VNI, which limits peered VPCs to L3VNI 50001–50255.
- `verify` should also compare each route's EVPN label with the VPC's L3VNI (see Break it #1).
- A Kubernetes operator wrapping the same model in CRDs is on the roadmap, not built.
