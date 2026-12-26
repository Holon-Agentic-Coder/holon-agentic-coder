import math

import pytest
from sandbox_executor.budget_limits import minutes_text
from sandbox_executor.budgets import (
    _ACTIVE_STAGE_TIMER,
    DEFAULT_ENTROPY_BUDGET,
    DEFAULT_TURN_SECONDS,
    ENV_STAGE_BUDGET_MINUTES,
    ENV_STAGE_BUDGET_SECONDS,
    ENV_TURN_STALL,
    ENV_TURN_TIMEOUT,
    MAX_BUDGET_SECONDS,
    BudgetBreach,
    StageBudgets,
    StageTimer,
    active_stage_timer,
    format_stage_summary,
    load_budgets,
    resolve_entropy_budget,
    resolve_review_ci_wait_seconds,
    stage_budget_handdown_env,
)


class FakeClock:
    def __init__(self, start=100.0):
        self.now = start

    def __call__(self):
        return self.now


class TestBudgets:
    def test_defaults(self):
        budgets = load_budgets({})
        assert DEFAULT_TURN_SECONDS == 3600.0
        assert budgets.turn.turn_seconds == 3600
        assert budgets.turn.stall_seconds == 90
        assert budgets.stage_seconds("intent") == 600
        assert budgets.stage_seconds("plan") == 2100
        assert budgets.stage_seconds("execute") == 2700
        assert budgets.stage_seconds("review") == 7200
        assert budgets.stage_seconds("review_iteration") == 7200
        assert budgets.stage_seconds("calibrate") == 600

    def test_env_overrides(self):
        env = {
            ENV_TURN_TIMEOUT: "120",
            ENV_TURN_STALL: "30",
            ENV_STAGE_BUDGET_MINUTES["plan"]: "20",
            ENV_STAGE_BUDGET_MINUTES["review_iteration"]: "7.5",
        }
        budgets = load_budgets(env)
        assert budgets.turn.turn_seconds == 120
        assert budgets.turn.stall_seconds == 30
        assert budgets.stage_seconds("plan") == 1200
        assert budgets.stage_seconds("review_iteration") == 450
        assert budgets.stage_seconds("execute") == 2700

    def test_stage_seconds_override_wins(self):
        budgets = load_budgets({ENV_STAGE_BUDGET_SECONDS: "45", ENV_STAGE_BUDGET_MINUTES["plan"]: "20"})
        assert budgets.stage_seconds("plan") == 45

    @pytest.mark.parametrize("raw", ("abc", "-5", "0", "nan", "inf", ""))
    def test_invalid_values_keep_defaults(self, raw, caplog):
        with caplog.at_level("ERROR", logger="sandbox_executor.budgets"):
            budgets = load_budgets({ENV_TURN_TIMEOUT: raw, ENV_STAGE_BUDGET_MINUTES["execute"]: raw})
        assert caplog.records == []
        assert budgets.turn.turn_seconds == 3600
        assert budgets.stage_seconds("execute") == 2700

    @pytest.mark.parametrize(
        "env",
        [
            {ENV_STAGE_BUDGET_MINUTES["plan"]: "1e308"},
            {ENV_STAGE_BUDGET_MINUTES["plan"]: str(MAX_BUDGET_SECONDS / 60 + 1)},
            {ENV_TURN_TIMEOUT: "1e308"},
            {ENV_STAGE_BUDGET_SECONDS: str(MAX_BUDGET_SECONDS + 1)},
        ],
    )
    def test_values_above_the_bound_keep_defaults_after_conversion(self, env, caplog):
        with caplog.at_level("WARNING", logger="sandbox_executor.budgets"):
            budgets = load_budgets(env)
        assert caplog.records
        message = caplog.records[0].getMessage()
        assert next(iter(env)) in message
        assert next(iter(env.values())) not in message
        assert budgets.stage_seconds("plan") == 2100
        assert budgets.turn.turn_seconds == 3600
        timer = StageTimer("plan", budgets.stage_seconds("plan"), clock=FakeClock())
        assert stage_budget_handdown_env(timer) == {ENV_STAGE_BUDGET_SECONDS: "2040"}

    def test_max_budget_seconds_boundary_is_accepted(self):
        plan = ENV_STAGE_BUDGET_MINUTES["plan"]
        assert load_budgets({plan: str(MAX_BUDGET_SECONDS / 60)}).stage_seconds("plan") == MAX_BUDGET_SECONDS

    def test_invalid_value_logs_a_warning(self, caplog):
        with caplog.at_level("WARNING", logger="sandbox_executor.budgets"):
            load_budgets({ENV_TURN_TIMEOUT: "soon"})
        assert caplog.records
        assert ENV_TURN_TIMEOUT in caplog.records[0].getMessage()

    @pytest.mark.parametrize("raw", ("abc", "0", "-3", "inf"))
    def test_invalid_stage_override_warning_names_the_real_fallback(self, raw, caplog):
        with caplog.at_level("WARNING", logger="sandbox_executor.budgets"):
            budgets = load_budgets({ENV_STAGE_BUDGET_SECONDS: raw})
        assert caplog.records
        message = caplog.records[0].getMessage()
        assert budgets.stage_override_seconds is None
        assert budgets.stage_seconds("execute") == 2700
        assert "-1.0" not in message
        assert "per-stage budgets apply" in message

    def test_zero_stall_disables_stall_detection(self):
        assert load_budgets({ENV_TURN_STALL: "0"}).turn.stall_seconds == 0

    def test_unknown_stage(self):
        with pytest.raises(KeyError):
            StageBudgets().for_stage("deploy")

    def test_summary_format_matches_the_documented_example(self):
        assert format_stage_summary("plan", "ok", 246, 2100) == "plan: ok (4.1 min / 35 min)"
        assert format_stage_summary("review", "failed", 0, 450) == "review: failed (0.0 min / 7.5 min)"

    def test_format_minutes_never_rounds_a_sub_minute_budget_to_zero(self):
        assert minutes_text(2100) == "35"
        assert minutes_text(450) == "7.5"
        assert minutes_text(20) == "0.3"

    def test_stage_timer_arithmetic(self):
        clock = FakeClock()
        timer = StageTimer("execute", 60, clock=clock)
        clock.now += 15
        assert timer.elapsed() == 15
        assert timer.remaining() == 45
        assert not timer.breached()
        clock.now += 50
        assert timer.breached()
        assert timer.remaining() == 0
        breach = timer.breach()
        assert isinstance(breach, BudgetBreach)
        assert (breach.stage, breach.budget_name, breach.budget_seconds) == ("execute", "stage", 60)
        assert timer.stop() == 65
        clock.now += 100
        assert timer.elapsed() == 65
        summary = format_stage_summary(timer.stage, "failed", timer.elapsed(), timer.budget_seconds)
        assert summary == "execute: failed (1.1 min / 1 min)"


class TestStageBudgetHanddown:
    def test_no_active_timer_hands_down_nothing(self):
        assert _ACTIVE_STAGE_TIMER.get() is None
        assert stage_budget_handdown_env() == {}

    def test_non_finite_timer_hands_down_nothing(self, caplog):
        with caplog.at_level("WARNING", logger="sandbox_executor.budgets"):
            assert stage_budget_handdown_env(StageTimer("plan", float("inf"), clock=FakeClock())) == {}
        assert caplog.records

    def test_active_timer_hands_down_remaining_minus_margin_floored(self):
        clock = FakeClock()
        timer = StageTimer("execute", 2700, clock=clock)
        with active_stage_timer(timer):
            assert _ACTIVE_STAGE_TIMER.get() is timer
            clock.now += 600.4
            assert stage_budget_handdown_env() == {ENV_STAGE_BUDGET_SECONDS: "2039"}
            inner = StageTimer("plan", 100, clock=clock)
            with active_stage_timer(inner):
                assert stage_budget_handdown_env() == {ENV_STAGE_BUDGET_SECONDS: "90"}
            assert _ACTIVE_STAGE_TIMER.get() is timer
            clock.now += 5000
            assert stage_budget_handdown_env() == {ENV_STAGE_BUDGET_SECONDS: "1"}
        assert _ACTIVE_STAGE_TIMER.get() is None

    def test_handed_down_value_is_the_container_ceiling(self):
        clock = FakeClock()
        timer = StageTimer("plan", 2100, clock=clock)
        clock.now += 100
        env = stage_budget_handdown_env(timer)
        assert load_budgets(env).stage_seconds("plan") == 1940


@pytest.mark.parametrize(
    ("plan_row", "intent_row", "expected"),
    [
        ({"entropy_budget": 16.0}, {"entropy_budget": 5.0}, 16.0),
        ({}, {"entropy_budget": 16}, 16.0),
        ({}, {"entropy_budget": "7.5"}, 7.5),
        (None, None, DEFAULT_ENTROPY_BUDGET),
        ({}, {}, DEFAULT_ENTROPY_BUDGET),
        ({"entropy_budget": 0}, {"entropy_budget": 9.0}, 0.0),
    ],
)
def test_resolve_entropy_budget_order(plan_row, intent_row, expected):
    assert resolve_entropy_budget(plan_row, intent_row) == expected


@pytest.mark.parametrize("bad", [None, "lots", math.nan, math.inf, -1.0, True, [], {}])
def test_resolve_entropy_budget_invalid_values_fall_through(bad):
    assert resolve_entropy_budget({"entropy_budget": bad}, {"entropy_budget": 12.0}) == 12.0
    assert resolve_entropy_budget({"entropy_budget": bad}, {"entropy_budget": bad}) == DEFAULT_ENTROPY_BUDGET


def test_default_entropy_budget_is_the_single_shared_constant():
    from sandbox_executor import decomposition_rule
    from sandbox_executor.entrypoint import planner

    assert DEFAULT_ENTROPY_BUDGET == 15.0
    assert decomposition_rule.DEFAULT_ENTROPY_BUDGET is DEFAULT_ENTROPY_BUDGET
    assert planner.resolve_entropy_budget is resolve_entropy_budget
    assert decomposition_rule.resolve_entropy_budget is resolve_entropy_budget


def test_replan_and_depth_bounds_are_pinned_to_the_documented_values():
    from sandbox_executor.budgets import ENV_REPLAN_FEEDBACK, MAX_REPLAN_ATTEMPTS, MAX_SUB_INTENT_DEPTH

    assert MAX_REPLAN_ATTEMPTS == 2
    assert MAX_SUB_INTENT_DEPTH == 2
    assert ENV_REPLAN_FEEDBACK == "HOLON_REPLAN_FEEDBACK"


_SENTINELS = ("unlimited", "UNLIMITED", " UnLimited ", "\tunlimited\n")


@pytest.mark.parametrize("raw", _SENTINELS)
@pytest.mark.parametrize("stage", sorted(ENV_STAGE_BUDGET_MINUTES))
def test_each_stage_variable_accepts_the_sentinel(stage, raw, caplog):
    with caplog.at_level("WARNING", logger="sandbox_executor.budgets"):
        budgets = load_budgets({ENV_STAGE_BUDGET_MINUTES[stage]: raw})
    assert budgets.stage_seconds(stage) is None
    assert budgets.stages.for_stage(stage) is None
    assert budgets.unlimited_stages() == [stage]
    others = [name for name in ENV_STAGE_BUDGET_MINUTES if name != stage]
    assert all(budgets.stage_seconds(name) == StageBudgets().for_stage(name) for name in others)
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert ENV_STAGE_BUDGET_MINUTES[stage] in caplog.records[0].getMessage()


@pytest.mark.parametrize("raw", _SENTINELS)
def test_the_stage_override_sentinel_makes_every_stage_unlimited(raw):
    budgets = load_budgets({ENV_STAGE_BUDGET_SECONDS: raw, ENV_STAGE_BUDGET_MINUTES["execute"]: "30"})
    assert budgets.stage_override_unlimited
    assert budgets.stage_override_seconds is None
    assert all(budgets.stage_seconds(name) is None for name in ENV_STAGE_BUDGET_MINUTES)
    assert budgets.stage_seconds("review") is None


@pytest.mark.parametrize("raw", _SENTINELS)
def test_the_turn_timeout_accepts_the_sentinel(raw):
    budgets = load_budgets({ENV_TURN_TIMEOUT: raw})
    assert budgets.turn.turn_seconds is None
    assert budgets.turn.stall_seconds == 90
    assert budgets.stage_seconds("execute") == 2700


def test_unset_and_blank_still_mean_the_default():
    for env in ({}, {ENV_STAGE_BUDGET_MINUTES["execute"]: "  ", ENV_TURN_TIMEOUT: ""}):
        budgets = load_budgets(env)
        assert budgets.stage_seconds("execute") == 2700
        assert budgets.turn.turn_seconds == DEFAULT_TURN_SECONDS
        assert not budgets.stage_override_unlimited


@pytest.mark.parametrize("raw", ["inf", "-inf", "nan", "Infinity", "unlimit", "none"])
def test_infinite_and_near_miss_values_still_keep_the_default(raw, caplog):
    env = {ENV_STAGE_BUDGET_MINUTES["execute"]: raw, ENV_TURN_TIMEOUT: raw, ENV_STAGE_BUDGET_SECONDS: raw}
    with caplog.at_level("WARNING", logger="sandbox_executor.budgets"):
        budgets = load_budgets(env)
    assert budgets.stage_seconds("execute") == 2700
    assert budgets.turn.turn_seconds == DEFAULT_TURN_SECONDS
    assert not budgets.stage_override_unlimited
    assert len(caplog.records) == 3
    assert all(raw not in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("variable", [ENV_TURN_STALL, "HOLON_REVIEW_CI_WAIT_SECONDS"])
def test_stall_and_ci_wait_reject_the_sentinel(variable, caplog):
    with caplog.at_level("WARNING", logger="sandbox_executor.budgets"):
        budgets = load_budgets({variable: "unlimited"})
        ci_wait = resolve_review_ci_wait_seconds({variable: "unlimited"})
    assert budgets.turn.stall_seconds == 90
    assert ci_wait == 1800
    assert any("not a number" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(("override", "expected"), [(45.0, 45.0), (0.0, 0.0), (None, 900.0)])
def test_an_explicit_ci_wait_override_wins_over_the_environment(override, expected):
    env = {"HOLON_REVIEW_CI_WAIT_SECONDS": "900"}
    assert resolve_review_ci_wait_seconds(env, override) == expected


def test_an_unlimited_stage_timer_never_breaches():
    clock = FakeClock()
    timer = StageTimer("execute", None, clock=clock)
    clock.now += MAX_BUDGET_SECONDS + 1
    assert timer.unlimited
    assert not timer.breached()
    assert timer.remaining() is None
    assert timer.has_time_left()
    assert timer.remaining_capped(30) == 30


def test_a_finite_stage_timer_caps_and_runs_out():
    clock = FakeClock()
    timer = StageTimer("execute", 60, clock=clock)
    clock.now += 15
    assert timer.remaining_capped(30) == 30
    clock.now += 30
    assert timer.remaining_capped(30) == 15
    assert timer.has_time_left()
    clock.now += 20
    assert not timer.has_time_left()
    assert timer.remaining_capped(30) == 0


def test_the_summary_line_shows_unlimited():
    assert format_stage_summary("execute", "ok", 73.2 * 60, None) == "execute: ok (73.2 min / unlimited)"
    clock = FakeClock()
    timer = StageTimer("execute", None, clock=clock)
    clock.now += 73.2 * 60
    summary = format_stage_summary(timer.stage, "ok", timer.elapsed(), timer.budget_seconds)
    assert summary == "execute: ok (73.2 min / unlimited)"


def test_an_unlimited_timer_hands_down_the_sentinel_and_the_container_honours_it():
    clock = FakeClock()
    timer = StageTimer("execute", None, clock=clock)
    clock.now += 10 * 24 * 3600
    with active_stage_timer(timer):
        env = stage_budget_handdown_env()
    assert env == {ENV_STAGE_BUDGET_SECONDS: "unlimited"}
    container = load_budgets(env)
    assert all(container.stage_seconds(name) is None for name in ENV_STAGE_BUDGET_MINUTES)


def _error_records(caplog):
    return [record for record in caplog.records if record.levelname == "ERROR"]


def test_every_limit_disabled_logs_one_error(caplog):
    env = {ENV_TURN_TIMEOUT: "unlimited", ENV_TURN_STALL: "0", ENV_STAGE_BUDGET_MINUTES["execute"]: "unlimited"}
    with caplog.at_level("WARNING", logger="sandbox_executor.budgets"):
        load_budgets(env)
    errors = _error_records(caplog)
    assert len(errors) == 1
    assert "execute" in errors[0].getMessage()
    assert "hung agent" in errors[0].getMessage()


@pytest.mark.parametrize(
    "env",
    [
        {ENV_TURN_TIMEOUT: "unlimited", ENV_TURN_STALL: "90", ENV_STAGE_BUDGET_MINUTES["execute"]: "unlimited"},
        {ENV_TURN_TIMEOUT: "3600", ENV_TURN_STALL: "0", ENV_STAGE_BUDGET_MINUTES["execute"]: "unlimited"},
        {ENV_TURN_TIMEOUT: "unlimited", ENV_TURN_STALL: "0"},
    ],
)
def test_a_remaining_limit_logs_no_error_but_still_warns(env, caplog):
    with caplog.at_level("WARNING", logger="sandbox_executor.budgets"):
        load_budgets(env)
    assert _error_records(caplog) == []
    assert any(record.levelname == "WARNING" for record in caplog.records)


def test_load_budgets_scales_default_stall_for_long_thinking_models():
    assert load_budgets({}).turn.stall_seconds == 90.0
    assert load_budgets({"HOLON_MODEL": "gemini-4-neon"}).turn.stall_seconds == 300.0
    assert load_budgets({"HOLON_AGENT": "antigravity"}).turn.stall_seconds == 300.0
    assert load_budgets({"HOLON_MODEL": "gemini-4-neon", ENV_TURN_TIMEOUT: "150"}).turn.stall_seconds == 150.0


@pytest.mark.parametrize(("raw", "expected"), [("45", 45.0), ("0", 0.0), ("900", 900.0)])
def test_explicit_stall_override_wins_for_long_thinking_models(raw, expected):
    budgets = load_budgets({"HOLON_MODEL": "gemini-4-neon", ENV_TURN_STALL: raw})
    assert budgets.turn.stall_seconds == expected


def test_invalid_stall_falls_back_to_scaled_default_for_long_thinking_models(caplog):
    with caplog.at_level("WARNING", logger="sandbox_executor.budgets"):
        budgets = load_budgets({"HOLON_MODEL": "gemini-4-neon", ENV_TURN_STALL: "invalid"})
    assert budgets.turn.stall_seconds == 300.0
    assert any(ENV_TURN_STALL in record.getMessage() for record in caplog.records)


def test_describe_budgets_logs_scaled_stall_value():
    from sandbox_executor.budgets import describe_budgets

    budgets = load_budgets({"HOLON_MODEL": "gemini-4-neon"})
    lines = describe_budgets(budgets)
    assert "stall=300s" in lines[0]


def test_stall_breach_describe_names_stall_budget_and_env_var():
    stall_msg = BudgetBreach("plan", "stall", 90, 95).describe()
    assert "plan" in stall_msg
    assert "stall budget" in stall_msg
    assert "90 s" in stall_msg
    assert "95.0 s" in stall_msg
    assert ENV_TURN_STALL in stall_msg

    turn_msg = BudgetBreach("plan", "turn", 3600, 3601).describe()
    stage_msg = BudgetBreach("plan", "stage", 2100, 2101).describe()
    assert ENV_TURN_STALL not in turn_msg
    assert ENV_TURN_STALL not in stage_msg


@pytest.mark.parametrize("agent_id", ["antigravity", "antigravity-agent", "codex", "  AntiGravity-Agent  "])
def test_load_budgets_scales_default_stall_for_long_thinking_agent_id(agent_id):
    assert load_budgets({"HOLON_AGENT_ID": agent_id}).turn.stall_seconds == 300.0


@pytest.mark.parametrize("agent_id", ["claude", "pi", ""])
def test_load_budgets_keeps_base_stall_for_non_long_thinking_agent_id(agent_id):
    assert load_budgets({"HOLON_AGENT_ID": agent_id}).turn.stall_seconds == 90.0


@pytest.mark.parametrize(("raw", "expected"), [("45", 45.0), ("0", 0.0), ("900", 900.0)])
def test_explicit_stall_override_wins_for_long_thinking_agent_id(raw, expected):
    budgets = load_budgets({"HOLON_AGENT_ID": "antigravity", ENV_TURN_STALL: raw})
    assert budgets.turn.stall_seconds == expected


def test_turn_timeout_clamps_scaled_stall_for_long_thinking_agent_id():
    budgets = load_budgets({"HOLON_AGENT_ID": "antigravity", ENV_TURN_TIMEOUT: "150"})
    assert budgets.turn.stall_seconds == 150.0


def test_rate_limit_wait_span_is_credited_once_and_recorded():
    clock = FakeClock()
    timer = StageTimer("plan", 600, clock=clock)
    clock.now += 10
    with timer.crediting_rate_limit_wait():
        clock.now += 30
    assert timer.elapsed() == 10
    assert timer.rate_limit_wait_seconds == 30


def test_concurrent_rate_limit_wait_spans_are_merged():
    clock = FakeClock()
    timer = StageTimer("plan", 600, clock=clock)
    outer_wait = timer.crediting_rate_limit_wait()
    outer_wait.__enter__()
    clock.now += 5
    with timer.crediting_rate_limit_wait():
        clock.now += 20
    clock.now += 5
    outer_wait.__exit__(None, None, None)
    assert timer.rate_limit_wait_seconds == 30
    assert timer.elapsed() == 0


def test_credit_is_netted_against_a_rate_limit_wait_inside_it():
    clock = FakeClock()
    timer = StageTimer("plan", 600, clock=clock)
    clock.now += 10
    with timer.crediting_rate_limit_wait():
        clock.now += 30
    clock.now += 20
    assert timer.credit(60) == 30
    assert timer.elapsed() == 0
    assert StageTimer("plan", 600, clock=clock).credit(12) == 12


def test_credit_landing_during_an_open_rate_limit_wait_is_not_counted_twice():
    clock = FakeClock()
    timer = StageTimer("plan", 600, clock=clock)
    clock.now += 10
    open_wait = timer.crediting_rate_limit_wait()
    open_wait.__enter__()
    clock.now += 30
    assert timer.credit(40) == 40
    clock.now += 20
    open_wait.__exit__(None, None, None)
    clock.now += 5
    assert timer.rate_limit_wait_seconds == 50
    assert timer.elapsed() == 5


@pytest.mark.parametrize(
    ("credits", "expected_credited"),
    [
        pytest.param([(30, 0), (20, 0)], [30, 0], id="nested"),
        pytest.param([(30, 0), (20, 20)], [30, 20], id="touching"),
        pytest.param([(10, 0), (10, 40)], [10, 10], id="disjoint"),
        pytest.param([(10, 0), (20, 5)], [10, 10], id="overlapping"),
    ],
)
def test_each_second_is_credited_once_whatever_the_order_of_credits(credits, expected_credited):
    clock = FakeClock()
    timer = StageTimer("review", 600, clock=clock)
    clock.now += 100
    credited = []
    for seconds, advance_before in credits:
        clock.now += advance_before
        credited.append(timer.credit(seconds))
    assert credited == expected_credited
    assert timer.credited_seconds == sum(expected_credited)
    assert timer.elapsed() == clock.now - 100 - sum(expected_credited)


def test_a_credit_after_stop_leaves_the_frozen_elapsed_time_unchanged():
    clock = FakeClock()
    timer = StageTimer("plan", 600, clock=clock)
    clock.now += 50
    assert timer.stop() == 50
    clock.now += 40
    assert timer.credit(30) == 0
    with timer.crediting_rate_limit_wait():
        clock.now += 10
    assert timer.elapsed() == 50


def test_a_credit_spanning_stop_credits_only_the_part_before_stop():
    clock = FakeClock()
    timer = StageTimer("plan", 600, clock=clock)
    clock.now += 50
    timer.stop()
    clock.now += 10
    assert timer.credit(30) == 20
    assert timer.elapsed() == 30


def test_a_running_outside_budget_wait_is_kept_out_of_the_elapsed_time_and_credited_once():
    clock = FakeClock()
    timer = StageTimer("review", 600, clock=clock)
    clock.now += 10
    with timer.marking_running_outside_budget_wait(), timer.marking_running_outside_budget_wait():
        clock.now += 200
        assert timer.elapsed() == 10
        assert timer.remaining() == 590
        timer.credit(150)
        clock.now += 50
        assert timer.elapsed() == 10
    assert timer.credit(250) == 100
    clock.now += 5
    assert timer.elapsed() == 15


def test_an_excluded_outside_budget_wait_reports_only_the_newly_credited_seconds():
    clock = FakeClock()
    timer = StageTimer("pr_publish", 600, clock=clock)
    clock.now += 10
    with timer.excluding_outside_budget_wait() as excluded:
        clock.now += 20
        with timer.crediting_rate_limit_wait():
            clock.now += 30
        clock.now += 40
    assert excluded.credited_seconds == 60
    assert timer.rate_limit_wait_seconds == 30
    assert timer.credited_seconds == 90
    assert timer.elapsed() == 10
