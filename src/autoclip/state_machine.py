"""Round bookkeeping and save scheduling for authenticated CS2 GSI snapshots."""

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum

from .config import BUFFER_MARGIN_SEC, ObsConfig, RulesConfig, TimingConfig


@dataclass(frozen=True, slots=True)
class KillObservation:
    """One own-counter increase, bounded by receipt times, never a kill-feed event."""

    since: float | None
    observed_at: float
    kills: int
    headshots: int | None
    weapon: str | None
    weapon_confidence: str
    timing_confidence: str


@dataclass
class RoundContext:
    map_name: str = ""
    map_mode: str = ""
    map_phase: str = ""
    round_num: int = 1
    own_kills: int = 0
    own_hs_kills: int = 0
    kill_timestamps: list[float] = field(default_factory=list)
    special_tags: set[str] = field(default_factory=set)
    round_started_at: float | None = None
    saved_for_round: bool = False
    timing_uncertain: bool = False
    round_ended_at: float | None = None
    kill_weapons: list[str | None] = field(default_factory=list)
    trigger_reason: str = "round_end"
    rule_reasons: list[str] = field(default_factory=list)
    observations: list[KillObservation] = field(default_factory=list)
    best_double_sec: float | None = None
    best_triple_sec: float | None = None
    best_headshot_streak: int = 0
    awp_kills: int = 0
    post_death_kills: int = 0
    death_at: float | None = None
    round_outcome: str = ""
    headshots_known: bool = False


class CaptureState(StrEnum):
    OBSERVING = "OBSERVING"
    QUALIFIED = "QUALIFIED"
    SCHEDULED = "SCHEDULED"
    SUBMITTING = "SUBMITTING"
    CAPTURED = "CAPTURED"
    PERSISTED = "PERSISTED"
    ARCHIVED = "ARCHIVED"
    EXPIRED = "EXPIRED"
    FAILED = "FAILED"
    AMBIGUOUS = "AMBIGUOUS"
    RETRY_PENDING = "RETRY_PENDING"


class Observation(StrEnum):
    OWN = "own"
    OTHER = "other"
    UNKNOWN = "unknown"


@dataclass(slots=True)
class SaveDecision:
    ctx: RoundContext
    delay: float
    reason: str
    earliest_at: float | None = None
    expires_at: float = float("inf")
    state: CaptureState = CaptureState.QUALIFIED


_MODE_ALIASES = {
    "scrimcomp2v2": "wingman",
    "scrimcomp5v5": "premier",
}


def _canonical_mode(mode: str) -> str:
    return _MODE_ALIASES.get(mode, mode)


def _allowed(ctx: RoundContext, rules: RulesConfig) -> bool:
    canonical = _canonical_mode(ctx.map_mode)
    return (not (rules.ignore_warmup and ctx.map_phase == "warmup")
            and (not rules.allowed_modes or ctx.map_mode in rules.allowed_modes or canonical in rules.allowed_modes))


def matching_reasons(ctx: RoundContext, rules: RulesConfig) -> list[str]:
    """Evaluate bounded aggregates only. Reservation state is independent."""
    if not _allowed(ctx, rules):
        return []
    canonical = _canonical_mode(ctx.map_mode)
    reasons = []
    threshold = rules.wingman_min_round_kills if canonical == "wingman" else rules.min_round_kills
    if ctx.own_kills >= threshold:
        reasons.append("multi_kill")
    if rules.always_save_knife_or_zeus:
        if "KNIFE" in ctx.special_tags:
            reasons.append("knife")
        if "ZEUS" in ctx.special_tags:
            reasons.append("zeus")
    if ctx.best_double_sec is not None and 0 < ctx.best_double_sec <= rules.fast_double_kill_window_sec:
        reasons.append("fast_double")
    if ctx.best_triple_sec is not None and 0 < ctx.best_triple_sec <= rules.fast_triple_kill_window_sec:
        reasons.append("fast_triple")
    if 2 <= rules.headshot_streak_min <= ctx.best_headshot_streak:
        reasons.append("headshot_streak")
    if (ctx.round_ended_at is not None and ctx.headshots_known
            and 2 <= rules.perfect_headshot_min_kills <= ctx.own_kills == ctx.own_hs_kills):
        reasons.append("perfect_headshot_round")
    if 2 <= rules.awp_min_kills <= ctx.awp_kills:
        reasons.append("awp_multi_kill")
    if rules.save_post_death_kill and ctx.post_death_kills:
        reasons.append("post_death_kill")
    return reasons


def should_save(ctx: RoundContext, rules: RulesConfig) -> bool:
    return bool(matching_reasons(ctx, rules))


def approach_lead(ctx: RoundContext, mode: str, pre: float) -> float:
    return pre + 2.0 if mode == "smart" and ctx.special_tags.intersection(("KNIFE", "ZEUS")) else pre


def action_end(ctx: RoundContext, mode: str, tail: float, round_tail: float) -> float | None:
    """Last desired media time, shared by the capture timer and trim window."""
    if mode not in {"smart", "kills_window"}:
        return None
    if ctx.observations:
        # The upper bound is safe for padding even for a batched increase.
        last = ctx.observations[-1].observed_at
    elif ctx.kill_timestamps:
        last = ctx.kill_timestamps[-1]
    else:
        return None
    end = last + tail
    if mode == "smart":
        if ctx.death_at is not None and ctx.death_at >= last:
            end = max(end, ctx.death_at + 1.5)
        # A nearby win is confirmation of the outcome, not proof of who won it.
        over = ctx.round_ended_at
        final_hs = (ctx.observations and ctx.observations[-1].timing_confidence == "observed"
                    and ctx.observations[-1].headshots == 1)
        if (over is not None and 0 <= over - last <= 5.0
                and (final_hs or ctx.round_outcome == "win")):
            end = max(end, over + round_tail)
    return end


_EMPTY: Mapping[str, object] = {}
_ROUND_PHASES = {"freezetime", "live", "over"}
_MAP_END_PHASES = {"intermission", "gameover"}
# Allow custom modes while bounding per-packet timestamp and weapon allocations.
_MAX_ROUND_KILLS = 128


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else _EMPTY


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _counter(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


class RoundStateMachine:
    """Consume GSI snapshots in arrival order, using the local monotonic clock.

    The service schedules each returned decision by context identity. A boundary
    can return that same context with zero delay to bring a pending save forward.
    Stats remain mutable only until the deadline, so late frags can improve the
    pending clip without scheduling another save.
    """

    def __init__(
        self,
        rules: RulesConfig,
        timing: TimingConfig,
        obs: ObsConfig,
        clock: Callable[[], float] = time.monotonic,
        *, trim_mode: str = "kills_window",
    ) -> None:
        self._rules = rules
        self._timing = timing
        self._clock = clock
        self._mode = trim_mode
        self._buffer = obs.replay_buffer_seconds
        self._ctx: RoundContext | None = None
        self._manual = False
        self._in_menu = False
        self._phase = ""
        self._map_name = ""
        self._map_mode = ""
        self._map_phase = ""
        self._completed_rounds: int | None = None
        self._round_number_known = False
        self._save_deadline: float | None = None
        self._first_kill_at: float | None = None
        self._provider_id = ""
        self._provider_timestamp: int | None = None
        self.observation = Observation.UNKNOWN
        self.protection: SaveDecision | None = None
        self._sample_at: float | None = None
        self._health: int | None = None
        self._team = ""
        self._hs_run = 0
        self._previous_weapons: dict[str, tuple[bool, int | None, bool]] = {}

    def live_status(self) -> dict[str, object]:
        ctx = self._ctx
        return {
            "current_map": ctx.map_name if ctx else self._map_name,
            "current_mode": ctx.map_mode if ctx else self._map_mode,
            "current_phase": self._phase,
            "current_round": ctx.round_num if ctx else None,
            "current_kills": ctx.own_kills if ctx else 0,
            "map_phase": self._map_phase,
            "observation": self.observation,
        }

    def ingest(self, payload: Mapping[str, object], *, now: float | None = None) -> SaveDecision | None:
        if now is None:
            now = self._clock()
        map_state = _mapping(payload.get("map"))
        provider = _mapping(payload.get("provider"))
        provider_id = _string(provider.get("steamid"))
        timestamp = _counter(provider.get("timestamp"))
        if (timestamp is not None and self._provider_timestamp is not None
                and timestamp < self._provider_timestamp):
            return None
        name = _string(map_state.get("name"))
        map_changed = bool(self._map_name and name and name != self._map_name)
        map_phase = _string(map_state.get("phase")) or ("" if map_changed else self._map_phase)
        warmup_changed = (map_phase == "warmup") != (self._map_phase == "warmup")
        completed = _counter(map_state.get("round"))
        round_state = _mapping(payload.get("round"))
        reported_phase = _string(round_state.get("phase"))
        reset = (completed == 0 and reported_phase in {"freezetime", "live"}
                 and self._map_phase == "gameover" and _string(map_state.get("phase")) not in _MAP_END_PHASES)
        if reset:
            map_phase = _string(map_state.get("phase"))
        new_session = map_changed or warmup_changed or reset
        ctx = self._ctx
        if (provider_id and self._provider_id and provider_id != self._provider_id
                and not (new_session and self._map_phase in _MAP_END_PHASES)):
            self.observation = Observation.OTHER
            self._break_continuity()
            return None
        if new_session:
            if self._map_phase in _MAP_END_PHASES:
                self._provider_id = ""
            self._provider_timestamp = None
        elif ctx is not None and self._stale(ctx, reported_phase, completed, map_phase):
            return None
        if provider_id and not self._provider_id:
            self._provider_id = provider_id
        if timestamp is not None:
            self._provider_timestamp = timestamp
        player = _mapping(payload.get("player"))
        player_id = _string(player.get("steamid"))
        self.observation = (Observation.UNKNOWN if not provider_id or not player_id else
                            Observation.OWN if provider_id == player_id else Observation.OTHER)
        self._in_menu = player.get("activity") == "menu" or (not map_state and not round_state)
        if (player.get("activity") == "menu"
                or _string(player.get("team")).casefold() in {"spectator", "spectators", "spec"}):
            self.observation = Observation.OTHER
        mode = _string(map_state.get("mode")) or ("" if map_changed else self._map_mode)
        self._map_name = name or self._map_name
        self._map_mode = mode
        self._map_phase = map_phase

        if completed is not None or new_session:
            self._completed_rounds = completed

        previous_phase = self._phase
        if map_phase in _MAP_END_PHASES:
            phase = "over"
        elif reported_phase in _ROUND_PHASES:
            phase = reported_phase
        else:
            phase = "" if new_session else previous_phase
        self._phase = phase

        decision = None
        if ctx is not None:
            # In over, map.round may advance to the number of the round we just
            # played. A live packet beyond that number belongs to a later round.
            next_round = (
                (phase == "freezetime" and previous_phase not in {"", "freezetime"})
                or (phase == "live" and previous_phase == "over")
                or (
                    phase == reported_phase == "live"
                    and self._round_number_known
                    and completed is not None
                    and completed >= ctx.round_num
                )
            )
            if new_session or next_round:
                decision = self._close_round(ctx, now)
                next_num = 1 if new_session else ctx.round_num + 1
                self._round_number_known = not new_session and self._round_number_known
                ctx = self._begin_round(next_num)
                previous_phase = ""
        else:
            ctx = self._begin_round(1)

        if (self._save_deadline is not None and now >= self._save_deadline
                and ctx.trigger_reason != "buffer_overflow"):
            return decision

        mode_changed = mode != ctx.map_mode
        ctx.map_name = self._map_name
        ctx.map_mode = mode
        ctx.map_phase = map_phase
        if (not self._round_number_known or previous_phase == "") and self._completed_rounds is not None and phase:
            number = self._completed_rounds if phase == "over" else self._completed_rounds + 1
            ctx.round_num = max(ctx.round_num, number) if self._round_number_known else max(1, number)
            self._round_number_known = True

        if phase == "live" and previous_phase == "freezetime":
            ctx.round_started_at = now
        if phase not in {"live", "over"} or (map_phase == "warmup" and self._rules.ignore_warmup):
            return decision
        old_kills, old_death = ctx.own_kills, ctx.death_at
        self._update_player(ctx, player, now)
        if phase == "over" and ctx.round_ended_at is None:
            ctx.round_ended_at = now
        winner = _string(round_state.get("win_team"))
        if phase == "over" and winner in {"CT", "T"} and self._team:
            ctx.round_outcome = "win" if winner == self._team else "loss"

        if self._first_kill_at is None:
            return decision
        if self._save_deadline is not None:
            if (now < self._save_deadline and ctx.trigger_reason != "buffer_overflow"
                    and (ctx.own_kills != old_kills or ctx.death_at != old_death)):
                end = self._action_end(ctx)
                if end is not None and end > self._save_deadline:
                    return self._reserve(ctx, now, end - now, ctx.trigger_reason)
            return decision
        if not ctx.rule_reasons:
            if not (mode_changed or ctx.own_kills != old_kills or phase == "over"):
                return decision
            ctx.rule_reasons = matching_reasons(ctx, self._rules)
            if self._manual and ctx.own_kills >= 1 and _allowed(ctx, self._rules):
                ctx.rule_reasons.append("manual")
            if not ctx.rule_reasons:
                return decision
        return self._arm(ctx, now, previous_phase, decision)

    def mark_manual(self) -> tuple[bool, SaveDecision | None]:
        """Accept once per round. A zero-kill mark alone never arms a timer."""
        ctx = self._ctx
        now = self._clock()
        if (ctx is None or self._manual or self._in_menu
                or self._phase not in {"live", "over"} or not _allowed(ctx, self._rules)
                or (self._save_deadline is not None and now >= self._save_deadline)
                or (self._phase == "over" and not ctx.own_kills)
                or (not ctx.own_kills and self.observation != Observation.OWN)):
            return False, None
        self._manual = True
        if not ctx.own_kills:
            return True, None
        ctx.rule_reasons.append("manual")
        if self._save_deadline is not None:
            return True, None  # A pending auto-save already owns the round tail.
        return True, self._arm(ctx, now, self._phase, None)

    def _arm(self, ctx: RoundContext, now: float, previous_phase: str,
             decision: SaveDecision | None) -> SaveDecision | None:
        assert self._first_kill_at is not None
        # Arm once on qualification, even if this packet also closed the last
        # round. A tail or boundary may bring the same reservation forward.
        if self.protection is None or (self._mode == "smart"
                                       and self._expires(ctx, self._first_kill_at) < self.protection.expires_at):
            expires = self._expires(ctx, self._first_kill_at)
            self.protection = SaveDecision(ctx, max(0.0, expires - BUFFER_MARGIN_SEC - now),
                                           "buffer_overflow", self._first_kill_at, expires)
        if decision is not None:
            return decision
        if now >= self.protection.expires_at - BUFFER_MARGIN_SEC:
            return self._reserve(ctx, now, 0.0, "buffer_overflow")
        if self._phase == "over":
            if self._manual and previous_phase == "over" and ctx.round_ended_at is not None:
                delay = max(0.0, ctx.round_ended_at + self._timing.post_round_tail_sec - now)
                return self._reserve(ctx, now, delay, "round_end")
            if previous_phase == "live":
                return self._reserve(ctx, now, self._timing.post_round_tail_sec, "round_end")
            return self._reserve(ctx, now, self._timing.exit_frag_tail_sec, "exit_frag")
        return None

    def _stale(self, ctx: RoundContext, phase: str, completed: int | None, map_phase: str) -> bool:
        if not self._round_number_known:
            return False
        if completed is None:
            return ((self._phase == "over" and phase == "live")
                    or (self._phase == "freezetime" and phase == "over"))
        # map.round counts completed rounds. An old over packet has the
        # same number as the next freeze, but cannot close the new round.
        floor = ctx.round_num - 1
        if completed < floor:
            return True
        if self._phase == "over" and phase in {"live", "freezetime"}:
            return completed < ctx.round_num
        if self._phase == "live" and phase == "freezetime" and completed == floor:
            return True
        if phase == "over" and completed == floor and map_phase not in _MAP_END_PHASES:
            return self._phase == "freezetime" or (self._phase == "live" and floor > 0)
        return False

    def _begin_round(self, number: int) -> RoundContext:
        ctx = RoundContext(round_num=number)
        self._ctx = ctx
        self._manual = False
        self._save_deadline = None
        self.protection = None
        self._first_kill_at = None
        self._team = ""
        self._break_continuity()
        return ctx

    def _close_round(self, ctx: RoundContext, now: float) -> SaveDecision | None:
        if self._save_deadline is not None:
            if now < self._save_deadline:
                return self._reserve(ctx, now, 0.0, "round_boundary")
        elif ctx.rule_reasons:
            return self._reserve(ctx, now, 0.0, "round_boundary")
        return None

    def _expires(self, ctx: RoundContext, earliest: float) -> float:
        lead = approach_lead(ctx, self._mode, self._timing.pre_kill_lead_sec)
        return earliest + self._buffer - lead

    def _action_end(self, ctx: RoundContext) -> float | None:
        return action_end(ctx, self._mode, self._timing.post_kill_tail_sec, self._timing.post_round_tail_sec)

    def _reserve(self, ctx: RoundContext, now: float, delay: float, reason: str) -> SaveDecision:
        earliest = self._first_kill_at if self._first_kill_at is not None else now
        expires = self._expires(ctx, earliest)
        end = self._action_end(ctx)
        if end is not None and reason != "buffer_overflow":
            delay = max(delay, end - now)
        if delay > 0 and now + delay >= expires - BUFFER_MARGIN_SEC:
            delay, reason = max(0.0, expires - BUFFER_MARGIN_SEC - now), "buffer_overflow"
        self.protection = None
        ctx.trigger_reason = reason
        self._save_deadline = now + delay
        return SaveDecision(ctx, delay, reason, earliest, expires)

    def seal(self, decision: SaveDecision) -> bool:
        """Detach the queued snapshot. Live play can continue after early capture."""
        ctx = decision.ctx
        if "manual" in ctx.rule_reasons:
            # The manual mark may have qualified the round before an automatic rule.
            for reason in matching_reasons(ctx, self._rules):
                if reason not in ctx.rule_reasons:
                    ctx.rule_reasons.append(reason)
        # A late exit frag can invalidate a previously perfect round. Other
        # qualification evidence remains historical even if more kills arrive.
        if "perfect_headshot_round" in ctx.rule_reasons and ctx.own_kills != ctx.own_hs_kills:
            ctx.rule_reasons.remove("perfect_headshot_round")
            if not ctx.rule_reasons:
                ctx.rule_reasons = matching_reasons(ctx, self._rules)
                if not ctx.rule_reasons:
                    return False
        if ctx is self._ctx:
            self.protection = None
            self._save_deadline = self._clock()
            self._ctx = replace(ctx, trigger_reason=decision.reason, observations=ctx.observations.copy(),
                                kill_timestamps=ctx.kill_timestamps.copy(), kill_weapons=ctx.kill_weapons.copy(),
                                special_tags=ctx.special_tags.copy(), rule_reasons=ctx.rule_reasons.copy())
        decision.ctx.trigger_reason = decision.reason
        return True

    def _break_continuity(self) -> None:
        self._sample_at = self._health = None
        self._hs_run = 0
        self._previous_weapons.clear()

    def _update_player(self, ctx: RoundContext, player: Mapping[str, object], now: float) -> None:
        if self.observation is not Observation.OWN:
            self._break_continuity()
            return
        team = _string(player.get("team"))
        if team in {"T", "CT"}:
            self._team = team
        state = _mapping(player.get("state"))
        kills = _counter(state.get("round_kills"))
        if kills is None or not ctx.own_kills <= kills <= _MAX_ROUND_KILLS:
            self._break_continuity()
            return

        since = self._sample_at
        health = _counter(state.get("health"))
        if health == 0 and self._health and since is not None and since < now:
            ctx.death_at = now
        elif health and ctx.death_at is not None:
            ctx.death_at = None  # respawn
        delta = kills - ctx.own_kills
        hs = _counter(state.get("round_killhs"))
        valid_hs = hs is not None and ctx.own_hs_kills <= hs <= kills
        hs_delta = hs - ctx.own_hs_kills if valid_hs and ctx.headshots_known and since is not None else None
        if hs_delta is not None and hs_delta > delta:
            hs_delta = None  # delayed correction cannot identify a particular kill
        if valid_hs:
            ctx.own_hs_kills = hs
        ctx.headshots_known = valid_hs
        ctx.own_kills = kills

        current = self._weapon_snapshot(player)
        if delta:
            if self._first_kill_at is None:
                self._first_kill_at = now
            single = delta == 1 and since is not None and since < now
            timing = "observed" if single else ("interval" if since is not None else "unknown")
            weapon, confidence = None, "unknown"
            # A short counter jump is a burst within one GSI sample. Keep the
            # receipt time for each kill, but retain the interval as evidence.
            burst = delta > 1 and since is not None and 0 < now - since <= 1.0
            if single or burst:
                weapon, confidence = self._kill_weapon(current)
                if self._health == 0 and weapon is not None:
                    confidence = "candidate"
                if confidence == "high" and weapon in {"weapon_hegrenade", "weapon_molotov", "weapon_incgrenade"}:
                    ctx.special_tags.add("UTILITY_USED")
                    confidence = "candidate"  # discharge is not attribution
                ctx.kill_timestamps.extend([now] * delta)
                ctx.kill_weapons.extend([weapon if confidence == "high" else None] * delta)
                if confidence == "high":
                    if weapon == "weapon_awp":
                        ctx.awp_kills += delta
                        if ctx.awp_kills >= 2:
                            ctx.special_tags.add("AWP")
                    elif weapon == "weapon_taser":
                        ctx.special_tags.add("ZEUS")
                    elif current[weapon][2]:
                        ctx.special_tags.add("KNIFE")
            else:
                ctx.timing_uncertain = True
            if (ctx.death_at is not None and ctx.death_at < now and health == self._health == 0
                    and since is not None and since >= ctx.death_at):
                ctx.post_death_kills += delta
            self._hs_run = self._hs_run + delta if (single or burst) and hs_delta == delta else 0
            ctx.best_headshot_streak = max(ctx.best_headshot_streak, self._hs_run)
            obs = KillObservation(since, now, delta, hs_delta, weapon, confidence, timing)
            ctx.observations.append(obs)
            if single or burst:
                self._update_spans(ctx, now)
            if kills == 5:
                ctx.special_tags.add("5K")
            elif kills > 5:
                ctx.special_tags.discard("5K")
        if delta or kills == 5:
            if kills == 5 and _canonical_mode(ctx.map_mode) in {"competitive", "premier"}:
                ctx.special_tags.add("ACE")
            else:
                ctx.special_tags.discard("ACE")
        self._sample_at, self._health = now, health
        self._previous_weapons = current

    @staticmethod
    def _update_spans(ctx: RoundContext, now: float) -> None:
        # Bound the *longest* possible interval. Receipt-to-receipt differences
        # alone would classify two delayed counter updates as a fast pair.
        count = 0
        for obs in reversed(ctx.observations):
            if obs.since is None or (obs.timing_confidence != "observed"
                                     and not 0 < obs.observed_at - obs.since <= 1.0):
                break
            span = now - obs.since
            if count < 2 <= count + obs.kills and (ctx.best_double_sec is None or span < ctx.best_double_sec):
                ctx.best_double_sec = span
            count += obs.kills
            if count >= 3:
                if ctx.best_triple_sec is None or span < ctx.best_triple_sec:
                    ctx.best_triple_sec = span
                break

    @staticmethod
    def _weapon_snapshot(player: Mapping[str, object]) -> dict[str, tuple[bool, int | None, bool]]:
        snapshot: dict[str, tuple[bool, int | None, bool]] = {}
        for value in _mapping(player.get("weapons")).values():
            weapon = _mapping(value)
            name = _string(weapon.get("name"))
            if not name or len(name) > 80:
                continue
            ammo = weapon.get("ammo_clip")
            is_active = weapon.get("state") == "active"
            is_knife = name.startswith(("weapon_knife", "weapon_bayonet")) or weapon.get("type") == "Knife"
            value = (is_active, ammo if type(ammo) is int and ammo >= 0 else None, is_knife)
            if name not in snapshot or is_active:
                snapshot[name] = value
        return snapshot

    def _kill_weapon(self, current: dict[str, tuple[bool, int | None, bool]]) -> tuple[str | None, str]:
        """GSI has no kill weapon. An active slot by itself is only a candidate."""
        shot = active = None
        for name, (equipped, ammo, knife) in current.items():
            if equipped:
                if active is not None:
                    return None, "unknown"
                active = name
            previous = self._previous_weapons.get(name)
            if previous is None or ammo is None or previous[1] is None or ammo >= previous[1]:
                continue
            if shot is not None or not (previous[0] or equipped):
                return None, "unknown"
            shot = name
        if shot is not None:
            return shot, "high"
        # A spent Zeus may disappear entirely on a quick switch.
        taser = self._previous_weapons.get("weapon_taser")
        if taser and taser[0] and taser[1] == 1 and "weapon_taser" not in current:
            return "weapon_taser", "high"
        if active:
            previous = self._previous_weapons.get(active)
            if current[active][2] and previous and previous[0] and previous[2]:
                return active, "high"
            return active, "candidate"
        return None, "unknown"
