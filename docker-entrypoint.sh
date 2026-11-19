#!/bin/sh
# Bind loopback plus this container's own address on every attached network that is inside
# trusted_networks. Wildcard binds are refused by design. Other networks (the internal `pg` one, for
# the database) are for outgoing connections only, so nothing is served there.
set -eu
if [ "$#" -gt 0 ]; then
    exec "$@"
fi
hosts=""
for ip in $(python - <<'PY'
import socket, tomllib
from ipaddress import ip_address, ip_network
trusted = [ip_network(n) for n in tomllib.load(open("/app/localrouter.toml", "rb")).get("trusted_networks", [])]
mine = socket.gethostbyname_ex(socket.gethostname())[2]
print(*[a for a in mine if any(ip_address(a) in n for n in trusted)])
PY
); do
    hosts="$hosts --host $ip"
done
# shellcheck disable=SC2086
exec localrouter --config /app/localrouter.toml serve --host 127.0.0.1 $hosts --port 8787
