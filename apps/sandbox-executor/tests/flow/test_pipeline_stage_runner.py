from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus
from sandbox_executor.flow.pipeline import STAGE_RUNNER_KEY


def _engine_over(tmp_path, slug: str) -> PipelineEngine:
    context = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": slug, "goal": slug.upper()}, dry_run=True)
    return PipelineEngine(context)


def _success_result(stage: FlowStage, payload: dict | None = None) -> StageResult:
    return StageResult(stage=stage, status=StageStatus.SUCCESS, payload=payload if payload is not None else {})


def test_after_stage_records_the_context_agent_and_model_in_the_payload(tmp_path):
    engine = _engine_over(tmp_path, "rec")
    engine.context.agent = "runner-agent"
    engine.context.model = "runner-model"
    result = _success_result(FlowStage.PLAN)
    engine.after_stage(FlowStage.PLAN, result)
    recorded = engine.context.stage_results[FlowStage.PLAN.value]
    assert recorded.payload[STAGE_RUNNER_KEY] == {"agent": "runner-agent", "model": "runner-model"}


def test_a_step_down_before_recording_stores_the_replacement_model(tmp_path):
    engine = _engine_over(tmp_path, "step")
    engine.context.agent = "runner-agent"
    engine.context.model = "first-rung"
    result = _success_result(FlowStage.PLAN)
    engine.context.model = "replacement-rung"
    engine.after_stage(FlowStage.PLAN, result)
    recorded = engine.context.stage_results[FlowStage.PLAN.value]
    assert recorded.payload[STAGE_RUNNER_KEY]["model"] == "replacement-rung"


def test_the_record_survives_a_stage_result_and_context_round_trip(tmp_path):
    engine = _engine_over(tmp_path, "round")
    engine.context.agent = "runner-agent"
    engine.context.model = "runner-model"
    engine.after_stage(FlowStage.PLAN, _success_result(FlowStage.PLAN))
    restored_result = StageResult.from_dict(engine.context.stage_results[FlowStage.PLAN.value].to_dict())
    restored_context = FlowContext.from_dict(engine.context.to_dict())
    assert restored_result.payload[STAGE_RUNNER_KEY] == {"agent": "runner-agent", "model": "runner-model"}
    assert restored_context.stage_results[FlowStage.PLAN.value].payload[STAGE_RUNNER_KEY] == {
        "agent": "runner-agent",
        "model": "runner-model",
    }


def test_a_skipped_stage_carries_no_runner_record(tmp_path):
    engine = _engine_over(tmp_path, "skip")
    engine.context.agent = "runner-agent"
    engine.context.model = "runner-model"
    skipped = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SKIPPED, payload={"skipped_by_flag": True})
    engine.after_stage(FlowStage.CALIBRATE, skipped)
    recorded = engine.context.stage_results[FlowStage.CALIBRATE.value]
    assert STAGE_RUNNER_KEY not in recorded.payload


def test_an_existing_runner_record_is_kept(tmp_path):
    engine = _engine_over(tmp_path, "keep")
    engine.context.agent = "runner-agent"
    engine.context.model = "runner-model"
    own_record = {STAGE_RUNNER_KEY: {"agent": "own-agent", "model": "own-model"}}
    engine.after_stage(FlowStage.EXECUTE, _success_result(FlowStage.EXECUTE, payload=dict(own_record)))
    recorded = engine.context.stage_results[FlowStage.EXECUTE.value]
    assert recorded.payload[STAGE_RUNNER_KEY] == {"agent": "own-agent", "model": "own-model"}


def test_every_recorded_stage_has_its_own_record(tmp_path):
    engine = _engine_over(tmp_path, "each")
    engine.context.agent = "runner-agent"
    engine.context.model = "first-model"
    engine.after_stage(FlowStage.PLAN, _success_result(FlowStage.PLAN))
    engine.context.model = "second-model"
    engine.after_stage(FlowStage.EXECUTE, _success_result(FlowStage.EXECUTE))
    plan_record = engine.context.stage_results[FlowStage.PLAN.value].payload[STAGE_RUNNER_KEY]
    execute_record = engine.context.stage_results[FlowStage.EXECUTE.value].payload[STAGE_RUNNER_KEY]
    assert plan_record == {"agent": "runner-agent", "model": "first-model"}
    assert execute_record == {"agent": "runner-agent", "model": "second-model"}


def test_a_stage_result_without_the_key_still_loads_from_a_legacy_checkpoint_dict(tmp_path):
    legacy_result = {"stage": "plan", "status": "success", "payload": {"summary": "legacy"}}
    restored_result = StageResult.from_dict(legacy_result)
    assert restored_result.payload == {"summary": "legacy"}
    engine = _engine_over(tmp_path, "legacy")
    engine.context.stage_results[FlowStage.PLAN.value] = restored_result
    restored_context = FlowContext.from_dict(engine.context.to_dict())
    loaded = restored_context.stage_results[FlowStage.PLAN.value]
    assert STAGE_RUNNER_KEY not in loaded.payload
    assert loaded.payload == {"summary": "legacy"}
