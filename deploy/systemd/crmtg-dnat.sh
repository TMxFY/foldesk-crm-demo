#!/usr/bin/env bash
set -euo pipefail

BR_IFACE="$(ip -o -4 addr show | awk '$4 ~ /^172\.18\.0\.1\// {print $2; exit}')"
if [ -z "$BR_IFACE" ]; then
  echo "No bridge interface found for 172.18.0.1/; skipping crmtg DNAT setup." >&2
  exit 0
fi

sysctl -w "net.ipv4.conf.${BR_IFACE}.route_localnet=1" >/dev/null

iptables -t nat -C PREROUTING -i "$BR_IFACE" -d 172.18.0.1 -p tcp --dport 18084 -j DNAT --to-destination 127.0.0.1:18084 2>/dev/null \
  || iptables -t nat -A PREROUTING -i "$BR_IFACE" -d 172.18.0.1 -p tcp --dport 18084 -j DNAT --to-destination 127.0.0.1:18084

iptables -C INPUT -i "$BR_IFACE" -d 127.0.0.1 -p tcp --dport 18084 -j ACCEPT 2>/dev/null \
  || iptables -I INPUT -i "$BR_IFACE" -d 127.0.0.1 -p tcp --dport 18084 -j ACCEPT
