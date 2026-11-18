import socket
from contextlib import contextmanager
from ipaddress import ip_address, ip_network


def validate_bind(host, settings):
    address = ip_address(host)
    if settings.auth_mode == "local":
        allowed = address.is_loopback or any(
            address in ip_network(network) for network in settings.trusted_networks
        )
        if address.is_unspecified or not allowed:
            raise ValueError(
                "Token-free mode may bind only loopback or a configured container-network address"
            )
    return address


@contextmanager
def listeners(hosts, port, settings):
    addresses = [validate_bind(host, settings) for host in hosts]
    sockets = []
    try:
        for address in addresses:
            family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
            sock = socket.socket(family, socket.SOCK_STREAM)
            sockets.append(sock)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            sock.bind((str(address), port))
            sock.setblocking(False)
        yield sockets
    finally:
        for sock in sockets:
            sock.close()
