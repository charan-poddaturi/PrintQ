"""Refuse oversized request bodies before the application reads them into memory.

Without this, anyone could POST a multi-hundred-MB JSON body to a login or settings endpoint and the
server would read all of it. Only the two upload endpoints may receive big bodies.
"""
import re

from app.config import settings

MiB = 1024 * 1024
JSON_LIMIT = 1 * MiB                  # every ordinary API call (logins, settings, orders ...)
CHUNK_LIMIT = 4 * MiB + 64 * 1024     # one upload chunk (shop_public.CHUNK_SIZE_BYTES * 2, plus slack)

_UPLOAD_FILE = re.compile(r"^/s/[^/]+/upload-file/?$")
_UPLOAD_CHUNK = re.compile(r"^/s/[^/]+/upload-chunk/[^/]+/\d+$")
_METHODS_WITH_BODY = {"POST", "PUT", "PATCH", "DELETE"}


def body_limit_for(path: str) -> int:
    """Largest request body (bytes) allowed for this URL path."""
    if _UPLOAD_FILE.match(path):
        # One file per request, so the file-size ceiling (not the whole-order size) bounds the body.
        # The handler refines this to the shop's own, lower limit from the Content-Length header.
        return (settings.MAX_FILE_SIZE_MB + 1) * MiB
    if _UPLOAD_CHUNK.match(path):
        return CHUNK_LIMIT
    return JSON_LIMIT


async def _send_413(send) -> None:
    body = b'{"detail":"Request body too large"}'
    await send({
        "type": "http.response.start",
        "status": 413,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"connection", b"close"),
        ],
    })
    await send({"type": "http.response.body", "body": body})


class BodyLimitMiddleware:
    """Pure ASGI middleware: checks Content-Length first, then counts bytes while the body streams in."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in _METHODS_WITH_BODY:
            await self.app(scope, receive, send)
            return
        limit = body_limit_for(scope["path"])
        for name, value in scope["headers"]:
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = 0
                if declared > limit:
                    await _send_413(send)
                    return
                break

        received = 0
        exceeded = False
        answered = False

        async def limited_receive():
            nonlocal received, exceeded
            if exceeded:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    # Chunked body with no Content-Length: stop feeding the app (it sees a dropped connection).
                    exceeded = True
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message):
            nonlocal answered
            if not exceeded:
                await send(message)
            elif not answered:
                answered = True
                await _send_413(send)   # whatever the app tried to answer, the real answer is 413

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            if exceeded and not answered:
                answered = True
                await _send_413(send)
            elif not exceeded:
                raise
