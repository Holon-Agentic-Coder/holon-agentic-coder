# Plan Calibration Report: P-1796266214-ANA-G4N

- **Plan Reference:**
  [`plans/I-1796266191-hac-shallow-wrapper-ratchet/P-1796266214-ANA-G4N.md`](P-1796266214-ANA-G4N.md)
- **Execution ID:** `E-1796266442-ANA-G4N`
- **Execution Branch:** `I-1796266191-hac-shallow-wrapper-ratchet/P-1796266214-ANA-G4N/E-1796266442-ANA-G4N/_`
- **Intent Branch:** `I-1796266191-hac-shallow-wrapper-ratchet/_`
- **Evaluating Agent:** `antigravity-agent/gemini-4-neon`
- **Plan Agent:** `antigravity-agent/gemini-4-neon`
- **Evaluation Timestamp:** `2026-12-03T03:41:02.000Z`
- **Evaluated Commit SHA:** `41cc0717869378ff538a3207d33ea5458026d92d`
- **Base SHA:** `542ff14a8c6a245d68890e0718c39a23317bf3a4`
- **Merge-Base SHA:** `542ff14a8c6a245d68890e0718c39a23317bf3a4`
- **Merged Commits:** `1`
- **Patch Size Base:** `target_merge_base` (merge-base `542ff14a8c6a245d68890e0718c39a23317bf3a4` with the target
  branch)

---

## 1. Executive Calibration Summary

| Metric                                             | Predicted (`pred`) | Actual (`actual`) | Absolute Error (`abs(pred - actual)`) | Accuracy Rating | Bias Direction             |
| :------------------------------------------------- | :----------------- | :---------------- | :------------------------------------ | :-------------- | :------------------------- |
| **$P(\text{success})$**                            | `0.81`             | `1.00`            | `0.19`                                | Moderate        | Slight Underconfidence     |
| **Entropy ($\Delta S$)**                           | `3.20`             | `1.04`            | `2.16`                                | Moderate        | Overestimated Risk         |
| **Impact**                                         | `65.00`            | `65.00`           | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Cost**                                           | `8.00`             | `6.80`            | `1.20`                                | Moderate        | Conservative Cost Estimate |
| **Learning Value**                                 | `4.00`             | `4.00`            | `0.00`                                | Exact           | Perfectly Calibrated       |
| **Expected Value — Clean (without bugs)**          | `45.69`            | `59.89`           | `14.20`                               | Moderate        | Conservative Underestimate |
| **Expected Value — Observed (with bugs included)** | `45.69`            | `59.89`           | `14.20`                               | Moderate        | Conservative Underestimate |
| **Bug EV Drag**                                    | `0.00`             | `0.00`            | `0.00`                                | -               | Drag Penalty               |

---

## 2. Mathematical Derivations & Calibration Errors

- **Success Probability Error:** $|0.81 - 1.00| = 0.19$
- **Entropy Error:** $|3.20 - 1.04| = 2.16$
- **Impact Error:** $|65.00 - 65.00| = 0.00$
- **Cost Error:** $|8.00 - 6.80| = 1.20$
- **Learning Value Error:** $|4.00 - 4.00| = 0.00$
- **Expected Value Realization:**
  $$EV_{\text{pred}} = 0.81 \times 65.0 + 0.5 \times 4.0 - 0.3 \times 3.20 - 8.00 = 45.69$$
  $$EV_{\text{actual}} = EV_{\text{clean}} = 1.00 \times 65.0 + 0.5 \times 4.0 - 0.3 \times 1.04 - 6.80 = 59.89$$
  $$EV_{\text{with\_bugs}} = 1.00 \times 65.0 + 0.5 \times 4.0 - 0.3 \times 1.04 - 6.80 = 59.89$$
  $$\text{Bug EV Drag} = round(EV_{\text{clean}} - EV_{\text{with\_bugs}}, 2) = 0.00$$ $$\Delta EV = +14.20$$

---

## 3. Entropy Factor Breakdown

- **State Surface Area (SSA):** Predicted `0.6` vs Observed `3.4` (3 files modified).
- **Irreversibility (IRR):** Predicted `0.0` vs Observed `0.0` (Zero destructive or stateful changes).
- **Conflict Likelihood (CL):** Predicted `0.1` vs Observed `0.0` (Clean sequential branch merges).
- **Sandbox Escape Risk (SER):** Predicted `0.0` vs Observed `0.0` (Zero security exceptions).
- **Novelty (NOV):** Predicted `0.4` vs Observed `0.4` (Standard calibration reporting schema).

---

## 4. Calibration Assessment

Plan `P-1796266214-ANA-G4N` executed with minimal error ($p\_success\_error = 0.19$, $cost\_error = 1.20$). The
calibration step successfully completed the execution lifecycle and delivered verified post-execution analysis.

---

## 5. Touch Set Accuracy

- **Precision (declared entries the diff touched):** `75.0%`
- **Recall (changed files the touch set covered):** `100.0%`

Changed files outside the touch set:

- none

Declared entries the diff did not touch:

- `apps/sandbox-executor/tests/test_preflight_cooldown.py`

---

## 6. Review Churn

- **Full reviews:** `1`
- **Scoped reviews:** `1`
- **Approval carry-overs:** `2`
- **Pipeline runs:** `2`
- **Pipeline reruns:** `0`
- **Non-defect churn (target merge):** `2`
- **Non-defect churn (bookkeeping):** `1`
- **Non-defect churn (CI noise):** `0`

---

## 7. Self-Explaining Code Counts

Against the merge base with origin/main: added 0 docstring(s), added 0 comment(s), removed 0 docstring(s) and removed 0
comment(s) across 8 changed file(s).

- Changed files checked: 8
- Added docstrings: 0
- Added comments (not '# why:'): 0
- Removed docstrings: 0
- Removed comments (not '# why:'): 0
