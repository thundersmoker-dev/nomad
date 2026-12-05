"""The ASGI app: MCP at /mcp, the voice shell API, the projector UI, health and the receipt key."""

import functools
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from nomad_mcp.booking import BookingService
from nomad_mcp.config import Settings, load_settings
from nomad_mcp.server import build_server
from nomad_mcp.voice.delivery import configured_email_sender
from nomad_mcp.voice.routes import register_voice_routes

logger = logging.getLogger(__name__)

PATH_HEALTH = "/healthz"
PATH_RECEIPT_KEY = "/.well-known/nomad-receipt-key"
STATIC_DIR = Path(__file__).parent / "voice" / "static"
MAX_DISCOVERY_BYTES = 16_384


class _AnonymousMcpHandshake:
    """Guide anonymous clients to the handshake that allocates a trip session."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != "/mcp" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        if request.headers.get("authorization") or request.headers.get("mcp-method") != "server/discover":
            await self.app(scope, receive, send)
            return

        # Modern discovery deliberately has no transport session ID. Our anonymous sandbox
        # needs one, so let auto-negotiating clients fall back to initialize as specified.
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_DISCOVERY_BYTES:
                await PlainTextResponse("Discovery request is too large.", status_code=413)(scope, receive, send)
                return
            body.extend(chunk)
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError):
            payload = None
        if not isinstance(payload, dict) or payload.get("method") != "server/discover":
            await PlainTextResponse("Invalid discovery request.", status_code=400)(scope, receive, send)
            return
        request_id = payload.get("id")
        if type(request_id) not in (str, int):
            request_id = None
        response = JSONResponse({
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": "Use initialize for an anonymous MCP session."},
        })
        await response(scope, receive, send)


def create_app(settings: Settings | None = None, service: BookingService | None = None) -> Starlette:
    """Build the whole app from settings, or around an already-built service (tests do this)."""
    settings = settings or load_settings()
    service = service or BookingService.create(settings)
    mcp = build_server(service, email_sender=configured_email_sender(settings))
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

    return Starlette(routes=routes, lifespan=lifespan, middleware=[Middleware(_AnonymousMcpHandshake)])


@functools.cache
def _default_app() -> Starlette:
    return create_app()


async def app(scope: Scope, receive: Receive, send: Send) -> None:
    """`uvicorn nomad_mcp.app:app`. Built on first use so importing this module has no side effects."""
    await _default_app()(scope, receive, send)
