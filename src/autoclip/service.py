"""Coordinates GSI accounting, delayed captures and background archival."""

import asyncio
import logging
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
        self.gsi = GsiServer(config.gsi, self._on_payload)
        self._timers: dict[int, tuple[asyncio.TimerHandle, SaveDecision]] = {}
        self._submitted: RoundContext | None = None
        self._saves: asyncio.Queue[SaveDecision] = asyncio.Queue()
        self._replays: asyncio.Queue[tuple[Path, RoundContext, float]] = asyncio.Queue()
        self._tasks: tuple[asyncio.Task, ...] = ()
        self._lifecycle = asyncio.Lock()
        self._stopping = False

    async def start(self) -> int:
        async with self._lifecycle:
            if self._stopping:
                raise RuntimeError("An AutoClipService cannot restart after shutdown")
            port = await self.gsi.start()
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

    def _on_payload(self, payload: dict) -> None:
        if self._stopping or (decision := self._state.ingest(payload)) is None:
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
                logger.info("Saved %s", path)
            finally:
                self._replays.task_done()
