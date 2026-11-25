# HANDOFF — B1-LIVE-001 closed: Run 11 accepted live (2026-11-25)

Owner decision 2026-11-25: **B1-LIVE-001 CLOSED as LIVE VERIFIED / INDEPENDENT ORACLE PASS.** Run 11 is the canonical
successful live reference. This document is self-contained; every claim is labelled MEASURED (observed in a file/log/command
named here), TRACED (read in the source named here) or INFERRED. Nothing here claims general reliability, production
readiness or model-verified terminal acceptance.

---

## 1. Repository identity

| Item | Value |
|---|---|
| Repository | `~/WorkingDirectory/AI/ClaudeCode/Kriya-implementation` (git worktree), branch `agentic-core` |
| **Executable revision that ran Run 11** | `b21cf10a11fbc63c53f10f89f32102f81b6d389b`, tree `84cd42c6266f08bd4dcfc7b01fd84d237423b880` (MEASURED: `prepare_summary.txt`, `evaluate_summary.txt`) |
| This handoff | one documentation-only commit on top of `b21cf10` (adds this file only); it is NOT the executable baseline |
| Cleanliness | clean before and after Run 11 (`kriya_worktree_clean_after YES`, MEASURED) |
| Remote | nothing pushed, no tags. `agentic-core` has no upstream; every commit since `main`'s fork point is local only |
| Commits since the CP1 baseline `b527fcd` | `3023749` P1 change-set response · `52e0ad7` P2 retry continuity · `373724c` P4 formatter recompile scope · `7681820` P3 unit selection + invariant contradiction · `ffd1bc6` P3 room · `842c814` test reconciliation · `2bae24f` EDIT-first alternatives · `9960e34` SO-4 repair-turn fit · `e1e9681` legacy prompt fix + EDIT-first fallout · `d05ca95` INVARIANT-SCOPE-RECONCILIATION-001 · `d088f5c` Task A proof (tests) · `c428605` TERMINAL-UNKNOWN-ORACLE-DISPATCH-001 · `b21cf10` 3 EDIT-first test-premise reds |

## 2. Live qualification — Run 11

| Item | Value (all MEASURED) |
|---|---|
| Launched / ended | `kriya analyze` from 14:40:16 local (09:10:16Z); `kriya generate` launched 09:13:56Z → exit 0 at 10:09:22Z (wall **55m26s**, generate only) |
| Goal | `~/kriya-brownfield/b1/run11/goal.md`, sha256 `2b780e3b…1843` (frozen B1 goal, unchanged since Run 1) |
| Target base | apache maven-resolver `ef1d7690cf03b6a63af60bfbae5e72587b93577f` (fresh clone; workspace HEAD unchanged after the run) |
| Configuration | production profile, `workflow_controller.mode: enforce`, `autonomy.mode: guardrails` (risk threshold default 100 lines), `self_correction_loop_enabled: true`, `developer_edit_repair_turns: 2`, `generation_time_budget_seconds: 2400`, OCI containment required, web lookup off; config sha256 `98ba92e2…5a8e`, byte-identical to Run 9/10 after path normalisation |
| Models (Ollama 0.40.14) | primary `qwen3-coder:30b-kriya-60a16193a400` = `f3cbb8f2…f8e7` (every chat request); configured fallback `qwen3.6:35b-a3b-q4_K_M-kriya-4c0c096ae6eb` = `7b63cf4f…3961` (capability profile resolved, **never called**); embeddings `nomic-embed-text:latest` = `0a109f42…e59f` |
| Sealed oracle | manifest sha256 `a46bf72a…6792` (the one sealed for runs 5-6); bundle digest `8c0d6ddb…790a`; pre-run sanity: base **FAIL** (expected), reference **PASS** (expected) |
| Container image | `maven:3.9-eclipse-temurin-21` id `sha256:c2888809…20d4` |
| Result | **independent oracle PASS — B1 RUN11 CLASSIFICATION: ACCEPTED** |

**Candidate** (oracle `candidate_digest` `718fb16e0428056215a321c1c5d58df8ac367d600ae457c1ae3052132a91bbb0`): 4 modified files
(31 insertions, 32 deletions) + 1 new file:
- NEW `maven-resolver-util/src/main/java/org/eclipse/aether/util/ConfigUtilsParser.java` — `parseCommaSeparatedNames` and
  `parseCommaSeparatedUniqueNames`, the original logic moved verbatim.
- `maven-resolver-util/.../util/ConfigUtils.java` — both methods `@Deprecated`, bodies are one-line delegations; unused imports removed.
- callers migrated: `maven-resolver-impl/.../impl/Maven2RepositoryLayoutFactory.java` (2 calls),
  `maven-resolver-impl/.../impl/resolution/TrustedChecksumsArtifactResolverPostProcessor.java` (1),
  `maven-resolver-util/.../util/connector/transport/http/HttpTransporterUtils.java` (1).
- No pom.xml, no test file, no other file changed (oracle "scope held: 1789 original files present, 4 authorized files modified").

**Requirement closures** (MEASURED, `kriya.log` "Original requirement contract closures" / "test-immutability evidence"):

| Requirement | Closed by | Outcome |
|---|---|---|
| REQ-1 (new utility, identical behaviour) | sealed oracle, BEHAVIOR claim | HUMAN_ACCEPTED (operator sufficiency) |
| REQ-2 (deprecated delegates) | sealed oracle, BEHAVIOR claim | HUMAN_ACCEPTED |
| REQ-3 (migrate every caller; no pom/test/unrelated change) | sealed oracle BEHAVIOR claim + test-immutability check | closed once the test-immutability claim recorded (the oracle entry reads `unknown` because it was logged before that claim) |

## 3. Evidence provenance — what was model output and what was authority

- **Real model responses (MEASURED, Ollama window: 35 `/api/chat` 200, 0 truncations; attempt evidence `records.jsonl`: 35 model results).**
  By role: Developer 20 (483.2 s), Planner 2 (85.7 s), Localization 4 (18.7 s), Run verifier 3 (78.1 s), Spec compliance 3
  (62.5 s), Reviewer 3 (99.1 s) — 827.4 s of model-call time. Of the 20 Developer requests, 16 were read-only investigation
  turns and 4 were generation requests (1 CREATE_FULL_FILE, 3 modification requests). No replay fixture, no synthetic answer,
  no fallback model.
- **The terminal model judge did NOT execute.** At 15:35:44 local the run's model deadline was exhausted:
  `Spec Compliance check() call failed entirely ... INFERENCE_DEADLINE_EXHAUSTED: the run_generation_budget deadline left 0 ms`.
  The requirements were recorded UNKNOWN / `VERIFIER_CALL_FAILED` (a typed no-verdict).
- **Acceptance is operator-sealed, not model-verified.** Because of `c428605` (TRACED: `requirements.judge_gave_no_verdict`,
  `authority_bundle.close_requirements_with_authority_bundle`), a typed judge no-verdict no longer suppresses the operator's
  sealed oracle; the oracle ran under containment on the exact candidate and PASSED. Outcomes are HUMAN_ACCEPTED (operator
  sufficiency), never "verified by the model". INFERRED (traced, not run): before `c428605` this run would have stopped
  REQUIREMENTS_UNRESOLVED exactly as replay11 did.
- The unit-level spec-compliance verdicts during execution are advisory model claims; they never close a requirement (TRACED:
  `record_requirement_verdicts` records every model verdict as `MODEL_CLAIMED`/UNVERIFIED).

## 4. Execution economics

**Measured facts**

| Phase (local time) | Duration |
|---|---|
| `kriya analyze` (before the launch timestamp; not in the 55m26s) | 14:40:16 → 14:43:52 (1,631 files indexed) |
| Planning (1 Planner repair: `REFACTOR_BASELINE_MISSING`) | 14:43:58 → 14:48:11 = 4m13s |
| Unit s1 (new class) | 14:48:13 → 15:02:21 ≈ 14m |
| Unit s2 (deprecated delegates) | 15:02:21 → 15:11:52 ≈ 9.5m |
| Unit s3 (callers) | 15:11:52 → 15:25:38 ≈ 14m |
| Unit s4 (verification unit) | 15:25:38 → 15:35:44 ≈ 10m |
| Terminal (judge starved; oracle 219.7 s) | 15:35:44 → 15:39:21 ≈ 3.6m |

- Budget: `generation_time_budget_seconds: 2400` ("120 s reserved for gates/review"); the work ledger records
  `consumed_seconds 3157.4`. The 2,400 s limit acts as a **model-inference deadline**, not a wall-clock cap: deterministic
  gates and the oracle continued after it (MEASURED). This is why the terminal judge got 0 ms.
- Model server (Ollama window): prefill 550.8 s for 224,791 uncached prompt tokens; decode 251.4 s for 10,474 output tokens;
  4 cold-slot requests.
- Gates (`records.jsonl` gate.result): full regression suite `tests` **6 runs, 1,788 s (~29.8 min)**, every run
  `success=false` with every failure classified PRE_EXISTING_FAILURE against the captured pre-mutation baseline (2,300 cases
  per run); `compile` 5 runs, 265 s (2 failed on formatting, then the project formatter was applied and the recompile passed).
- Contained dependency acquisition: **11 windows, 1,121 s**; the identical `mvn test -fae` acquisition **exited 1 six times**
  (~126 s each; each followed by the authoritative offline run). Why that acquisition exits 1: UNKNOWN.
- Approximate split of the 55m26s (windows overlap, so this is attribution, not an exact partition): full-suite runs ~30 min
  (including their acquisitions), model calls ~14 min, compiles ~4.4 min, oracle ~3.7 min, the rest planning/context/IO.

**Proposed optimizations (NOT measured, NOT implemented)**
1. Characterize the `mvn test -fae` acquisition exit 1, then key dependency acquisition by exact identity (all build-file
   digests + image digest + toolchain + goal class): one acquisition per key per workspace, no repeat of a typed failure.
   Upper bound from this run: about 5 × 126 s ≈ 10.5 min.
2. Reuse the full-suite result across units only when the evidence identity is identical (candidate tree digest, toolchain,
   environment, test selection, baseline) — the existing `baseline_policy.full_suite_evidence_for_reuse` /
   `validation_baseline._reuse_or_capture` owners, not a new mechanism. Each unit currently reruns the whole suite.
3. Budget semantics: decide whether the terminal judge should have a reserved slice (today it can be starved to 0 ms).

## 5. Verification evidence

- Contained Maven (OCI, network denied except registry-scoped acquisition): compile passed on every unit (after formatting);
  the full regression suite ran 6 times with only pre-existing failures (attribution against the pre-mutation baseline).
- Independent oracle (`post/oracle.txt`, MEASURED): `scope held`, `delegation held` (both ConfigUtils methods →
  ConfigUtilsParser), `api held` (both `public static List<String>(String)` and `@Deprecated`), `callers held` (no compiled use
  of the deprecated methods; calls into the new class from the 3 callers and ConfigUtils), `equivalence held: 437 inputs x 2
  methods x old and new API`, **ORACLE PASS** (verify exit 0, 219.7 s).
- Kriya terminal gates: migration, stack contract, preserved references, static analysis, semantic safety, terminal
  obligations, original requirements, artifact registry — all passed (records.jsonl).
- Approval: none was requested. The change (63 diff lines) is under the guardrails risk threshold (100); `governance.jsonl`
  is empty and no pending question was raised. No exact-candidate human approval exists for this run.

## 6. Workspace semantics

- **Kriya harness repository**: clean, unchanged by the run.
- **Target workspace** `~/kriya-brownfield/b1/run11/scenario/workspace`: the candidate is **applied, not committed** (HEAD
  still `ef1d769`, 4 modified tracked files, 1 untracked new file, plus Kriya's own untracked `.kriya/` state). This matches
  replay12. Kriya does not commit into the target repository in this configuration.
- **Separately exported** (preserved, verified): `~/kriya-brownfield/evidence_export/run11-live-accepted/`
  - `candidate_full.patch` (sha256 `50ed8f8d…2507`) = tracked diff + the new file; applied to a fresh `ef1d769` clone it
    reproduces the workspace bytes exactly (MEASURED, `git apply` + `cmp` on every changed file).
  - `diff_from_base.patch` (`01f4a12f…`, tracked only), `oracle.txt` (`65423e9f…`), `evaluate_summary.txt`, `metrics.json`,
    `ollama_window_summary.txt`, `goal.md`, `manifest.json`, `prepare_summary.txt`, `SHA256SUMS`.
- Full Run 11 evidence stays in `~/kriya-brownfield/b1/run11` (file listing sha256 `0cb32e29…5a2f`, every file incl. post/).
  Attempt evidence: `run11/scenario/state-20261125T085859Z-u5Nw1J/attempt-evidence/20261125T144358-b9011145/` (`records.jsonl`,
  `blobs/`, `seal.json`). The Ollama window log stays local (it may hold proprietary source in prompts).

## 7. Architecture (canonical control flow and authority owners)

```
kriya generate (kriya/cli.py)
 -> WorkflowController (kriya/workflow/workflow_controller.py): run identity, RequirementSet (requirement_contract.py),
    KnowledgeGuard.check_goal BEFORE planning (workflow_controller.py ~1329), sealed verification contract + authority bundle
 -> enforce loop (enforce_loop.py): structured Planner -> canonicalize -> reconcile_invariant_scope (d05ca95) ->
    validate_plan (plan_validation.py, the single admission owner) -> bounded Planner repair (<=2) -> execution units
 -> per unit (work_unit_runner.py / workflow.py): projections (no extra Planner/Architect model call in enforce) ->
    Developer (agents/agent.py; investigation.py read-only loop; self_correction.py governed repair loop) ->
    AuthorizedFileWriter + candidate transaction (candidate_transaction.py) -> gates (compile, tests, spec advisory)
 -> TerminalGateService (terminal_gate_service.py): terminal judge (advisory) -> requirement closers
    (requirement_closers.py: authority bundle / test immutability / API / ...) -> requirement_outcomes (requirements.py,
    the single requirement truth) -> apply to workspace / rollback
```
Authority owners (TRACED): write scope = validated plan's planned files → `allowed_write_relpaths` (enforce_loop.py ~2139) →
AuthorizedFileWriter; network = `NetworkAuthority` / registry-scoped acquisition; execution = OCI containment; requirement truth
= `requirements.requirement_outcomes` (model verdicts are evidence only); acceptance = the operator-sealed authority bundle.

**Run 9-11 defects and corrections**
| Run | First wrong decision (owner) | Correction |
|---|---|---|
| 9 | a correct 3-file answer refused by the single-file response protocol (agent response protocol); budget used by 3 units | P1 `3023749`, P2 `52e0ad7`, P3 `7681820`/`ffd1bc6`, EDIT-first `2bae24f` (+`e1e9681`), SO-4 `9960e34`, P4 `373724c` |
| 10 | a Planner-authored confinement in gi1 vetoed plan admission (plan_validation, introduced by `7681820`) | `d05ca95`: the clause is cut from the effective plan only when every outside file is a goal-required caller proven by the structural index; proof `d088f5c` |
| replay11 | a typed judge no-verdict (UNKNOWN) kept the sealed oracle from running (authority_bundle + requirement_outcomes) | `c428605` |
| 11 | none — accepted | — |

## 8. Known limitations (honest)

1. **One successful live run.** Runs 1-10 were not accepted. No reliability or variance claim is made.
2. **Terminal model judge unavailable in Run 11** (deadline exhausted); acceptance rests on the operator-sealed oracle.
3. **Contradictory advisory unit judge** (MEASURED, s3, 15:19:40): "callers ... should directly call methods in the new
   utility class. The code shows that these methods are still being called from ConfigUtils ..." reported as PASSED.
   Advisory, changed nothing; a judge-quality signal.
4. **Runtime/budget:** wall 55m26s; consumed 3,157 s against a 2,400 s budget that limits model calls only; the full suite
   runs once per unit; the test-goal acquisition fails identically each time (cause UNKNOWN).
5. **Baseline test reds (pre-existing, not ours):** `tests/test_workflow.py::test_run_attempt_runtime_verification_fails_closed_with_no_approval_callback`,
   `tests/test_workflow.py::test_semantic_grade_cannot_override_failed_required_sequence_step`, platform_paths lexical guard
   on `kriya/tools/dependency_execution.py`. **The full suite has NOT been run since `b527fcd`.**
6. **d05ca95 residual (TRACED):** a user confinement is recognised by a regex on the goal (`_SCOPE_RESTRICTION_RE`); a
   differently phrased one would be missed. Mitigated: the clause is cut only for files the index proves are callers the
   goal's own requirement migrates. The long-term fix (derive scope invariants from the RequirementSet; Planner never authors
   them) needs an owner ruling.
7. **Developer first-modification prompt** says "MODE: REPAIR. Repair ... existing file" with no failure being repaired.
   MEASURED in Run 11: all 3 first-attempt modification requests (s2 x1, s3 x2) carried it and Qwen answered each correctly.
   A wording defect, not shown to cause failure; fix only with live evidence.
8. **Target repository not committed by Kriya** (applied only) — a product-semantics decision for the owner.
9. Not proven: other repositories/languages live, Gradle B-scenarios live, the reviewer's and judges' live quality, latency
   at scale.

## 9. Recovery and operations

```bash
# Harness
cd ~/WorkingDirectory/AI/ClaudeCode/Kriya-implementation
git checkout agentic-core && git rev-parse HEAD     # executable baseline: b21cf10a11fbc63c53f10f89f32102f81b6d389b
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/pip install -e . --no-deps   # from the lock
.venv/bin/kriya doctor
# Model server (Ollama 0.40.14) with the pinned tags (digests in section 2)
ollama list | grep -E "qwen3-coder:30b-kriya-60a16193a400|qwen3.6:35b-a3b-q4_K_M-kriya-4c0c096ae6eb|nomic-embed-text"
# Docker running with maven:3.9-eclipse-temurin-21 (id sha256:c2888809...) present; Kriya never pulls

# A new frozen-B1 live run (derive scripts for runN from run11 like agentic_core/run11_check/make_run11.py; work areas are never reused)
bash ~/kriya-brownfield/b1/owner_b1_prepare_run11.sh    # reference only: refuses now (run11 exists) - one run, no rerun
bash ~/kriya-brownfield/b1/owner_b1_launch_run11.sh
bash ~/kriya-brownfield/b1/owner_b1_evaluate_run11.sh

# Restore the accepted candidate on a fresh clone
git clone ~/kriya-brownfield/maven-resolver-full /tmp/b1-candidate && cd /tmp/b1-candidate
git checkout ef1d7690cf03b6a63af60bfbae5e72587b93577f
git apply ~/kriya-brownfield/evidence_export/run11-live-accepted/candidate_full.patch
(cd ~/kriya-brownfield/evidence_export/run11-live-accepted && shasum -a 256 -c SHA256SUMS)

# Inspect evidence
E=~/kriya-brownfield/b1/run11
less $E/scenario/evidence/kriya-logs/kriya.log            # control flow, gates, closures
python3 -c "import json;[print(json.loads(l)['kind']) for l in open('$E/scenario/state-20261125T085859Z-u5Nw1J/attempt-evidence/20261125T144358-b9011145/records.jsonl')]" | sort | uniq -c
sqlite3 $E/scenario/state-20261125T085859Z-u5Nw1J/traces.db 'select run_id,status,duration_sec,failure_category from runs'
cat $E/post/oracle.txt $E/post/ollama_window_summary.txt
```
Script hashes: prepare `88801ac8…`, launch `3c755104…`, evaluate `7b7b5db8…`, generator `make_run11.py` `eeaf6533…`.
Earlier archives (unchanged): `evidence_export/kriya-execution-evidence.tar.gz` `555d7c2d…`, `kriya-source-d05ca95.tar.gz` `721cbf8d…`.

## 10. Next milestones (priority order; no speculative architecture)

| # | Milestone | Why (evidence) | Done when |
|---|---|---|---|
| 1 | Characterize the `mvn test -fae` acquisition exit 1; key acquisition by exact identity | 6 identical failures, ~10.5 min avoidable upper bound (MEASURED) | same-key repeat skipped, changed pom re-acquires, transient failure never reused; Run 11 timeline re-measured |
| 2 | Full-suite evidence reuse across units on identical evidence identity | 6 × ~297 s suite runs in one run (MEASURED) | one suite run per distinct candidate identity; verdicts unchanged |
| 3 | Terminal-judge budget slice | judge starved to 0 ms (MEASURED) | terminal judge runs within the budget or is explicitly skipped by policy |
| 4 | Distinct live scenarios (a second brownfield task; a Gradle project; a greenfield task) | only B1 is live-proven | each independently accepted by its own sealed oracle |
| 5 | Full suite once at the current HEAD (owner-run) | not run since `b527fcd` | green except the listed pre-existing reds |
| 6 | Developer conversation consolidation (one governed conversation per unit) | Developer = 58% of model-call time in Run 11 (483/827 s); only if a live scenario fails in the Developer path or latency work requires it | measured before/after on calls, uncached prefill, time to accepted candidate |
| 7 | Owner rulings: scope invariants derived from the RequirementSet; whether Kriya commits into the target repository | sections 8.6, 8.8 | ruled and recorded |
