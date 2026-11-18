#!/bin/sh
# Bind loopback plus this container's own address on every attached network. Wildcard binds are
# refused by design, and the container's addresses are already inside trusted_networks.
set -eu
hosts=""
for ip in $(python -c "import socket; print(*socket.gethostbyname_ex(socket.gethostname())[2])"); do
    hosts="$hosts --host $ip"
done
# shellcheck disable=SC2086
exec localrouter --config /app/localrouter.toml serve --host 127.0.0.1 $hosts --port 8787
