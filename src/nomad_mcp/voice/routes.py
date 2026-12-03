"""Routes of the voice shell (SPEC section 11): session, turn and state, plus the Gemini voice modes.

The modes: "browser" needs nothing here, "cascade" relays microphone audio for transcription
(/api/voice/listen) and voices the checker-approved reply (/api/voice/speech), "live" bridges a
native-audio model (/api/voice/live).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from typing import Any, Protocol

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from nomad_mcp.config import Settings
from nomad_mcp.constants import FlightsSource
from nomad_mcp.suppliers import available_flight_sources
from nomad_mcp.ledger import Ledger
from nomad_mcp.receipts import ReceiptStore
from nomad_mcp.sessions import SessionStore
from nomad_mcp.voice.agent import MCP_PATH, Agent, ToolboxFactory, build_agent, http_toolbox_factory
from nomad_mcp.voice.audio import (
    GeminiTranscribeAdapter,
    GeminiTtsAdapter,
    TranscriptionRelay,
    TtsError,
    build_gemini_client,
    send_json,
)
from nomad_mcp.voice.live import ActiveConnections, LiveBridge
from nomad_mcp.voice.delivery import BrevoSender, GmailSender, ItinerarySender
from nomad_mcp.voice.shell import VoiceAuthError, VoiceInputError, VoiceSessionGone, VoiceShell

logger = logging.getLogger(__name__)

PATH_SESSION = "/api/voice/session"
PATH_FLIGHT_SOURCES = "/api/voice/flight-sources"
PATH_TURN = "/api/voice/turn"
PATH_STATE = "/api/voice/state"
PATH_SPEECH = "/api/voice/speech"
PATH_LISTEN = "/api/voice/listen"
PATH_LIVE = "/api/voice/live"
HOST_LOOPBACK = "127.0.0.1"

HTTP_BAD_REQUEST = 400
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_GONE = 410
HTTP_UNAVAILABLE = 503

MODE_BROWSER = "browser"
MODE_CASCADE = "cascade"
MODE_LIVE = "live"

CLOSE_BAD_FIRST_FRAME = 4400
CLOSE_FORBIDDEN = 4403
CLOSE_SESSION_GONE = 4410
CLOSE_MODE_UNAVAILABLE = 4503
CLOSE_INTERNAL_ERROR = 1011
FIRST_FRAME_TIMEOUT_S = 10.0
CONTENT_TYPE_WAV = "audio/wav"
NO_STORE = {"Cache-Control": "no-store"}


class VoiceService(Protocol):
    """What the voice layer needs from BookingService."""

    sessions: SessionStore
    receipts: ReceiptStore
    ledger: Ledger

    def itinerary_snapshot(self, session_id: str) -> Any:
        """A JSON-ready list of the session's live bookings for the projector."""
        ...


class McpLink:
    """Where the agent reaches this server's own /mcp: over loopback, on the port really being served.

    Why not configuration: PORT in a file, a platform-assigned port or a public URL that is wrong
    all break the agent's every turn, while the socket a request arrived on is never wrong.
    """

    def __init__(self, default_url: str, *, pinned: bool = False) -> None:
        self._url = default_url
        self._pinned = pinned

    @property
    def url(self) -> str:
        return self._url

    def learn_from(self, request: Request) -> None:
        server = request.scope.get("server")
        if not self._pinned and server and server[1]:
            self._url = f"http://{HOST_LOOPBACK}:{server[1]}{MCP_PATH}"


def register_voice_routes(
    routes: list,
    service: VoiceService,
    settings: Settings,
    *,
    agent: Agent | None = None,
    mcp_url: str | None = None,
    toolbox_factory: ToolboxFactory | None = None,
    gemini_client_factory: Callable[[str], Any] = build_gemini_client,
) -> VoiceShell:
    """Append the voice routes to `routes` and return the shell that serves them.

    The agent reaches the server's own /mcp endpoint like any outside MCP client would: at `mcp_url`
    when given, otherwise over loopback on the port the first request arrived on. The Gemini voice
    modes exist only when settings carry a Gemini key; `gemini_client_factory(api_key)` is the seam
    that lets tests hand in a fake Google client.
    """
    if routes is None or service is None or settings is None:
        raise ValueError("routes, service and settings are required")
    for name in ("sessions", "receipts", "ledger", "itinerary_snapshot"):
        if not hasattr(service, name):
            raise TypeError(f"service must provide {name!r} for the voice shell")

    link = McpLink(mcp_url or f"http://{HOST_LOOPBACK}:{settings.port}{MCP_PATH}", pinned=mcp_url is not None)
    link_check_factory = http_toolbox_factory(lambda: link.url) if agent is None else None
    gmail_user = getattr(settings, "gmail_user", None)
    gmail_password = getattr(settings, "gmail_app_password", None)
    brevo_key = getattr(settings, "brevo_api_key", None)
    brevo_email = getattr(settings, "brevo_sender_email", None)
    email_sender: ItinerarySender | None = None
    if brevo_key and brevo_email:
        email_sender = BrevoSender(brevo_key, brevo_email)
    elif gmail_user and gmail_password:
        email_sender = GmailSender(gmail_user, gmail_password.replace(" ", ""))
    flight_sources = available_flight_sources(settings)
    default_source = getattr(settings, "flights_source", FlightsSource.SIMULATED)

    async def flight_source_options(_: Request) -> JSONResponse:
        return JSONResponse({"available": flight_sources, "default": default_source})

    shell = VoiceShell(
        sessions=service.sessions,
        receipts=service.receipts,
        ledger=service.ledger,
        itinerary_view=service.itinerary_snapshot,
        agent=agent or build_agent(settings, link_check_factory),
        default_plant_turn=settings.plant_misquote_turn,
        email_sender=email_sender,
    )
    routes.extend(
        [
            Route(PATH_FLIGHT_SOURCES, flight_source_options),
            Route(PATH_SESSION, _session_endpoint(shell, link, link_check_factory, _voice_modes(settings), flight_sources), methods=["POST"]),
            Route(PATH_TURN, _turn_endpoint(shell, link), methods=["POST"]),
            Route(PATH_STATE, _state_endpoint(shell), methods=["POST"]),
        ]
    )
    routes.extend(_gemini_routes(shell, settings, toolbox_factory or link_check_factory or http_toolbox_factory(lambda: link.url), gemini_client_factory))
    return shell


def _voice_modes(settings: Settings) -> list[str]:
    return [MODE_BROWSER] + ([MODE_CASCADE, MODE_LIVE] if settings.gemini_api_key else [])


def _gemini_routes(shell: VoiceShell, settings: Settings, toolbox_factory: ToolboxFactory, client_factory) -> list:
    """The speech endpoint and the two sockets. Without a key they answer "unavailable" rather than vanish."""
    if not settings.gemini_api_key:
        return [
            Route(PATH_SPEECH, _speech_endpoint(shell, None), methods=["POST"]),
            WebSocketRoute(PATH_LISTEN, _socket_endpoint(shell, None)),
            WebSocketRoute(PATH_LIVE, _socket_endpoint(shell, None)),
        ]
    client = client_factory(settings.gemini_api_key)
    speaker = GeminiTtsAdapter(client, settings.gemini_tts_model, settings.gemini_tts_voice)
    relay = TranscriptionRelay(GeminiTranscribeAdapter(client, settings.gemini_transcribe_model))
    bridge = LiveBridge(
        shell=shell, client=client, model=settings.gemini_live_model, toolbox_factory=toolbox_factory, speaker=speaker
    )
    connections = ActiveConnections()
    return [
        Route(PATH_SPEECH, _speech_endpoint(shell, speaker), methods=["POST"]),
        WebSocketRoute(PATH_LISTEN, _socket_endpoint(shell, lambda ws, session: relay.run(ws, session.session_id))),
        WebSocketRoute(PATH_LIVE, _socket_endpoint(shell, bridge.run, connections)),
    ]


def _session_endpoint(shell: VoiceShell, link: McpLink, toolbox_factory, voice_modes: list[str], flight_sources: list[str]):
    async def endpoint(request: Request) -> JSONResponse:
        link.learn_from(request)
        try:
            body = await _json_body(request, required=False)
            source = body.get("flight_source")
            if source is not None and source not in flight_sources:
                raise VoiceInputError("That flight data source is unavailable.")
            created = shell.start_session(body.get("plant_misquote_turn"), body.get("email"), source)
        except VoiceInputError as error:
            return _error(HTTP_BAD_REQUEST, str(error))
        if toolbox_factory is not None:
            problem = await _link_problem(toolbox_factory, created.mcp_token, link.url)
            if problem is not None:
                return _error(HTTP_UNAVAILABLE, problem)
        return JSONResponse(
            {
                "session_id": created.session_id,
                "voice_key": created.voice_key,
                "mcp_token": created.mcp_token,
                "voice_modes": voice_modes,
                **({"flight_source": source} if source is not None else {}),
            }
        )

    return endpoint


async def _link_problem(toolbox_factory, mcp_token: str, url: str) -> str | None:
    """None if the agent can list the server's tools; otherwise why not, said once at start rather than every turn."""
    try:
        async with toolbox_factory(mcp_token) as toolbox:
            await toolbox.list_tools()
    except Exception as error:  # noqa: BLE001 - whatever stops the link is what the operator needs to read
        logger.exception("the agent cannot reach this server's own MCP endpoint at %s", url)
        return f"The assistant cannot reach this server's own MCP endpoint at {url}: {type(error).__name__}: {error}"
    return None


def _turn_endpoint(shell: VoiceShell, link: McpLink):
    async def endpoint(request: Request) -> JSONResponse:
        link.learn_from(request)
        try:
            body = await _json_body(request, required=True)
            result = await shell.turn(body.get("session_id"), body.get("voice_key"), body.get("transcript"))
        except VoiceInputError as error:
            return _error(HTTP_BAD_REQUEST, str(error))
        except VoiceAuthError as error:
            return _error(HTTP_FORBIDDEN, str(error))
        except VoiceSessionGone as error:
            return _error(HTTP_GONE, str(error))
        return JSONResponse(result)

    return endpoint


def _state_endpoint(shell: VoiceShell):
    """A POST with the key in the body: a key in the URL would be written to every access log."""

    async def endpoint(request: Request) -> JSONResponse:
        try:
            body = await _json_body(request, required=True)
            result = shell.state(body.get("session_id", ""), body.get("voice_key", ""))
        except VoiceInputError as error:
            return _error(HTTP_BAD_REQUEST, str(error))
        except VoiceAuthError as error:
            return _error(HTTP_FORBIDDEN, str(error))
        except VoiceSessionGone as error:
            return _error(HTTP_GONE, str(error))
        return JSONResponse(result)

    return endpoint


def _speech_endpoint(shell: VoiceShell, speaker: GeminiTtsAdapter | None):
    """Voices the session's last checker-approved reply. It takes no text from the client, so it
    cannot be used to make the server say something the checker never saw."""

    async def endpoint(request: Request) -> Response:
        try:
            body = await _json_body(request, required=True)
            say = shell.last_say(body.get("session_id", ""), body.get("voice_key", ""))
        except VoiceInputError as error:
            return _error(HTTP_BAD_REQUEST, str(error))
        except VoiceAuthError as error:
            return _error(HTTP_FORBIDDEN, str(error))
        except VoiceSessionGone as error:
            return _error(HTTP_GONE, str(error))
        if say is None:
            return _error(HTTP_NOT_FOUND, "there is nothing to speak yet")
        if speaker is None:
            return _error(HTTP_UNAVAILABLE, "natural voice needs GEMINI_API_KEY")
        try:
            wav = await speaker.synthesize(say)
        except TtsError as error:
            logger.error("speech synthesis failed for session %s: %s", body.get("session_id"), error)
            return _error(HTTP_UNAVAILABLE, "speech synthesis is unavailable")
        return Response(wav, media_type=CONTENT_TYPE_WAV, headers=NO_STORE)

    return endpoint


def _socket_endpoint(shell: VoiceShell, serve, connections: ActiveConnections | None = None):
    """A websocket whose first frame carries the credentials, then `serve(websocket, session)` runs.

    The socket is accepted before anything else because a close before accept reaches the browser
    as a bare HTTP 403, and the close codes are how the page tells the cases apart.
    """

    async def endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        if serve is None:
            await websocket.close(code=CLOSE_MODE_UNAVAILABLE)
            return
        session = await _handshake(websocket, shell)
        if session is None:
            return
        if connections is not None:
            await connections.claim(session.session_id, websocket)
        try:
            await send_json(websocket, {"type": "ready"})
            await serve(websocket, session)
        except Exception:
            logger.exception("voice socket for session %s failed", session.session_id)
            await _close_quietly(websocket, CLOSE_INTERNAL_ERROR)
            return
        finally:
            if connections is not None:
                connections.release(session.session_id, websocket)
        await _close_quietly(websocket, 1000)

    return endpoint


async def _handshake(websocket: WebSocket, shell: VoiceShell):
    """The session behind the first frame, or None after closing the socket with the reason as the code."""
    try:
        message = await asyncio.wait_for(websocket.receive(), FIRST_FRAME_TIMEOUT_S)
        if message["type"] == "websocket.disconnect":
            return None
        frame = json.loads(message.get("text") or "")
        if not isinstance(frame, dict):
            raise ValueError("first frame must be a JSON object")
    except (ValueError, TimeoutError):
        await _close_quietly(websocket, CLOSE_BAD_FIRST_FRAME)
        return None
    try:
        return shell.authenticate(frame.get("session_id"), frame.get("voice_key"))
    except VoiceAuthError:
        await _close_quietly(websocket, CLOSE_FORBIDDEN)
    except VoiceSessionGone:
        await _close_quietly(websocket, CLOSE_SESSION_GONE)
    return None


async def _close_quietly(websocket: WebSocket, code: int) -> None:
    with contextlib.suppress(RuntimeError, WebSocketDisconnect):  # already closed by either side
        await websocket.close(code=code)


async def _json_body(request: Request, *, required: bool) -> dict[str, Any]:
    raw = await request.body()
    if not raw.strip():
        if required:
            raise VoiceInputError("a JSON body is required")
        return {}
    try:
        body = await request.json()
    except ValueError as error:
        raise VoiceInputError("body is not valid JSON") from error
    if not isinstance(body, dict):
        raise VoiceInputError("body must be a JSON object")
    return body


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)
