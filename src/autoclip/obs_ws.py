"""Async obs-websocket v5 client for the OBS Replay Buffer."""

import asyncio
import base64
import hashlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import count
from pathlib import Path
from typing import Any

from websockets.asyncio.client import ClientConnection, connect as ws_connect
from websockets.exceptions import WebSocketException
from websockets.protocol import State

from .config import ObsConfig

logger = logging.getLogger(__name__)

_REQUEST_TIMEOUT = 5.0
_RECONNECT_DELAYS = (1, 2, 5, 10)
_OUTPUT_RUNNING = 500
_MAX_QUARANTINE_SEC = 20.0
_RECONNECT_QUARANTINE_SEC = 3.0


class ObsError(RuntimeError):
    """An OBS connection, request or replay capture failed."""


class _RequestError(ObsError):
    def __init__(self, request_type: str, status: dict[str, Any]) -> None:
        self.code = status.get("code")
        comment = status.get("comment")
        super().__init__(f"OBS {request_type} failed (status {self.code})" +
                         (f": {comment}" if comment else ""))


@dataclass(slots=True)
class _Session:
    socket: ClientConnection
    pending: dict[str, asyncio.Future[dict[str, Any] | str]] = field(default_factory=dict)
    reader: asyncio.Task[None] | None = None
    error: str | None = None


@dataclass(slots=True)
class _Capture:
    session: _Session
    request_id: str
    path: asyncio.Future[Path | str]
    created_at: float


def _decode(raw: str | bytes) -> tuple[int, dict[str, Any]]:
    if not isinstance(raw, str):
        raise ObsError("Expected an OBS WebSocket JSON text message")
    try:
        message = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise ObsError("Invalid JSON from OBS WebSocket") from error
    if (not isinstance(message, dict) or type(message.get("op")) is not int
            or not isinstance(message.get("d"), dict)):
        raise ObsError("Invalid OBS WebSocket message")
    return message["op"], message["d"]


def _digest(text: str) -> str:
    return base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii")


class ObsClient:
    """Use connect() or run() before sending requests; close() is terminal.

    ReplayBufferSaved has no request ID and is broadcast to other connections.
    While this client handles captures, don't also trigger saves manually (e.g.
    with OBS hotkeys or another client, including via the raw request method).
    """

    def __init__(self, config: ObsConfig, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._config = config
        self._clock = clock
        self._session: _Session | None = None
        self._connection_lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()
        self._closed = asyncio.Event()
        self._ids = count(1)
        self._capture: _Capture | None = None
        self._reconnect_quarantine_until: float | None = None
        self._replay_buffer_active = False

    @property
    def connected(self) -> bool:
        session = self._session
        return session is not None and session.socket.state is State.OPEN and session.error is None

    @property
    def replay_buffer_active(self) -> bool:
        return self._replay_buffer_active

    async def __aenter__(self) -> "ObsClient":
        await self.connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def connect(self) -> None:
        """Identify a connection and ensure Replay Buffer is active if configured."""
        await self._connect()

    async def _connect(self) -> _Session:
        async with self._connection_lock:
            if self._closed.is_set():
                raise ObsError("OBS client is closed")
            if self._session is not None:
                if self._session.socket.state is State.OPEN and self._session.error is None:
                    return self._session
                await self._disconnect(self._session)
                if self._closed.is_set():
                    raise ObsError("OBS client is closed")
            host = self._config.host
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            uri = f"ws://{host}:{self._config.port}"
            try:
                socket = await ws_connect(uri, open_timeout=_REQUEST_TIMEOUT, close_timeout=1)
            except (OSError, WebSocketException, TimeoutError) as error:
                raise ObsError(f"Could not connect to OBS at {uri}: {error}") from error
            session = self._session = _Session(socket)
            try:
                if self._closed.is_set():
                    raise ObsError("OBS client is closed")
                async with asyncio.timeout(_REQUEST_TIMEOUT):
                    await self._identify(socket)
                session.reader = asyncio.create_task(self._receive(session), name="obs-ws-reader")
                if self._config.auto_start_replay_buffer:
                    async with asyncio.timeout(_REQUEST_TIMEOUT):
                        if not await self._replay_active(session):
                            await self._start_replay(session)
                self._check_session(session)
            except BaseException as error:
                await self._disconnect(session)
                if isinstance(error, TimeoutError):
                    raise ObsError("Timed out initializing OBS or starting its Replay Buffer") from error
                if isinstance(error, (OSError, WebSocketException)):
                    raise ObsError(f"OBS WebSocket handshake failed: {error}") from error
                raise
            return session

    async def _identify(self, socket: ClientConnection) -> None:
        op, hello = _decode(await socket.recv())
        if op != 0:
            raise ObsError("Expected Hello from obs-websocket v5")
        identify: dict[str, Any] = {"rpcVersion": 1, "eventSubscriptions": 64}
        if "authentication" in hello:
            auth = hello["authentication"]
            if not isinstance(auth, dict) or not all(isinstance(auth.get(key), str)
                                                     for key in ("salt", "challenge")):
                raise ObsError("Invalid OBS WebSocket authentication challenge")
            secret = _digest(self._config.password + auth["salt"])
            identify["authentication"] = _digest(secret + auth["challenge"])
        await socket.send(json.dumps({"op": 1, "d": identify}))
        op, identified = _decode(await socket.recv())
        if op != 2 or identified.get("negotiatedRpcVersion") != 1:
            raise ObsError("OBS WebSocket did not identify with RPC version 1")

    def _check_session(self, session: _Session) -> None:
        if self._closed.is_set():
            raise ObsError("OBS client is closed")
        if session.error is not None:
            raise ObsError(session.error)
        if session.socket.state is not State.OPEN:
            raise ObsError("OBS WebSocket disconnected")

    async def _connected_session(self) -> _Session:
        # If the supervisor is currently connecting, wait for initialization.
        async with self._connection_lock:
            session = self._session
            if session is None:
                raise ObsError("OBS WebSocket is not connected")
            self._check_session(session)
            return session

    async def _receive(self, session: _Session) -> None:
        error = "OBS WebSocket disconnected"
        try:
            async for raw in session.socket:
                op, data = _decode(raw)
                capture = self._capture
                if capture is not None and capture.session is not session:
                    capture = None
                if op == 7:
                    request_id = data.get("requestId")
                    if not isinstance(request_id, str):
                        continue
                    status = data.get("requestStatus")
                    if (capture is not None and capture.request_id == request_id
                            and data.get("requestType") == "SaveReplayBuffer"
                            and isinstance(status, dict) and status.get("result") is False):
                        # A definitive rejection can't produce a saved event, even
                        # if the caller has already timed out awaiting this reply.
                        self._capture = None
                    future = session.pending.get(request_id)
                    if future is not None and not future.done():
                        future.set_result(data)
                elif op == 5 and capture is not None and data.get("eventType") == "ReplayBufferSaved":
                    event = data.get("eventData")
                    path = event.get("savedReplayPath") if isinstance(event, dict) else None
                    if isinstance(path, str) and path:
                        self._capture = None
                        if not capture.path.done():
                            capture.path.set_result(Path(path))
        except ObsError as problem:
            error = str(problem)
        except (OSError, WebSocketException) as problem:
            error = f"OBS WebSocket disconnected: {problem}"
        finally:
            session.error = error
            # Use results, not Future exceptions: cancellation or an early event
            # can mean the caller never awaits one of these futures.
            for future in session.pending.values():
                if not future.done():
                    future.set_result(error)
            capture = self._capture
            if capture is not None and capture.session is session:
                self._capture = None
                if not capture.path.done():
                    capture.path.set_result(error)
                # Events are broadcast. Allow an old save to complete while the
                # new session has no capture armed, but never retain the old one.
                self._reconnect_quarantine_until = self._clock() + _RECONNECT_QUARANTINE_SEC
            await session.socket.close()

    async def request(self, request_type: str, request_data: dict[str, Any] | None = None,
                      *, timeout: float = _REQUEST_TIMEOUT) -> dict[str, Any]:
        """Return responseData (or {}), raising ObsError on failure."""
        try:
            async with asyncio.timeout(timeout):
                session = await self._connected_session()
                response = await self._request(session, request_type, request_data)
                if request_type == "GetReplayBufferStatus":
                    active = response.get("outputActive")
                    if type(active) is bool:
                        self._replay_buffer_active = active
                return response
        except TimeoutError as error:
            raise ObsError(f"Timed out waiting for OBS {request_type}") from error

    async def _request(self, session: _Session, request_type: str,
                       request_data: dict[str, Any] | None = None, *,
                       request_id: str | None = None) -> dict[str, Any]:
        self._check_session(session)
        request_id = request_id if request_id is not None else str(next(self._ids))
        data: dict[str, Any] = {"requestType": request_type, "requestId": request_id}
        if request_data is not None:
            data["requestData"] = request_data
        future = asyncio.get_running_loop().create_future()
        session.pending[request_id] = future
        try:
            await session.socket.send(json.dumps({"op": 6, "d": data}))
            response = await future
        except (OSError, WebSocketException) as error:
            raise ObsError(f"OBS WebSocket request {request_type} failed: {error}") from error
        finally:
            session.pending.pop(request_id)
            future.cancel()
        if isinstance(response, str):
            raise ObsError(response)
        status = response.get("requestStatus")
        if (response.get("requestType") != request_type or not isinstance(status, dict)
                or type(status.get("result")) is not bool):
            raise ObsError(f"Invalid OBS response to {request_type}")
        if not status["result"]:
            raise _RequestError(request_type, status)
        response_data = response.get("responseData", {})
        if not isinstance(response_data, dict):
            raise ObsError(f"Invalid OBS response data for {request_type}")
        return response_data

    async def _replay_active(self, session: _Session) -> bool:
        status = await self._request(session, "GetReplayBufferStatus")
        active = status.get("outputActive")
        if type(active) is not bool:
            raise ObsError("OBS GetReplayBufferStatus did not report outputActive")
        self._replay_buffer_active = active
        return active

    async def _start_replay(self, session: _Session) -> None:
        try:
            await self._request(session, "StartReplayBuffer")
        except _RequestError as error:
            if error.code != _OUTPUT_RUNNING:
                raise
            # OBS or another client started it since our inactive status check.
            return
        # OBS can acknowledge StartReplayBuffer before the output has started.
        while not await self._replay_active(session):
            await asyncio.sleep(0.1)

    async def save_replay_buffer(self, timeout: float = 15.0) -> Path:
        """Return the path from ReplayBufferSaved, with one capture in flight.

        An abandoned save blocks its session until its event or rejection is
        drained, at most 20 seconds from submission. A disconnect drops that
        session's capture and gives broadcast events a short grace period.
        OBS provides no way to disambiguate events that arrive after these limits.
        """
        try:
            async with asyncio.timeout(timeout):
                async with self._save_lock:
                    session = await self._connected_session()
                    try:
                        return await self._save_once(session)
                    except _RequestError:
                        if not self._config.auto_start_replay_buffer or await self._replay_active(session):
                            raise
                        await self._start_replay(session)
                    return await self._save_once(session)
        except TimeoutError as error:
            raise ObsError("Timed out saving the OBS replay (requires a reply and ReplayBufferSaved)") from error

    async def _save_once(self, session: _Session) -> Path:
        self._check_session(session)
        if (deadline := self._reconnect_quarantine_until) is not None:
            if (remaining := deadline - self._clock()) > 0:
                await asyncio.sleep(remaining)
                self._check_session(session)
            self._reconnect_quarantine_until = None
        now = self._clock()
        previous = self._capture
        if (previous is not None and previous.session is session
                and now - previous.created_at < _MAX_QUARANTINE_SEC):
            raise ObsError("OBS save quarantined: a previous save may still emit ReplayBufferSaved")
        event = asyncio.get_running_loop().create_future()
        capture = self._capture = _Capture(session, str(next(self._ids)), event, now)
        try:
            # Register the event before sending SaveReplayBuffer. OBS may emit
            # it before its request reply arrives; both are required.
            await self._request(session, "SaveReplayBuffer", request_id=capture.request_id)
            path = await event
            if isinstance(path, str):
                raise ObsError(path)
            return path
        finally:
            event.cancel()

    async def _disconnect(self, session: _Session) -> None:
        await session.socket.close()
        if session.reader is not None:
            await asyncio.shield(session.reader)
        self._session = None
        self._replay_buffer_active = False

    async def close(self) -> None:
        """Stop reconnecting and wait for the socket and its reader to close."""
        self._closed.set()
        # Interrupt a handshake or initialization before waiting for its lock.
        if self._session is not None:
            await self._session.socket.close()
        async with self._connection_lock:
            if self._session is not None:
                await self._disconnect(self._session)
            self._capture = None
            self._reconnect_quarantine_until = None
            self._replay_buffer_active = False

    async def run(self) -> None:
        """Supervise one persistent connection until close() or cancellation."""
        failures = 0
        warned_offline = False
        try:
            while not self._closed.is_set():
                try:
                    session = await self._connect()
                    failures = 0
                    if warned_offline:
                        logger.info("Connected to OBS WebSocket; Replay Buffer ready")
                        warned_offline = False
                    assert session.reader is not None
                    await asyncio.shield(session.reader)
                    error = session.error
                except ObsError as problem:
                    error = problem
                if self._closed.is_set():
                    break
                delay = _RECONNECT_DELAYS[failures]
                failures = min(failures + 1, len(_RECONNECT_DELAYS) - 1)
                if not warned_offline:
                    logger.warning("%s; waiting for OBS in background (retrying every 1-10 s)", error)
                    warned_offline = True
                else:
                    logger.debug("%s; reconnecting to OBS in %s s", error, delay)
                try:
                    async with asyncio.timeout(delay):
                        await self._closed.wait()
                except TimeoutError:
                    pass
        finally:
            await self.close()
