#!/usr/bin/env bash
# Verify the multi-tenant EVPN/VXLAN fabric, layer by layer, bottom up:
#   0. Configs    - startup configs are safe to load (no quote characters in comments)
#   1. Underlay   - eBGP sessions up, every loopback reachable, ECMP across both spines
#   2. Overlay    - iBGP EVPN sessions up to both route reflectors
#   3. VPC routes - each VPC (ip-vrf) holds exactly the prefixes it should, via EVPN Type-5
#   4. Tenants    - allow/deny reachability matrix: same VPC or peered VPC = allow, else deny
#
# A freshly deployed fabric needs ~1-2 minutes to converge, so "should work" checks
# retry until WAIT_SECS (default 180) has passed. "Should fail" checks run once, after
# everything that should work already does.
set -uo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.." && LAB=clab-evpn-lab
WAIT_SECS="${WAIT_SECS:-180}"
SPINES=(spine1 spine2)
LEAVES=(leaf1 leaf2)
HOSTS=(host1 host2 host3 host4 host5)
declare -A HOST_IP=([host1]=10.10.1.11 [host2]=10.10.1.21 [host3]=10.10.2.11 [host4]=10.10.2.21 [host5]=10.99.0.10)
declare -A TENANT=([host1]=acme [host2]=globex [host3]=acme [host4]=globex [host5]=shared)
PEERINGS=("acme shared")   # VPC pairs connected through softgate1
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

# ping a loopback from inside the node's default network-instance, sourced from its own loopback
loopback_ping() { # node target_ip
  docker exec "$LAB-$1" ip netns exec srbase-default ping -c1 -W1 -I "${LOOPBACK[$1]}" "$2"
}

# the remote leaf's loopback is installed with 2 next hops (one via each spine)
ecmp_to_peer() { # leaf
  local peer_lo="${LOOPBACK[${PEER_LEAF[$1]}]}"
  [ "$(cli "$1" "show network-instance default protocols bgp routes ipv4 summary" | grep -cE "u\*>.* ${peer_lo}/32")" -eq 2 ]
}

# a prefix is present and active in a VPC's route table, learned the expected way
vpc_route() { # node vpc prefix route-type(bgp-evpn|local|static)
  cli "$1" "info from state network-instance $2 route-table ipv4-unicast route $3 id * route-type $4 route-owner * origin-network-instance $2 active" \
    | grep -q "active true"
}

vpc_has_prefix() { # node vpc prefix
  cli "$1" "info from state network-instance $2 route-table ipv4-unicast" | grep -qE "^\s+route $3 "
}

allowed() { # tenant_a tenant_b
  [ "$1" = "$2" ] && return 0
  local p; for p in "${PEERINGS[@]}"; do
    [ "$p" = "$1 $2" ] || [ "$p" = "$2 $1" ] && return 0
  done
  return 1
}

host_ping() { # src_host dst_ip
  docker exec "$LAB-$1" ping -c1 -W1 "$2"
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

echo "== 3. VPC route tables (EVPN Type-5)"
# Overlap: the same subnet is local in two VPCs on the same leaf.
check "leaf1: 10.10.1.0/24 local in vpc-acme"   vpc_route leaf1 vpc-acme   10.10.1.0/24 local
check "leaf1: 10.10.1.0/24 local in vpc-globex" vpc_route leaf1 vpc-globex 10.10.1.0/24 local
# Each VPC learns its remote V-Nets from the other leaf.
check "leaf1: vpc-acme learned 10.10.2.0/24 (Type-5)"   vpc_route leaf1 vpc-acme   10.10.2.0/24 bgp-evpn
check "leaf1: vpc-globex learned 10.10.2.0/24 (Type-5)" vpc_route leaf1 vpc-globex 10.10.2.0/24 bgp-evpn
check "leaf2: vpc-acme learned 10.10.1.0/24 (Type-5)"   vpc_route leaf2 vpc-acme   10.10.1.0/24 bgp-evpn
check "leaf2: vpc-globex learned 10.10.1.0/24 (Type-5)" vpc_route leaf2 vpc-globex 10.10.1.0/24 bgp-evpn
# Peering: acme sees shared services, globex does not.
check "leaf2: vpc-acme static route 10.99.0.0/24 -> softgate1"   vpc_route leaf2 vpc-acme   10.99.0.0/24 static
check "leaf2: vpc-shared static route 10.10.0.0/16 -> softgate1" vpc_route leaf2 vpc-shared 10.10.0.0/16 static
check "leaf1: vpc-acme learned 10.99.0.0/24 (peering, Type-5)"   vpc_route leaf1 vpc-acme   10.99.0.0/24 bgp-evpn
check_absent "leaf1: vpc-globex has NO route to 10.99.0.0/24"    vpc_has_prefix leaf1 vpc-globex 10.99.0.0/24
check_absent "leaf2: vpc-globex has NO route to 10.99.0.0/24"    vpc_has_prefix leaf2 vpc-globex 10.99.0.0/24
check_absent "leaf1: vpc-shared not instantiated (no V-Net there)" vpc_has_prefix leaf1 vpc-shared 10.99.0.0/24

echo "== 4. Tenant reachability matrix (allow = same VPC or peered VPC)"
for s in "${HOSTS[@]}"; do
  for d in "${HOSTS[@]}"; do
    [ "$s" = "$d" ] && continue
    allowed "${TENANT[$s]}" "${TENANT[$d]}" || continue
    check "allow  $s(${TENANT[$s]}) -> $d(${TENANT[$d]}) ${HOST_IP[$d]}" host_ping "$s" "${HOST_IP[$d]}"
  done
done
for s in "${HOSTS[@]}"; do
  for d in "${HOSTS[@]}"; do
    [ "$s" = "$d" ] && continue
    allowed "${TENANT[$s]}" "${TENANT[$d]}" && continue
    check_absent "deny   $s(${TENANT[$s]}) -> $d(${TENANT[$d]}) ${HOST_IP[$d]}" host_ping "$s" "${HOST_IP[$d]}"
  done
done

# Print the matrix (rows = source, columns = destination)
printf '\n  %-16s' "src \\ dst"; for d in "${HOSTS[@]}"; do printf '%-16s' "$d(${TENANT[$d]})"; done; echo
for s in "${HOSTS[@]}"; do
  printf '  %-16s' "$s(${TENANT[$s]})"
  for d in "${HOSTS[@]}"; do
    if [ "$s" = "$d" ]; then printf '%-16s' "-"
    elif host_ping "$s" "${HOST_IP[$d]}" >/dev/null 2>&1; then printf '\033[32m%-16s\033[0m' "reach"
    else printf '\033[90m%-16s\033[0m' "isolated"; fi
  done; echo
done

echo
if (( fails == 0 )); then green "ALL CHECKS PASSED"; else red "$fails CHECK(S) FAILED"; exit 1; fi
