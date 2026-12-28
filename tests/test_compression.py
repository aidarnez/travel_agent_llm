"""Check the API compression configured in the actual application."""
import gzip
import unittest

from fastapi import FastAPI
from fastapi.responses import Response, StreamingResponse
from httpx import ASGITransport, AsyncClient

from app.compression import NegotiatedGZipMiddleware
from app.main import app

PAYLOAD = {"trips": [{"id": i, "title": "Weekend itinerary", "days": 3} for i in range(120)]}
EVENTS = [b"data: " + b"a" * 1500 + b"\n\n", b"data: completed\n\n"]
PRECOMPRESSED = gzip.compress(b"already encoded\n" * 200)


def probe_app():
    compression = next(middleware for middleware in app.user_middleware if middleware.cls is NegotiatedGZipMiddleware)
    probe = FastAPI(middleware=[compression])

    @probe.get("/trips")
    async def trips():
        return PAYLOAD

    @probe.get("/health")
    async def health():
        return {"status": "ok"}

    @probe.get("/events")
    async def events():
        async def stream():
            for event in EVENTS:
                yield event
        return StreamingResponse(stream(), media_type="text/event-stream")

    @probe.get("/encoded")
    async def encoded():
        return Response(PRECOMPRESSED, media_type="application/octet-stream", headers={"Content-Encoding": "gzip"})

    return probe


class CompressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = AsyncClient(transport=ASGITransport(app=probe_app()), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_json_is_compressed_and_decodes_to_the_same_data(self):
        identity = await self.client.get("/trips", headers={"Accept-Encoding": "identity"})
        compressed = await self.client.get("/trips", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Content-Encoding", identity.headers)
        self.assertEqual(compressed.headers["Content-Encoding"], "gzip")
        self.assertIn("accept-encoding", compressed.headers["Vary"].lower())
        self.assertLess(int(compressed.headers["Content-Length"]), len(identity.content))
        self.assertEqual(identity.json(), PAYLOAD)
        self.assertEqual(compressed.json(), PAYLOAD)

    async def test_accept_encoding_respects_quality_and_case(self):
        for offer in ("gzip;q=0, identity;q=1", "*;q=1, gzip;q=0", "br", "gzip;q=invalid"):
            with self.subTest(offer=offer):
                response = await self.client.get("/trips", headers={"Accept-Encoding": offer})
                self.assertNotIn("Content-Encoding", response.headers)
                self.assertEqual(response.json(), PAYLOAD)
        for offer in ("GZIP;q=0.5", "*;q=1"):
            with self.subTest(offer=offer):
                response = await self.client.get("/trips", headers={"Accept-Encoding": offer})
                self.assertEqual(response.headers["Content-Encoding"], "gzip")
                self.assertEqual(response.json(), PAYLOAD)

    async def test_small_response_is_not_compressed(self):
        response = await self.client.get("/health", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Content-Encoding", response.headers)
        self.assertEqual(response.json(), {"status": "ok"})

    async def test_event_stream_remains_uncompressed(self):
        response = await self.client.get("/events", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("Content-Encoding", response.headers)
        self.assertEqual(response.content, b"".join(EVENTS))

    async def test_existing_encoding_is_preserved(self):
        response = await self.client.get("/encoded", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(response.headers["Content-Encoding"], "gzip")
        self.assertEqual(response.content, gzip.decompress(PRECOMPRESSED))
        self.assertEqual(int(response.headers["Content-Length"]), len(PRECOMPRESSED))
