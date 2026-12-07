# Plan Calibration Report: P-1796660967-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796660938-hac-agy-stream-json-tool-calls/P-1796660967-ANA-G4N.md`](P-1796660967-ANA-G4N.md)
- **Execution ID:** `E-1796661218-ANA-G4N`
- **Execution Branch:** `I-1796660938-hac-agy-stream-json-tool-calls/P-1796660967-ANA-G4N/E-1796661218-ANA-G4N/_`
- **Intent Branch:** `I-1796660938-hac-agy-stream-json-tool-calls/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-07T19:16:10.000Z`
- **Evaluated Commit SHA:** `aa9e7875be53d143f32cb757baaca0840f4d8e05`
- **Base SHA:** `d5df6aec727a0c9c0ff5f235d37b866951c84fb0`
- **Merge-Base SHA:** `d5df6aec727a0c9c0ff5f235d37b866951c84fb0`
- **Merged Commits:** `0`
- **Patch Size Base:** `plan`
- **Actual Tokens:** `126,120`
- **Execution Duration:** `1206.4s`

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.90`             | `1.00`            | `0.10`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.10`             | `0.42`            | `2.68`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `72.00`            | `72.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `9.00`             | `7.65`            | `1.35`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `2.50`             | `2.50`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `65.95`            | `65.47`           | `0.48`                                | High            | Optimistic Overestimate    |
| **Expected Value — Observed (with bugs included)** | `65.95`            | `65.47`           | `0.48`                                | High            | Optimistic Overestimate    |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.90 - 1.00| = 0.10$
- **Entropy Error:** $|3.10 - 0.42| = 2.68$
- **Impact Error:** $|72.00 - 72.00| = 0.00$
- **Cost Error:** $|9.00 - 7.65| = 1.35$
- **Learning Value Error:** $|2.50 - 2.50| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.90 \times 72.0 + 0.5 \times 2.5 - 0.3 \times 3.10 - 9.00 + 9.84 = 65.95$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 72.0 + 0.5 \times 2.5 - 0.3 \times 0.42 - 7.65 = 65.47$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 72.0 + 0.5 \times 2.5 - 0.3 \times 0.42 - 7.65 = 65.47$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = -0.48$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `1.3` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796660967-ANA-G4N` executed with minimal error ($p\_success\_error = 0.10$, $cost\_error = 1.35$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `75.0%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/src/sandbox_executor/agy_stream_output.py`

---

## 6. Review Churn

- **Full reviews:** `4`
- **Scoped reviews:** `0`
- **Approval carry-overs:** `0`
- **Pipeline runs:** `3`
- **Pipeline reruns:** `5`
- **Non-defect churn (target merge):** `0`
- **Non-defect churn (bookkeeping):** `0`
- **Non-defect churn (CI noise):** `4`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
