"""Network boundary for trusted, token-free local clients."""

from ipaddress import ip_address, ip_network

from fastapi.responses import JSONResponse

from .errors import GatewayError


class LocalAccess:
    def __init__(self, app, networks):
        self.app = app
        self.networks = [ip_network(value) for value in networks]

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        host = (scope.get("client") or ("", 0))[0]
        try:
            address = ip_address(host)
            if address.version == 6 and address.ipv4_mapped:
                address = address.ipv4_mapped
            allowed = address.is_loopback or any(address in network for network in self.networks)
        except ValueError:
            allowed = False
        headers = dict(scope.get("headers", []))
        # Local browser pages don't need access. Refuse browser-originated calls,
        # including simple form/text requests that CORS alone would not prevent.
        browser = b"origin" in headers or b"sec-fetch-site" in headers
        if not allowed or browser:
            error = GatewayError(
                "local_access_only", "Only trusted local processes and containers may connect", 403
            )
            return await JSONResponse(error.payload(), status_code=403)(scope, receive, send)
        await self.app(scope, receive, send)
