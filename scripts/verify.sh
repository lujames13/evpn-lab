#!/usr/bin/env bash
# Verify the EVPN/VXLAN fabric, layer by layer, bottom up:
#   1. Underlay  - eBGP sessions up, every loopback reachable, ECMP across both spines
#   2. Overlay   - iBGP EVPN sessions up to both route reflectors
#   3. EVPN      - each leaf learned the other leaf's VTEP (Type-3) and MACs (Type-2)
#   4. Data plane - every host can ping every other host in 192.168.10.0/24
#
# A freshly deployed fabric needs ~1-2 minutes to converge, so each check retries
# until WAIT_SECS (default 180) has passed.
set -uo pipefail

LAB=clab-evpn-lab
WAIT_SECS="${WAIT_SECS:-180}"
SPINES=(spine1 spine2)
LEAVES=(leaf1 leaf2)
declare -A HOST_IP=([host1]=192.168.10.11 [host2]=192.168.10.12 [host3]=192.168.10.13 [host4]=192.168.10.14)
declare -A LOOPBACK=([spine1]=10.0.0.1 [spine2]=10.0.0.2 [leaf1]=10.0.1.1 [leaf2]=10.0.1.2)
declare -A PEER_LEAF=([leaf1]=leaf2 [leaf2]=leaf1)

fails=0
green() { printf '\033[32m%s\033[0m\n' "$*"; }
red()   { printf '\033[31m%s\033[0m\n' "$*"; }
cli()   { docker exec "$LAB-$1" sr_cli "$2" 2>/dev/null; }

# check "<description>" <command...> : retry the command until it succeeds or time runs out
check() {
  local desc="$1"; shift
  local deadline=$(( $(date +%s) + WAIT_SECS ))
  until "$@" >/dev/null 2>&1; do
    if (( $(date +%s) >= deadline )); then red "  FAIL  $desc"; fails=$((fails+1)); return; fi
    sleep 3
  done
  green "  PASS  $desc"
}

# --- predicates ---------------------------------------------------------------

# all <n> BGP neighbors of a group are established
group_established() { # node group expected
  local n
  n=$(cli "$1" "show network-instance default protocols bgp neighbor" | grep -E "\| $2 " | grep -c established)
  [ "$n" -eq "$3" ]
}

# ping a loopback from inside the node's default network-instance, sourced from its own loopback
loopback_ping() { # node target_ip
  docker exec "$LAB-$1" ip netns exec srbase-default ping -c1 -W1 -I "${LOOPBACK[$1]}" "$2"
}

# the remote leaf's loopback is installed with 2 next hops (one via each spine)
ecmp_to_peer() { # leaf
  local peer_lo="${LOOPBACK[${PEER_LEAF[$1]}]}"
  [ "$(cli "$1" "show network-instance default protocols bgp routes ipv4 summary" | grep -cE "u\*>.* ${peer_lo}/32")" -eq 2 ]
}

# Type-3 (IMET) route from the other leaf's VTEP => this leaf knows where to flood BUM traffic
imet_from_peer() { # leaf
  cli "$1" "show network-instance default protocols bgp routes evpn route-type 3 summary" \
    | grep -qE "u\*>.*${LOOPBACK[${PEER_LEAF[$1]}]}"
}

# MAC table of the mac-vrf has entries learned via EVPN (i.e. from the remote leaf)
evpn_macs_learned() { # leaf
  cli "$1" "show network-instance mac-vrf-10 bridge-table mac-table all" | grep -q "evpn"
}

host_ping() { # src_host dst_ip
  docker exec "$LAB-$1" ping -c1 -W1 "$2"
}

# --- run ----------------------------------------------------------------------

echo "== 1. Underlay (eBGP, loopbacks, ECMP)"
for n in "${SPINES[@]}" "${LEAVES[@]}"; do
  check "$n: 2/2 underlay eBGP sessions established" group_established "$n" underlay 2
done
for n in "${LEAVES[@]}"; do
  for t in "${!LOOPBACK[@]}"; do
    [ "$t" = "$n" ] && continue
    check "$n -> $t loopback ${LOOPBACK[$t]} reachable" loopback_ping "$n" "${LOOPBACK[$t]}"
  done
  check "$n: ECMP - ${LOOPBACK[${PEER_LEAF[$n]}]}/32 via both spines" ecmp_to_peer "$n"
done

echo "== 2. Overlay (iBGP EVPN via route reflectors)"
for n in "${SPINES[@]}" "${LEAVES[@]}"; do
  check "$n: 2/2 overlay iBGP EVPN sessions established" group_established "$n" overlay 2
done

echo "== 3. EVPN control plane"
# Generate traffic first so every host MAC gets learned and advertised as a Type-2 route.
for h in "${!HOST_IP[@]}"; do docker exec "$LAB-$h" ping -c1 -W1 -b 192.168.10.255 >/dev/null 2>&1; done
for n in "${LEAVES[@]}"; do
  check "$n: Type-3 IMET route from VTEP ${LOOPBACK[${PEER_LEAF[$n]}]}" imet_from_peer "$n"
  check "$n: remote MACs learned via EVPN (Type-2)" evpn_macs_learned "$n"
done

echo "== 4. Data plane (host full mesh over VXLAN VNI 10010)"
for s in $(printf '%s\n' "${!HOST_IP[@]}" | sort); do
  for d in $(printf '%s\n' "${!HOST_IP[@]}" | sort); do
    [ "$s" = "$d" ] && continue
    check "$s -> $d (${HOST_IP[$d]})" host_ping "$s" "${HOST_IP[$d]}"
  done
done

echo
if (( fails == 0 )); then green "ALL CHECKS PASSED"; else red "$fails CHECK(S) FAILED"; exit 1; fi
