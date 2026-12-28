"""
RobinHood AI — FastAPI Application Entry Point.

Configures CORS, mounts routers, sets up logging, and keeps the local
PriceEngine v2 bundle synced from the rolling GitHub Release asset.
"""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.routers import negotiate
from app.services.market_price_service import market_price_service

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)


async def _bundle_refresh_loop() -> None:
    url = settings.price_bundle_url.strip()
    interval_seconds = max(300.0, float(settings.price_bundle_refresh_hours) * 3600.0)
    while True:
        try:
            await market_price_service.refresh_from_url(url)
        except Exception as exc:
            logger.warning("Background price bundle sync failed (%r); retaining current bundle.", exc)
        await asyncio.sleep(interval_seconds)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task: asyncio.Task | None = None
    if settings.enable_market_model and settings.price_bundle_url.strip():
        task = asyncio.create_task(_bundle_refresh_loop())
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


# Create the FastAPI app
app = FastAPI(
    title="RobinHood AI",
    description="AI-powered negotiation advisor for farmers, retailers, and small businesses.",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS — allow all origins for deployment (Vercel frontend → Render backend)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount routers
app.include_router(negotiate.router)


@app.get("/")
async def root():
    """Root redirect to API docs."""
    return {
        "app": "RobinHood AI",
        "version": "0.1.0",
        "docs": "/docs",
        "message": "Visit /docs for API documentation.",
    }
