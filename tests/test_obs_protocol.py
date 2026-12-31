import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from websockets.asyncio.server import serve

from autoclip.config import ObsConfig
from autoclip.obs_ws import ObsClient, ObsError, ObsState, SaveAttempt


AUTH = {
    "challenge": "+IxH4CnCiqpX1rM9scsNynZzbOe4KhDeYcTNS3PDaeY=",
    "salt": "lM1GncleQOaCu9lT1yeUZhFYnqhsLLP1G5lAGo3ixaI=",
}
AUTH_RESPONSE = "1Ct943GAT+6YQUUX47Ia/ncufilbe6+oD6lY+5kaCu4="


def run(scenario):
    async def bounded():
        loop_errors = []
        before = asyncio.all_tasks()
        asyncio.get_running_loop().set_exception_handler(lambda loop, context: loop_errors.append(context))
        async with asyncio.timeout(6):
            await scenario()
        assert asyncio.all_tasks() == before
        assert not loop_errors

    asyncio.run(bounded(), debug=True)


async def send(ws, op, **data):
    await ws.send(json.dumps({"op": op, "d": data}))


async def handshake(ws, *, auth=False, active=True):
    await send(ws, 0, rpcVersion=1, **({"authentication": AUTH} if auth else {}))
    expected = {"rpcVersion": 1, "eventSubscriptions": 64}
    if auth:
        expected["authentication"] = AUTH_RESPONSE
    assert json.loads(await ws.recv()) == {"op": 1, "d": expected}
    await send(ws, 2, negotiatedRpcVersion=1)
    await respond(ws, await receive(ws, "GetReplayBufferStatus"), outputActive=active)


async def receive(ws, kind):
    message = json.loads(await ws.recv())
    assert message["op"] == 6
    request = message["d"]
    assert request["requestType"] == kind
    assert isinstance(request["requestId"], str) and request["requestId"]
    return request


async def respond(ws, request, *, code=100, comment=None, **data):
    status = {"result": code == 100, "code": code}
    if comment is not None:
        status["comment"] = comment
    await send(ws, 7, requestType=request["requestType"], requestId=request["requestId"],
               requestStatus=status, **({"responseData": data} if data else {}))


async def saved(ws, path):
    await send(ws, 5, eventType="ReplayBufferSaved", eventIntent=64, eventData={"savedReplayPath": path})


@asynccontextmanager
async def mock_obs(script, *, clock=None, **config):
    errors = []

    async def handler(ws):
        try:
            async with asyncio.timeout(4):
                await script(ws)
                await ws.wait_closed()
        except Exception as error:
            errors.append(error)
            raise

    async with serve(handler, "127.0.0.1", 0) as server:
        options = {} if clock is None else {"clock": clock}
        client = ObsClient(ObsConfig(port=server.sockets[0].getsockname()[1], **config), **options)
        try:
            yield client
        finally:
            await client.close()
    assert not errors


@pytest.mark.parametrize("auth", [False, True])
def test_handshake_connect_is_idempotent_and_responses_follow_request_ids(auth):
    async def scenario():
        connections = 0

        async def script(ws):
            nonlocal connections
            connections += 1
            await handshake(ws, auth=auth)
            first = await receive(ws, "GetVersion")
            second = await receive(ws, "GetReplayBufferStatus")
            assert first["requestId"] != second["requestId"]
            assert first["requestData"] == {"example": "value"}
            assert "requestData" not in second
            await respond(ws, second, outputActive=True)
            await respond(ws, first, obsVersion="31.0")

        async with mock_obs(script, auto_start_replay_buffer=False,
                            password="supersecretpassword") as client:
            async with client as entered:
                assert entered is client
                await asyncio.gather(client.connect(), client.connect())
                responses = await asyncio.gather(client.request("GetVersion", {"example": "value"}),
                                                 client.request("GetReplayBufferStatus"))
                assert responses == [{"obsVersion": "31.0"}, {"outputActive": True}]
            assert connections == 1

    run(scenario)


def test_restart_holds_off_automatic_buffer_rearm_until_close_attempt_finishes():
    async def scenario():
        rearmed = asyncio.Event()

        async def script(ws):
            await handshake(ws)
            await respond(ws, await receive(ws, "StopReplayBuffer"))
            await send(ws, 5, eventType="ReplayBufferStateChanged", eventData={"outputActive": False})
            start = await receive(ws, "StartReplayBuffer")
            rearmed.set()
            await send(ws, 5, eventType="ReplayBufferStateChanged", eventData={"outputActive": True})
            await respond(ws, start)

        async with mock_obs(script) as client:
            supervisor = asyncio.create_task(client.run())
            try:
                await client.wait_ready()
                async with client.prepare_restart():
                    assert not client.replay_buffer_active and not rearmed.is_set()
                # If process shutdown fails, the existing connection must still recover.
                await rearmed.wait()
                while not client.replay_buffer_active:
                    await asyncio.sleep(0.005)
            finally:
                await client.close()
                await supervisor

    run(scenario)


def test_rejected_handshake_closes_and_surfaces_obs_error():
    async def scenario():
        async def script(ws):
            await send(ws, 0, rpcVersion=1, authentication=AUTH)
            identify = json.loads(await ws.recv())
            assert identify["op"] == 1 and "authentication" in identify["d"]
            await ws.close(code=4009, reason="Authentication failed")

        async with mock_obs(script, password="incorrect") as client:
            with pytest.raises(ObsError, match="Authentication failed"):
                await client.connect()
            with pytest.raises(ObsError, match="not connected"):
                await client.request("GetVersion")

    run(scenario)


def test_startup_waits_for_active_and_serializes_saves_with_event_before_ack():
    async def scenario():
        event_sent = asyncio.Event()
        acknowledge = asyncio.Event()

        async def script(ws):
            await handshake(ws, active=False)
            await respond(ws, await receive(ws, "StartReplayBuffer"))
            await send(ws, 5, eventType="ReplayBufferStateChanged",
                       eventData={"outputActive": True, "outputState": "OBS_WEBSOCKET_OUTPUT_STARTED"})
            first = await receive(ws, "SaveReplayBuffer")
            await send(ws, 5, eventType="RecordStateChanged", eventIntent=64,
                       eventData={"savedReplayPath": "unrelated.mkv"})
            await saved(ws, "")
            await saved(ws, "Névé/first.mkv")
            event_sent.set()
            # GetVersion from the test is a barrier: a premature second save
            # would be the next wire message instead.
            await respond(ws, await receive(ws, "GetVersion"))
            await acknowledge.wait()
            await respond(ws, first)
            second = await receive(ws, "SaveReplayBuffer")
            assert first["requestId"] != second["requestId"]
            await respond(ws, second)
            await saved(ws, "Névé/second.mkv")

        async with mock_obs(script) as client, client:
            # The first capture arms immediately, while the second must wait
            # for both the event and the first request's positive reply.
            first = asyncio.create_task(client.save_replay_buffer())
            second = asyncio.create_task(client.save_replay_buffer())
            try:
                await event_sent.wait()
                await client.request("GetVersion")
                assert not first.done()
                acknowledge.set()
                assert await asyncio.gather(first, second) == [Path("Névé/first.mkv"), Path("Névé/second.mkv")]
            finally:
                acknowledge.set()
                first.cancel()
                second.cancel()
                await asyncio.gather(first, second, return_exceptions=True)

    run(scenario)


@pytest.mark.parametrize("auto,active,start_code", [
    (False, False, None), (True, True, None), (True, False, 501),
    (True, False, 500), (True, False, 100),
])
def test_save_rejection_never_saves_empty_restarted_buffer(auto, active, start_code):
    async def scenario():
        async def script(ws):
            await handshake(ws)
            await respond(ws, await receive(ws, "SaveReplayBuffer"), code=501, comment="original rejection")
            await respond(ws, await receive(ws, "GetReplayBufferStatus"), outputActive=active)
            if start_code is not None:
                await respond(ws, await receive(ws, "StartReplayBuffer"), code=start_code, comment="start response")
                if start_code != 501:
                    await respond(ws, await receive(ws, "GetReplayBufferStatus"), outputActive=True)
            await respond(ws, await receive(ws, "GetVersion"))

        async with mock_obs(script, auto_start_replay_buffer=auto) as client, client:
            attempt = SaveAttempt(earliest_at=0)
            with pytest.raises(ObsError, match="start response" if start_code == 501 else "original rejection"):
                await client.save_replay_buffer(attempt=attempt)
            assert attempt.rejected and not attempt.uncertain
            if active or start_code in {100, 500}:
                assert client.replay_buffer_active
                with pytest.raises(ObsError, match="restarted"):
                    await client.save_replay_buffer(attempt=SaveAttempt(earliest_at=0))
            assert await client.request("GetVersion") == {}

    run(scenario)


@pytest.mark.parametrize("abort", ["timeout", "cancel"])
@pytest.mark.parametrize("completion", ["event", "late rejection"])
def test_abandoned_save_quarantines_late_completion(abort, completion):
    async def scenario():
        first_seen = asyncio.Event()

        async def script(ws):
            await handshake(ws)
            first = await receive(ws, "SaveReplayBuffer")
            if completion == "event":
                await respond(ws, first)
            first_seen.set()
            # No second save can be sent while the first is unresolved.
            probe = await receive(ws, "GetVersion")
            if completion == "event":
                await saved(ws, "late.mkv")
            else:
                await respond(ws, first, code=501)
            await respond(ws, probe)
            second = await receive(ws, "SaveReplayBuffer")
            await respond(ws, second)
            await saved(ws, "fresh.mkv")

        async with mock_obs(script, auto_start_replay_buffer=False) as client, client:
            capture = asyncio.create_task(client.save_replay_buffer(timeout=0.25 if abort == "timeout" else 2))
            try:
                await first_seen.wait()
                if abort == "cancel":
                    capture.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await capture
                else:
                    with pytest.raises(ObsError, match="Timed out"):
                        await capture
                with pytest.raises(ObsError, match="quarantined"):
                    await client.save_replay_buffer()
                await client.request("GetVersion")
                assert await client.save_replay_buffer() == Path("fresh.mkv")
            finally:
                capture.cancel()
                await asyncio.gather(capture, return_exceptions=True)

    run(scenario)


def test_abandoned_save_with_no_completion_expires_on_same_session():
    async def scenario():
        now = 100.0
        first_seen = asyncio.Event()

        async def script(ws):
            await handshake(ws)
            await respond(ws, await receive(ws, "SaveReplayBuffer"))
            first_seen.set()
            await respond(ws, await receive(ws, "SaveReplayBuffer"))
            await saved(ws, "fresh.mkv")

        async with mock_obs(script, clock=lambda: now, auto_start_replay_buffer=False) as client, client:
            capture = asyncio.create_task(client.save_replay_buffer())
            await first_seen.wait()
            capture.cancel()
            with pytest.raises(asyncio.CancelledError):
                await capture
            now = 119.9
            with pytest.raises(ObsError, match="quarantined"):
                await client.save_replay_buffer()
            now = 120.0
            assert await client.save_replay_buffer() == Path("fresh.mkv")

    run(scenario)


@pytest.mark.parametrize("late_event", [False, True])
def test_supervisor_reconnects_rechecks_output_and_recovers_abandoned_save(late_event):
    async def scenario():
        connections = 0
        first_ready = asyncio.Event()
        second_ready = asyncio.Event()

        async def script(ws):
            nonlocal connections
            connections += 1
            number = connections
            await handshake(ws, active=number == 1)
            if number == 1:
                first_ready.set()
                await receive(ws, "SaveReplayBuffer")
                # Drop the connection with an outstanding save and no response.
                await ws.close()
            else:
                await respond(ws, await receive(ws, "StartReplayBuffer"))
                await respond(ws, await receive(ws, "GetReplayBufferStatus"), outputActive=True)
                second_ready.set()
                if late_event:
                    probe = await receive(ws, "GetVersion")
                    await saved(ws, "late-from-previous-connection.mkv")
                    await respond(ws, probe)
                await respond(ws, await receive(ws, "SaveReplayBuffer"))
                await saved(ws, "new-connection.mkv")

        async with mock_obs(script) as client:
            supervisor = asyncio.create_task(client.run())
            try:
                await first_ready.wait()
                with pytest.raises(ObsError, match="disconnected"):
                    await client.save_replay_buffer()
                await second_ready.wait()
                if late_event:
                    await client.request("GetVersion")
                assert await client.save_replay_buffer() == Path("new-connection.mkv")
                assert connections == 2
                supervisor.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await supervisor
                with pytest.raises(ObsError, match="closed"):
                    await client.connect()
            finally:
                supervisor.cancel()
                await asyncio.gather(supervisor, return_exceptions=True)

    run(scenario)


def test_request_timeout_preserves_connection_and_close_releases_pending_waiters():
    async def scenario():
        pending = asyncio.Event()

        async def script(ws):
            await handshake(ws)
            expired = await receive(ws, "GetVersion")
            current = await receive(ws, "GetVersion")
            assert expired["requestId"] != current["requestId"]
            await respond(ws, expired, marker="stale")
            await respond(ws, current, marker="fresh")
            await respond(ws, await receive(ws, "SaveReplayBuffer"))
            await receive(ws, "GetVersion")
            pending.set()

        async with mock_obs(script, auto_start_replay_buffer=False) as client, client:
            with pytest.raises(ObsError, match="Timed out.*GetVersion"):
                await client.request("GetVersion", timeout=0.25)
            assert await client.request("GetVersion") == {"marker": "fresh"}
            capture = asyncio.create_task(client.save_replay_buffer())
            request = asyncio.create_task(client.request("GetVersion"))
            try:
                await pending.wait()
                await client.close()
                with pytest.raises(ObsError, match="disconnected"):
                    await capture
                with pytest.raises(ObsError, match="disconnected"):
                    await request
            finally:
                capture.cancel()
                request.cancel()
                await asyncio.gather(capture, request, return_exceptions=True)

    run(scenario)


def test_close_interrupts_supervisor_during_handshake():
    async def scenario():
        accepted = asyncio.Event()
        peer_closed = asyncio.Event()

        async def script(ws):
            accepted.set()
            await ws.wait_closed()
            peer_closed.set()

        async with mock_obs(script) as client:
            supervisor = asyncio.create_task(client.run())
            try:
                await accepted.wait()
                await client.close()
                await supervisor
                await peer_closed.wait()
            finally:
                supervisor.cancel()
                await asyncio.gather(supervisor, return_exceptions=True)

    run(scenario)


@pytest.mark.parametrize("foreign", [False, True])
def test_broadcast_conflict_only_affects_current_request(foreign):
    async def scenario():
        async def script(ws):
            await handshake(ws)
            request = await receive(ws, "SaveReplayBuffer")
            if foreign:
                await saved(ws, "other.mkv")
            await saved(ws, "capture.mkv")
            await respond(ws, request)
            await respond(ws, await receive(ws, "GetVersion"))
            await saved(ws, "manual.mkv")
            await respond(ws, await receive(ws, "GetVersion"))
            request = await receive(ws, "SaveReplayBuffer")
            await respond(ws, request)
            await saved(ws, "next.mkv")

        async with mock_obs(script) as client, client:
            attempt = SaveAttempt()
            if foreign:
                with pytest.raises(ObsError, match="Multiple"):
                    await client.save_replay_buffer(attempt=attempt)
            else:
                assert await client.save_replay_buffer(attempt=attempt) == Path("capture.mkv")
            assert attempt.owned is not foreign
            await client.request("GetVersion")
            await client.request("GetVersion")
            following = SaveAttempt()
            assert await client.save_replay_buffer(attempt=following) == Path("next.mkv")
            assert following.owned
            assert following.generation != attempt.generation

    run(scenario)


def test_state_events_and_wire_times_with_manual_buffer_and_event_before_reply():
    async def scenario():
        now = 10.0

        async def script(ws):
            nonlocal now
            await handshake(ws, active=False)
            probe = await receive(ws, "GetVersion")
            await send(ws, 5, eventType="ReplayBufferStateChanged", eventData={"outputActive": True})
            await respond(ws, probe)
            save = await receive(ws, "SaveReplayBuffer")
            now = 12.0
            await saved(ws, "wire.mkv")
            await respond(ws, await receive(ws, "GetVersion"))
            await respond(ws, await receive(ws, "GetVersion"))
            await respond(ws, save)
            probe = await receive(ws, "GetVersion")
            await send(ws, 5, eventType="ReplayBufferStateChanged", eventData={"outputActive": False})
            await respond(ws, probe)

        async with mock_obs(script, clock=lambda: now, auto_start_replay_buffer=False) as client, client:
            assert client.state is ObsState.BUFFER_DISABLED
            await client.request("GetVersion")
            assert client.state is ObsState.BUFFER_ACTIVE
            attempt = SaveAttempt(earliest_at=10, expires_at=12)
            now = 11.0
            task = asyncio.create_task(client.save_replay_buffer(attempt=attempt))
            await asyncio.sleep(0)
            await client.request("GetVersion")
            assert client.state is ObsState.CAPTURE_PENDING and attempt.event_at == 12
            now = 13.0
            await client.request("GetVersion")
            assert await task == Path("wire.mkv")
            assert (attempt.submitted_at, attempt.acknowledged_at) == (11, 13)
            await client.request("GetVersion")
            assert client.state is ObsState.BUFFER_INTERRUPTED and not client.replay_buffer_active

    run(scenario)
