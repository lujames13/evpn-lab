# ROI one-pager: Tembusu Compute

> **Say it in 30 seconds.** I don't know the platform's price, so I don't invent
> one. I work out what faster onboarding and a smaller team are worth, and turn that
> into a break-even: the platform pays for itself if it costs less than about
> **$510k a year**, within a range of $230k–$910k depending on assumptions. I only
> credit the network share of onboarding delay. The biggest possible gain, opening
> Johor earlier, is shown separately and kept out of the break-even, because the
> network is rarely the only thing on that critical path.

Every input is either **measured** (cited from this repository's `metrics/*.json`) or
an **assumption**, labelled and varied below. Prices are in US dollars.

## 1. Inputs

| Input | Value | Type | Source / reasoning |
|---|---|---|---|
| Tenant network ready after the change | 13 s p50, 15 s p95 | Measured | `metrics/m3.json` provisioning_time_s.reachable_s |
| Harm to other tenants during changes | 0 lost of 16,800 | Measured | `metrics/m3.json` hitless |
| Mistake classes rejected before push | 9 | Measured | milestone 3 / 4 tests |
| GPU fleet (Singapore) | 1,024 | Assumption | Discovery |
| Tenant onboardings per year | 40 | Assumption | Start-ups on short reservations; check with the CFO |
| Average GPUs per onboarding | 64 | Assumption | 8 servers |
| Network days per onboarding today | 3 of the 5–10 days | Assumption | Discovery hypothesis 1 |
| Network days after | 0.5 | Assumption | Not 13 s: approvals, cabling checks and the tenant's own setup remain |
| → Days saved, d | 2.5 | Assumption | Varied 1–4 |
| GPU-hour price, p | $2.00 | Assumption | Public H200 rental listings vary widely; varied $1.50–$3.00 |
| Share of recovered days actually billed | 50% | Assumption | Not every tenant would have started earlier |
| Network engineers avoided for Johor | 2 | Assumption | Do it yourself: +3 for 4× GPUs; with the platform: +1. Varied 1–3 |
| Loaded cost per engineer (Singapore) | $180k / year | Assumption | Check with HR |

## 2. Value per year

**V1: GPU-hours recovered by faster onboarding.**

```
40 onboardings × 64 GPUs × d days × 24 h × p × 50% billed  =  30,720 × d × p
base: 30,720 × 2.5 × $2.00  =  $153,600 / year
```

**V2: Engineers not hired for Johor.**

```
2 × $180k  =  $360,000 / year
```

**V3: Avoided incidents.** The lab found two defects of the kind that cause them: up
to 4.5 s blackholes from withdrawal batching, and elastic IPs stuck on the wrong server.
It also found cabling mistakes that break rails silently. In direct GPU-hours this is
small. For example, 4 incidents a year × 256 GPUs × 4 h × $2 ≈ **$8k**. The real cost
is SLA credits and churn, which I can't size without Tembusu's contracts, so it is
**not counted**.

**Break-even: V1 + V2 ≈ $514k / year.** The platform pays for itself if its yearly
cost is below that. The cost includes the licence, the SoftGate servers and the
migration effort spread over 3 years.

## 3. Sensitivity

V1 in $k / year, for days saved and GPU price:

| GPU-hour price | d = 1 day | d = 2.5 days | d = 4 days |
|---|---|---|---|
| $1.50 | 46 | 115 | 184 |
| $2.00 | 61 | **154** | 246 |
| $3.00 | 92 | 230 | 369 |

Break-even (V1 + V2) at the corners:

| Case | V1 | V2 | Break-even / year |
|---|---|---|---|
| Low (d = 1, $1.50, 1 engineer) | $46k | $180k | **$226k** |
| Base | $154k | $360k | **$514k** |
| High (d = 4, $3.00, 3 engineers) | $369k | $540k | **$909k** |

What moves the result: **headcount**, more than GPU price. Even in the low case, V2
accounts for most of the value. So the first question to the CFO is the Johor hiring
plan, not the GPU-hour price.

## 4. Upside kept out of the break-even: opening Johor earlier

If the network build-out is on Johor's critical path and the platform shortens it by
two weeks:

```
3,072 GPUs × 336 h × $2.00 × 60% utilisation  ≈  $1.24M, once
```

This is the largest number on the page and the least certain. Power, cooling,
delivery of the GPUs and contracts usually decide the opening date. I would show it as
a question ("Is the network on your critical path?"), not as a promise.

## 5. What would make this wrong

- Onboarding is slow for reasons other than the network: OS images, storage,
  contracts. V1 then shrinks toward the d = 1 column.
- Tembusu would not hire for Johor anyway and would accept slower onboarding. V2 then
  becomes the cost of the risk taken, not money saved.
- The platform needs more operating effort than assumed. Count it in the yearly cost
  side.
