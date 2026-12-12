"""
Redis-backed Streamable HTTP session manager.

The installed MCP SDK keeps live transports in process memory, which is fine
for a single process but not for a horizontally scaled gateway. This manager
keeps the transport objects per process (they own the request streams) while
moving the authoritative session record to Redis:

* ``session:{id}`` holds the owner, timestamps, and initialize state.
* every request re-validates ownership and refreshes the sliding TTL;
* a session that exists in Redis but not in this process's memory is adopted
  by rebuilding its connection from the stored initialize state;
* stream events are buffered by a per-session ``RedisEventStore`` so another
  process can replay them after ``Last-Event-ID``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Final
from uuid import uuid4

import anyio
from anyio.abc import TaskStatus
from mcp_types import INTERNAL_ERROR, INVALID_REQUEST, ErrorData, InitializeRequestParams, JSONRPCError
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, LATEST_HANDSHAKE_VERSION
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mcp.server.connection import Connection
from mcp.server.runner import serve_connection
from mcp.server.streamable_http import (
    MCP_SESSION_ID_HEADER,
    EventStore,
    StreamableHTTPServerTransport,
)
from mcp.server.streamable_http_manager import (
    StreamableHTTPSessionManager,
)
from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher

from src.mcp_server.observability.metrics import set_active_sessions
from src.mcp_server.sessions.store import (
    RedisSessionStore,
    SessionStoreUnavailable,
)

logger = logging.getLogger(__name__)

_SESSION_STORE_UNAVAILABLE_STATUS: Final = 503


@dataclass(frozen=True)
class _RestoredSession:
    """Initialize state loaded from Redis for an adopted session."""

    protocol_version: str | None = None
    client_params: dict[str, Any] | None = None


def _error_response(
    message: str,
    status_code: int,
    code: int = INVALID_REQUEST,
) -> Response:
    """A JSON-RPC error body (no request id) with the given HTTP status."""
    body = JSONRPCError(
        jsonrpc="2.0",
        id=None,
        error=ErrorData(code=code, message=message),
    )
    return Response(
        body.model_dump_json(by_alias=True, exclude_unset=True),
        status_code=status_code,
        media_type="application/json",
    )


async def _send_and_report_status(
    app: ASGIApp,
    scope: Scope,
    receive: Receive,
    send: Send,
) -> int | None:
    """Run an ASGI app for one request and capture the status it answered with."""
    status: int | None = None

    async def watch_status(message: Message) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        await send(message)

    await app(scope, receive, watch_status)
    return status


class RedisStreamableHTTPSessionManager(StreamableHTTPSessionManager):
    """Session manager that validates ownership and stores state in Redis."""

    def __init__(
        self,
        app: Any,
        session_store: RedisSessionStore,
        *,
        json_response: bool = False,
        security_settings: Any = None,
        retry_interval: int | None = None,
        session_idle_timeout: float | None = None,
        max_request_body_size: int = 4 * 1024 * 1024,
        max_sessions: int | None = 10_000,
    ) -> None:
        super().__init__(
            app=app,
            event_store=None,
            json_response=json_response,
            stateless=False,
            security_settings=security_settings,
            retry_interval=retry_interval,
            session_idle_timeout=session_idle_timeout,
            max_request_body_size=max_request_body_size,
            max_sessions=max_sessions,
        )
        self.session_store = session_store

    # ------------------------------------------------------------------
    # Session admission and request routing
    # ------------------------------------------------------------------
    @property
    def active_session_count(self) -> int:
        """Number of sessions currently held in this process."""
        return len(self._server_instances)

    def _publish_session_count(self) -> None:
        set_active_sessions(len(self._server_instances))

    def _new_transport(self, session_id: str) -> StreamableHTTPServerTransport:
        """Create a transport bound to this session's Redis event buffer."""
        event_store: EventStore = self.session_store.event_store(session_id)
        return StreamableHTTPServerTransport(
            mcp_session_id=session_id,
            is_json_response_enabled=self.json_response,
            event_store=event_store,
            security_settings=self.security_settings,
            retry_interval=self.retry_interval,
            idle_timeout=self.session_idle_timeout,
        )

    def _admit_session(self, user_id: str) -> StreamableHTTPServerTransport | None:
        """Register a new session for ``user_id`` unless the session limit is reached."""
        if self.max_sessions is not None and len(self._server_instances) >= self.max_sessions:
            return None
        session_id = uuid4().hex
        transport = self._new_transport(session_id)
        self._server_instances[session_id] = transport
        self._publish_session_count()
        logger.info("Created new transport with session ID: %s", session_id)
        return transport

    async def _handle_stateful_request(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Route a request after validating the Redis session record."""
        state = scope.get("state") or {}
        user_id = state.get("user_id")
        request = Request(scope, receive)
        session_id = request.headers.get(MCP_SESSION_ID_HEADER)

        if session_id is None:
            if user_id is None:
                await _error_response("Authentication required", 401)(scope, receive, send)
                return
            async with self._session_creation_lock:
                transport = self._admit_session(str(user_id))
            if transport is None:
                logger.warning(
                    "Refusing to open a new session: %d sessions are already open",
                    len(self._server_instances),
                )
                await _error_response("Too many open sessions", 503, INTERNAL_ERROR)(
                    scope, receive, send
                )
                return
            await self._serve_opening_request(transport, str(user_id), scope, receive, send)
            return

        if user_id is None:
            await _error_response("Authentication required", 401)(scope, receive, send)
            return

        # A session ID alone grants nothing: the Redis record must exist and
        # its owner must match the token's user. The check also refreshes TTL.
        try:
            valid = await self.session_store.validate_and_touch(session_id, str(user_id))
        except SessionStoreUnavailable:
            logger.error("Session store unavailable while validating session %s", session_id[:64])
            await _error_response(
                "Session store unavailable",
                _SESSION_STORE_UNAVAILABLE_STATUS,
                INTERNAL_ERROR,
            )(scope, receive, send)
            return

        if not valid:
            # Distinguish an expired/missing session (safe to forget locally)
            # from a live session owned by somebody else (the owner's local
            # transport must survive the rejected attempt).
            try:
                metadata = await self.session_store.get(session_id)
            except SessionStoreUnavailable:
                logger.error(
                    "Session store unavailable while inspecting session %s",
                    session_id[:64],
                )
                await _error_response(
                    "Session store unavailable",
                    _SESSION_STORE_UNAVAILABLE_STATUS,
                    INTERNAL_ERROR,
                )(scope, receive, send)
                return

            if metadata is None:
                logger.info("Rejected unknown or expired session ID: %s", session_id[:64])
                local = self._server_instances.get(session_id)
                if local is not None:
                    await self._discard_session(session_id, local, delete_redis=False)
            else:
                logger.warning(
                    "Rejecting request for session %s: credential does not match the owner",
                    session_id[:64],
                )
            await _error_response("Session not found", 404)(scope, receive, send)
            return

        transport = self._server_instances.get(session_id)
        if transport is not None:
            await transport.handle_request(scope, receive, send)
            if transport.is_terminated:
                # Client sent DELETE: the session is closed, remove its Redis keys.
                await self._discard_session(session_id, transport, delete_redis=True)
            return

        await self._adopt_session(session_id, scope, receive, send)

    # ------------------------------------------------------------------
    # Opening and adopting sessions
    # ------------------------------------------------------------------
    async def _serve_opening_request(
        self,
        http_transport: StreamableHTTPServerTransport,
        user_id: str,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        """Create the Redis record and serve the initialize request."""
        session_id = http_transport.mcp_session_id
        assert session_id is not None

        restored = self._initialize_state_from_scope(scope)
        try:
            await self.session_store.create(
                session_id,
                user_id,
                protocol_version=restored.protocol_version,
                client_params=restored.client_params,
            )
        except SessionStoreUnavailable:
            logger.error("Session store unavailable while creating session %s", session_id[:64])
            await self._discard_session(session_id, http_transport, delete_redis=False)
            await _error_response(
                "Session store unavailable",
                _SESSION_STORE_UNAVAILABLE_STATUS,
                INTERNAL_ERROR,
            )(scope, receive, send)
            return

        established = False
        try:
            await self._start_session(session_id, http_transport, restored=None)
            status = await _send_and_report_status(
                http_transport.handle_request,
                scope,
                receive,
                send,
            )
            established = status is not None and status < 400
        finally:
            if not established:
                # initialize was refused or failed: nothing was established.
                await self._discard_session(session_id, http_transport, delete_redis=True)

    async def _adopt_session(
        self,
        session_id: str,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        """Serve a valid Redis session that this process does not hold in memory."""
        metadata = await self.session_store.get(session_id)
        if metadata is None:
            await _error_response("Session not found", 404)(scope, receive, send)
            return

        if self.max_sessions is not None and len(self._server_instances) >= self.max_sessions:
            logger.warning(
                "Refusing to adopt session %s: %d sessions are already open",
                session_id[:64],
                len(self._server_instances),
            )
            await _error_response("Too many open sessions", 503, INTERNAL_ERROR)(
                scope, receive, send
            )
            return

        restored = _RestoredSession(
            protocol_version=metadata.get("protocol_version") or None,
            client_params=_load_client_params(metadata.get("client_params")),
        )
        transport = self._new_transport(session_id)
        self._server_instances[session_id] = transport
        self._publish_session_count()
        logger.info("Adopted session %s from Redis", session_id[:64])

        try:
            await self._start_session(session_id, transport, restored=restored)
        except BaseException:
            # The local loop never started: do not leave a half-built session
            # registered. The Redis record stays for another process.
            await self._discard_session(session_id, transport, delete_redis=False)
            raise

        try:
            await transport.handle_request(scope, receive, send)
        finally:
            if transport.is_terminated:
                await self._discard_session(session_id, transport, delete_redis=True)

    # ------------------------------------------------------------------
    # Session loop
    # ------------------------------------------------------------------
    async def _start_session(
        self,
        session_id: str,
        transport: StreamableHTTPServerTransport,
        *,
        restored: _RestoredSession | None,
    ) -> None:
        async def run_session(
            *,
            task_status: TaskStatus[None] = anyio.TASK_STATUS_IGNORED,
        ) -> None:
            await self._run_session(
                session_id,
                transport,
                restored=restored,
                task_status=task_status,
            )

        assert self._task_group is not None
        await self._task_group.start(run_session)

    async def _run_session(
        self,
        session_id: str,
        transport: StreamableHTTPServerTransport,
        *,
        restored: _RestoredSession | None,
        task_status: TaskStatus[None],
    ) -> None:
        async with transport.connect() as streams:
            read_stream, write_stream = streams
            task_status.started()

            idle_scope = transport.idle_scope
            if idle_scope is None:
                idle_scope = anyio.CancelScope()

            cancelled_for_idle = False
            try:
                with idle_scope:
                    await self._serve_session_loop(
                        session_id,
                        read_stream,
                        write_stream,
                        restored=restored,
                    )
                cancelled_for_idle = idle_scope.cancelled_caught
                if cancelled_for_idle:
                    logger.info("Session %s idle timeout", session_id[:64])
            except Exception:
                logger.exception("Session %s crashed", session_id[:64])
            finally:
                # A client DELETE closes the session; an idle reap only frees
                # local memory and leaves Redis to expire on its sliding TTL,
                # so another app copy can still serve the session.
                delete_redis = transport.is_terminated and not cancelled_for_idle
                await self._discard_session(session_id, transport, delete_redis=delete_redis)

    async def _serve_session_loop(
        self,
        session_id: str,
        read_stream: Any,
        write_stream: Any,
        *,
        restored: _RestoredSession | None,
    ) -> None:
        """Drive the MCP kernel for one session, restoring initialize state if needed."""
        dispatcher = JSONRPCDispatcher(
            read_stream,
            write_stream,
            inline_methods=frozenset({"initialize"}),
        )
        connection = Connection.for_loop(
            dispatcher,
            session_id=session_id,
            protocol_version_hint=(
                restored.protocol_version if restored is not None else None
            ),
        )
        if restored is not None and restored.client_params is not None:
            try:
                connection.client_params = InitializeRequestParams.model_validate(
                    restored.client_params,
                    by_name=False,
                )
                if restored.protocol_version:
                    connection.protocol_version = restored.protocol_version
                # The handshake completed before the session moved to this
                # process; mark it ready so non-initialize requests pass the gate.
                connection.initialized.set()
            except Exception:
                logger.exception(
                    "Could not restore initialize state for session %s",
                    session_id[:64],
                )

        await serve_connection(
            self.app,
            dispatcher,
            connection=connection,
            lifespan_state=self._lifespan_state,
        )

    async def _discard_session(
        self,
        session_id: str,
        transport: StreamableHTTPServerTransport,
        *,
        delete_redis: bool = False,
    ) -> None:
        """Forget the local session and optionally delete its Redis record and events."""
        self._server_instances.pop(session_id, None)
        self._session_owners.pop(session_id, None)
        self._publish_session_count()

        if delete_redis:
            try:
                await self.session_store.delete(session_id)
            except SessionStoreUnavailable:
                logger.error(
                    "Session store unavailable while deleting session %s",
                    session_id[:64],
                )

        if not transport.is_terminated:
            with anyio.CancelScope(shield=True):
                await transport.terminate()

    # ------------------------------------------------------------------
    # Initialize-state helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _initialize_state_from_scope(scope: Scope) -> _RestoredSession:
        """Read the initialize payload the auth middleware attached to the scope."""
        state = scope.get("state") or {}
        payload = state.get("jsonrpc_payload")
        if not isinstance(payload, dict) or payload.get("method") != "initialize":
            return _RestoredSession()

        params = payload.get("params")
        if not isinstance(params, dict):
            return _RestoredSession()

        protocol_version = params.get("protocolVersion")
        if not isinstance(protocol_version, str) or protocol_version not in HANDSHAKE_PROTOCOL_VERSIONS:
            # Match the runner's negotiation: an unsupported request falls
            # forward to the latest handshake version the server speaks.
            protocol_version = LATEST_HANDSHAKE_VERSION
        return _RestoredSession(
            protocol_version=protocol_version,
            client_params=params,
        )


def _load_client_params(raw: str | None) -> dict[str, Any] | None:
    """Decode stored initialize params, treating malformed data as absent."""
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None
