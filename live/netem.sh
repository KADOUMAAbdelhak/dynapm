#!/bin/zsh
# (Re-)apply the emulated WAN between the edge node and the cloud nodes, as in bringup.sh.
# Idempotent; needed after a Docker or host restart (tc rules live in the node containers'
# network namespaces and node IPs may change).  Usage: netem.sh <cluster-name> [delay_ms] [jitter_ms] [rate]
set -euo pipefail
NAME=${1:?cluster name}; DELAY=${2:-20}; JITTER=${3:-5}; RATE=${4:-100mbit}
T=~/dynapm/.local-tools/system-v1/bin
K() { $T/kubectl --context kind-$NAME "$@"; }
EDGE=$(K get nodes -l dynapm/tier=edge -o jsonpath='{.items[0].metadata.name}')
CLOUD=($(K get nodes -l dynapm/tier=cloud -o jsonpath='{.items[*].metadata.name}'))
ip() { docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' $1; }
shape() {
  local node=$1; shift
  docker exec $node tc qdisc del dev eth0 root 2>/dev/null || true
  docker exec $node tc qdisc add dev eth0 root handle 1: prio bands 3 priomap 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1
  docker exec $node tc qdisc add dev eth0 parent 1:3 handle 30: netem delay ${DELAY}ms ${JITTER}ms rate $RATE
  for dst in "$@"; do docker exec $node tc filter add dev eth0 parent 1:0 protocol ip prio 3 u32 match ip dst $dst/32 flowid 1:3; done
}
shape $EDGE $(for n in $CLOUD; do ip $n; done)
for n in $CLOUD; do shape $n $(ip $EDGE); done
echo "netem on $EDGE <-> ${CLOUD[*]}: ${DELAY}ms +- ${JITTER}ms, $RATE"
