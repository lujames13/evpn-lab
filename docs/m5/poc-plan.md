# Proof-of-concept plan: Tembusu Compute

> **Say it in 30 seconds.** The proof of concept takes four weeks in two phases. The
> first is a digital twin on NVIDIA Air, which costs no hardware and checks the tenant
> model and the workflow. The second is a small hardware pod that re-runs the same
> failure tests I ran in my lab, this time at line rate with real BFD. Every success
> criterion is a number with an owner, agreed before we start. That way the go/no-go
> is a reading of results, not a debate.

## 1. Scope

**In scope:** the four hypotheses from [discovery](discovery.md) and requirements R1–R6
from the [HLD](hld.md).

**Out of scope:**
- the Johor design;
- NCCL performance tuning, which belongs to the GPU team, although we record busbw
  during the failure tests;
- connecting the platform to the billing system.

## 2. Phases

| Week | Phase | Where | What happens |
|---|---|---|---|
| 0 | Agree | Workshop | Agree the success criteria, owners, test list and the 3 tenant scenarios (start-up, university, bank) |
| 1 | Phase 0: digital twin | NVIDIA Air + platform controller | Model the Singapore fabric. Onboard the 3 tenants through the API. Run the 9 mistake classes. Generate the isolation report for the bank's auditor. |
| 2–3 | Phase 1: hardware pod | 2 spines, 2 rail leaves, 4 GPU servers, 2 SoftGate HS, traffic generator, UFM with 2 InfiniBand servers | Run the same tenants on real switches, then the failure matrix, NAT and InfiniBand partition tests |
| 4 | Readout | Workshop | Results against the criteria, gaps, go/no-go, Johor plan |

## 3. Success criteria

| # | Criterion | Target | Measured how | Owner |
|---|---|---|---|---|
| S1 | Time from tenant request to first packet (VPC + 2 V-Nets + SNAT) | p95 < 15 min, n ≥ 10 | API timestamp to the first probe packet | Platform team |
| S2 | Existing tenants during adds and removals | 0 packets lost | Sequenced probe in 3 other tenants (lab method, milestone 3) | Network lead |
| S3 | Mistakes rejected before push | 9 of 9 classes, including a swapped GPU cable | Test list from milestone 3 / 4; each must fail *before* any switch changes | Network lead |
| S4 | Same-rail traffic during a spine-link failure | 0 lost; busbw dip recorded | Traffic generator plus `all_reduce_perf` across the failure | GPU team + network lead |
| S5 | Cross-rail outage, carrier loss | p95 < 50 ms, n = 20 | Loss-derived (RFC 6412/6413), line-rate generator | Network lead |
| S6 | Cross-rail outage, silent loss (bad optic) | p95 < 1 s with hardware BFD, n = 20 | Same, loss injected in the middle of the link | Network lead |
| S7 | Planned drain | 0 lost | GSHUT or the platform's maintenance mode, then shut the link | Network lead |
| S8 | NAT behaviour | RFC 4787 REQ-1, 5, 9 pass; elastic IP move p95 < 10 s, 0 loss for others | Lab NAT tests, run against SoftGate HS | Platform team |
| S9 | Bank isolation evidence | Report accepted by the bank's compliance lead | Generated report vs their control list | Compliance |
| S10 | InfiniBand partition from the same tenant object | Partition created and removed through the platform, nothing done by hand in UFM | UFM audit log | Network lead |

Targets S5 and S6 are starting points for the workshop. The customer's own failure
budget wins. My lab numbers (22 ms carrier, 2.6 s silent with BFD at 1 s) are
container results and are **not** the targets. Only the method carries over.

## 4. Go / no-go

- **Go:** S1–S4 and S9 pass. These are the business case: time to tenant, no harm to
  others, no mistakes, rails hold, and the bank can sign.
- **Go with an action plan:** one of S5–S8 or S10 misses, with a known cause and a
  date for the fix.
- **No-go:** any of S2, S3 or S9 fails without a fix. Those are trust issues, not
  tuning issues.

## 5. Risks

| Risk | Mitigation |
|---|---|
| Hardware for the pod arrives late | Phase 0 needs no hardware. If phase 1 slips a week, the readout uses phase 0 results and a dated plan. |
| The InfiniBand team doesn't release servers for the test | S10 runs on 2 spare nodes or is moved to a later phase. Agree this in week 0. |
| The auditor's control list is unknown until week 3 | Ask for it in week 0. S9 depends on it. |
| The success criteria move during the PoC | Signed criteria in week 0. Changes are logged, not silently accepted. |

## 6. What I bring from the lab

- The probe and failure matrix (`scripts/probe.py`, `scripts/metrics_m4.py`), as a test
  plan to repeat with a hardware traffic generator.
- The mistake test list (milestone 3 §4, milestone 4 break-it #1).
- The isolation-matrix idea (`make verify`) as a starting point for the bank's report.
