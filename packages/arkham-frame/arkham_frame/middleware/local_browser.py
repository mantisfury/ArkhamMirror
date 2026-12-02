"""Same-origin browser policy for the packaged local UI and API.

Docker supplies the network boundary. These checks also keep a web page
served elsewhere from treating the local service as its own origin.
"""
import re

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse


_LOCAL = re.compile(r"(localhost|127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?", re.ASCII)
POLICY = (
    "default-src 'none'; base-uri 'none'; object-src 'none'; "
    "frame-ancestors 'none'; form-action 'self'; "
    "script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; media-src 'self' blob:; font-src 'self' data:; "
    "connect-src 'self'; worker-src 'self' blob:; manifest-src 'self'"
)


def local_request(headers: Headers) -> bool:
    hosts = headers.getlist("host")
    if len(hosts) != 1:
        return False
    host = hosts[0].lower()
    match = _LOCAL.fullmatch(host)
    if not match or (match[2] and not 1 <= int(match[2]) <= 65535):
        return False
    origins = headers.getlist("origin")
    if origins and origins != ["http://" + host]:
        return False
    return headers.getlist("sec-fetch-site") in ([], ["none"], ["same-origin"])


class LocalBrowserMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        if not local_request(Headers(scope=scope)):
            if scope["type"] == "websocket":
                return await send({"type": "websocket.close", "code": 1008})
            response = PlainTextResponse("Open ArkhamMirror directly on this computer.", status_code=403)
            return await response(scope, receive, send)

        async def secured(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                # If a response already has a stricter content policy, keep both.
                headers.append("Content-Security-Policy", POLICY)
                headers["Referrer-Policy"] = "no-referrer"
                headers["X-DNS-Prefetch-Control"] = "off"
                headers["Cross-Origin-Resource-Policy"] = "same-origin"
                headers["Cross-Origin-Opener-Policy"] = "same-origin"
            await send(message)

        await self.app(scope, receive, secured)
