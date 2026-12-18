# Final certification preparation: candidate 589ef74 (2026-12-18)

- **Candidate (executable revision):** `589ef74` on `feature/adaptive-developer`.
- **Later commits:** evidence and docs only, under `handover/`.
- **Not pushed or tagged.** The owner decides on any push, tag or release.

## Verdict

**PRODUCT-READY FOR THE ONE LIVE RUN. NOT FINAL-CERTIFIED.**

- No red is introduced by this session's commits (`3f65391`, `589ef74`). MEASURED, details below.
- FINAL certification stays blocked by the open families listed under "Blockers". The standing rule requires that all
  CERTIFICATION-MECHANICAL-CLEANUP is resolved before FINAL certification, and that guard reds are never carried.

## 1. Corrected boundary: AUTHORITY-OUTPUT-CONFIDENTIALITY-001 (CLOSED, `3f65391`)

- **The hidden authority's output may never reach a model request.** This is the sealed verification authority, visibility `hidden`.
  Its stdout and stderr stay operator evidence only:
  - the attempt-evidence store;
  - `closure_attempts`;
  - the early-acceptance event's `operator_only_output`.
- **What the Developer may see.** `final_authority_repair.model_visible_refusal` is the only form a refusal takes in a model request:
  - that the operator's check refused, for which requirement IDs;
  - which candidate files its output names by path. Kriya derives this; it never copies the text.
- **The three model sinks now use that form:**
  - `recovery_context` (final-gate owner reopen);
  - `early_acceptance_text` (unit retry);
  - `triage_text` (final-gate attribution triage).
- **Attribution is unchanged.** `attribute_owners` is model-free and still reads the raw output by exact path.
- **The oracle's verdict authority is unchanged.** It comes from the exit code. A PASS is HUMAN_ACCEPTED, never VERIFIED.

## 2. Proof

- **B2 replay (real preserved FAIL outputs).** Hidden lines in model text fell from 21 / 9 / 15 / 27 to 0. Attribution is unchanged in
  all 5 scenarios.
- **Mutants: 6 killed of 6.** One of them is the boundary mutant re-run at the function's final location in `final_authority_repair`
  at `589ef74`: 10 tests failed.
- **Kit at `589ef74`, sequential, model-free.** A per-run hidden marker is echoed by the oracle on stdout and stderr.

  | case | verdict | outcome | model requests | marker hits | oracle-line hits |
  |---|---|---|---|---|---|
  | refused, then repaired | PASS | SUCCESS, RESOLVED_WITH_OPERATOR_ACCEPTANCE, verified 0 | 22 | 0 | 0 |
  | fail control | PASS | FAILURE, 4 refusals, nothing applied | 33 | 0 | 0 |
  | pass | PASS | SUCCESS, verified 0 | 21 | 0 | 0 |
  | `--live`, stand-in model, all approved | PASS | SUCCESS_SEALED_PASS | 21 | 0 | 0 |
  | `--live`, stand-in model, change rejected | PASS | OWNER_REJECTED_NOTHING_APPLIED, person-accepted [] | 21 | 0 | 0 |

  - In every case the marker is present in operator evidence.
  - Docker residue: 0 kriya-acq containers and 0 networks.
  - Evidence: `~/kriya-desktop-0.0.45-candidate/evidence-p2-authority-20261218/candidate-589ef74/`.
- **Adjacent checks.**
  - State-machine tier plus coordinator, attribution, adaptive M1 and architecture: 407 passed.
  - Early acceptance, mr2 coordinator, attribution, adaptive M1, architecture and failure reporting: 370 passed.
  - ruff and pylint: 0 findings.

## 3. T6 (T6-SCENARIO-PREMISES-SUPERSEDED-001: CLOSED)

- **What was red.** 10 reds: the 9 T6 tests plus `equivalence[output_budget_fallback]`, which has the same root.
- **How they were fixed.** Each is re-premised on its own real path to the current contract, and each change was MEASURED first.
  - Family 2: EDIT-FIRST means the request is dispatched. There is no pre-dispatch refusal and no fallback transition.
  - Family 3: with the misdirection route removed, s2 stops on no_progress. There is no plan-scope conflict.
- **Where each test went.** The registry row lists the disposition of every test.
- **Superseded branches.** The explain branches the old premises exercised keep their own synthetic proofs. A synthetic Q4 case for a
  call refused before dispatch was added.
- **Negative control.** Reverting EDIT-FIRST fails all six family-2 rewrites.
- **Not mutant-proven.** The family-3 rewrites assert the measured behaviour, but no mutant can cheaply reintroduce the removed route.

## 4. Full suite at 589ef74 (the one authorized run)

DECISION THIS RUN CAN CHANGE: the final certification verdict of 589ef74.

- **Command and result.** `scripts/run_full_suite.py` on a clean tree: 43 failed + 103 errors (146 red IDs), 24221 passed, 8 skipped,
  1h26m. No root pollution.
- **Compared by exact ID with the 213-ID ledger from 33ba926:**
  - 133 red IDs are ledger IDs;
  - **82 ledger IDs are now green**;
  - **13 IDs are new since 33ba926.**
- **Introduced by this session: none (MEASURED).**
  - All 13 new IDs fail identically in a `c59a32b` export.
  - The 5 ledger-matched reds in files that touch this session's code fail with identical messages at `c59a32b`.
  - Not done: the other 128 ledger-matched reds were not re-run at the base, so for them this rests on the ID match alone.
- **Expected-red ledger from now on:** `handover/evidence/final-cert-589ef74/reds_589ef74.txt`.
- **The 13 new reds are classified in FULL-SUITE-NEW-REDS-589EF74-001:**
  - **Guard reds, which cannot be carried:**
    - INF-001 provider seam: `kriya/application/configuration_edit.py` and 3 more files.
    - w33_u1 x2: TRACED as a stale parametrization. The invariant holds, because the call moved and still passes the declared paths.
  - **Product-visible:**
    - DESKTOP-KNOWLEDGE-GAP-VERSION-NONE-001 (P3): the desktop card shows `"<lib> None"`. The fix is proposed, not applied inside the
      candidate.
    - run_unverified x2: an offline KnowledgeGuard gap (`spring-context 5.3.29`). It has been red since the test's own commit
      (bisected). Root UNKNOWN.
  - **Stale pins (C/D):** s16a, outcome, kriya_client_contract, e14, d1, and cert_tmp_growth x2.

## 5. Carried, each with its reason

- **RESULT-REFUSED-REQUIREMENT-OUTCOME-PENDING-001 (P3).** It needs the owner's decision on the result-truth contract first. On a
  refused run, "pending" means the sealed check refused the candidate.
- **DESKTOP-RESUME-UNSUPPORTED-001 (P2 OPEN). Release limitation.** Desktop resume is out of scope for this release. It fails closed:
  a resume is refused, it is never approximated. A release built from this candidate cannot resume an interrupted desktop run.
- **FULL-SUITE-PREEXISTING-REDS-D3B2B7B-001 (P2).** The remaining pre-existing families. Tracing their first wrong decision is the
  cleanup before FINAL certification.

## 6. Blockers to FINAL certification, with my proposed order

1. **INF-001 seam.** Move the `num_ctx` check and the `/api/tags` list read in `configuration_edit.py` behind
   `kriya/core/model_runtime.py`, a function the adapter owns. Add any remaining hit to `INF_001_INVENTORY` with a written reason.
   Proof: the guard turns green, and `test_configuration_edit*` and the desktop `models.list` tests pass.
2. **w33_u1.** Re-point the two parametrizations to `run_runtime_verification_gate`. The proof is the existing guard.
3. **DESKTOP-KNOWLEDGE-GAP-VERSION-NONE-001.** A one-line join. Its regression test is the existing red test.
4. **run_unverified.** Pin the source the KnowledgeGuard uses to date libraries, then re-run. Decide product vs environment from that
   result.
5. **The five stale pins and cert_tmp_growth.** Correct each against its current contract, with evidence.
6. **D3B2B7B families.** One representative per family.

Then run one full suite on the new candidate and compare it with `reds_589ef74.txt`.

## 7. Live run readiness

Ready. See `~/kriya-desktop-0.0.45-candidate/LIVE_AUTHORITY_RUN.md`.

- **Who launches it:** the owner, never Claude.
- **Which backend:** the dev tree at the executable revision `589ef74`, not the installed 0.0.45 app.
- **The only part still unproven:** live model behaviour.
