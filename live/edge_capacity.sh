#!/bin/zsh
# Set the edge node's CPU capacity (campaign 2, LIVE_DESIGN_v2 section 12): Docker CPU limit of the node
# container = CPUS, and kubelet --system-reserved cpu = node capacity - CPUS, so allocatable CPU = CPUS.
# Memory is unchanged (2560m container, 5800Mi reserved). Idempotent; restarts the kubelet (running pods
# keep running). Usage: edge_capacity.sh <cluster-name> <cpus, e.g. 0.35>; 1.5 restores campaign 1.
set -euo pipefail
NAME=${1:?cluster name}; CPUS=${2:?cpus}
T=~/dynapm/.local-tools/system-v1/bin
K() { $T/kubectl --context kind-$NAME "$@"; }
EDGE=$(K get nodes -l dynapm/tier=edge -o jsonpath='{.items[0].metadata.name}')
CAP=$(K get node $EDGE -o jsonpath='{.status.capacity.cpu}')
MILLI=$(python3 -c "import math,sys; print(int(round(float(sys.argv[1])*1000)))" $CPUS)
RES=$(( CAP * 1000 - MILLI ))
(( MILLI > 0 && RES > 0 )) || { echo "bad cpus $CPUS (capacity $CAP)"; exit 1; }
docker update --cpus $CPUS $EDGE >/dev/null
docker exec $EDGE sed -i -E "s/--system-reserved=cpu=[0-9]+m,/--system-reserved=cpu=${RES}m,/" /var/lib/kubelet/kubeadm-flags.env
docker exec $EDGE grep -q -- "--system-reserved=cpu=${RES}m," /var/lib/kubelet/kubeadm-flags.env
docker exec $EDGE systemctl restart kubelet
for i in {1..60}; do
  A=$(K get node $EDGE -o jsonpath='{.status.allocatable.cpu}' 2>/dev/null || true)
  R=$(K get node $EDGE -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null || true)
  [[ "$A" == "${MILLI}m" || "$A" == "$CPUS" ]] && [[ "$R" == "True" ]] && break
  sleep 2
done
echo "edge $EDGE: docker cpus $(docker inspect -f '{{.HostConfig.NanoCpus}}' $EDGE | python3 -c 'import sys; print(int(sys.stdin.read())/1e9)'), allocatable cpu $A, Ready $R"
[[ "$R" == "True" ]] && [[ "$A" == "${MILLI}m" || "$A" == "$CPUS" ]]
