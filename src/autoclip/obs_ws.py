"""Async obs-websocket v5 client for the OBS Replay Buffer."""

import asyncio
import base64
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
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
_OUTPUT_NOT_RUNNING = 501
_MAX_QUARANTINE_SEC = 20.0
_RECONNECT_QUARANTINE_SEC = 3.0


class ObsError(RuntimeError):
    """An OBS connection, request or replay capture failed."""


class ObsConnectionError(ObsError):
    """The WebSocket could not be opened."""


class ObsIdentificationError(ObsError):
    """OBS did not complete the v5 Hello/Identify exchange."""


class ObsNotSubmitted(ObsError):
    """Safe to wait for readiness and try again within the retention budget."""


class ObsExpired(ObsError):
    """The submission deadline passed before the save was sent."""


class ObsState(StrEnum):
    OFFLINE = "OFFLINE"
    CONNECTING = "CONNECTING"
    IDENTIFIED = "IDENTIFIED"
    BUFFER_DISABLED = "BUFFER_DISABLED"
    BUFFER_STARTING = "BUFFER_STARTING"
    BUFFER_ACTIVE = "BUFFER_ACTIVE"
    BUFFER_INTERRUPTED = "BUFFER_INTERRUPTED"
    CAPTURE_PENDING = "CAPTURE_PENDING"


@dataclass(slots=True)
class SaveAttempt:
    """One wire attempt. A send without a definitive rejection may have succeeded."""

    earliest_at: float | None = None
    expires_at: float = float("inf")
    submitted_at: float | None = None
    submitted_wall: datetime | None = None
    acknowledged_at: float | None = None
    event_at: float | None = None
    rejected: bool = False
    generation: str = field(default_factory=lambda: uuid.uuid4().hex)
    owned: bool = False
    conflicting_events: bool = False
    malformed_event: bool = False

    @property
    def uncertain(self) -> bool:
        return self.submitted_at is not None and not self.rejected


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
    stopped: asyncio.Event = field(default_factory=asyncio.Event)
    active: asyncio.Event = field(default_factory=asyncio.Event)
    revision: int = 0


@dataclass(slots=True)
class _Capture:
    session: _Session
    request_id: str
    path: asyncio.Future[Path | str]
    attempt: SaveAttempt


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
    Attribute only one uncontested event per acknowledged local request.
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
        self._state = ObsState.OFFLINE
        self._ready = asyncio.Event()
        self._start_lock = asyncio.Lock()
        self._buffer_since: float | None = None
        self._interrupted = False

    @property
    def state(self) -> ObsState:
        if self._state is ObsState.BUFFER_ACTIVE and self._save_lock.locked() and self._capture is not None:
            return ObsState.CAPTURE_PENDING
        return self._state

    async def wait_ready(self) -> None:
        if not self.connected:
            self._ready.clear()
        await self._ready.wait()

    @property
    def connected(self) -> bool:
        session = self._session
        return (self._state not in {ObsState.OFFLINE, ObsState.CONNECTING}
                and session is not None and session.socket.state is State.OPEN and session.error is None)

    @property
    def replay_buffer_active(self) -> bool:
        return self.connected and self._state is ObsState.BUFFER_ACTIVE

    def _buffer_changed(self, session: _Session, active: bool, output_state: str = "") -> None:
        session.revision += 1
        if output_state.endswith("_STARTING"):
            self._state = ObsState.BUFFER_STARTING
            self._interrupted = True
            session.active.clear()
        elif active and not output_state.endswith("_STOPPING"):
            if self._interrupted:
                self._buffer_since = self._clock()
                self._interrupted = False
            self._state = ObsState.BUFFER_ACTIVE
            session.active.set()
            session.stopped.clear()
        else:
            self._state = (ObsState.BUFFER_DISABLED if self._state is ObsState.IDENTIFIED
                           else ObsState.BUFFER_INTERRUPTED)
            self._interrupted = True
            session.active.clear()
            if not output_state.endswith("_STOPPING"):
                session.stopped.set()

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
            self._state = ObsState.CONNECTING
            try:
                socket = await ws_connect(uri, open_timeout=_REQUEST_TIMEOUT, close_timeout=1)
            except (OSError, WebSocketException, TimeoutError) as error:
                self._state = ObsState.OFFLINE
                raise ObsConnectionError(f"Could not connect to OBS at {uri}: {error}") from error
            session = self._session = _Session(socket)
            try:
                if self._closed.is_set():
                    raise ObsError("OBS client is closed")
                try:
                    async with asyncio.timeout(_REQUEST_TIMEOUT):
                        await self._identify(socket)
                except (ObsError, OSError, WebSocketException) as error:
                    raise ObsIdentificationError(f"OBS WebSocket handshake failed: {error}") from error
                self._state = ObsState.IDENTIFIED
                session.reader = asyncio.create_task(self._receive(session), name="obs-ws-reader")
                async with asyncio.timeout(_REQUEST_TIMEOUT):
                    if not await self._replay_active(session) and self._config.auto_start_replay_buffer:
                        await self._start_replay(session)
                self._check_session(session)
                self._ready.set()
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
                            and data.get("requestType") == "SaveReplayBuffer" and isinstance(status, dict)):
                        if status.get("result") is False:
                            capture.attempt.rejected = True
                            self._capture = None
                        elif status.get("result") is True:
                            capture.attempt.acknowledged_at = self._clock()
                    future = session.pending.get(request_id)
                    if future is not None and not future.done():
                        future.set_result(data)
                elif op == 5 and data.get("eventType") == "ReplayBufferStateChanged":
                    event = data.get("eventData")
                    if isinstance(event, dict) and type(event.get("outputActive")) is bool:
                        self._buffer_changed(session, event["outputActive"], str(event.get("outputState", "")))
                elif op == 5 and data.get("eventType") == "ReplayBufferSaved":
                    event = data.get("eventData")
                    path = event.get("savedReplayPath") if isinstance(event, dict) else None
                    if capture is None or capture.attempt.submitted_at is None:
                        continue  # An independent manual save says nothing about the next request.
                    if not isinstance(path, str) or not path:
                        capture.attempt.malformed_event = True
                    elif capture.attempt.event_at is not None:
                        capture.attempt.conflicting_events = True
                    else:
                        capture.attempt.event_at = self._clock()
                        if not capture.path.done():
                            capture.path.set_result(Path(path))
                        else:
                            self._capture = None  # drain a quarantined event
        except ObsError as problem:
            error = str(problem)
        except (OSError, WebSocketException) as problem:
            error = f"OBS WebSocket disconnected: {problem}"
        finally:
            session.error = error
            self._ready.clear()
            self._state = ObsState.OFFLINE
            session.stopped.set()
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
                revision = session.revision
                response = await self._request(session, request_type, request_data)
                if request_type == "GetReplayBufferStatus":
                    active = response.get("outputActive")
                    if type(active) is bool and revision == session.revision and not session.error:
                        self._buffer_changed(session, active)
                return response
        except TimeoutError as error:
            raise ObsError(f"Timed out waiting for OBS {request_type}") from error

    async def capture_program_frame(self, *, width: int, height: int) -> bytes:
        """Capture the current program scene without consulting OBS Preview."""
        scene = await self.request("GetCurrentProgramScene")
        scene_name = scene.get("sceneName") or scene.get("currentProgramSceneName")
        if not isinstance(scene_name, str) or not scene_name:
            raise ObsError("OBS did not report a current program scene")
        screenshot = await self.request("GetSourceScreenshot", {
            "sourceName": scene_name,
            "imageFormat": "png",
            "imageWidth": width,
            "imageHeight": height,
        })
        image_data = screenshot.get("imageData")
        if not isinstance(image_data, str):
            raise ObsError("OBS did not return imageData")
        try:
            return base64.b64decode(image_data.split(",", 1)[-1], validate=True)
        except ValueError as error:
            raise ObsError("OBS returned invalid screenshot data") from error

    async def _request(self, session: _Session, request_type: str,
                       request_data: dict[str, Any] | None = None, *,
                       request_id: str | None = None, attempt: SaveAttempt | None = None) -> dict[str, Any]:
        self._check_session(session)
        request_id = request_id if request_id is not None else str(next(self._ids))
        data: dict[str, Any] = {"requestType": request_type, "requestId": request_id}
        if request_data is not None:
            data["requestData"] = request_data
        future = asyncio.get_running_loop().create_future()
        session.pending[request_id] = future
        try:
            message = json.dumps({"op": 6, "d": data})
            if attempt is not None:
                now = self._clock()
                if now >= attempt.expires_at:
                    raise ObsExpired("Replay retention deadline passed before submission")
                attempt.submitted_at = now
                attempt.submitted_wall = datetime.now()
            await session.socket.send(message)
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
        revision = session.revision
        status = await self._request(session, "GetReplayBufferStatus")
        self._check_session(session)
        active = status.get("outputActive")
        if type(active) is not bool:
            raise ObsError("OBS GetReplayBufferStatus did not report outputActive")
        if revision == session.revision:
            self._buffer_changed(session, active)
        return session.active.is_set()

    async def _start_replay(self, session: _Session) -> None:
        async with self._start_lock:
            self._check_session(session)
            if session.active.is_set():
                return
            self._state = ObsState.BUFFER_STARTING
            try:
                await self._request(session, "StartReplayBuffer")
            except _RequestError as error:
                if error.code != _OUTPUT_RUNNING:
                    self._state = ObsState.BUFFER_DISABLED
                    raise
            # STARTED can arrive before the reply. Older servers may omit it.
            try:
                async with asyncio.timeout(0.25):
                    await session.active.wait()
            except TimeoutError:
                if not await self._replay_active(session):
                    raise ObsError("Replay Buffer did not become active")

    @asynccontextmanager
    async def prepare_restart(self):
        """Leave outputs idle for WM_CLOSE without having run() immediately rearm replay."""
        async with self._start_lock:
            session = self._session
            if session is not None and self.replay_buffer_active:
                try:
                    async with asyncio.timeout(1.5):
                        await self._request(session, "StopReplayBuffer")
                        await session.stopped.wait()
                except (ObsError, TimeoutError):
                    logger.debug("OBS did not confirm replay shutdown before restart")
            yield

    async def save_replay_buffer(self, timeout: float = 15.0, *, attempt: SaveAttempt | None = None) -> Path:
        """Serialize saves. Only a definitive rejection can disprove a wire submission."""
        attempt = attempt or SaveAttempt()
        try:
            async with asyncio.timeout(timeout):
                async with self._save_lock:
                    try:
                        session = await self._connected_session()
                    except ObsError as error:
                        raise ObsNotSubmitted(str(error)) from error
                    try:
                        return await self._save_once(session, attempt)
                    except _RequestError as error:
                        # The output may restart between this rejection and our
                        # status query. A fresh active buffer has lost old footage.
                        if error.code == _OUTPUT_NOT_RUNNING:
                            self._interrupted = True
                        try:
                            active = await self._replay_active(session)
                        except ObsError as status_error:
                            if error.code == _OUTPUT_NOT_RUNNING:
                                raise ObsError(f"{error}. Replay Buffer interrupted") from status_error
                            if not self.connected:
                                raise ObsNotSubmitted(str(error)) from status_error
                            raise
                        if not active:
                            if self._config.auto_start_replay_buffer:
                                await self._start_replay(session)
                            raise ObsError(f"{error}. Replay Buffer interrupted, highlight unavailable") from error
                        if error.code == _OUTPUT_NOT_RUNNING:
                            raise ObsError(f"{error}. Replay Buffer restarted, highlight unavailable") from error
                        # A negative reply is definitive. A still-active output can
                        # accept a later attempt without duplicating this request.
                        raise ObsNotSubmitted(str(error)) from error
        except TimeoutError as error:
            if attempt.submitted_at is None:
                raise ObsNotSubmitted("Timed out before submitting OBS save") from error
            raise ObsError("Timed out saving the OBS replay (requires a reply and ReplayBufferSaved)") from error

    async def _save_once(self, session: _Session, attempt: SaveAttempt) -> Path:
        if (deadline := self._reconnect_quarantine_until) is not None:
            if deadline >= attempt.expires_at:
                raise ObsExpired("No safe submission time after reconnect quarantine")
            if (remaining := deadline - self._clock()) > 0:
                await asyncio.sleep(remaining)
            self._reconnect_quarantine_until = None
        if not self.connected:
            raise ObsNotSubmitted("OBS WebSocket disconnected before submission")
        if not self.replay_buffer_active:
            if self._config.auto_start_replay_buffer:
                await self._start_replay(session)
            raise ObsError("Replay Buffer inactive, highlight unavailable")
        if (self._buffer_since is not None and attempt.earliest_at is not None
                and attempt.earliest_at < self._buffer_since):
            raise ObsError("Replay Buffer restarted after the highlight")
        previous = self._capture
        if (previous is not None and previous.session is session
                and previous.attempt.submitted_at is not None
                and self._clock() - previous.attempt.submitted_at < _MAX_QUARANTINE_SEC):
            raise ObsNotSubmitted("OBS save quarantined: a previous save may still emit ReplayBufferSaved")
        event = asyncio.get_running_loop().create_future()
        capture = self._capture = _Capture(session, str(next(self._ids)), event, attempt)
        try:
            # Register before sending. OBS may emit the event before its reply.
            await self._request(session, "SaveReplayBuffer", request_id=capture.request_id, attempt=attempt)
            path = await event
            if isinstance(path, str):
                raise ObsError(path)
            if attempt.conflicting_events:
                raise ObsError("Multiple saved events during one request. Leaving recordings untouched")
            attempt.owned = (self._config.host == "127.0.0.1" and attempt.acknowledged_at is not None
                             and not attempt.malformed_event)
            return path
        finally:
            if self._capture is capture and (attempt.event_at is not None or attempt.submitted_at is None):
                self._capture = None
            event.cancel()

    async def _disconnect(self, session: _Session) -> None:
        await session.socket.close()
        if session.reader is not None:
            await asyncio.shield(session.reader)
        self._session = None
        self._state = ObsState.OFFLINE
        self._ready.clear()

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
            self._state = ObsState.OFFLINE
            self._ready.clear()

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
                        logger.info("Connected to OBS WebSocket (%s)", self.state)
                        warned_offline = False
                    assert session.reader is not None
                    if self._config.auto_start_replay_buffer:
                        while not session.error:
                            await session.stopped.wait()
                            if not session.error:
                                async with asyncio.timeout(_REQUEST_TIMEOUT):
                                    await self._start_replay(session)
                    await asyncio.shield(session.reader)
                    error = session.error
                except (ObsError, TimeoutError) as problem:
                    error = problem
                    if self._session is not None:
                        await self._disconnect(self._session)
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
