"""Coordinates GSI accounting, delayed captures and background archival."""

import asyncio
import logging
import os
import time
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Protocol

from .clipper import Clipper
from .config import AppConfig
from .gsi_server import GsiServer
from .obs_ws import ObsClient, ObsError
from .state_machine import RoundContext, RoundStateMachine, SaveDecision

logger = logging.getLogger(__name__)


class ReplayClient(Protocol):
    async def run(self) -> None: ...
    async def close(self) -> None: ...
    async def save_replay_buffer(self) -> Path: ...


class ReplayProcessor(Protocol):
    async def process(self, replay: Path, ctx: RoundContext, saved_at: float) -> Path: ...


class AutoClipService:
    def __init__(self, config: AppConfig, *, clock: Callable[[], float] = time.monotonic,
                 obs: ReplayClient | None = None, clipper: ReplayProcessor | None = None) -> None:
        self._clock = clock
        self._obs = obs if obs is not None else ObsClient(config.obs)
        self._clipper = clipper if clipper is not None else Clipper(config)
        self._state = RoundStateMachine(config.rules, config.timing, config.obs, clock=clock)
        self._timers: dict[int, tuple[asyncio.TimerHandle, SaveDecision]] = {}
        self._submitted: RoundContext | None = None
        self._saves: asyncio.Queue[SaveDecision] = asyncio.Queue()
        self._replays: asyncio.Queue[tuple[Path, RoundContext, float]] = asyncio.Queue()
        self._tasks: tuple[asyncio.Task, ...] = ()
        self._lifecycle = asyncio.Lock()
        self._stopping = False
        self._started_at: float | None = None
        self._gsi_packets = 0
        self._last_gsi_at: float | None = None
        self._current_map = ""
        self._current_mode = ""
        self._current_phase = ""
        self._current_round: int | None = None
        self._current_kills = 0
        self._saved_clips_session = 0
        self._output_dir = config.output.output_dir
        self.shutdown_requested = asyncio.Event()
        self.gsi = GsiServer(config.gsi, self._on_payload, status=self.status, on_shutdown=self._request_shutdown)

    async def start(self) -> int:
        async with self._lifecycle:
            if self._stopping:
                raise RuntimeError("An AutoClipService cannot restart after shutdown")
            port = await self.gsi.start()
            if self._started_at is None:
                self._started_at = self._clock()
            if not self._tasks:
                self._tasks = (asyncio.create_task(self._obs.run(), name="autoclip-obs"),
                               asyncio.create_task(self._save_worker(), name="autoclip-save"),
                               asyncio.create_task(self._clip_worker(), name="autoclip-clip"))
            return port

    async def stop(self, flush: bool = True, flush_timeout: float = 15.0) -> None:
        """Stop accepting GSI and optionally finish accepted captures and archives."""
        async with self._lifecycle:
            if self._stopping:
                return
            self._stopping = True
            for timer, _ in self._timers.values():
                timer.cancel()
            if not flush:
                for task in self._tasks:
                    task.cancel()
            try:
                await self.gsi.stop()
                if flush and self._tasks:
                    # Enqueue any reserved rounds instead of waiting out the tail.
                    for _, decision in self._timers.values():
                        self._saves.put_nowait(decision)
                    try:
                        async with asyncio.timeout(flush_timeout):
                            # Saves produce replay jobs; waiting in parallel could
                            # see an empty clip queue before the last save finishes.
                            await self._saves.join()
                            await self._replays.join()
                    except TimeoutError:
                        logger.warning("Shutdown flush timed out; unfinished replays may remain in OBS's output directory")
            finally:
                self._timers.clear()
                if flush:
                    for task in self._tasks:
                        task.cancel()
                try:
                    results = await asyncio.gather(*self._tasks, return_exceptions=True)
                    for result in results:
                        if isinstance(result, Exception):
                            logger.error("Background task stopped unexpectedly", exc_info=result)
                finally:
                    self._tasks = ()
                    self._submitted = None
                    for queue in (self._saves, self._replays):
                        while not queue.empty():
                            queue.get_nowait()
                            queue.task_done()
                    await self._obs.close()

    def _request_shutdown(self) -> None:
        if not self.shutdown_requested.is_set():
            self.shutdown_requested.set()

    def status(self) -> dict[str, object]:
        now = self._clock()
        started = self._started_at
        return {
            "ok": True,
            "pid": os.getpid(),
            "uptime_sec": max(0.0, now - started) if started is not None else 0.0,
            "obs_connected": bool(getattr(self._obs, "connected", False)),
            "replay_buffer_active": bool(getattr(self._obs, "replay_buffer_active", False)),
            "gsi_packets": self._gsi_packets,
            "last_gsi_age_sec": (max(0.0, now - self._last_gsi_at)
                                  if self._last_gsi_at is not None else None),
            "current_map": self._current_map,
            "current_mode": self._current_mode,
            "current_phase": self._current_phase,
            "current_round": self._current_round,
            "current_kills": self._current_kills,
            "saved_clips_session": self._saved_clips_session,
            "output_dir": str(self._output_dir),
        }

    def _on_payload(self, payload: dict) -> None:
        self._gsi_packets += 1
        self._last_gsi_at = self._clock()
        map_state = payload.get("map")
        if isinstance(map_state, dict):
            name = map_state.get("name")
            mode = map_state.get("mode")
            phase = map_state.get("phase")
            if isinstance(name, str):
                self._current_map = name
            if isinstance(mode, str):
                self._current_mode = mode
            if isinstance(phase, str):
                self._current_phase = phase
            round_number = map_state.get("round")
            if type(round_number) is int and round_number > 0:
                self._current_round = round_number
        round_state = payload.get("round")
        if isinstance(round_state, dict) and isinstance(round_state.get("phase"), str):
            self._current_phase = round_state["phase"]
        provider = payload.get("provider")
        player = payload.get("player")
        if isinstance(provider, dict) and isinstance(player, dict) and provider.get("steamid") == player.get("steamid"):
            state = player.get("state")
            if isinstance(state, dict) and type(state.get("round_kills")) is int and state["round_kills"] >= 0:
                self._current_kills = state["round_kills"]
        decision = self._state.ingest(payload)
        live = self._state.live_status()
        self._current_map = str(live["current_map"] or self._current_map)
        self._current_mode = str(live["current_mode"] or self._current_mode)
        self._current_phase = str(live["current_phase"] or self._current_phase)
        self._current_round = live["current_round"] if type(live["current_round"]) is int else self._current_round
        self._current_kills = live["current_kills"] if type(live["current_kills"]) is int else self._current_kills
        if self._stopping or decision is None:
            return
        if self._submitted is decision.ctx:
            return
        key = id(decision.ctx)
        if (previous := self._timers.pop(key, None)) is not None:
            previous[0].cancel()
        if decision.delay <= 0:
            self._enqueue(key, decision)
        else:
            timer = asyncio.get_running_loop().call_later(decision.delay, self._enqueue, key, decision)
            self._timers[key] = (timer, decision)

    def _enqueue(self, key: int, decision: SaveDecision) -> None:
        self._timers.pop(key, None)
        self._submitted = decision.ctx
        self._saves.put_nowait(decision)

    async def _save_worker(self) -> None:
        while True:
            decision = await self._saves.get()
            # Keep accepting exit frags throughout the tail, until OBS is asked to capture.
            ctx = deepcopy(decision.ctx)
            saved_at = self._clock()
            try:
                path = await self._obs.save_replay_buffer()
            except (ObsError, OSError, TimeoutError) as error:
                logger.warning("OBS save failed for %s R%02d: %s", ctx.map_name, ctx.round_num, error)
            else:
                self._replays.put_nowait((path, ctx, saved_at))
            finally:
                self._saves.task_done()

    async def _clip_worker(self) -> None:
        while True:
            replay, ctx, saved_at = await self._replays.get()
            try:
                path = await self._clipper.process(replay, ctx, saved_at)
            except (OSError, ValueError) as error:
                logger.error("Could not archive %s: %s", replay, error)
            else:
                self._saved_clips_session += 1
                logger.info("Saved %s", path)
            finally:
                self._replays.task_done()
