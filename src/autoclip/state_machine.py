"""Round bookkeeping and save scheduling for authenticated CS2 GSI snapshots."""

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from itertools import pairwise

from .config import ObsConfig, RulesConfig, TimingConfig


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


@dataclass(frozen=True)
class SaveDecision:
    ctx: RoundContext
    delay: float
    reason: str


_MODE_ALIASES = {
    "scrimcomp2v2": "wingman",
    "scrimcomp5v5": "premier",
}


def _canonical_mode(mode: str) -> str:
    return _MODE_ALIASES.get(mode, mode)


def should_save(ctx: RoundContext, rules: RulesConfig) -> bool:
    """Apply eligibility rules without considering save reservations."""
    if rules.ignore_warmup and ctx.map_phase == "warmup":
        return False
    canonical = _canonical_mode(ctx.map_mode)
    if rules.allowed_modes and ctx.map_mode not in rules.allowed_modes and canonical not in rules.allowed_modes:
        return False
    if rules.always_save_knife_or_zeus and ("KNIFE" in ctx.special_tags or "ZEUS" in ctx.special_tags):
        return True
    threshold = rules.wingman_min_round_kills if canonical == "wingman" else rules.min_round_kills
    if ctx.own_kills >= threshold:
        return True
    window = rules.fast_double_kill_window_sec
    return window > 0 and not ctx.timing_uncertain and any(
        later - earlier <= window for earlier, later in pairwise(ctx.kill_timestamps)
    )


def matching_reasons(ctx: RoundContext, rules: RulesConfig) -> list[str]:
    """Return stable, user-facing rule names that explain a qualifying context."""
    reasons: list[str] = []
    canonical = _canonical_mode(ctx.map_mode)
    threshold = rules.wingman_min_round_kills if canonical == "wingman" else rules.min_round_kills
    if ctx.own_kills >= 5:
        reasons.append("ace")
    elif ctx.own_kills >= threshold:
        reasons.append("multi_kill")
    window = rules.fast_double_kill_window_sec
    if window > 0 and not ctx.timing_uncertain and any(
        later - earlier <= window for earlier, later in pairwise(ctx.kill_timestamps)
    ):
        reasons.append("fast_double")
    if "KNIFE" in ctx.special_tags and rules.always_save_knife_or_zeus:
        reasons.append("knife")
    if "ZEUS" in ctx.special_tags and rules.always_save_knife_or_zeus:
        reasons.append("zeus")
    return reasons

_EMPTY: Mapping[str, object] = {}
_ROUND_PHASES = {"freezetime", "live", "over"}
_MAP_END_PHASES = {"intermission", "gameover"}
_BUFFER_MARGIN_SEC = 3.0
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
    ) -> None:
        self._rules = rules
        self._timing = timing
        self._clock = clock
        self._overflow_age = obs.replay_buffer_seconds - timing.pre_kill_lead_sec - _BUFFER_MARGIN_SEC
        self._ctx: RoundContext | None = None
        self._phase = ""
        self._map_name = ""
        self._map_mode = ""
        self._map_phase = ""
        self._completed_rounds: int | None = None
        self._round_number_known = False
        self._save_deadline: float | None = None
        self._saw_own_kills = False
        self._previous_weapons: dict[str, tuple[bool, int | None, bool]] = {}

    def live_status(self) -> dict[str, object]:
        ctx = self._ctx
        return {
            "current_map": ctx.map_name if ctx else self._map_name,
            "current_mode": ctx.map_mode if ctx else self._map_mode,
            "current_phase": self._phase,
            "current_round": ctx.round_num if ctx else None,
            "current_kills": ctx.own_kills if ctx else 0,
        }

    def ingest(self, payload: Mapping[str, object]) -> SaveDecision | None:
        now = self._clock()
        map_state = _mapping(payload.get("map"))
        name = _string(map_state.get("name"))
        map_changed = bool(self._map_name and name and name != self._map_name)
        map_phase = _string(map_state.get("phase")) or ("" if map_changed else self._map_phase)
        warmup_changed = (map_phase == "warmup") != (self._map_phase == "warmup")
        new_session = map_changed or warmup_changed
        mode = _string(map_state.get("mode")) or ("" if map_changed else self._map_mode)
        self._map_name = name or self._map_name
        self._map_mode = mode
        self._map_phase = map_phase

        completed = _counter(map_state.get("round"))
        if completed is not None or new_session:
            self._completed_rounds = completed

        previous_phase = self._phase
        reported_phase = _string(_mapping(payload.get("round")).get("phase"))
        if map_phase in _MAP_END_PHASES:
            phase = "over"
        elif reported_phase in _ROUND_PHASES:
            phase = reported_phase
        else:
            phase = "" if new_session else previous_phase
        self._phase = phase

        ctx = self._ctx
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

        if self._save_deadline is not None and now >= self._save_deadline:
            return decision

        ctx.map_name = self._map_name
        ctx.map_mode = mode
        ctx.map_phase = map_phase
        if (not self._round_number_known or previous_phase == "") and self._completed_rounds is not None and phase:
            number = self._completed_rounds if phase == "over" else self._completed_rounds + 1
            ctx.round_num = max(ctx.round_num, number) if self._round_number_known else max(1, number)
            self._round_number_known = True

        if phase == "live" and previous_phase == "freezetime":
            ctx.round_started_at = now
        if phase in {"live", "over"}:
            self._update_player(ctx, payload, now)
        if phase == "over" and ctx.round_ended_at is None:
            ctx.round_ended_at = now

        if decision is not None or ctx.saved_for_round or not should_save(ctx, self._rules):
            return decision
        if phase == "over":
            if previous_phase == "live":
                return self._reserve(ctx, now, self._timing.post_round_tail_sec, "round_end")
            return self._reserve(ctx, now, self._timing.exit_frag_tail_sec, "exit_frag")
        if (
            phase == "live"
            and ctx.kill_timestamps
            and now - ctx.kill_timestamps[0] >= self._overflow_age
        ):
            return self._reserve(ctx, now, 0.0, "buffer_overflow")
        return None

    def _begin_round(self, number: int) -> RoundContext:
        ctx = RoundContext(round_num=number)
        self._ctx = ctx
        self._save_deadline = None
        self._saw_own_kills = False
        self._previous_weapons.clear()
        return ctx

    def _close_round(self, ctx: RoundContext, now: float) -> SaveDecision | None:
        if ctx.saved_for_round:
            if self._save_deadline is not None and now < self._save_deadline:
                return self._reserve(ctx, now, 0.0, "round_boundary")
        elif should_save(ctx, self._rules):
            return self._reserve(ctx, now, 0.0, "round_boundary")
        return None

    def _reserve(self, ctx: RoundContext, now: float, delay: float, reason: str) -> SaveDecision:
        ctx.saved_for_round = True
        ctx.trigger_reason = reason
        self._save_deadline = now + delay
        return SaveDecision(ctx, delay, reason)

    def _update_player(self, ctx: RoundContext, payload: Mapping[str, object], now: float) -> None:
        provider_id = _string(_mapping(payload.get("provider")).get("steamid"))
        player = _mapping(payload.get("player"))
        if not provider_id or provider_id != _string(player.get("steamid")):
            return

        state = _mapping(player.get("state"))
        kills = _counter(state.get("round_kills"))
        if kills is not None and not ctx.own_kills <= kills <= _MAX_ROUND_KILLS:
            return  # Ignore stale resets and implausible counter jumps.
        headshots = _counter(state.get("round_killhs"))
        if headshots is not None and headshots <= _MAX_ROUND_KILLS:
            ctx.own_hs_kills = max(ctx.own_hs_kills, headshots)
        if kills is None:
            return

        delta = kills - ctx.own_kills
        ctx.own_kills = kills
        if delta:
            if not self._saw_own_kills:
                # Mid-round baseline: count these frags but don't invent their times or weapons.
                ctx.timing_uncertain = True
            else:
                ctx.kill_timestamps.extend([now] * delta)
                ctx.kill_weapons.extend([None] * (delta - 1))
                ctx.kill_weapons.append(self._kill_weapon(ctx, player))
            if kills >= 5:
                ctx.special_tags.add("ACE")
        self._saw_own_kills = True
        self._previous_weapons = self._weapon_snapshot(player)

    @staticmethod
    def _weapon_snapshot(player: Mapping[str, object]) -> dict[str, tuple[bool, int | None, bool]]:
        snapshot: dict[str, tuple[bool, int | None, bool]] = {}
        for value in _mapping(player.get("weapons")).values():
            weapon = _mapping(value)
            name = _string(weapon.get("name"))
            if not name:
                continue
            ammo = weapon.get("ammo_clip")
            is_active = weapon.get("state") == "active"
            is_knife = name.startswith(("weapon_knife", "weapon_bayonet")) or weapon.get("type") == "Knife"
            value = (is_active, ammo if type(ammo) is int and ammo >= 0 else None, is_knife)
            if name not in snapshot or is_active:
                snapshot[name] = value
        return snapshot

    def _kill_weapon(self, ctx: RoundContext, player: Mapping[str, object]) -> str | None:
        """Identify the weapon at the kill, rather than a later switched weapon."""
        current = self._weapon_snapshot(player)
        decremented = [
            name for name, (active, ammo, _) in current.items()
            if ammo is not None
            and (previous := self._previous_weapons.get(name, (False, None, False)))[1] is not None
            and previous[0]
            and ammo < previous[1]
        ]
        name = decremented[0] if decremented else None
        if name is None:
            has_ammo_telemetry = any(ammo is not None for _, ammo, _ in current.values())
            name = next((weapon_name for weapon_name, (active, _, is_knife) in current.items()
                         if active and (not has_ammo_telemetry or is_knife or weapon_name == "weapon_taser")), None)
        if name == "weapon_taser":
            ctx.special_tags.add("ZEUS")
        elif name and current.get(name, (False, None, False))[2]:
            ctx.special_tags.add("KNIFE")
        return name
