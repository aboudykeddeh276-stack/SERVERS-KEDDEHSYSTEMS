#!/usr/bin/env bash
# Install only the native transport unit on the identified ServerSpace edge.
# Existing firewall, WireGuard private keys and unrelated services are untouched.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROFILE="${1:?Provide the owner-bound edge JSON profile}"
MODE="${2:---check}"
[[ "$MODE" == --check || "$MODE" == --apply ]] || { echo "USE --check OR --apply" >&2; exit 2; }
result="$(python3 "$ROOT/deploy/keddeh_dns_edge.py" "$PROFILE" check)"
echo "$result"
iface="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["interface"])' <<< "$result")"
[[ "$MODE" == --apply ]] || exit 0
[[ "$EUID" == 0 ]] || { echo "HOST_ROOT_REQUIRED" >&2; exit 3; }
for cmd in systemctl wg ip install; do command -v "$cmd" >/dev/null; done
# An authenticated tunnel must already exist; no global firewall changes.
systemctl is-active --quiet "wg-quick@${iface}.service" || { echo "WIREGUARD_NOT_ACTIVE" >&2; exit 4; }
expected_peer="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["workstation_public_key"])' "$PROFILE")"
expected_port="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["wireguard_udp"])' <<< "$result")"
[[ "$(wg show "$iface" listen-port)" == "$expected_port" ]] || { echo "WIREGUARD_LISTEN_PORT_MISMATCH" >&2; exit 5; }
wg show "$iface" peers | grep -Fxq "$expected_peer" || { echo "WIREGUARD_PEER_MISMATCH" >&2; exit 6; }
expected_local="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["edge_public_key"])' "$PROFILE")"
[[ "$(wg show "$iface" public-key)" == "$expected_local" ]] || { echo "WIREGUARD_LOCAL_KEY_MISMATCH" >&2; exit 7; }
expected_route="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["authority_tunnel_ipv4"]+"/32")' "$PROFILE")"
wg show "$iface" allowed-ips | awk -v k="$expected_peer" -v r="$expected_route" '$1==k && $2==r && NF==2 {ok=1} END {exit !ok}' || { echo "WIREGUARD_ROUTE_MISMATCH" >&2; exit 8; }
python3 - "$PROFILE" <<'PY'
import json,socket,sys
p=json.load(open(sys.argv[1]))
for ip in (p['listen_ipv4'],p['edge_tunnel_ipv4']):
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock: sock.bind((ip,0))
PY
install -d -m 0755 /opt/keddeh/SERVERS-KEDDEHSYSTEMS/deploy /etc/keddeh/dns-edge
# The profile contains public keys only. Private keys remain in /etc/wireguard.
dst=/opt/keddeh/SERVERS-KEDDEHSYSTEMS/deploy/keddeh_dns_edge.py
if [[ "$ROOT/deploy/keddeh_dns_edge.py" != "$dst" ]]; then
  install -m 0644 "$ROOT/deploy/keddeh_dns_edge.py" "$dst"
fi
if [[ "$(realpath "$PROFILE")" != "/etc/keddeh/dns-edge/${iface}.json" ]]; then
  install -m 0644 "$PROFILE" "/etc/keddeh/dns-edge/${iface}.json"
fi
install -m 0644 "$ROOT/deploy/keddeh-dns-edge@.service" /etc/systemd/system/keddeh-dns-edge@.service
systemctl daemon-reload
systemctl enable "keddeh-dns-edge@${iface}.service"
systemctl restart "keddeh-dns-edge@${iface}.service"
systemctl is-active --quiet "keddeh-dns-edge@${iface}.service"
echo "EDGE_PROCESS_ACTIVE interface=$iface; external UDP/TCP proof still required"
