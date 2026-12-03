from sandbox_executor.flow import FlowContext, FlowStage, PipelineEngine, StageResult, StageStatus, pipeline


def test_pipeline_runs_stage5_after_approved(tmp_path, monkeypatch):
    ctx = FlowContext(repo_dir=str(tmp_path), intent_data={"slug": "appr", "goal": "Appr"}, auto_calibrate=True)
    review = StageResult(
        stage=FlowStage.REVIEW,
        status=StageStatus.APPROVED,
        payload={"consensus": {"approved": True, "iterations": 1}, "approved": True},
    )
    calibrate = StageResult(stage=FlowStage.CALIBRATE, status=StageStatus.SUCCESS)
    calibrate_calls = []

    def fake_review(context):
        context.stage_results["review"] = review
        return review

    def fake_calibrate(context):
        calibrate_calls.append(context)
        return calibrate

    monkeypatch.setattr(pipeline, "run_review_stage", fake_review)
    monkeypatch.setattr(pipeline, "run_calibrate_stage", fake_calibrate)
    engine = PipelineEngine(ctx, from_stage="review")
    engine.run()
    assert review.status == StageStatus.APPROVED
    assert len(calibrate_calls) == 1
    assert any("Pipeline finished at the merge boundary: review approved" in log for log in ctx.logs)
