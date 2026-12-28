import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.compression import NegotiatedGZipMiddleware
from app.config import get_settings
from app.hybrid.api import maintenance
from app.hybrid.api import router as hybrid_router
from app.perf import ChatPerfMiddleware
from app.routers import auth, catalog, chat, favorites, guest, health, illustrations, me, telegram, trips, wiki_media

settings = get_settings()

# Логи приложения и время ответа LLM — docker compose logs api | grep llm
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

@asynccontextmanager
async def lifespan(app):
    cleanup = asyncio.create_task(guest.housekeeping())
    refresh = asyncio.create_task(maintenance())
    try:
        yield
    finally:
        cleanup.cancel()
        refresh.cancel()
        with suppress(asyncio.CancelledError):
            await refresh
        with suppress(asyncio.CancelledError):
            await cleanup


app = FastAPI(title="Remanso API", version="0.1.0", lifespan=lifespan)

app.add_middleware(ChatPerfMiddleware)
app.add_middleware(NegotiatedGZipMiddleware, minimum_size=1024, compresslevel=5)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID"],
)

app.include_router(health.router)
app.include_router(guest.router)
app.include_router(me.router)
app.include_router(trips.router)
app.include_router(chat.router)
app.include_router(hybrid_router)
app.include_router(telegram.router)
app.include_router(auth.router)
app.include_router(favorites.router)

app.include_router(catalog.router)
app.include_router(illustrations.router)
app.include_router(wiki_media.router)
