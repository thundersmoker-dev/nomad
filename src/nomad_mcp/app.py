"""The ASGI app: MCP at /mcp, the voice shell API, the projector UI, health and the receipt key."""

import functools
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

from nomad_mcp.booking import BookingService
from nomad_mcp.config import Settings, load_settings
from nomad_mcp.server import build_server
from nomad_mcp.voice.routes import register_voice_routes

logger = logging.getLogger(__name__)

PATH_HEALTH = "/healthz"
PATH_RECEIPT_KEY = "/.well-known/nomad-receipt-key"
STATIC_DIR = Path(__file__).parent / "voice" / "static"


def create_app(settings: Settings | None = None, service: BookingService | None = None) -> Starlette:
    """Build the whole app from settings, or around an already-built service (tests do this)."""
    settings = settings or load_settings()
    service = service or BookingService.create(settings)
    mcp = build_server(service)
    # Why: DNS-rebinding protection guards unauthenticated localhost servers; this one is public by
    # design and every sandbox is behind its own bearer token, so a Host allow-list would only block
    # the Render / Hugging Face hostnames.
    mcp_app = mcp.streamable_http_app(
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False)
    )

    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def receipt_key(_: Request) -> PlainTextResponse:
        return PlainTextResponse(service.receipt_public_key())

    routes = [
        Route(PATH_HEALTH, health),
        Route(PATH_RECEIPT_KEY, receipt_key),
        *mcp_app.routes,
    ]
    register_voice_routes(routes, service, settings)
    routes.append(Mount("/", app=StaticFiles(directory=STATIC_DIR, html=True)))

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            yield

    return Starlette(routes=routes, lifespan=lifespan)


@functools.cache
def _default_app() -> Starlette:
    return create_app()


async def app(scope: Scope, receive: Receive, send: Send) -> None:
    """`uvicorn nomad_mcp.app:app`. Built on first use so importing this module has no side effects."""
    await _default_app()(scope, receive, send)
