"""Bound API traffic before request parsing and multipart spooling."""

import asyncio
import os
import time

from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from .rate_limit import AUTH_LIMIT, DEFAULT_LIMIT, DEFAULT_WINDOW, UPLOAD_LIMIT, check_rate_limit


class RequestLimitsMiddleware:
    def __init__(self, app, max_bytes=None, check=check_rate_limit):
        self.app = app
        self.maximum = int(max_bytes or os.getenv("ARKHAM_MAX_REQUEST_BYTES", 105906176))
        if self.maximum <= 0:
            raise ValueError("ARKHAM_MAX_REQUEST_BYTES must be positive")
        self.check = check
        self.upload_slots = asyncio.Semaphore(4)

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "").rstrip("/")
        if scope["type"] != "http" or not path.startswith("/api/") or scope["method"] == "OPTIONS":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        size = headers.get("content-length")
        if size is not None and (not size.isascii() or not size.isdecimal() or len(size) > 20):
            return await JSONResponse({"detail": "Invalid content length"}, 400)(scope, receive, send)
        if size is not None and int(size) > self.maximum:
            return await JSONResponse({"detail": "Request body too large"}, 413)(scope, receive, send)
        if (path, scope["method"]) in {
            ("/api/auth/jwt/login", "POST"), ("/api/auth/setup", "POST"),
            ("/api/auth/users/me", "PATCH"),  # confirms the current password
        }:
            bucket, limit = "authentication", AUTH_LIMIT
        elif headers.get("content-type", "").lower().startswith("multipart/"):
            bucket, limit = "upload", UPLOAD_LIMIT
        else:
            bucket, limit = "general", DEFAULT_LIMIT
        peer = (scope.get("client") or ("unknown", 0))[0]
        try:
            allowed, _, _ = await self.check(f"{bucket}:{peer}", limit, DEFAULT_WINDOW)
        except Exception:
            return await JSONResponse({"detail": "Rate limiter unavailable"}, 503)(scope, receive, send)
        if not allowed:
            return await JSONResponse({"detail": "Too many requests"}, 429,
                                      headers={"Retry-After": str(DEFAULT_WINDOW)})(scope, receive, send)

        uploads = bucket == "upload"
        if uploads and self.upload_slots.locked():
            return await JSONResponse({"detail": "Uploads are busy"}, 429,
                                      headers={"Retry-After": "5"})(scope, receive, send)
        total = 0
        deadline = time.monotonic() + 120

        async def bounded_receive():
            nonlocal total
            if uploads:
                try:
                    message = await asyncio.wait_for(receive(), max(0, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    raise HTTPException(status_code=408, detail="Upload timed out") from None
            else:
                message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > self.maximum:
                    raise HTTPException(status_code=413, detail="Request body too large")
            return message

        if uploads:
            async with self.upload_slots:
                return await self.app(scope, bounded_receive, send)
        return await self.app(scope, bounded_receive, send)
