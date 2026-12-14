#!/usr/bin/env bash
# Linux / Docker Compose traffic-shaping helper using iproute2 tc netem + tbf.
# Usage:
#   ./tools/netsim/tc_netem.sh apply customer eth0
#   ./tools/netsim/tc_netem.sh apply shop eth0
#   ./tools/netsim/tc_netem.sh clear eth0

set -euo pipefail

ACTION="${1:-}"
PROFILE="${2:-customer}"
IFACE="${3:-eth0}"

if [ "$ACTION" = "clear" ]; then
  IFACE="${2:-eth0}"
  tc qdisc del dev "$IFACE" root 2>/dev/null || true
  echo "Cleared tc qdisc on $IFACE"
  exit 0
fi

if [ "$ACTION" != "apply" ]; then
  echo "Usage: $0 {apply <customer|shop> [iface] | clear [iface]}"
  exit 1
fi

tc qdisc del dev "$IFACE" root 2>/dev/null || true

if [ "$PROFILE" = "customer" ]; then
  # 10 Mbps, 100 ms RTT (50 ms egress if asymmetric, or 100 ms single-node test), 2% loss
  tc qdisc add dev "$IFACE" root handle 1: netem delay 100ms 15ms loss 2%
  tc qdisc add dev "$IFACE" parent 1:1 handle 10: tbf rate 10mbit burst 32kbit latency 400ms
elif [ "$PROFILE" = "shop" ]; then
  # 1 Mbps, 300 ms delay, 2% loss
  tc qdisc add dev "$IFACE" root handle 1: netem delay 300ms 40ms loss 2%
  tc qdisc add dev "$IFACE" parent 1:1 handle 10: tbf rate 1mbit burst 16kbit latency 600ms
else
  echo "Unknown profile: $PROFILE (expected customer or shop)"
  exit 1
fi

echo "Applied $PROFILE profile to $IFACE"
