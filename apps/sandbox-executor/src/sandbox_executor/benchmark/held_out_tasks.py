from __future__ import annotations

from sandbox_executor.benchmark.pass_at_1 import OPEN_DEFECT, REGRESSION, BenchmarkTask

PLANNING = "planning"
CALIBRATION = "calibration"
REVIEW = "review"
SAFETY = "safety"
FLOW = "flow"
DOMAINS = (PLANNING, CALIBRATION, REVIEW, SAFETY, FLOW)
DEFECT_PROVENANCE_PREFIX = "defect: "

RegressionLabel = tuple[str, str, str, str]
OpenDefectLabel = tuple[str, str, str]


def regression(label: RegressionLabel, prompt: str, expected: str) -> BenchmarkTask:
    task_id, domain, difficulty, provenance = label
    return BenchmarkTask(task_id, prompt, expected, provenance, difficulty, domain, REGRESSION)


def open_defect(label: OpenDefectLabel, defect: str, prompt: str, expected: str) -> BenchmarkTask:
    task_id, domain, difficulty = label
    return BenchmarkTask(task_id, prompt, expected, DEFECT_PROVENANCE_PREFIX + defect, difficulty, domain, OPEN_DEFECT)


HELD_OUT_TASKS: tuple[BenchmarkTask, ...] = (
    regression(
        ("budgets-describe-unlimited-and-zero", PLANNING, "hard", "#225 481159979"),
        "Describe stage budgets when execute is unlimited, plan is zero and the stall timeout is zero.",
        (
            "budgets turn=3600s stall=0s intent=10min plan=35min execute=unlimited review_iteration=120min "
            "calibration=10min"
        ),
    ),
    regression(
        ("calibration-dual-ev-no-rows", CALIBRATION, "easy", "#149 c554e8ef4"),
        "Compute the dual EV outcome of an execution with no ledger rows.",
        "7.5,7.5,0.0",
    ),
    regression(
        ("calibration-entropy-budget-rejects-bool", CALIBRATION, "medium", "#97 fbd3b35e4"),
        "Resolve the entropy budget when the plan budget is a boolean or negative and the intent's is text or NaN.",
        "12.0,15.0",
    ),
    regression(
        ("calibration-matching-record", CALIBRATION, "hard", "#149 c554e8ef4"),
        "Decide which ledger rows count as the calibrated execution's delivery record.",
        "True,False,True,False",
    ),
    regression(
        ("decomposition-row-rejects-stray-sub-intents", PLANNING, "easy", "#158 14886b853"),
        "Read a plan row that records an execute decision yet carries sub-intents.",
        "InvalidPlanDecisionError: a plan row recording 'execute' must not carry sub_intents",
    ),
    regression(
        ("decomposition-sub-intents-skip-placeholders", PLANNING, "hard", "#97 fbd3b35e4"),
        "Parse a sub-intent list with placeholders, a rule, a duplicate item and a fenced item.",
        "add-the-parser|Add the parser\n- nested detail;add-the-parser-2|Add the parser",
    ),
    regression(
        ("ev-negative-high-cost", PLANNING, "easy", "#468 1ecfcee68"),
        "Compute rounded_plan_ev for a high-cost, high-entropy plan with ev_lambda=0.3 and ev_mu=0.5.",
        "-5.1000",
    ),
    regression(
        ("ev-positive-nominal", PLANNING, "easy", "#468 1ecfcee68"),
        "Compute rounded_plan_ev for a nominal positive-EV plan with ev_lambda=0.3 and ev_mu=0.5.",
        "48.4100",
    ),
    regression(
        ("flow-appended-list-union", FLOW, "hard", "#283 ce2c4c7a4"),
        "Merge two sides that each append to a Python list, and refuse two sides that set the same dict key.",
        "\"X = [\\n    'a',\\n    'c',\\n    'b',\\n]\\n\"|None",
    ),
    regression(
        ("flow-chain-too-long", FLOW, "hard", "#166 0528a6342"),
        "Check whether a very long intent branch still leaves room for the plan and execution segments.",
        (
            "RefTooLongError: ref too long: the branch name measures 272 characters with the 'refs/heads/' "
            "prefix and the '/calibrated' suffix, over the limit of 255; the segment that cannot be shortened "
            "is 'intent'"
        ),
    ),
    regression(
        ("flow-cooldown-ttl-parse", FLOW, "hard", "#456 27b4197e7"),
        "Read the provider cooldown length from five quota and rate-limit messages at a fixed time.",
        "120.0,3600.0,15.0,1800.0,300.0",
    ),
    regression(
        ("flow-metadata-path", FLOW, "easy", "#85 d83df4052"),
        "Tell flow metadata paths from code paths, including a rename into metadata.",
        "True,True,False,True,False",
    ),
    regression(
        ("flow-outage-connectivity", FLOW, "medium", "#320 0cd63e0ea"),
        "Name the connectivity reason of four readiness probe results and describe an outage length.",
        (
            "DNS resolution failure|probe finished with no output|None|None#Connectivity outage lasted 1h 2m "
            "5s; gave up after 60 minutes of waiting."
        ),
    ),
    regression(
        ("flow-own-execution-notes", FLOW, "medium", "#471 2cf1735b0"),
        "Find the execution notes a flow branch owns and the pathspec the resolver stages.",
        "['executions/E-3-c.md', None, None]|['--', 'executions/E-3-c.md']",
    ),
    regression(
        ("flow-root-intent-slug", FLOW, "medium", "#206 cac463b98"),
        "Derive a root intent slug from a goal title and truncate a long derived slug at a word boundary.",
        "grow-hac-held-out-benchmark-30,grow-the-held-out-benchmark-to",
    ),
    regression(
        ("flow-stage-id-model-code", FLOW, "medium", "#206 cac463b98"),
        "Build a plan stage id, a provider-prefixed model code and a distinct id when the first two are taken.",
        "P-1796369734-CLA-CO5.5,G5.1CM,P-1-CLA-CO5.5-3",
    ),
    regression(
        ("flow-test-pass-rate-validation", FLOW, "easy", "#95 b3e27276f"),
        "Validate recorded test pass rates of several types and ranges.",
        "None,1.0,0.5,None,None,None",
    ),
    regression(
        ("intent-assumptions-required", PLANNING, "easy", "#438 e2e4e6c0f"),
        "Check an intent that states no assumptions.",
        "intent must declare a non-empty 'assumptions' list",
    ),
    regression(
        ("intent-scope-shape-violations", PLANNING, "medium", "#363 cde6ea401"),
        "Check intent scope entries for a directory, a glob and a new file.",
        (
            "scope entry 'src/' ends in a slash: list each file on its own; a directory or glob widens the "
            "touch set and blocks every other flow at Stage 3 admission||scope entry 'src/*.py' contains a "
            "glob character: list each file on its own; a directory or glob widens the touch set and blocks "
            "every other flow at Stage 3 admission"
        ),
    ),
    regression(
        ("plan-artifact-own-files", PLANNING, "medium", "#461 2ce240aca"),
        "Decide which plan and calibration files an execution branch owns.",
        "True,True,False",
    ),
    regression(
        ("plan-paths-calibration-report-path-shapes", PLANNING, "medium", "#206 cac463b98"),
        "Recognise calibration report paths among nested, legacy, docs and flat plan paths.",
        "True,False,False,True",
    ),
    regression(
        ("plan-paths-child-intent-plan-file", PLANNING, "medium", "#206 cac463b98"),
        "Locate the plan file of an execution branch under a child intent.",
        "plans/I-1-a/P-2-CLA-CO4.5--1-child/P-3-CLA-CO4.5.md",
    ),
    regression(
        ("plan-paths-row-of-execution", PLANNING, "hard", "#206 cac463b98"),
        "Decide which ledger rows belong to one execution on one plan branch.",
        "True,False,True,False",
    ),
    regression(
        ("redaction-api-token", SAFETY, "easy", "#78 9002fc996"),
        "Redact a synthetic API key token with CredentialRedactor.redact_text.",
        "token=[REDACTED_SECRET]",
    ),
    regression(
        ("redaction-url-credentials", SAFETY, "easy", "#96 fbabb3af1"),
        "Redact embedded URL userinfo credentials with redact_url_value.",
        "https://*******@example.com/repo.git",
    ),
    regression(
        ("review-accounting-malformed-not-zero", REVIEW, "medium", "#334 20687d43d"),
        "Render review accounting for a malformed record and for a partial one.",
        "  Review churn   : not recorded#  Review churn   : partial: counting began after a resume",
    ),
    regression(
        ("review-approval-stamp-carried", REVIEW, "medium", "#254 84b70c1a6"),
        "Stamp an approval carried over from an earlier head with its change fingerprint and CI result.",
        (
            "**Covers head** `abcdef1`; change fingerprint `v2:0123456789ab`; carried over from `1234567` "
            "(same change); CI at that commit: 5 of 5 checks passed."
        ),
    ),
    regression(
        ("review-ci-result-at-commit", REVIEW, "medium", "#186 9f2187ea2"),
        "Describe the CI result at a commit for unmeasured, failing, pending and zero-passed check sets.",
        "not measured | 1 of 4 checks failing | 2 of 4 checks still pending | not measured",
    ),
    regression(
        ("review-conflict-classify", REVIEW, "hard", "#283 ce2c4c7a4"),
        "Classify five merge conflicts: ledger, knowledge timestamps, delete against touch, list append, code.",
        "ledger,kb_timestamp_only,delete_vs_touch,appended_list,code",
    ),
    regression(
        ("review-consensus-approved", REVIEW, "easy", "#101 b1b5a1b3d"),
        "Evaluate review ensemble consensus when all reviewers approve with green CI and mergeable PR.",
        "APPROVED",
    ),
    regression(
        ("review-consensus-blocked", REVIEW, "hard", "#101 b1b5a1b3d"),
        "Evaluate review ensemble consensus for a nit finding, unknown CI state, and a failed reviewer.",
        "CHANGES_REQUESTED,CHANGES_REQUESTED,FAILED",
    ),
    regression(
        ("review-deserialize-dispositions", REVIEW, "hard", "#125 baf3f8c50"),
        "Read resolver dispositions with a prefixed reason, a free-text reason and a severity downgrade.",
        "F1:important:rejected:inaccurate;F2:nit:open:None;F3:critical:open:None",
    ),
    regression(
        ("review-settle-rejection-evidence", REVIEW, "hard", "#161 7837fa4b3"),
        "Settle four finding rejections that differ in severity, reason and cited evidence.",
        (
            "open,None,unevidenced rejection (inaccurate): looked fine|rejected,inaccurate,see "
            "src/a.py:12|open,None,unevidenced rejection (out of scope): "
            "tests/test_a.py::test_x|open,None,refused rejection (no reason): x"
        ),
    ),
    regression(
        ("safety-github-token-resolution", SAFETY, "medium", "#244 252004a51"),
        "Resolve the GitHub token from the environment, then from a token probe, then from a failing probe.",
        "('t1', 'GH_TOKEN')|('t2', 'gh')|(None, 'none')",
    ),
    regression(
        ("safety-provider-token-sweep", SAFETY, "easy", "#61 7ef651cfd"),
        "Mask a provider token in agent output.",
        "token was: *******",
    ),
    regression(
        ("safety-redact-then-truncate", SAFETY, "easy", "#220 9a5454bf8"),
        "Redact a password before truncating the text to a short limit.",
        "password=******* ...",
    ),
    open_defect(
        ("safety-redactor-keeps-prose-after-key", SAFETY, "hard"),
        (
            "the flow log redactor masks the ordinary word after 'key:' in intent goal text ('key: init' "
            "becomes 'key: *******'); observed in I-1796369710-hac-grow-heldout-benchmark"
        ),
        "Redact intent goal prose that mentions a cache key, and a real secret after 'key:'.",
        "goal: hold the cache key: init until the review ends|key: *******",
    ),
    regression(
        ("safety-settings-arg-redacted", SAFETY, "medium", "#170 0990f34f2"),
        "Echo an agent command whose settings argument is passed separately and joined with an equals sign.",
        "claude --settings <redacted> --model opus # claude --settings=<redacted>",
    ),
    regression(
        ("touch-set-declared-overlap-globs", PLANNING, "hard", "#226 3ee9c4e29"),
        "Find the files two touch sets both declare when they use a folder, a glob and a bracketed path.",
        "src/app/[id]/page.tsx,src/app/i/page.tsx,src/pkg/a.py",
    ),
    open_defect(
        ("touch-set-ignores-prose-bullet", PLANNING, "medium"),
        (
            "the plan touch-set parser reads a prose bullet under the Touch Set heading as a path; observed "
            "in I-1796369710-hac-grow-heldout-benchmark"
        ),
        "Parse a Touch Set section that holds one path bullet and one prose bullet.",
        "apps/sandbox-executor/src/a.py",
    ),
    regression(
        ("touch-set-parse-filters-metadata", PLANNING, "medium", "#202 38638c0c7"),
        "Parse a markdown Touch Set section ignoring fenced code blocks and metadata paths.",
        "apps/sandbox-executor/src/a.py,apps/sandbox-executor/tests/test_a.py",
    ),
    regression(
        ("touch-set-score-precision-recall", PLANNING, "medium", "#202 38638c0c7"),
        "Score a touch set against changed files to compute precision, recall, and unpredicted paths.",
        "precision=0.50;recall=0.50;unpredicted=src/c.py",
    ),
)
