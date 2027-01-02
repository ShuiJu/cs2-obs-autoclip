from dataclasses import replace

import pytest

from autoclip.config import ObsConfig, RulesConfig, TimingConfig
from autoclip.state_machine import RoundContext, RoundStateMachine, matching_reasons, should_save


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def machine(*, rules=None, timing=None, obs=None, mode="kills_window"):
    clock = Clock()
    return clock, RoundStateMachine(rules or RulesConfig(), timing or TimingConfig(), obs or ObsConfig(), clock, trim_mode=mode)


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


def test_manual_zero_kills_never_arm_or_leak_to_next_round():
    _, fsm = machine()
    assert fsm.mark_manual() == (False, None)
    fsm.ingest(snapshot("live"))
    assert fsm.mark_manual() == (True, None) and fsm.protection is None
    assert fsm.mark_manual() == (False, None)
    assert fsm.ingest(snapshot("over", completed=1)) is None
    assert fsm.ingest(snapshot("freezetime", completed=1)) is None
    fsm.ingest(snapshot("live", 1, completed=1))
    assert fsm.protection is None and fsm.ingest(snapshot("over", 1, completed=2)) is None


@pytest.mark.parametrize("mark", ["early", "after_kill", "over"])
def test_manual_one_kill_uses_same_trim_timing_and_single_reservation(mark):
    clock, fsm = machine()
    fsm.ingest(snapshot("live"))
    if mark == "early":
        assert fsm.mark_manual() == (True, None)
    clock.now = 10
    fsm.ingest(snapshot("live", 1, 1))
    if mark == "after_kill":
        assert fsm.mark_manual() == (True, None)
    if mark != "over":
        assert fsm.protection.reason == "buffer_overflow" and fsm.protection.earliest_at == 10
    clock.now = 20
    decision = fsm.ingest(snapshot("over", 1, 1, completed=1))
    if mark == "over":
        assert decision is None
        clock.now = 21
        accepted, decision = fsm.mark_manual()
        assert accepted and decision.delay == 1.5
    assert decision.reason == "round_end" and decision.ctx.kill_timestamps == [10]
    assert decision.ctx.rule_reasons == ["manual"] and fsm.protection is None
    assert fsm.seal(decision)
    assert fsm.mark_manual() == (False, None)
    assert fsm.ingest(snapshot("freezetime", completed=1)) is None


@pytest.mark.parametrize("phase", ["live", "over"])
def test_manual_and_automatic_rules_merge_once(phase):
    clock, fsm = machine()
    fsm.ingest(snapshot("live"))
    if phase == "live":
        assert fsm.mark_manual() == (True, None)
    clock.now = 1
    fsm.ingest(snapshot("live", 1))
    clock.now = 5
    fsm.ingest(snapshot("live", 5))
    decision = fsm.ingest(snapshot("over", 5, completed=1))
    if phase == "over":
        assert fsm.mark_manual() == (True, None)
    assert fsm.seal(decision) and set(decision.ctx.rule_reasons) == {"manual", "multi_kill"}
    assert "ACE" in decision.ctx.special_tags and fsm.protection is None
    assert fsm.ingest(snapshot("over", 5, completed=1)) is None
    assert fsm.mark_manual() == (False, None)


def test_manual_ignores_excluded_mode_warmup_and_menu_but_keeps_own_spectated_kill():
    for kwargs in ({"mode": "deathmatch"}, {"map_phase": "warmup"}):
        _, fsm = machine()
        fsm.ingest(snapshot("live", 1, **kwargs))
        assert fsm.mark_manual() == (False, None)
    _, fsm = machine()
    fsm.ingest(snapshot("live", 1))
    fsm.ingest({"player": {"activity": "menu"}})
    assert fsm.mark_manual() == (False, None)
    fsm.ingest(snapshot("live", 5, player="teammate"))
    assert fsm.mark_manual() == (True, None)
    assert fsm.protection.ctx.own_kills == 1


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
    assert ctx.kill_timestamps == [] and ctx.timing_uncertain
    event, = ctx.observations
    assert (event.since, event.observed_at, event.kills, event.headshots) == (2.0, 4.0, kills, 1)
    assert event.timing_confidence == "interval" and event.weapon_confidence == "unknown"
    assert ctx.special_tags == ({"5K", "ACE"} if kills == 5 else set())
    assert not ctx.saved_for_round  # reservation only, awaiting confirmation
    assert fsm.ingest(snapshot("over", kills, 1, completed=9)) is None


def test_completed_counter_without_new_round_phase_cannot_reset_live_stats():
    clock, fsm = machine()
    fsm.ingest(snapshot("live", completed=8))
    fsm.ingest(snapshot("live", 3, 1, completed=8))
    assert fsm.ingest({"map": {"round": 9}}) is None
    clock.now = 5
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
        assert not decision.ctx.kill_timestamps and decision.ctx.observations[0].kills == 3
        assert decision.ctx.special_tags == set()
    else:
        assert decision is None


@pytest.mark.parametrize(("provider", "player"), [("", ""), (None, None), (123, 123), ("123", 123), (True, True)])
def test_matching_ids_must_both_be_nonempty_strings(provider, player):
    _, fsm = machine()
    fsm.ingest(snapshot("live"))
    for phase in ("live", "over"):
        assert fsm.ingest(snapshot(phase, 5, 5, provider=provider, player=player)) is None


def test_exit_frag_and_boundary_preserve_same_context_and_action_tail():
    clock, fsm = machine()
    fsm.ingest(snapshot("live"))
    clock.now = 15.0
    fsm.ingest(snapshot("live", 2))
    clock.now = 20.0
    assert fsm.ingest(snapshot("over", 2, completed=1)) is None
    clock.now = 22.0
    late = fsm.ingest(snapshot("over", 3, 1, completed=1))
    assert late is not None
    assert (late.delay, late.reason, late.ctx.round_num) == (3.5, "exit_frag", 1)
    assert late.ctx.kill_timestamps == [22.0]
    assert not late.ctx.saved_for_round
    clock.now = 23.0
    fast = fsm.ingest(snapshot("freezetime", completed=1))
    assert fast is not None
    assert fast.ctx is late.ctx
    assert (fast.delay, fast.reason, fast.ctx.own_kills) == (2.5, "round_boundary", 3)
    assert fsm.ingest(snapshot("freezetime", completed=1)) is None
    fsm.ingest(snapshot("live", completed=1))
    fsm.ingest(snapshot("live", 3, completed=1))
    following = fsm.ingest(snapshot("over", 3, completed=2))
    assert following is not None
    assert following.ctx is not late.ctx
    assert following.ctx.round_num == 2


@pytest.mark.parametrize("boundary_at", [24.5, 25.0])
def test_late_4k_extends_same_reservation_until_action_tail(boundary_at):
    clock, fsm = machine()
    fsm.ingest(snapshot("live"))
    clock.now = 10.0
    fsm.ingest(snapshot("live", 3, 1))
    clock.now = 20.0
    normal = fsm.ingest(snapshot("over", 3, 1, completed=1))
    assert normal is not None and normal.delay == 2.5
    clock.now = 21.0
    extended = fsm.ingest(snapshot("over", 4, 2, completed=1))
    assert extended.ctx is normal.ctx and extended.delay == 3.5
    assert (normal.ctx.own_kills, normal.ctx.own_hs_kills) == (4, 2)
    assert normal.ctx.kill_timestamps == [21.0]
    clock.now = 24.5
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
    assert not decision.ctx.saved_for_round
    assert decision.ctx.round_num == 4
    assert decision.ctx.map_name == "de_mirage"
    assert decision.ctx.map_phase == "live"
    assert (decision.ctx.own_kills, decision.ctx.own_hs_kills) == (3, 1)


@pytest.mark.parametrize(("status", "completed"), [("intermission", 12), ("gameover", 24)])
def test_map_end_without_round_over_qualifies_and_preserves_display_number(status, completed):
    clock, fsm = machine()
    fsm.ingest(snapshot("live", completed=completed - 1))
    fsm.ingest(snapshot("live", 3, 1, completed=completed - 1))
    clock.now = 5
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
def test_special_tags_require_continuous_knife_or_taser_discharge(weapon, weapon_type, tag):
    clock, fsm = machine()
    for count in (0, 1):
        clock.now = count
        data = snapshot("live", count, weapon=weapon, weapon_type=weapon_type)
        if tag == "ZEUS":
            data["player"]["weapons"]["current"]["ammo_clip"] = 1 - count
        assert fsm.ingest(data) is None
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
    clock, fsm = machine(rules=RulesConfig(min_round_kills=1))
    before = snapshot("live", weapon="weapon_awp")
    before["player"]["weapons"]["current"]["ammo_clip"] = 5
    before["player"]["weapons"]["awp"] = {"state": "holstered", "name": "weapon_awp", "ammo_clip": 5}
    fsm.ingest(before)
    clock.now = 1
    after = snapshot("live", 1, weapon="weapon_knife_karambit")
    after["player"]["weapons"]["current"]["ammo_clip"] = None
    after["player"]["weapons"]["awp"] = {"state": "holstered", "name": "weapon_awp", "ammo_clip": 4}
    assert fsm.ingest(after) is None
    decision = fsm.ingest(snapshot("over", 1, completed=1, weapon="weapon_knife_karambit"))
    assert decision is not None
    assert decision.ctx.kill_weapons == ["weapon_awp"]
    assert decision.ctx.special_tags == set()


def test_ammo_delta_wins_over_post_kill_knife_switch():
    clock, fsm = machine(rules=RulesConfig(min_round_kills=1))
    before = snapshot("live", weapon="weapon_awp")
    before["player"]["weapons"]["current"]["ammo_clip"] = 5
    before["player"]["weapons"]["awp"] = {"state": "holstered", "name": "weapon_awp", "ammo_clip": 5}
    fsm.ingest(before)
    clock.now = 1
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
    clock, fsm = machine(rules=rules)
    for clock.now, count in [(0, 0), (4, 1), (20, 1), (21, 2), (22.5, 3)]:
        fsm.ingest(snapshot("live", count))
    ctx = fsm.ingest(snapshot("over", 3, completed=1)).ctx
    assert ctx.best_double_sec == 2.5 and ctx.rule_reasons == ["fast_double"]
    assert should_save(ctx, rules)
    assert not should_save(ctx, replace(rules, fast_double_kill_window_sec=0.0))
    assert not should_save(ctx, replace(rules, fast_double_kill_window_sec=2.49))
    assert not should_save(RoundContext(map_mode="competitive", own_kills=2, kill_timestamps=[1, 1]), rules)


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
    clock, fsm = machine()
    assert fsm.ingest(snapshot("live", 3, 1, completed=5)) is None
    clock.now = 5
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
    assert not emergency.ctx.saved_for_round
    assert fsm.ingest(snapshot("over", 4, completed=1)) is None
    assert fsm.ingest(snapshot("freezetime", completed=1)) is None


def test_configured_save_tails_and_overflow_age_are_used():
    timing = TimingConfig(post_round_tail_sec=4.0, exit_frag_tail_sec=0.25, pre_kill_lead_sec=7.0,
                          post_kill_tail_sec=0.2)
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


def test_closed_round_cannot_be_resurrected_after_over_or_freeze():
    _, fsm = machine()
    fsm.ingest(snapshot("live", completed=7))
    fsm.ingest(snapshot("live", 3, completed=7))
    end = fsm.ingest(snapshot("over", 3, completed=8))
    assert fsm.ingest(snapshot("live", 4, completed=7)) is None
    assert fsm.live_status()["current_phase"] == "over"
    assert fsm.ingest(snapshot("freezetime", completed=8)).ctx is end.ctx
    for phase in ("freezetime", "live"):
        fsm.ingest(snapshot(phase, completed=8))
        assert fsm.ingest(snapshot("over", 3, completed=8)) is None
        assert fsm.ingest(snapshot("live", 4, completed=7)) is None
        assert fsm.live_status()["current_phase"] == phase
        assert fsm.live_status()["current_kills"] == 0
    assert fsm.ingest(snapshot("over", 1, completed=9)) is None


def test_same_map_new_match_repins_provider_and_rejects_foreign_stats():
    _, fsm = machine()
    fsm.ingest(snapshot("live", 1, completed=23))
    fsm.ingest(snapshot("live", 5, completed=23, provider="B", player="B"))
    assert fsm.observation == "other" and fsm.live_status()["current_kills"] == 1
    fsm.ingest(snapshot("live", 5, completed=23, provider=None))
    assert fsm.observation == "unknown"
    assert fsm.ingest(snapshot("over", 1, completed=24, map_phase="gameover")) is None
    for phase in ("freezetime", "live"):
        fsm.ingest(snapshot(phase, provider="B", player="B"))
    assert fsm.observation == "own" and fsm.live_status()["current_round"] == 1
    fsm.ingest(snapshot("live", 3, 5, provider="B", player="B"))
    end = fsm.ingest(snapshot("over", 3, 2, completed=1, provider="B", player="B"))
    assert (end.ctx.round_num, end.ctx.own_kills, end.ctx.own_hs_kills) == (1, 3, 2)


def test_tail_is_capped_by_earliest_kill_even_when_third_kill_was_late():
    clock, fsm = machine(obs=ObsConfig(replay_buffer_seconds=30))
    fsm.ingest(snapshot("live"))
    fsm.ingest(snapshot("live", 1))
    clock.now = 21
    end = fsm.ingest(snapshot("over", 3, completed=1))
    assert (end.reason, end.delay, end.expires_at) == ("buffer_overflow", 1, 25)


@pytest.mark.parametrize("weapon", ["weapon_knife", "weapon_taser", "weapon_awp"])
def test_switch_without_discharge_is_only_a_candidate(weapon):
    clock, fsm = machine(rules=RulesConfig(min_round_kills=1))
    fsm.ingest(snapshot("live"))
    clock.now = 1
    fsm.ingest(snapshot("live", 1, weapon=weapon))
    ctx = fsm.ingest(snapshot("over", 1, completed=1)).ctx
    assert ctx.observations[0].weapon_confidence == "candidate"
    assert not ctx.special_tags and not should_save(ctx, RulesConfig())


@pytest.mark.parametrize("counts", [[(0, 0), (0.2, 3)], [(0, 0), (0.2, 1), (0.3, 3)],
                                     [(0, 0), (10, 1), (10.2, 2)]])
def test_fast_kills_use_interval_bounds_including_bursts(counts):
    clock, fsm = machine(rules=RulesConfig(min_round_kills=5, fast_double_kill_window_sec=1,
                                           fast_triple_kill_window_sec=2))
    for clock.now, count in counts:
        fsm.ingest(snapshot("live", count))
    result = fsm.ingest(snapshot("over", count, completed=1))
    if count == 3:
        assert result.ctx.rule_reasons == ["fast_double", "fast_triple"]
        assert result.ctx.best_triple_sec == clock.now
    else:
        assert result is None and fsm.protection is None


def test_adjacent_triple_and_headshot_streak_merge_without_changing_first_reasons():
    rules = RulesConfig(min_round_kills=5, fast_triple_kill_window_sec=2, headshot_streak_min=3,
                        perfect_headshot_min_kills=3)
    clock, fsm = machine(rules=rules)
    for clock.now, count in [(0, 0), (0.5, 1), (1, 2), (2, 3)]:
        assert fsm.ingest(snapshot("live", count, count)) is None
    assert fsm.protection is not None
    result = fsm.ingest(snapshot("over", 3, 3, completed=1))
    assert result.ctx.rule_reasons == ["fast_triple", "headshot_streak"]
    assert result.ctx.best_triple_sec == 2 and result.ctx.best_headshot_streak == 3
    assert matching_reasons(result.ctx, rules) == result.ctx.rule_reasons + ["perfect_headshot_round"]
    assert result.reason == "round_end" and result.delay == 3.5
    assert fsm.ingest(snapshot("over", 3, 3, completed=1)) is None


def test_perfect_round_requires_end_and_consistent_totals_not_a_streak():
    clock, fsm = machine(rules=RulesConfig(min_round_kills=5, headshot_streak_min=2,
                                           perfect_headshot_min_kills=2))
    fsm.ingest(snapshot("live"))
    clock.now = 1
    fsm.ingest(snapshot("live", 1, 3))
    clock.now = 2
    fsm.ingest(snapshot("live", 2, 2))
    assert fsm.protection is None
    ctx = fsm.ingest(snapshot("over", 2, 2, completed=1)).ctx
    assert ctx.rule_reasons == ["perfect_headshot_round"]
    assert ctx.best_headshot_streak == 0 and ctx.observations[0].headshots is None
    assert not should_save(ctx, RulesConfig())


@pytest.mark.parametrize("weapon,tag", [("weapon_awp", "AWP"), ("weapon_hegrenade", "UTILITY_USED")])
def test_weapon_evidence_requires_ammo_and_distinguishes_utility_use(weapon, tag):
    clock, fsm = machine(rules=RulesConfig(min_round_kills=2, awp_min_kills=2))
    for count in range(3):
        clock.now = count
        data = snapshot("live", count, weapon=weapon)
        data["player"]["weapons"]["current"]["ammo_clip"] = 3 - count
        fsm.ingest(data)
    ctx = fsm.ingest(snapshot("over", 2, completed=1)).ctx
    assert tag in ctx.special_tags
    assert ctx.awp_kills == (2 if tag == "AWP" else 0)
    assert ("awp_multi_kill" in ctx.rule_reasons) == (tag == "AWP")
    expected = "high" if tag == "AWP" else "candidate"
    assert all(o.weapon_confidence == expected for o in ctx.observations)
    assert not should_save(ctx, RulesConfig())


@pytest.mark.parametrize("initial,at_death,expected", [(100, 0, True), (0, 0, False), (100, 1, False)])
def test_post_death_requires_observed_death_before_counter_increase(initial, at_death, expected):
    clock, fsm = machine(rules=RulesConfig(save_post_death_kill=True))
    for clock.now, hp, kills in [(0, initial, 0), (1, 0, at_death), (2, 0, 1)]:
        packet = snapshot("live", kills)
        packet["player"]["state"]["health"] = hp
        fsm.ingest(packet)
    result = fsm.ingest(snapshot("over", 1, completed=1))
    assert bool(result) == expected
    if result:
        assert result.ctx.death_at == 1 and result.ctx.rule_reasons == ["post_death_kill"]


@pytest.mark.parametrize("mode,ace", [("casual", False), ("competitive", True), ("wingman", False)])
def test_five_kills_are_factual_ace_is_mode_inferred(mode, ace):
    _, fsm = machine()
    fsm.ingest(snapshot("live", mode=mode))
    ctx = fsm.ingest(snapshot("over", 5, completed=1, mode=mode)).ctx
    assert "5K" in ctx.special_tags and ("ACE" in ctx.special_tags) == ace


def test_spectator_and_foreign_map_packets_cannot_change_local_round():
    clock, fsm = machine()
    fsm.ingest(snapshot("live", 1))
    data = snapshot("live", 5)
    data["player"]["team"] = "SPECTATOR"
    fsm.ingest(data)
    fsm.ingest(snapshot("live", 5, name="de_nuke", player="B", provider="B"))
    clock.now = 1
    fsm.ingest(snapshot("live", 2, weapon="weapon_knife"))
    assert fsm.live_status()["current_map"] == "de_mirage"
    assert fsm.live_status()["current_kills"] == 2
    assert fsm.ingest(snapshot("over", 2, completed=1)) is None


def test_smart_batched_round_end_preserves_tail_without_inventing_an_event_time():
    clock, fsm = machine(mode="smart", timing=TimingConfig(post_round_tail_sec=1, post_kill_tail_sec=4))
    fsm.ingest(snapshot("live"))
    clock.now = 10
    result = fsm.ingest(snapshot("over", 3, 2, completed=1))
    assert result.delay == 4 and not result.ctx.kill_timestamps
    assert result.ctx.observations[0].timing_confidence == "interval"


@pytest.mark.parametrize("threshold,keep", [(3, True), (5, False)])
def test_late_non_headshot_revokes_only_perfect_round_reason(threshold, keep):
    clock, fsm = machine(rules=RulesConfig(min_round_kills=threshold, perfect_headshot_min_kills=2))
    fsm.ingest(snapshot("live"))
    clock.now = 1
    first = fsm.ingest(snapshot("over", 2, 2, completed=1))
    assert first.ctx.rule_reasons == ["perfect_headshot_round"]
    clock.now = 2
    updated = fsm.ingest(snapshot("over", 3, 2, completed=1))
    assert fsm.seal(updated) is keep
    assert updated.ctx.rule_reasons == (["multi_kill"] if keep else [])


def test_short_burst_counts_collateral_and_multi_bullet_spray():
    clock, fsm = machine(rules=RulesConfig(fast_double_kill_window_sec=0.5))
    for clock.now, count, ammo in [(0, 0, 5), (0.25, 2, 4), (0.55, 3, 2)]:
        data = snapshot("live", count, weapon="weapon_awp")
        data["player"]["weapons"]["current"]["ammo_clip"] = ammo
        fsm.ingest(data)
    ctx = fsm.ingest(snapshot("over", 3, completed=1)).ctx
    assert ctx.kill_timestamps == [0.25, 0.25, 0.55] and not ctx.timing_uncertain
    assert ctx.observations[0].timing_confidence == "interval"
    assert ctx.kill_weapons == ["weapon_awp"] * 3 and ctx.best_double_sec == 0.25


def test_spent_zeus_disappearing_on_switch_is_not_a_knife_kill():
    clock, fsm = machine()
    before = snapshot("live", weapon="weapon_taser")
    before["player"]["weapons"]["current"]["ammo_clip"] = 1
    fsm.ingest(before)
    clock.now = 0.1
    ctx = fsm.ingest(snapshot("over", 1, completed=1, weapon="weapon_knife")).ctx
    assert ctx.special_tags == {"ZEUS"}
