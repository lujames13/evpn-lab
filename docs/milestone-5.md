# Milestone 5: the solutions-architect package

Milestones 1–4 answer "can I build it?". This one answers **"how would I take it to a
customer?"** The customer is fictional: **Tembusu Compute**, a Singapore neocloud.
- **Fleet:** 1,024 H200 GPUs, and a 3,072-GPU second site planned in Johor.
- **Team:** two network engineers.
- **Onboarding:** tenants wait 5 to 10 days for their networks.
- **The deal at stake:** a bank whose contract depends on an isolation audit.

Each document is short and opens with a "say it in 30 seconds" summary. Every number
from the lab is cited from `metrics/*.json`. Every other number is labelled as an
assumption.

| Document | Question it answers | Built on |
|---|---|---|
| [Discovery](m5/discovery.md) | What is actually slowing revenue, and which answer changes which design decision? | Questions by stakeholder, fit / no-fit signals, four hypotheses |
| [High-level design](m5/hld.md) | What does the network look like, and why? | Three fabrics, tenant model, indicative sizing (1,024 GPUs → 32 rail leaves + 8 spines), alternatives, lab vs hardware |
| [PoC plan](m5/poc-plan.md) | How do we prove it in four weeks, without a debate at the end? | Digital twin, then hardware pod; 10 numeric criteria with owners; go/no-go |
| [ROI one-pager](m5/roi.md) | Is it worth it, without inventing a price? | Break-even ≈ $514k / year (range $226k–$909k); headcount matters more than GPU price |
| [Product feedback](m5/product-feedback.md) | What should product management hear from the field? | 6 items: 4 measured in the lab, 2 from discovery, each with how to verify |

## How the lab feeds the package

| Lab result | Where it is used |
|---|---|
| 10 lines of intent → network reachable in 13 s, 0 loss for others (milestone 3) | ROI input, PoC S1–S2 |
| 9 mistake classes rejected before push, including miscabling (milestones 3–4) | HLD decisions, PoC S3 |
| 0 of 8.27 M same-rail packets lost across 165 link failures (milestone 4) | HLD backend choice, PoC S4 |
| Withdrawal batching: 2.8 s → 22 ms (milestone 4) | HLD decision, product feedback 1 |
| Elastic IP stuck on the old server (conntrack), fixed (milestone 4) | Product feedback 2, PoC S8 |
| VLAN pool caps the fabric at 112 eight-rail clusters (milestone 4) | HLD sizing, product feedback 3 |
| What a container lab can't prove (milestone 4 §4.6) | HLD §6, PoC criteria |

## What this milestone is not

- It is not a Netris proposal. I haven't used the product. Netris terms (VPC, V-Net,
  Server Cluster, SoftGate) are used because they fit, and every claim about the
  product is marked as something to verify.
- It is not a real customer. Tembusu Compute, its numbers and its bank are made up to
  make the documents concrete.
- It is not a deck. The material is meant to be talked through, on a whiteboard if
  needed.
