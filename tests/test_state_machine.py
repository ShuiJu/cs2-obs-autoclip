from dataclasses import replace

import pytest

from autoclip.config import ObsConfig, RulesConfig, TimingConfig
from autoclip.state_machine import RoundContext, RoundStateMachine, matching_reasons, should_save


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def machine(*, rules=None, timing=None, obs=None):
    clock = Clock()
    return clock, RoundStateMachine(rules or RulesConfig(), timing or TimingConfig(), obs or ObsConfig(), clock)


def snapshot(phase, kills=0, hs=0, *, completed=0, name="de_mirage", mode="competitive", map_phase="live",
             provider="self", player="self", weapon="weapon_ak47", weapon_type="Rifle"):
    return {
        "provider": {"steamid": provider},
        "player": {
            "steamid": player,
            "state": {"round_kills": kills, "round_killhs": hs},
            "weapons": {
                "stowed": {"state": "holstered", "name": "weapon_knife"},
                "current": {"state": "active", "name": weapon, "type": weapon_type},
            },
        },
        "map": {"name": name, "mode": mode, "phase": map_phase, "round": completed},
        "round": {"phase": phase} if phase else {},
    }


@pytest.mark.parametrize("kills", [1, 2, 3, 4, 5, 6])
def test_normal_round_end_and_completed_counter_increment(kills):
    clock, fsm = machine()
    clock.now = 1.0
    assert fsm.ingest(snapshot("freezetime", completed=8)) is None
    clock.now = 2.0
    assert fsm.ingest(snapshot("live", completed=8)) is None
    clock.now = 4.0
    assert fsm.ingest(snapshot("live", kills, 1, completed=8)) is None
    clock.now = 10.0
    decision = fsm.ingest(snapshot("over", kills, 1, completed=9))
    if kills < 3:
        assert decision is None
        return
    assert decision is not None
    assert decision.delay == 2.5
    assert decision.reason == "round_end"
    ctx = decision.ctx
    assert ctx.round_num == 9
    assert ctx.round_started_at == 2.0
    assert ctx.round_ended_at == 10.0
    assert ctx.own_kills == kills
    assert ctx.own_hs_kills == 1
    assert ctx.kill_timestamps == [4.0] * kills
    assert ctx.special_tags == ({"ACE"} if kills >= 5 else set())
    assert ctx.saved_for_round
    assert fsm.ingest(snapshot("over", kills, 1, completed=9)) is None


def test_completed_counter_without_new_round_phase_cannot_reset_live_stats():
    _, fsm = machine()
    fsm.ingest(snapshot("live", completed=8))
    fsm.ingest(snapshot("live", 3, 1, completed=8))
    assert fsm.ingest({"map": {"round": 9}}) is None
    end = fsm.ingest(snapshot("over", completed=9, player="teammate"))
    assert end is not None and end.delay == 2.5
    assert (end.ctx.round_num, end.ctx.own_kills, end.ctx.own_hs_kills) == (9, 3, 1)


@pytest.mark.parametrize(("own", "teammate"), [(3, 0), (0, 4), (2, 3)])
def test_spectating_never_changes_local_counters_but_still_processes_end(own, teammate):
    clock, fsm = machine()
    fsm.ingest(snapshot("live"))
    clock.now = 10.0
    fsm.ingest(snapshot("live", own, int(own > 0)))
    clock.now = 15.0
    fsm.ingest(snapshot("live", teammate, teammate, player="teammate", weapon="weapon_taser"))
    decision = fsm.ingest(snapshot("over", teammate, teammate, completed=1, player="teammate"))
    if own == 3:
        assert decision is not None
        assert decision.delay == 2.5
        assert (decision.ctx.own_kills, decision.ctx.own_hs_kills) == (3, 1)
        assert decision.ctx.kill_timestamps == [10.0, 10.0, 10.0]
        assert decision.ctx.special_tags == set()
    else:
        assert decision is None


@pytest.mark.parametrize(("provider", "player"), [("", ""), (None, None), (123, 123), ("123", 123), (True, True)])
def test_matching_ids_must_both_be_nonempty_strings(provider, player):
    _, fsm = machine()
    fsm.ingest(snapshot("live"))
    for phase in ("live", "over"):
        assert fsm.ingest(snapshot(phase, 5, 5, provider=provider, player=player)) is None


def test_exit_frag_qualifies_and_boundary_accelerates_same_context():
    clock, fsm = machine()
    fsm.ingest(snapshot("live"))
    clock.now = 15.0
    fsm.ingest(snapshot("live", 2))
    clock.now = 20.0
    assert fsm.ingest(snapshot("over", 2, completed=1)) is None
    clock.now = 22.0
    late = fsm.ingest(snapshot("over", 3, 1, completed=1))
    assert late is not None
    assert (late.delay, late.reason, late.ctx.round_num) == (1.5, "exit_frag", 1)
    assert late.ctx.kill_timestamps == [15.0, 15.0, 22.0]
    assert late.ctx.saved_for_round
    clock.now = 23.0
    fast = fsm.ingest(snapshot("freezetime", completed=1))
    assert fast is not None
    assert fast.ctx is late.ctx
    assert (fast.delay, fast.reason, fast.ctx.own_kills) == (0.0, "round_boundary", 3)
    assert fsm.ingest(snapshot("freezetime", completed=1)) is None
    fsm.ingest(snapshot("live", completed=1))
    fsm.ingest(snapshot("live", 3, completed=1))
    following = fsm.ingest(snapshot("over", 3, completed=2))
    assert following is not None
    assert following.ctx is not late.ctx
    assert following.ctx.round_num == 2


@pytest.mark.parametrize("boundary_at", [22.5, 23.0])
def test_late_4k_updates_pending_save_but_deadline_prevents_rescheduling(boundary_at):
    clock, fsm = machine()
    fsm.ingest(snapshot("live"))
    clock.now = 10.0
    fsm.ingest(snapshot("live", 3, 1))
    clock.now = 20.0
    normal = fsm.ingest(snapshot("over", 3, 1, completed=1))
    assert normal is not None and normal.delay == 2.5
    clock.now = 21.0
    assert fsm.ingest(snapshot("over", 4, 2, completed=1)) is None
    assert (normal.ctx.own_kills, normal.ctx.own_hs_kills) == (4, 2)
    assert normal.ctx.kill_timestamps == [10.0, 10.0, 10.0, 21.0]
    clock.now = 22.5
    assert fsm.ingest(snapshot("over", 5, 3, completed=1)) is None
    assert normal.ctx.own_kills == 4
    assert "ACE" not in normal.ctx.special_tags
    clock.now = boundary_at
    assert fsm.ingest(snapshot("freezetime", completed=1)) is None


@pytest.mark.parametrize("boundary", ["freezetime", "new_map", "warmup", "skipped"])
def test_boundary_fallback_preserves_previous_round_and_stats(boundary):
    clock, fsm = machine()
    fsm.ingest(snapshot("live", completed=3))
    fsm.ingest(snapshot("live", 3, 1, completed=3))
    next_snapshot = {
        "freezetime": snapshot("freezetime", 5, 5, completed=4),
        "new_map": snapshot("live", 5, 5, name="de_nuke"),
        "warmup": snapshot("live", 5, 5, map_phase="warmup"),
        "skipped": snapshot("live", 5, 5, completed=4),
    }
    clock.now = 10.0
    decision = fsm.ingest(next_snapshot[boundary])
    assert decision is not None
    assert decision.delay == 0
    assert decision.ctx.saved_for_round
    assert decision.ctx.round_num == 4
    assert decision.ctx.map_name == "de_mirage"
    assert decision.ctx.map_phase == "live"
    assert (decision.ctx.own_kills, decision.ctx.own_hs_kills) == (3, 1)


@pytest.mark.parametrize(("status", "completed"), [("intermission", 12), ("gameover", 24)])
def test_map_end_without_round_over_qualifies_and_preserves_display_number(status, completed):
    _, fsm = machine()
    fsm.ingest(snapshot("live", completed=completed - 1))
    fsm.ingest(snapshot("live", 3, 1, completed=completed - 1))
    end = fsm.ingest(snapshot(None, 0, completed=completed, map_phase=status))
    assert end is not None and end.delay == 2.5
    assert (end.ctx.round_num, end.ctx.own_kills, end.ctx.map_phase) == (completed, 3, status)
    assert fsm.ingest(snapshot("over", 3, 1, completed=completed, map_phase=status)) is None
    # The next packet may already be live without an intervening freeze.
    shifted = fsm.ingest(snapshot("live", completed=completed))
    assert shifted is not None and shifted.ctx is end.ctx and shifted.delay == 0
    fsm.ingest(snapshot("live", 3, completed=completed))
    next_end = fsm.ingest(snapshot("over", 3, completed=completed + 1))
    assert next_end is not None and next_end.ctx.round_num == completed + 1


@pytest.mark.parametrize(("weapon", "weapon_type", "tag"), [
    ("weapon_knife_karambit", "Rifle", "KNIFE"),
    ("weapon_bayonet", "Rifle", "KNIFE"),
    ("custom_melee", "Knife", "KNIFE"),
    ("weapon_taser", "Pistol", "ZEUS"),
])
def test_special_tags_from_active_weapon(weapon, weapon_type, tag):
    _, fsm = machine()
    fsm.ingest(snapshot("live"))
    assert fsm.ingest(snapshot("live", 1, weapon=weapon, weapon_type=weapon_type)) is None
    decision = fsm.ingest(snapshot("over", 1, completed=1))
    assert decision is not None
    assert decision.ctx.special_tags == {tag}
    assert decision.ctx.kill_weapons == [weapon]
    assert not should_save(decision.ctx, replace(RulesConfig(), always_save_knife_or_zeus=False))


def test_round_reinitializes_weapon_snapshot_and_reason_gating():
    _, fsm = machine(rules=RulesConfig(min_round_kills=1, always_save_knife_or_zeus=False))
    fsm.ingest(snapshot("live", weapon="weapon_ak47"))
    fsm.ingest(snapshot("live", 1, weapon="weapon_ak47"))
    first = fsm.ingest(snapshot("over", 1, completed=1))
    assert first is not None
    assert "knife" not in matching_reasons(first.ctx, RulesConfig(always_save_knife_or_zeus=False))
    fsm.ingest(snapshot("freezetime", completed=1))
    fsm.ingest(snapshot("live", completed=1, weapon="weapon_knife_karambit"))
    fsm.ingest(snapshot("live", 1, completed=1, weapon="weapon_knife_karambit"))
    second = fsm.ingest(snapshot("over", 1, completed=2, weapon="weapon_knife_karambit"))
    assert second is not None
    _, fsm = machine(rules=RulesConfig(min_round_kills=1))
    before = snapshot("live", weapon="weapon_awp")
    before["player"]["weapons"]["current"]["ammo_clip"] = 5
    before["player"]["weapons"]["awp"] = {"state": "holstered", "name": "weapon_awp", "ammo_clip": 5}
    fsm.ingest(before)
    after = snapshot("live", 1, weapon="weapon_knife_karambit")
    after["player"]["weapons"]["current"]["ammo_clip"] = None
    after["player"]["weapons"]["awp"] = {"state": "holstered", "name": "weapon_awp", "ammo_clip": 4}
    assert fsm.ingest(after) is None
    decision = fsm.ingest(snapshot("over", 1, completed=1, weapon="weapon_knife_karambit"))
    assert decision is not None
    assert decision.ctx.kill_weapons == ["weapon_awp"]
    assert decision.ctx.special_tags == set()


def test_ammo_delta_wins_over_post_kill_knife_switch():
    _, fsm = machine(rules=RulesConfig(min_round_kills=1))
    before = snapshot("live", weapon="weapon_awp")
    before["player"]["weapons"]["current"]["ammo_clip"] = 5
    before["player"]["weapons"]["awp"] = {"state": "holstered", "name": "weapon_awp", "ammo_clip": 5}
    fsm.ingest(before)
    after = snapshot("live", 1, weapon="weapon_knife_karambit")
    after["player"]["weapons"]["current"]["ammo_clip"] = None
    after["player"]["weapons"]["awp"] = {"state": "holstered", "name": "weapon_awp", "ammo_clip": 4}
    assert fsm.ingest(after) is None
    decision = fsm.ingest(snapshot("over", 1, completed=1, weapon="weapon_knife_karambit"))
    assert decision is not None
    assert decision.ctx.kill_weapons == ["weapon_awp"]
    assert decision.ctx.special_tags == set()


@pytest.mark.parametrize(("mode", "map_phase", "kills", "rules", "expected"), [
    ("wingman", "live", 2, RulesConfig(), True),
    ("wingman", "live", 1, RulesConfig(), False),
    ("scrimcomp2v2", "live", 2, RulesConfig(allowed_modes=("wingman",)), True),
    ("scrimcomp2v2", "live", 1, RulesConfig(allowed_modes=("wingman",)), False),
    ("scrimcomp5v5", "live", 3, RulesConfig(allowed_modes=("premier",)), True),
    ("custom", "live", 5, RulesConfig(), False),
    ("deathmatch", "live", 5, RulesConfig(), False),
    ("deathmatch", "live", 5, RulesConfig(allowed_modes=()), True),
    ("competitive", "warmup", 5, RulesConfig(), False),
    ("competitive", "warmup", 5, RulesConfig(ignore_warmup=False), True),
])
def test_round_rules(mode, map_phase, kills, rules, expected):
    _, fsm = machine(rules=rules)
    fsm.ingest(snapshot("live", mode=mode, map_phase=map_phase))
    fsm.ingest(snapshot("live", kills, mode=mode, map_phase=map_phase))
    assert (fsm.ingest(snapshot("over", kills, completed=1, mode=mode, map_phase=map_phase)) is not None) == expected


def test_fast_double_checks_any_adjacent_pair_inclusively_and_is_optional():
    rules = RulesConfig(min_round_kills=4, fast_double_kill_window_sec=2.5)
    ctx = RoundContext(map_mode="competitive", own_kills=3, kill_timestamps=[4.0, 20.0, 22.5])
    assert should_save(ctx, rules)
    assert not should_save(ctx, replace(rules, fast_double_kill_window_sec=0.0))
    assert not should_save(replace(ctx, kill_timestamps=[4.0, 20.0, 22.51]), rules)
    assert not should_save(replace(ctx, timing_uncertain=True), rules)


def test_mid_round_baseline_counts_existing_kills_but_not_their_timing():
    clock, fsm = machine(rules=RulesConfig(fast_double_kill_window_sec=2.5))
    fsm.ingest(snapshot("live", 2, 1, completed=5))
    clock.now = 0.5
    assert fsm.ingest(snapshot("over", 2, 1, completed=6)) is None
    clock.now = 1.0
    decision = fsm.ingest(snapshot("over", 3, 2, completed=6))
    assert decision is not None
    assert decision.ctx.timing_uncertain
    assert decision.ctx.round_started_at is None
    assert decision.ctx.kill_timestamps == [1.0]
    assert (decision.ctx.own_kills, decision.ctx.own_hs_kills, decision.ctx.round_num) == (3, 2, 6)


def test_mid_round_attach_already_qualified_waits_for_end():
    _, fsm = machine()
    assert fsm.ingest(snapshot("live", 3, 1, completed=5)) is None
    decision = fsm.ingest(snapshot("over", completed=6, player="teammate"))
    assert decision is not None and decision.delay == 2.5
    assert decision.ctx.timing_uncertain
    assert decision.ctx.own_kills == 3


def test_exact_overflow_threshold_is_relative_to_first_kill_and_saves_once():
    clock, fsm = machine()
    fsm.ingest(snapshot("live"))
    clock.now = 30.0
    fsm.ingest(snapshot("live", 1))
    clock.now = 45.0
    fsm.ingest(snapshot("live", 3))
    clock.now = 201.999
    assert fsm.ingest(snapshot("live", 3)) is None
    clock.now = 202.0
    emergency = fsm.ingest(snapshot("live", 3))
    assert emergency is not None
    assert emergency.delay == 0
    assert emergency.reason == "buffer_overflow"
    assert emergency.ctx.saved_for_round
    assert fsm.ingest(snapshot("over", 4, completed=1)) is None
    assert fsm.ingest(snapshot("freezetime", completed=1)) is None


def test_configured_save_tails_and_overflow_age_are_used():
    timing = TimingConfig(post_round_tail_sec=4.0, exit_frag_tail_sec=0.25, pre_kill_lead_sec=7.0)
    clock, fsm = machine(timing=timing, obs=ObsConfig(replay_buffer_seconds=100.0))
    fsm.ingest(snapshot("live"))
    fsm.ingest(snapshot("live", 2))
    assert fsm.ingest(snapshot("over", 2, completed=1)) is None
    late = fsm.ingest(snapshot("over", 3, completed=1))
    assert late is not None and late.delay == 0.25
    clock.now = 1.0
    assert fsm.ingest(snapshot("live", completed=1)) is None
    fsm.ingest(snapshot("live", 3, completed=1))
    normal = fsm.ingest(snapshot("over", 3, completed=2))
    assert normal is not None and normal.delay == 4.0
    clock.now = 10.0
    fsm.ingest(snapshot("live", completed=2))
    fsm.ingest(snapshot("live", 3, completed=2))
    clock.now = 99.999
    assert fsm.ingest(snapshot("live", 3, completed=2)) is None
    clock.now = 100.0
    emergency = fsm.ingest(snapshot("live", 3, completed=2))
    assert emergency is not None and emergency.delay == 0.0


def test_implausible_counter_does_not_pollute_round():
    _, fsm = machine()
    fsm.ingest(snapshot("live"))
    assert fsm.ingest(snapshot("live", 10 ** 30, 10 ** 30)) is None
    end = fsm.ingest(snapshot("over", 3, 2, completed=1))
    assert end is not None and (end.ctx.own_kills, end.ctx.own_hs_kills) == (3, 2)
