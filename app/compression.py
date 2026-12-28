"""Negotiate gzip while honoring the client's Accept-Encoding quality values."""

from fastapi.middleware.gzip import GZipMiddleware
from starlette.datastructures import Headers
from starlette.types import Receive, Scope, Send


def _accepts_gzip(headers: Headers) -> bool:
    weights: dict[str, float] = {}
    for offer in ",".join(headers.getlist("accept-encoding")).split(","):
        coding, *parameters = offer.split(";")
        coding = coding.strip().lower()
        if coding not in {"gzip", "*"}:
            continue
        quality = 1.0
        for parameter in parameters:
            name, _, value = parameter.partition("=")
            if name.strip().lower() == "q":
                try:
                    quality = float(value.strip())
                except ValueError:
                    quality = 0.0
        if not 0 <= quality <= 1:
            quality = 0.0
        weights[coding] = min(weights.get(coding, 1.0), quality)
    return weights.get("gzip", weights.get("*", 0.0)) > 0


class NegotiatedGZipMiddleware(GZipMiddleware):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            # Starlette's gzip selector checks for a substring, so an explicit
            # gzip;q=0 otherwise enables compression. Normalize the offer.
            encoding = b"gzip" if _accepts_gzip(Headers(scope=scope)) else b"identity"
            headers = [(name, value) for name, value in scope["headers"] if name.lower() != b"accept-encoding"]
            scope = {**scope, "headers": [*headers, (b"accept-encoding", encoding)]}
        await super().__call__(scope, receive, send)
