"""Coordinates GSI accounting, bounded replay capture and deferred archival."""

import asyncio
import logging
import os
import time
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Protocol

from .clipper import Clipper, MediaBlocked, _disk, _finish, published
from .config import AppConfig
from .cs2_detector import Cs2ExitGate, ProcessDetector, ProcessState, default_process_detector
from .daemon_control import PROTOCOL, config_identity, live_endpoint
from .frame_watchdog import FrameWatchdog, FrameWatchdogObs, WindowsAudioAlert, WindowsBalloonNotifier
from .gpu_watchdog import GpuWatchdog
from .gsi_server import GsiServer
from .instance_lock import InstanceLock
from .obs_ws import ObsClient, ObsError, ObsExpired, ObsNotSubmitted, SaveAttempt
from .pending_store import PendingClip, PendingStore, ReplayIdentity
from .round_hotkey import RoundHotkey
from .state_machine import CaptureState, RoundContext, RoundStateMachine, SaveDecision

logger = logging.getLogger(__name__)

_MAX_CAPTURES = 8


class ReplayClient(FrameWatchdogObs, Protocol):
    async def wait_ready(self) -> None: ...
    async def run(self) -> None: ...
    async def close(self) -> None: ...
    async def save_replay_buffer(self, *, attempt: SaveAttempt) -> Path: ...


class ReplayProcessor(Protocol):
    async def process(self, replay: Path, ctx: RoundContext, saved_at: float, *,
                      saved_at_wall: datetime | None = None) -> Path: ...


class AutoClipService:
    def __init__(self, config: AppConfig, *, clock: Callable[[], float] = time.monotonic,
                 obs: ReplayClient | None = None, clipper: ReplayProcessor | None = None,
                 cs2_detector: ProcessDetector | None = None, config_path: Path | None = None) -> None:
        self._clock = clock
        self._instance_id = uuid.uuid4().hex
        self._config_id = config_identity(config, config_path)
        self._config_path = config_path
        self._binding = None
        self._capture_only = config.obs.capture_only
        self._last_capture_path: str | None = None
        if config.obs.host != "127.0.0.1" and not self._capture_only:
            raise ValueError("Remote OBS requires obs.capture_only = true. Replay paths belong to the OBS host.")
        self._obs = obs if obs is not None else ObsClient(config.obs, clock=clock)
        detector = cs2_detector if cs2_detector is not None else default_process_detector(config.system.cs2_process_name)
        self._cs2_gate = Cs2ExitGate(detector, interval=config.system.cs2_poll_interval_sec)
        self._audio = WindowsAudioAlert(config.obs.frozen_frame_sound)
        self._notifier = WindowsBalloonNotifier()
        self._frame_watchdog = FrameWatchdog(self._obs, detector, sound=self._audio, notifier=self._notifier)
        self._gpu_watchdog = GpuWatchdog(config.obs, self._obs, self._audio, self._notifier)
        self._clipper = clipper
        self._archiver = Clipper(config, detector=detector)
        self._state = RoundStateMachine(config.rules, config.timing, config.obs, clock=clock,
                                        trim_mode=config.output.trim_mode)
        self._hotkey = RoundHotkey(config.rules.manual_save_key, self._mark_round)
        self._timers: dict[int, tuple[asyncio.TimerHandle, SaveDecision]] = {}
        self._saves: asyncio.Queue[SaveDecision] = asyncio.Queue(maxsize=_MAX_CAPTURES)
        self._replays: asyncio.Queue[PendingClip] = asyncio.Queue()
        self._pending: dict[str, PendingClip] = {}
        self._recovering: dict[str, tuple[PendingClip, SaveDecision | None]] = {}
        self._retry = asyncio.Event()
        self._active: SaveDecision | None = None
        self._clip_processing = False
        self._counts: Counter[CaptureState] = Counter()
        self._last_state = CaptureState.OBSERVING
        self._archive_errors: Counter[str] = Counter()
        self._retries: dict[str, asyncio.TimerHandle] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self.worker_failure: str | None = None
        self._lifecycle = asyncio.Lock()
        self._stopping = False
        self._started_at: float | None = None
        self._gsi_packets = 0
        self._last_gsi_at: float | None = None
        self._output_dir = config.output.output_dir
        self._owner = InstanceLock(self._output_dir, config_path)
        self._pending_store = PendingStore(self._output_dir)
        self._recovery_store = self._pending_store.recovery_store()
        self.shutdown_requested = asyncio.Event()
        self.gsi = GsiServer(config.gsi, self._on_payload, status=self.status, on_shutdown=self._request_shutdown)

    def _watch(self, name: str, task: asyncio.Task) -> None:
        self._tasks[name] = task

        def stopped(done: asyncio.Task) -> None:
            if self._stopping:
                return
            error = None if done.cancelled() else done.exception()
            logger.error("Critical worker %s exited unexpectedly", name, exc_info=error)
            self.worker_failure = name
            self._request_shutdown()

        task.add_done_callback(stopped)

    async def start(self) -> int:
        async with self._lifecycle:
            if self._stopping:
                raise RuntimeError("An AutoClipService cannot restart after shutdown")
            if self.gsi.port is not None:
                return self.gsi.port
            try:
                await _disk(self._owner.acquire)
                records, recovery = ([], []) if self._capture_only else await _disk(self._restore)
                for record in records:
                    self._enqueue_replay(record)
                for record in recovery:
                    self._defer_persistence(record)
                self._watch("cs2", await self._cs2_gate.start())
                self._watch("frame-watchdog", await self._frame_watchdog.start())
                port = await self.gsi.start()
                if self._config_path is not None:
                    self._binding = live_endpoint(self._config_id)
                    if self._binding is not None:
                        self._binding[:] = port.to_bytes(2, "little") + self.gsi.control_key
                self._watch("obs", asyncio.create_task(self._obs.run(), name="autoclip-obs"))
                self._watch("save", asyncio.create_task(self._save_worker(), name="autoclip-save"))
                self._watch("clip", asyncio.create_task(self._clip_worker(), name="autoclip-clip"))
                self._watch("recovery", asyncio.create_task(self._retry_worker(), name="autoclip-recovery"))
                await self._gpu_watchdog.start()
                self._started_at = self._clock()
                self._hotkey.start()
                return port
            except BaseException:
                self._stopping = True
                await _finish(asyncio.create_task(self._shutdown(False, 0)))
                raise

    async def stop(self, flush: bool = True, flush_timeout: float = 15.0) -> None:
        async with self._lifecycle:
            if self._stopping:
                return
            self._stopping = True
            await _finish(asyncio.create_task(self._shutdown(flush, flush_timeout)))

    async def _shutdown(self, flush: bool, timeout: float) -> None:
        try:
            self._gpu_watchdog.request_stop()
            self._frame_watchdog.request_stop()  # Silence alerts before the replay flush.
            await self._hotkey.close()
            await self._audio.close()
            await self._notifier.close()
            for timer, decision in tuple(self._timers.values()):
                timer.cancel()
                if flush:
                    self._enqueue(decision)
                else:
                    self._complete(decision, CaptureState.FAILED)
            self._timers.clear()
            await self.gsi.stop()
            if flush and self._tasks and self.worker_failure not in {"obs", "save"}:
                try:
                    async with asyncio.timeout(timeout):
                        await self._saves.join()
                        if self._pending and not self.worker_failure:
                            # Let the worker's own observation decide. A game
                            # restart during a flush must also stop the drain.
                            drain = asyncio.create_task(self._replays.join())
                            blocked = asyncio.create_task(self._cs2_gate.blocked.wait())
                            try:
                                await asyncio.wait((drain, blocked), return_when=asyncio.FIRST_COMPLETED)
                            finally:
                                drain.cancel()
                                blocked.cancel()
                                await asyncio.gather(drain, blocked, return_exceptions=True)
                except TimeoutError:
                    logger.warning("Shutdown flush timed out")
        finally:
            try:
                await self._gpu_watchdog.close()
                for task in self._tasks.values():
                    task.cancel()
                results = await asyncio.gather(*self._tasks.values(), return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception):
                        logger.error("Worker exited with error", exc_info=result)
                while not self._saves.empty():
                    decision = self._saves.get_nowait()
                    self._complete(decision, CaptureState.EXPIRED if self._clock() >= decision.expires_at
                                   else CaptureState.FAILED)
                    self._saves.task_done()
                await self._cs2_gate.close()
                await self._frame_watchdog.close()
                await self._obs.close()
                logger.info("Shutdown: confirmed=%d persisted=%d archived=%d expired=%d failed=%d "
                            "ambiguous=%d pending=%d unpersisted=%s",
                            self._counts[CaptureState.CAPTURED], self._counts[CaptureState.PERSISTED],
                            self._counts[CaptureState.ARCHIVED], self._counts[CaptureState.EXPIRED],
                            self._counts[CaptureState.FAILED], self._counts[CaptureState.AMBIGUOUS],
                            len(self._pending) + len(self._recovering), self._unpersisted)
            finally:
                for handle in self._retries.values():
                    handle.cancel()
                self._retries.clear()
                if self._binding is not None:
                    self._binding.close()
                self._owner.close()

    @property
    def _unpersisted(self) -> Path | None:
        if self._recovering:
            record, _ = next(reversed(self._recovering.values()))
            return record.source
        return None

    def _request_shutdown(self) -> None:
        self.shutdown_requested.set()

    def status(self) -> dict[str, object]:
        now = self._clock()
        workers = {name: not task.done() for name, task in self._tasks.items()}
        live = self._started_at is not None and not self._stopping
        active = bool(getattr(self._obs, "replay_buffer_active", False))
        connected = self._obs.connected
        invalid = self._pending_store.invalid + self._recovery_store.invalid
        degraded = bool(self.worker_failure or self._unpersisted or self._archive_errors or invalid
                        or (self._cs2_gate.blocked.is_set() and self._cs2_gate.state is ProcessState.UNKNOWN)
                        or not all(workers.values()))
        ok = live and not degraded
        in_flight = self._active is not None and self._active.state is not CaptureState.PERSISTED and not (
            self._active.state is CaptureState.RETRY_PENDING and self._active.ctx.saved_for_round)
        scheduled = len(self._timers) + self._saves.qsize()
        state = self._active.state if self._active else (
            CaptureState.SCHEDULED if scheduled else self._last_state)
        return {
            "protocol": PROTOCOL, "instance_id": self._instance_id, "config_id": self._config_id,
            "stopping": self._stopping or self.shutdown_requested.is_set(),
            "capture_only": self._capture_only, "last_capture_path": self._last_capture_path,
            "observed_replay_seconds": self._archiver.last_duration,
            "ok": ok, "live": live, "ready": ok and connected and active and not self.shutdown_requested.is_set(),
            "degraded": degraded, "workers": workers, "worker_failure": self.worker_failure,
            "pid": os.getpid(),
            "uptime_sec": max(0.0, now - self._started_at) if self._started_at is not None else 0.0,
            "obs_connected": connected,
            "obs_state": getattr(self._obs, "state", None),
            "replay_buffer_active": active,
            "gsi_packets": self._gsi_packets,
            "last_gsi_age_sec": max(0.0, now - self._last_gsi_at) if self._last_gsi_at is not None else None,
            **self._state.live_status(),
            "saved_clips_session": self._counts[CaptureState.ARCHIVED],
            "cs2_running": self._cs2_gate.cs2_running,
            "cs2_state": self._cs2_gate.state,
            "capture_state": state,
            "capture_counts": dict(self._counts),
            "scheduled_captures": scheduled,
            "capture_in_flight": in_flight,
            "last_unpersisted_replay": str(self._unpersisted) if self._unpersisted else None,
            "archive_errors": len(self._archive_errors),
            "invalid_pending_jobs": invalid,
            "recovery_pending": len(self._recovering),
            "pending_clips": len(self._pending) + len(self._recovering) + scheduled + int(in_flight),
            "clip_deferred": bool(self._pending) and not self._cs2_gate.can_clip,
            "clip_processing": self._clip_processing,
            "output_dir": str(self._output_dir),
        }

    def _on_payload(self, payload: dict) -> bool:
        # No await between the cutoff and reservation. An accepted GSI update
        # either has its timer queued here or needs no capture.
        if self._stopping or self.shutdown_requested.is_set() or self._started_at is None:
            return False
        self._gsi_packets += 1
        self._last_gsi_at = self._clock()
        self._frame_watchdog.note_cs2_activity()
        self._schedule_round(self._state.ingest(payload, now=self._last_gsi_at))
        return True

    def _mark_round(self) -> None:
        if self._stopping or self.shutdown_requested.is_set() or self._started_at is None:
            return
        marked, decision = self._state.mark_manual()
        if marked:
            self._schedule_round(decision)
            self._audio.confirm_mark()

    def _schedule_round(self, decision: SaveDecision | None) -> None:
        if decision is not None:
            self._schedule(decision)
        protection = self._state.protection
        if protection is not None and protection.state is CaptureState.QUALIFIED:
            self._schedule(protection)

    def _schedule(self, decision: SaveDecision) -> None:
        key = id(decision.ctx)
        if previous := self._timers.pop(key, None):
            previous[0].cancel()
        decision.state = CaptureState.SCHEDULED
        if decision.delay <= 0:
            self._enqueue(decision)
        else:
            handle = asyncio.get_running_loop().call_later(decision.delay, self._enqueue, decision)
            self._timers[key] = (handle, decision)

    def _enqueue(self, decision: SaveDecision) -> None:
        self._timers.pop(id(decision.ctx), None)
        if not self._state.seal(decision):
            return
        if self._clock() >= decision.expires_at:
            self._complete(decision, CaptureState.EXPIRED)
        elif self._saves.full():
            logger.error("Capture queue full, cannot submit %s R%d", decision.ctx.map_name, decision.ctx.round_num)
            self._complete(decision, CaptureState.FAILED)
        else:
            self._saves.put_nowait(decision)

    def _complete(self, decision: SaveDecision, state: CaptureState) -> None:
        self._last_state = decision.state = state
        self._counts[state] += 1
        if state in {CaptureState.FAILED, CaptureState.EXPIRED, CaptureState.AMBIGUOUS}:
            logger.warning("Capture %s for %s R%02d", state, decision.ctx.map_name, decision.ctx.round_num)

    async def _save_worker(self) -> None:
        while True:
            decision = self._active = await self._saves.get()
            try:
                await self._capture(decision)
            except asyncio.CancelledError:
                if decision.state not in {CaptureState.PERSISTED, CaptureState.AMBIGUOUS}:
                    self._complete(decision, CaptureState.FAILED)
                raise
            except ObsExpired:
                self._complete(decision, CaptureState.EXPIRED)
            except ObsError as error:
                logger.warning("OBS capture failed: %s", error)
                if decision.state is not CaptureState.AMBIGUOUS:
                    self._complete(decision, CaptureState.FAILED)
            except Exception:
                logger.exception("Capture failed for %s R%02d", decision.ctx.map_name, decision.ctx.round_num)
                if decision.state is not CaptureState.AMBIGUOUS:
                    self._complete(decision, CaptureState.FAILED)
            finally:
                self._active = None
                self._saves.task_done()

    async def _capture(self, decision: SaveDecision) -> None:
        delay = 0.25
        while True:
            if self._clock() >= decision.expires_at:
                raise ObsExpired()
            attempt = SaveAttempt(decision.earliest_at, decision.expires_at)
            decision.state = CaptureState.SUBMITTING
            try:
                path = await self._obs.save_replay_buffer(attempt=attempt)
            except ObsNotSubmitted:
                decision.state = CaptureState.RETRY_PENDING
                remaining = decision.expires_at - self._clock()
                if remaining <= 0:
                    raise ObsExpired() from None
                try:
                    async with asyncio.timeout(remaining):
                        if not self._obs.connected:
                            await self._obs.wait_ready()
                        else:
                            await asyncio.sleep(delay)
                            delay = min(5.0, delay * 2)
                except TimeoutError:
                    raise ObsExpired() from None
                continue
            except BaseException:
                if attempt.uncertain:
                    self._complete(decision, CaptureState.AMBIGUOUS)
                raise
            break
        self._complete(decision, CaptureState.CAPTURED)
        assert attempt.submitted_at is not None and attempt.submitted_wall is not None
        decision.ctx.saved_for_round = True
        if self._capture_only:
            self._last_capture_path = str(path)
            logger.info("Capture-only OBS save reported at %s", path)
            return
        record = PendingClip(attempt.generation, Path(path).absolute(), attempt.submitted_at,
                             attempt.submitted_wall.astimezone().isoformat(), decision.ctx, generation=attempt.generation,
                             owned=attempt.owned and Path(path).is_absolute())
        # A cancelled await cannot stop a disk thread. Finish the commit and
        # update bookkeeping before releasing instance ownership.
        await _finish(asyncio.create_task(self._persist(record, decision)))

    def _restore(self) -> tuple[list[PendingClip], list[PendingClip]]:
        primary = {job.record_id: job for job in self._pending_store.load()}
        retry = []
        for backup in self._recovery_store.load():
            # A crash between the primary write and journal removal can leave
            # both files. Never dispatch either copy until promotion finishes.
            record = primary.pop(backup.record_id, backup)
            if self._promote(record):
                primary[record.record_id] = record
            else:
                retry.append(record)
        return list(primary.values()), retry

    def _commit_capture(self, record: PendingClip) -> bool:
        record.identity = ReplayIdentity.read(record.replay_path)
        if record.owned:
            # OBS broadcasts have no request ID. Require a new local media file
            # and recheck its identity at export and deletion. Leave it in place
            # so OBS can finish auto-remuxing and users can manage their files.
            submitted = datetime.fromisoformat(record.saved_at_wall).timestamp()
            record.owned = (record.identity.mtime_ns >= int(submitted * 1e9)
                            and record.replay_path.suffix.lower() in {".mkv", ".mp4", ".mov", ".flv", ".ts", ".m4v"})
        try:
            self._pending_store.add(record)
            return True
        except Exception:
            logger.exception("Cannot persist %s in output queue. Using recovery journal", record.replay_path)
            try:
                self._recovery_store.add(record)
            except Exception:
                logger.exception("Both queues unavailable. Retaining %s and retrying", record.replay_path)
            return False

    def _promote(self, record: PendingClip) -> bool:
        if record.identity is None:
            try:
                return self._commit_capture(record)
            except (OSError, ValueError):
                return False
        try:
            self._pending_store.add(record)
            self._recovery_store.remove(record.record_id)
        except OSError:
            # If both volumes were unavailable, retry the journal too.
            try:
                if not self._recovery_store.job_path(record.record_id).exists():
                    self._recovery_store.add(record)
            except OSError:
                logger.warning("Recovery storage still unavailable for %s", record.replay_path)
            return False
        return True

    def _defer_persistence(self, record: PendingClip, decision: SaveDecision | None = None) -> None:
        self._recovering[record.record_id] = record, decision
        self._retry.set()

    async def _retry_worker(self) -> None:
        while True:
            await self._retry.wait()
            delay = 1.0
            while self._recovering:
                await asyncio.sleep(delay)
                for record, decision in list(self._recovering.values()):
                    if await _disk(self._promote, record):
                        del self._recovering[record.record_id]
                        self._enqueue_replay(record)
                        if decision is not None:
                            self._complete(decision, CaptureState.PERSISTED)
                        logger.info("Recovered pending replay %s", record.source)
                delay = min(30.0, delay * 2)
            self._retry.clear()

    def _enqueue_replay(self, record: PendingClip) -> None:
        self._pending[record.record_id] = record
        self._replays.put_nowait(record)

    async def _persist(self, record: PendingClip, decision: SaveDecision) -> None:
        try:
            primary = await asyncio.to_thread(self._commit_capture, record)
        except (OSError, ValueError):
            logger.warning("Cannot identify OBS replay at %s yet, retrying", record.replay_path)
            record.owned = False  # a later file could be an unrelated replacement
            primary = False
        if not primary:
            self._defer_persistence(record, decision)
            self._last_state = decision.state = CaptureState.RETRY_PENDING
            return
        self._enqueue_replay(record)
        self._complete(decision, CaptureState.PERSISTED)
        logger.info("Saved original replay %s (%d pending)", record.source, len(self._pending))

    async def _clip_worker(self) -> None:
        while True:
            record = await self._replays.get()
            self._retries.pop(record.record_id, None)
            try:
                await self._cs2_gate.wait_for_clip()
                self._clip_processing = True
                if record.target is not None and await _disk(published, record):
                    path = record.target
                else:
                    if self._clipper is None:
                        path = await self._archiver.archive(record, self._pending_store)
                    else:
                        if record.identity is not None:
                            await _disk(record.identity.verify, record.source)
                        path = await self._clipper.process(
                            record.source, record.context, record.saved_at,
                            saved_at_wall=datetime.fromisoformat(record.saved_at_wall),
                        )
                logger.info("Saved %s", path)
                await _finish(asyncio.create_task(self._remove_pending(record.record_id)))
            except MediaBlocked:
                # CS2 relaunched during export. Re-enter the normal exit gate.
                self._replays.put_nowait(record)
            except Exception:
                key = record.record_id
                self._archive_errors[key] += 1
                delay = min(60, 2 ** min(6, self._archive_errors[key] - 1))
                logger.exception("Archival failed for %s. Retrying in %ds", record.source, delay)
                self._retries[key] = asyncio.get_running_loop().call_later(delay, self._replays.put_nowait, record)
            finally:
                self._clip_processing = False
                self._replays.task_done()

    async def _remove_pending(self, record_id: str) -> None:
        await asyncio.to_thread(self._pending_store.remove, record_id)
        self._pending.pop(record_id)
        self._archive_errors.pop(record_id, None)
        self._last_state = CaptureState.ARCHIVED
        self._counts[CaptureState.ARCHIVED] += 1
