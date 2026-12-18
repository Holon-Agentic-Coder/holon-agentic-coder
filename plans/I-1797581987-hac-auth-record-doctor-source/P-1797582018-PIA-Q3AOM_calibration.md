# Plan Calibration Report: P-1797582018-PIA-Q3AOM

- **Plan Reference:**
  [`plans/I-1797581987-hac-auth-record-doctor-source/P-1797582018-PIA-Q3AOM.md`](P-1797582018-PIA-Q3AOM.md)
- **Execution ID:** `E-1797582220-PIA-Q3AOM`
- **Execution Branch:** `I-1797581987-hac-auth-record-doctor-source/P-1797582018-PIA-Q3AOM/E-1797582220-PIA-Q3AOM/_`
- **Intent Branch:** `I-1797581987-hac-auth-record-doctor-source/_`
- **Evaluating Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Plan Agent:** `pi-agent/Qwen4-35B-A3B-oQ4e-mtp`
- **Evaluation Timestamp:** `2026-12-18T08:48:49.000Z`
- **Evaluated Commit SHA:** `17929c9e99aaccd0a5074eb18e9d6073d0eb9c0d`
- **Base SHA:** `ddb752b2bf00f2aee37a6467138e1322b5c9cb84`
- **Merge-Base SHA:** `ddb752b2bf00f2aee37a6467138e1322b5c9cb84`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Execution Duration:** `934.9s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.82`             | `1.00`            | `0.18`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `7.80`             | `1.09`            | `6.71`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `62.00`            | `62.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `24.00`            | `20.40`           | `3.60`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.60`             | `4.60`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `32.85`            | `43.57`           | `10.72`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `32.85`            | `43.57`           | `10.72`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.82 - 1.00| = 0.18$
- **Entropy Error:** $|7.80 - 1.09| = 6.71$
- **Impact Error:** $|62.00 - 62.00| = 0.00$
- **Cost Error:** $|24.00 - 20.40| = 3.60$
- **Learning Value Error:** $|4.60 - 4.60| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.82 \times 62.0 + 0.5 \times 4.6 - 0.3 \times 7.80 - 24.00 + 6.05 = 32.85$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 62.0 + 0.5 \times 4.6 - 0.3 \times 1.09 - 20.40 = 43.57$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 62.0 + 0.5 \times 4.6 - 0.3 \times 1.09 - 20.40 = 43.57$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +10.72$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.5` (8 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1797582018-PIA-Q3AOM` executed with minimal error ($p\_success\_error = 0.18$, $cost\_error = 3.60$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `34.8%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/cli/test_flow_authorisation.py`
- `apps/sandbox-executor/tests/cli/test_main_flow_recording.py`
- `apps/sandbox-executor/tests/test_flow_run_log.py`
- `apps/sandbox-executor/tests/cli/test_flow_status_cli.py`
- `apps/sandbox-executor/tests/test_self_doc_modules.py`
- `apps/sandbox-executor/tests/doctor_replay.py`
- `apps/sandbox-executor/tests/test_doctor_replay.py`
- `apps/sandbox-executor/tests/test_doctor_replay_users.py`
- `apps/sandbox-executor/tests/test_doctor_token_scopes.py`
- `apps/sandbox-executor/tests/test_config_env_inheritance.py`
- `apps/sandbox-executor/tests/test_local_llm.py`
- `apps/sandbox-executor/tests/test_malformed_config_never_crashes.py`
- `apps/sandbox-executor/tests/test_naming.py`
- `apps/sandbox-executor/tests/test_url_authority_and_delimiters.py`
- `apps/sandbox-executor/tests/test_url_credential_redaction.py`

---

## 6. Review Churn

- **Full reviews:** `1`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `1`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `0`
- **Review iterations:** `1` of cap `25`; converged: `yes`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 13 changed file(s).

- Changed files checked: 13
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
