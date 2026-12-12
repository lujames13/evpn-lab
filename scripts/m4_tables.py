"""Print the milestone 4 result tables (Markdown) from metrics/m4.json, so the figures in
docs/milestone-4.md are copied from the measurement, not typed. Usage:
    uv run python scripts/m4_tables.py
"""

import json
from pathlib import Path

M = json.loads((Path(__file__).resolve().parent.parent / "metrics/m4.json").read_text())


def ms(s, key="p50"):
    if not s:
        return "–"
    v = s[key]
    return f"{v / 1000:.2f} s" if v >= 1000 else f"{v:.0f} ms"


def rng(s):
    return f"{ms(s, 'min')}–{ms(s, 'max')}" if s else "–"


def convergence():
    c = M["convergence"]
    det = c["detection"]
    print(f"Probe: {len(c['flows'])} flows at {c['rate_pps_per_flow']} packets/s each "
          f"(resolution {c['resolution_ms']:.0f} ms). Baseline with no failure: "
          f"{c['baseline']['cross_rail_lost'] + c['baseline']['same_rail_lost']} lost of "
          f"{c['baseline']['cross_rail_sent'] + c['baseline']['same_rail_sent']:,}.\n")
    print("| Failure | Detection | n | Outage p50 | p95 | min–max | Restore (max) | Same-rail lost |")
    print("|---|---|---|---|---|---|---|---|")
    names = {"bfd": "BFD + rapid withdrawal", "bfd-batched": "BFD, SR Linux default batching",
             "bgp-3-9": "BGP 3 s / 9 s", "bgp-default": "BGP default 30 s / 90 s"}
    for key, cell in c["cells"].items():
        mode, d = key.split("/")
        f = cell["failure_outage_ms"]
        print(f"| {mode} | {names[d]} | {cell['runs']} | {ms(f)} | {ms(f, 'p95')} | {rng(f)} | "
              f"{ms(cell['restore_outage_ms'], 'max')} | {cell['same_rail_lost']} of {cell['same_rail_sent']:,} |")
    print()
    for d, v in det.items():
        print(f"- {d}: negotiated hold {v['negotiated_hold_time']} s, BFD {v['bfd_session_to_spine1']}"
              + (f" at {v['bfd_active_transmit_interval_us'] / 1000:.0f} ms" if v.get("bfd_active_transmit_interval_us") else "")
              + f", rapid withdrawal {v.get('rapid_withdrawal')}")
    skipped = {k: v["runs_where_no_flow_used_the_failed_link"] for k, v in c["cells"].items()
               if v["runs_where_no_flow_used_the_failed_link"]}
    ooo = sum(v["out_of_order"] for v in c["cells"].values())
    dup = sum(v["duplicates"] for v in c["cells"].values())
    print(f"- runs where no probe flow used the failed link (excluded): {skipped or 'none'}; "
          f"out-of-order {ooo}, duplicates {dup}")
    e = M.get("ecmp")
    if e:
        print(f"\nECMP: {e['flows']} cross-rail flows, share per uplink {e['share_per_uplink']}, "
              f"max/mean {e['max_over_mean']}, lost {e['lost']}")


def nat():
    n = M["nat"]
    r = n["rfc4787"]
    print("| RFC 4787 | Result | Observed |")
    print("|---|---|---|")
    eim = r["REQ-1_endpoint_independent_mapping"]
    print(f"| REQ-1 endpoint-independent mapping | {'PASS' if eim['pass'] else 'FAIL'} | same mapping "
          f"{eim['observed'][0]} towards 2 destinations |")
    hp = r["REQ-9_hairpinning"]
    print(f"| REQ-9 hairpinning | {'PASS' if hp['pass'] else 'FAIL'} | {hp['path']}, source seen "
          f"{hp['observed_source']} |")
    if t := r.get("REQ-5_mapping_kept_2_minutes"):
        print(f"| REQ-5 UDP mapping lives >= 2 min | {'PASS' if t['pass'] else 'FAIL'} | reply after "
              f"{t['silence_s']} s of silence delivered; timeout {t['conntrack_udp_timeout_s']} s |")
    print(f"| Port preservation | {'yes' if r['port_preserved'] else 'no'} | (informational) |")
    print(f"| REQ-8 filtering | reported | {r['filtering_observed']['behaviour']} |")
    m = n["elastic_ip_move"]
    print(f"\nElastic IP move, n={m['runs']}: new server reached after p50 {m['time_to_new_server_s']['p50']} s "
          f"/ p95 {m['time_to_new_server_s']['p95']} s (max {m['time_to_new_server_s']['max']} s); "
          f"apply p50 {m['apply_s']['p50']} s; EIP packets lost p50 {m['outage_ms']['p50']} ms / max "
          f"{m['outage_ms']['max']} ms; runs where traffic reached the new server {m['runs_where_new_server_got_traffic']}/{m['runs']}")
    h = n["hitless_during_nat_changes"]
    print(f"Hitless: {h['packets_lost']} lost of {h['packets_sent']:,} ({h['runs_with_any_loss']} runs with loss)")


def cost():
    c = M["config_cost"]
    print(json.dumps(c, indent=1))
    s = M["scale_curve"]
    print("\n| GPU servers | Rail leaves | Clusters | Intent lines | Switch lines | validate + allocate + render |")
    print("|---|---|---|---|---|---|")
    for p in s["points"]:
        print(f"| {p['gpu_servers']:,} | {p['rail_leaves']} | {p['clusters']} | {p['intent_lines']} | "
              f"{p['switch_lines']:,} | {p['validate_allocate_render_s']} s |")


for name, fn in (("convergence", convergence), ("nat", nat), ("cost", cost)):
    print(f"\n===== {name}")
    try:
        fn()
    except KeyError as e:
        print(f"(not measured yet: {e})")
