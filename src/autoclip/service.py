"""Coordinates GSI accounting, delayed captures and background archival."""

import asyncio
import logging
import os
import time
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Protocol

from .clipper import Clipper
from .config import AppConfig
from .cs2_detector import Cs2ExitGate, ProcessDetector, default_process_detector
from .gsi_server import GsiServer
from .obs_ws import ObsClient, ObsError
from .pending_store import PendingClip, PendingStore
from .state_machine import RoundContext, RoundStateMachine, SaveDecision

logger = logging.getLogger(__name__)


class ReplayClient(Protocol):
    async def run(self) -> None: ...
    async def close(self) -> None: ...
    async def save_replay_buffer(self) -> Path: ...


class ReplayProcessor(Protocol):
    async def process(self, replay: Path, ctx: RoundContext, saved_at: float, *,
                      saved_at_wall: datetime | None = None) -> Path: ...


class AutoClipService:
    def __init__(self, config: AppConfig, *, clock: Callable[[], float] = time.monotonic,
                 obs: ReplayClient | None = None, clipper: ReplayProcessor | None = None,
                 cs2_detector: ProcessDetector | None = None) -> None:
        self._clock = clock
        self._obs = obs if obs is not None else ObsClient(config.obs)
        self._clipper = clipper if clipper is not None else Clipper(config)
        self._state = RoundStateMachine(config.rules, config.timing, config.obs, clock=clock)
        self._timers: dict[int, tuple[asyncio.TimerHandle, SaveDecision]] = {}
        self._submitted: RoundContext | None = None
        self._saves: asyncio.Queue[SaveDecision] = asyncio.Queue()
        self._replays: asyncio.Queue[tuple[PendingClip, asyncio.Future[None] | None]] = asyncio.Queue()
        self._pending: dict[str, PendingClip] = {}
        self._save_processing = False
        self._clip_processing = False
        detector = cs2_detector if cs2_detector is not None else default_process_detector(config.system.cs2_process_name)
        self._cs2_gate = Cs2ExitGate(detector, interval=config.system.cs2_poll_interval_sec)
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
        self._pending_store = PendingStore(self._output_dir)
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
                await self._cs2_gate.start()
                records = await asyncio.to_thread(self._pending_store.load)
                for record in records:
                    if record.replay_path.exists():
                        self._pending[record.record_id] = record
                    else:
                        logger.warning("Removing missing pending replay %s", record.replay_path)
                        await asyncio.to_thread(self._pending_store.remove, record.record_id)
                self._tasks = (asyncio.create_task(self._obs.run(), name="autoclip-obs"),
                               asyncio.create_task(self._save_worker(), name="autoclip-save"),
                               asyncio.create_task(self._clip_worker(), name="autoclip-clip"))
                for record in tuple(self._pending.values()):
                    self._replays.put_nowait((record, self._cs2_gate.defer()))
            return port

    async def stop(self, flush: bool = True, flush_timeout: float = 15.0) -> None:
        """Stop GSI, durably finish saves, and archive only when CS2 is stopped."""
        async with self._lifecycle:
            if self._stopping:
                return
            self._stopping = True
            for timer, _ in self._timers.values():
                timer.cancel()
            try:
                await self.gsi.stop()
                if flush and self._tasks:
                    for _, decision in self._timers.values():
                        self._saves.put_nowait(decision)
                    logger.info("Stopping: flushing accepted saves (CS2 running=%s)", self._cs2_gate.cs2_running)
                    try:
                        async with asyncio.timeout(flush_timeout):
                            await self._saves.join()
                            await self._cs2_gate.refresh()
                            if not self._cs2_gate.cs2_running:
                                await self._replays.join()
                            else:
                                logger.info("CS2 is running; preserving deferred clips for next start")
                    except TimeoutError:
                        logger.warning("Shutdown flush timed out; pending clips were preserved")
                for task in self._tasks:
                    task.cancel()
                results = await asyncio.gather(*self._tasks, return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception) and not isinstance(result, asyncio.CancelledError):
                        logger.error("Background task stopped unexpectedly", exc_info=result)
            finally:
                self._timers.clear()
                self._tasks = ()
                self._submitted = None
                await self._cs2_gate.close()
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
            "cs2_running": self._cs2_gate.cs2_running,
            "pending_clips": len(self._pending) + self._saves.qsize() + (1 if self._save_processing else 0),
            "clip_deferred": bool(self._pending) and self._cs2_gate.cs2_running and not self._clip_processing,
            "clip_processing": self._clip_processing,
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
            self._save_processing = True
            ctx = deepcopy(decision.ctx)
            saved_at = self._clock()
            saved_at_wall = datetime.now()
            try:
                path = await self._obs.save_replay_buffer()
            except (ObsError, OSError, TimeoutError) as error:
                logger.warning("OBS save failed for %s R%02d: %s", ctx.map_name, ctx.round_num, error)
            else:
                wall_iso = saved_at_wall.isoformat()
                record = PendingClip(PendingStore.new_id(), Path(path), saved_at,
                                     wall_iso, ctx)
                await asyncio.to_thread(self._pending_store.add, record)
                self._pending[record.record_id] = record
                permit = self._cs2_gate.defer()
                self._replays.put_nowait((record, permit))
                if self._cs2_gate.cs2_running:
                    logger.info("Saved original replay %s; queued for lossless clipping after CS2 exits (%d pending)",
                                path, len(self._pending))
                else:
                    logger.info("Saved original replay %s; queued for background clipping", path)
            finally:
                self._save_processing = False
                self._saves.task_done()

    async def _clip_worker(self) -> None:
        while True:
            record, permit = await self._replays.get()
            try:
                await self._cs2_gate.wait_for_clip(permit)
                if permit is not None:
                    logger.info("检测到 CS2 已退出，开始无损剪辑待处理回放（当前 %d 段）", len(self._pending))
                self._clip_processing = True
                try:
                    path = await self._clipper.process(
                        record.replay_path, record.context, record.saved_at,
                        saved_at_wall=datetime.fromisoformat(record.saved_at_wall),
                    )
                except TypeError as error:
                    if "saved_at_wall" not in str(error):
                        raise
                    path = await self._clipper.process(record.replay_path, record.context, record.saved_at)
            except FileNotFoundError as error:
                self._pending.pop(record.record_id, None)
                await asyncio.to_thread(self._pending_store.remove, record.record_id)
                logger.warning("Removing missing pending replay %s: %s", record.replay_path, error)
            except ValueError as error:
                self._pending.pop(record.record_id, None)
                await asyncio.to_thread(self._pending_store.remove, record.record_id)
                logger.warning("Removing unrecoverable pending replay %s: %s", record.replay_path, error)
            except OSError as error:
                self._pending.pop(record.record_id, None)
                logger.error("Could not archive %s; retained on disk for the next start: %s",
                             record.replay_path, error)
            except asyncio.CancelledError:
                raise
            else:
                self._pending.pop(record.record_id, None)
                await asyncio.to_thread(self._pending_store.remove, record.record_id)
                self._saved_clips_session += 1
                logger.info("Saved %s", path)
            finally:
                self._clip_processing = False
                self._replays.task_done()
