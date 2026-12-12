#!/usr/bin/env bash
# Verify the multi-tenant EVPN/VXLAN fabric, layer by layer, bottom up:
#   0. Configs    - startup configs are safe to load (no quote characters in comments)
#   1. Underlay   - eBGP sessions up, BFD up on every fabric link, every loopback
#                   reachable, ECMP across both spines
#   2. Overlay    - iBGP EVPN sessions up to both route reflectors
#   3. Tenants    - fabricctl verify: per-VPC route tables, the allow/deny reachability
#                   matrix (frontend servers and every GPU NIC) and north-south (SNAT,
#                   elastic IPs), all derived from intent/ (a new tenant is checked automatically)
#
# A freshly deployed fabric needs ~1-2 minutes to converge, so "should work" checks
# retry until WAIT_SECS (default 180) has passed. "Should fail" checks run once, after
# everything that should work already does.
set -uo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.." && LAB=clab-evpn-lab
WAIT_SECS="${WAIT_SECS:-180}"
SPINES=(spine1 spine2)
LEAVES=(leaf1 leaf2 rail1 rail2)
declare -A LOOPBACK=([spine1]=10.0.0.1 [spine2]=10.0.0.2 [leaf1]=10.0.1.1 [leaf2]=10.0.1.2 [rail1]=10.0.1.3 [rail2]=10.0.1.4)
declare -A PEER_LEAF=([leaf1]=leaf2 [leaf2]=leaf1 [rail1]=rail2 [rail2]=rail1)
declare -A FABRIC_LINKS=([spine1]=4 [spine2]=4 [leaf1]=2 [leaf2]=2 [rail1]=2 [rail2]=2)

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

# check_absent "<description>" <command...> : the command must FAIL (run once, no retry)
check_absent() {
  local desc="$1"; shift
  if "$@" >/dev/null 2>&1; then red "  FAIL  $desc"; fails=$((fails+1)); else green "  PASS  $desc"; fi
}

# --- predicates ---------------------------------------------------------------

# all <n> BGP neighbors of a group are established
group_established() { # node group expected
  local n
  n=$(cli "$1" "show network-instance default protocols bgp neighbor" | grep -E "\| $2 " | grep -c established)
  [ "$n" -eq "$3" ]
}

# all <n> BFD sessions of a node are up
bfd_up() { # node expected
  [ "$(cli "$1" "info from state bfd network-instance default peer *" | grep -c "^ *session-state UP")" -eq "$2" ]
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

# --- run ----------------------------------------------------------------------

echo "== 0. Startup configs"
# SR Linux parses comments too: a ' in a comment opens a quote that swallows the rest of
# the file, and the switch boots with a partial config and no error.
for f in configs/*.cfg; do
  check_absent "$f: no quote characters in comments" grep -qE "^#.*['\"]" "$f"
done

echo "== 1. Underlay (eBGP, loopbacks, ECMP)"
for n in "${SPINES[@]}" "${LEAVES[@]}"; do
  k=${FABRIC_LINKS[$n]}
  check "$n: $k/$k underlay eBGP sessions established" group_established "$n" underlay "$k"
  check "$n: $k/$k BFD sessions up" bfd_up "$n" "$k"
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
  k=$([[ $n == spine* ]] && echo "${#LEAVES[@]}" || echo 2)
  check "$n: $k/$k overlay iBGP EVPN sessions established" group_established "$n" overlay "$k"
done

echo "== 3. Tenants (fabricctl verify, derived from intent/)"
uv run --quiet fabricctl verify --wait "$WAIT_SECS" || fails=$((fails+1))

echo
if (( fails == 0 )); then green "ALL CHECKS PASSED"; else red "$fails CHECK(S) FAILED"; exit 1; fi
