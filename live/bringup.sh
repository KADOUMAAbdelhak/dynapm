#!/bin/zsh
# Bring up the emulated cloud-edge cluster and deploy Online Boutique + Prometheus.
# Usage: bringup.sh <cluster-name> [wan_delay_ms] [jitter_ms] [rate]
set -euo pipefail
NAME=${1:?cluster name}; DELAY=${2:-20}; JITTER=${3:-5}; RATE=${4:-100mbit}
T=~/dynapm/.local-tools/system-v1/bin; KIND=$T/kind
K() { $T/kubectl --context kind-$NAME "$@"; }
HERE=${0:A:h}
$KIND create cluster --name $NAME --config $HERE/k8s/kind-cloud-edge.yaml --wait 180s
# cAdvisor container stats every 1 s (default 10 s gives ~15 s CPU samples, too coarse for 1.04 s trace slots)
for n in $(K get nodes -o jsonpath='{.items[*].metadata.name}'); do
  docker exec $n sh -c 'grep -q housekeeping-interval /var/lib/kubelet/kubeadm-flags.env || sed -i "s/\"$/ --housekeeping-interval=1s\"/" /var/lib/kubelet/kubeadm-flags.env; systemctl restart kubelet'
done
K wait --for=condition=Ready node --all --timeout=180s
EDGE=$(K get nodes -l dynapm/tier=edge -o jsonpath='{.items[0].metadata.name}')
docker update --cpus 1.5 --memory 2560m --memory-swap 2560m $EDGE >/dev/null
CLOUD=($(K get nodes -l dynapm/tier=cloud -o jsonpath='{.items[*].metadata.name}'))
ip() { docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' $1; }
EIP=$(ip $EDGE)
shape() {  # $1 node, then destination IPs: delay traffic from node to those IPs only
  local node=$1; shift
  docker exec $node tc qdisc add dev eth0 root handle 1: prio bands 3 priomap 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1
  docker exec $node tc qdisc add dev eth0 parent 1:3 handle 30: netem delay ${DELAY}ms ${JITTER}ms rate $RATE
  for dst in "$@"; do docker exec $node tc filter add dev eth0 parent 1:0 protocol ip prio 3 u32 match ip dst $dst/32 flowid 1:3; done
}
shape $EDGE $(for n in $CLOUD; do ip $n; done)
for n in $CLOUD; do shape $n $EIP; done
for img in $(docker images --format '{{.Repository}}:{{.Tag}}' | grep '^dynapm-ob/') dynapm-system-prometheus:v7a; do
  $KIND load docker-image $img --name $NAME >/dev/null
done
K create namespace ob
K apply -f $HERE/k8s/prometheus.yaml >/dev/null
K apply -f $HERE/k8s/online-boutique.yaml >/dev/null
K -n ob wait --for=condition=Available deployment --all --timeout=600s
K -n monitoring wait --for=condition=Available deployment/prometheus --timeout=300s
echo "UP $NAME edge=$EDGE cloud=${CLOUD[*]}"
