# Final certification: blockers 1-6, candidate 15cf14c (2026-12-18)

- **Branch:** `cert/final-blockers`, off `924e10e` on `feature/adaptive-developer`. That base's certified executable revision is `589ef74`.
- **Executable candidate:** `15cf14c`. The only commit after it is this document, which is a docs commit.
- **Authorization:** owner GO "FINAL CERTIFICATION BLOCKERS 1-6".
- **Not pushed, tagged, merged or released.** Integration into `feature/adaptive-developer` is the owner's decision.

## Verdict

**FINAL-CERTIFIED AT 15cf14c (model-free).** The live model run has not been executed at any candidate.

| gate | result | status |
|---|---|---|
| Full suite (`scripts/run_full_suite.py`), clean tree at `15cf14c` | **24268 passed, 10 skipped, 0 failed, 0 errors** (1h27m) | MEASURED |
| Exact-ID comparison with the 589ef74 red ledger (146 IDs; 147 once renamed IDs are mapped to their successors) | **0 still red, 0 new, 147 resolved** | MEASURED |
| ruff / pylint | 0 / exit 0 | MEASURED |
| Model-free kit rehearsal of the live path at `15cf14c` (5 cases) | 5/5 PASS, 0 hidden-marker hits, 0 leftover containers | MEASURED |

- **Full-suite log:** `~/kriya-desktop-0.0.45-candidate/evidence-p2-authority-20261218/candidate-15cf14c/full_suite_15cf14c.log`.
- **Baseline ledger:** `handover/evidence/final-cert-589ef74/reds_589ef74.txt`, as checked in on `924e10e`.
- **Totals check (no tests silently dropped), MEASURED:**
  - 589ef74 collected 24272 tests: 43 failed, 24221 passed, 8 skipped, plus 103 teardown errors on tests that passed.
  - 15cf14c collected 24278 tests: 24268 passed, 10 skipped. The extra 6 are the tests this branch added.
  - The 2 extra skips are environment skips: `test_demo_v2_state_root_001.py:208` and `:219`. They skip with "the kit needs this checkout's
    .venv and ui/node_modules", and the cert worktree has no `ui/node_modules`.
  - The branch changes nothing those tests read (`demo-v2/`, the walkthrough kit, `scripts/`, `ui/`). They were not run at 15cf14c.
  - The other 8 skips are the same environment skips as at 589ef74, for example the certification Maven repository not being provisioned.
- **How the comparison was made:**
  - The renamed tests were compared under their successor IDs. These are the file_template negative control and the k3 edit-first test.
  - The `w33_u1` parametrization was compared by function name.

## Per-blocker record

Each blocker records four things: the first wrong decision (where it was made and by whom), the intended contract, and the proof.

1. **INF-001 provider seam (`f0c1b06`)**
   - **First wrong decision:** `kriya/application/configuration_edit.py` (DESKTOP-CONFIG-001) read Ollama's native `/api/tags` itself and tested the raw `num_ctx` key.
   - **Owner:** `kriya/core/model_runtime.py`, which now provides `installed_models()` and `context_window_option_path()`.
   - **Contract:** only the runtime adapter names a provider or its options.
     - There is no new abstraction.
     - Provider capability and selection authority are unchanged.
   - **Proof:**
     - the INF-001 guard is green;
     - new behaviour tests;
     - 4/4 mutants killed;
     - 215 adjacent tests passed.
2. **`w33_u1` runtime-verification guard (`f6ba5d8`)**
   - **First wrong decision:** the guard still named `_run_executing_candidate_gates` after `a8ad0f0` moved the call to `run_runtime_verification_gate`.
   - **What was traced:** the invariant still held at the new location.
   - **Contract:** the guard covers the actual call path, and its swallowing-check self-test is kept.
   - **Proof:** two negative controls in the real function, and both are killed:
     - dropping the declared paths;
     - wrapping the call in `except Exception`.
3. **Desktop missing-version label (`52a6595`, DESKTOP-KNOWLEDGE-GAP-VERSION-NONE-001)**
   - **First wrong decision:** `LaunchRecord.finish` used `f"{library} {version}"`.
   - **Owner:** `kriya/control/launch.py` `_gap_label`.
   - **Contract:** this is a display change only. The acknowledgement semantics are unchanged.
   - **Proof:** a red test turned green, and a mutant was killed.
4. **`run_unverified` KnowledgeGuard (`27322cf`)**
   - **Characterization (MEASURED):** in real worktrees, `afb3f6e^` gives 0 gaps, and from `afb3f6e` (KNOWLEDGE-GUARD-NOVELTY-001) the coordinate `org.springframework:spring-context 5.3.29` is uncovered.
   - **The refusal is valid:** the Spring coordinate is a STRUCTURAL MEDIUM gap with no bundled Skill. Its release date was not used, because the decision does not depend on it.
   - **First wrong decision:** the test premise that "the bundled Skills clear the KnowledgeGuard".
   - **Product:** unchanged. The tests now pass the real `knowledge_risk_confirmed` input, and a new test pins the strict stop.
   - **Proof:** 2 negative controls, both killed.
5. **Stale test contracts and test hygiene**
   - **Commits:** `dd63437`, `292ea37`, `0625c7a`, `0ba0170`, `d5acf77`, `e70ff43`, `e33d6a5`, `9358b4a`, `d534053`, `3541c93`, `e2d8e40`, `0da9d69`, `146751d`.
   - **Shared first wrong decision:** each test did not follow an owner-approved product change, named in its commit. The changes include:
     - APPROVAL-CONSOLIDATION-001;
     - EDIT-FIRST-ALTERNATIVES-001;
     - RETRY-SLICE-WHOLE-OWNER-001;
     - S1-SIBLING-REUSE-001;
     - EXECUTION-UNIT-SELECTION-001;
     - MR-2 `c3b8b42`;
     - FIRST-LINE-INDENT-TOLERANCE-001;
     - QWEN-TOOL-ARGUMENTS-002;
     - the five approved config fields.
   - **Golden changes:** each was confirmed semantically, and none was blanket-regenerated.
     - The CLI help-tree diff has exactly 6 additions.
     - The KUP preflight fingerprint `d8e98ff3…` changed to `a6a2a902…`. This was CONFIRMED by dropping the 5 new fields and getting the old value back.
   - **Negative controls and mutants:** prd016 edit-first; the file_template accept-unfilled-template control and its new did-not-clear control; 2 val001 controls; the s16a and d1 controls. All killed.
6. **Older d3b2b7b families, reconciled by shared root**
   - **Containment census (`ff98142`):** 103 teardown errors come from one root, census entries missing for the W2-16a siblings and R13. They were classified like their sibling, and the tripwire is unchanged.
   - **Real product defect (`8a7dd5d`, W33-SELF-CORRECTION-SANDBOX-MEMBERSHIP-001):** `bind_self_correction_writes` did not call `record_candidate_write`. As a result, a file that only the self-correction loop created was not a member of a scoped snapshot sandbox.
     - The fix sits at the owner.
     - The structural guard now checks every maintainer, not only the first one.
     - A behavioural reproducer fails without the fix.
   - **Trusted-reader guard collision (`7f1c6ef`):** the trusted-reader guards matched the Maven path constant `_JAVA_MAIN_SOURCE_ROOT` as a substring. It was renamed, with no change in behaviour, and the guards are unchanged.
   - **Allowlists:** none was expanded, and no check was weakened.

## Correction to a commit message

The `d534053` commit message says two reuse-loop mutants "survive by construction". **That is wrong.** The wider sets kill both (MEASURED):

| mutant | killed by |
|---|---|
| m11 | `test_candidate_transaction` / `test_retry_continuity_001` |
| m12 | `test_d1_operation_mode_authority` |

## Preserved invariants

- **Adaptive development, candidate binding, containment and authority:** the full suite covers all four, including the state-machine tier and the structural guards.
- **Hidden-oracle confidentiality:**
  - the kit rehearsal had 0 marker hits in model requests across all 5 cases;
  - AUTHORITY-OUTPUT-CONFIDENTIALITY-001 was not touched.

## Kit rehearsal at 15cf14c

Model-free and run sequentially. The evidence is in `…/evidence-p2-authority-20261218/candidate-15cf14c/`.

| case | result |
|---|---|
| pass | PASS |
| fail | PASS |
| repair | PASS |
| live-approve | PASS / SUCCESS_SEALED_PASS |
| live-reject | PASS / OWNER_REJECTED_NOTHING_APPLIED |

All five cases had 0 hidden-marker hits and left 0 kit-owned containers. The two pre-existing non-kit containers, `kriya-linux-ctr` and `kriya-searxng-demo`, are not Kriya run resources.

## Finding: the acquisition proxy is orphaned on SIGKILL

- **What happened:**
  - one of my focused pytest probes hung, and I SIGKILLed it at 12:10:55Z;
  - `kriya-acq-proxy-695fbaa19574` and its network were created at 12:10:53Z and stayed behind;
  - I removed them as my own residue.
- **Evidence:** the container and the timing are MEASURED. The attribution is INFERRED.
- **Registry:** recorded on the existing row CONTAINER-ACQ-PROXY-LEFT-RUNNING-ORIGIN-UNKNOWN-001 (P2 OPEN), whose hard-kill path was previously unmeasured. It does not block this certification.
- **Owner decision:** the owner's 2026-11-18 ruling says "no sweeper before a measured Kriya-owned leak". The decision now is whether this observation, from a test process, is enough to lift that ruling.

## Live run

- `LIVE_AUTHORITY_RUN.md` pins `589ef74` in the `Kriya-implementation` worktree.
- The folder `LIVE-589ef74` does not exist, so **no live evidence exists**.
- **The binding was regenerated through the kit's own mechanism:** `~/kriya-desktop-0.0.45-candidate/LIVE_AUTHORITY_RUN_15cf14c.md`.
  - It is the same command with the same checks:
    - revision ancestry;
    - no `kriya/scripts/tests/plugins/skills` diff from `15cf14c`;
    - clean tree;
    - the model is served;
    - the output directory does not exist yet;
    - no `kriya-acq` residue.
  - It targets the `Kriya-cert-blockers` worktree, and its evidence goes to `LIVE-15cf14c`.
  - Its preflight checks passed when run alone. The launch line was NOT executed.
- **The 589ef74 pin is kept unchanged.**
- **A live run at 589ef74 would not certify 15cf14c.** 15cf14c changes the product on the live path:
  - `8a7dd5d` changes scoped-sandbox membership;
  - `f0c1b06` changes the model listing and option path.

## Live run LIVE-15cf14c (2026-12-18): review expired unanswered; no verdict

- **Outcome:** none of the three pinned outcomes. Nothing was applied and no requirement was accepted. The independent oracle never ran, so there is no live evidence of model behaviour at 15cf14c.
- **What happened (MEASURED from `generate.log`, the console log and the launch record):**
  - the KUP approval was accepted and the sealed oracle was bound; subtask s1 completed; for s2 the model proposed a change to `Protocol.java`;
  - the `runtime_command` review `ra-35581b0ed1cfdac13e44d04c` was requested at 15:26:29Z (20:56:29 IST) and expired, unanswered, at 16:26:29Z, exactly `APPROVAL_WAIT_SECONDS = 3600` later (`kriya/control/launch_approval.py:67`);
  - the launch record holds `pending_approval.status = EXPIRED`, `decision.source = timeout`; s2 stopped with `REQUIRED_RUNTIME_VERIFICATION_DECLINED` and Kriya exited cleanly;
  - the owner's `approve` arrived about 7.5 h later; the kit had kept waiting and died with `BrokenPipeError` before its verdict step (no `summary.json`).
- **First wrong decision:** none by Kriya; it failed closed as designed. The pinned instructions did not warn about the 3600 s window.
- **Findings registered:** LIVE-KIT-HOST-WAITS-AFTER-KRIYA-EXIT-001 (P3, kit) and RESULT-APPROVAL-EXPIRY-REPORTED-AS-DECLINED-001 (P2, result wording). Neither changes executable bytes at this checkpoint (owner decision 5).
- **Evidence (kept unchanged):** `~/kriya-desktop-0.0.45-candidate/evidence-p2-authority-20261218/LIVE-15cf14c` and `LIVE-15cf14c.console.txt`.
- **Next:** owner-launched R2 at the same executable revision 15cf14c, output `LIVE-15cf14c-r2`, instructions `~/kriya-desktop-0.0.45-candidate/LIVE_AUTHORITY_RUN_15cf14c_r2.md` (adds the 3600 s warning; command otherwise unchanged). The merge stays gated on an R2 success (owner decision 2).

## Live run R2 (LIVE-15cf14c-r2, 2026-12-19): SUCCESS_SEALED_PASS, verdict PASS

- **Revision:** executable 15cf14c (run from HEAD 0962e74, docs only after 15cf14c); launch `20261219T044959-9d74f867`, 687.5 s, `generate` exit 0.
- **Reviews:** `runtime_command` ra-2ac5eaa771915e26127ff6ea and `change_approval` ra-28d2676488a6fec777fc363f, both approved by the owner in time and ACCEPTED.
- **Independent oracle:** the sealed authority (manifest sha256 9633a49e...) passed the candidate (`authority_passed_seen`, 0 refusals); the kit's own oracle printed `[RESULT] PASS`, `[VERIFICATION] PASS` (exit 0).
- **Requirement truth:** RESOLVED_WITH_OPERATOR_ACCEPTANCE, accepted 5/5, verified 0 (never VERIFIED); staged == applied (`identity_same`).
- **Confidentiality:** 0 hidden-marker hits and 0 hidden-oracle-line hits in all 29 model requests.
- **Applied change (MEASURED):** one line in `src/main/java/com/example/Protocol.java`, `private final transient byte[] body` -> `private final byte[] body` (the serialized body was dropped: the root cause). `MainApplication.java` is byte-identical to the pristine c08015a2... (no check weakened).
- **Evidence:** `~/kriya-desktop-0.0.45-candidate/evidence-p2-authority-20261218/LIVE-15cf14c-r2` (summary.json, oracle.log, generate.log, model-requests.jsonl, launch record); attempt evidence `~/.kriya/state/attempt-evidence/20261219T044959-9d74f867`.
- **Still open, not release-blocking:** CONTAINER-ACQ-PROXY-LEFT-RUNNING-ORIGIN-UNKNOWN-001 (P2), RESULT-APPROVAL-EXPIRY-REPORTED-AS-DECLINED-001 (P2), LIVE-KIT-HOST-WAITS-AFTER-KRIYA-EXIT-001 (P3), RESULT-REFUSED-REQUIREMENT-OUTCOME-PENDING-001 (carried); the two named environment skips of the 24268-pass suite.
