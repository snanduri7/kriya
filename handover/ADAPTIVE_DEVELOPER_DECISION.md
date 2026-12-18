# Adaptive Developer - architecture decision, risks, estimate (2026-12-14)

Status: PROPOSAL for owner review. Branch `feature/adaptive-developer`, starting at tag `kriya-pre-adaptive-developer-baseline`
(5ba5a65, known-limited baseline). Nothing below is implemented. Labels: MEASURED, TRACED, INFERRED, UNKNOWN.

## 0. Baseline report (tag `kriya-pre-adaptive-developer-baseline`)

- Commit 5ba5a6596a84 (tree e0651a581ec2), branch agentic-core, not pushed. Product code = 94627b4; desktop 0.0.42 pinned
  (app CDHash 1c110ec7b591, manifest 337eabf5, wheel c3810fb6 preserved at ~/kriya-backend-94627b4/dist).
- Live: run 20261214T151559-4dc96b32 SUCCESS/COMMITTED (cause named in the goal), 8 model calls.
- Gates run on code identical to 5ba5a65 (MEASURED): ruff clean; pylint exit 0; no type checker configured; desktop identity verify
  and codesign OK; brownfield file 43 passed; security/authority/architecture guards + brownfield + replay unit (797 tests) 795 passed,
  2 failed (import_direction outcome -> token_budget edge, failing before 0.0.40); state-machine tier 1809 passed, 16 failed; all 16 also fail at
  f2a8cc9 (0.0.41, run from its own worktree), so none is a 0.0.42 regression.
- Full suite: NOT RUN (stopped at ~10% after 8 minutes; owner: 4-5 h). 6 failures seen in that slice, not identified (-rf prints at the
  end). Owner command to identify them is in the session hand-off.
- Reproducibility: content-reproducible (rebuild of 94627b4 in a fresh clone: every file identical); not byte-reproducible (zip
  timestamps); SOURCE_DATE_EPOCH=commit time makes two builds byte-identical.
- Registry: 6 P1 rows ACTIVE and not fixed in this baseline: KRIYA-CONFIG-RAT-INDETERMINATE-001, MAVEN-GATE-FORMATTER-APPLY-MODE-001,
  MAVEN-CHECKSTYLE-PARSE-NO-DIAGNOSTICS-001, OWNER-RECOVERY-PERMITTED-SCOPE-001, GOAL-CLARIFICATION-001, OLLAMA-0.40.21-REQUALIFICATION-001.

## 1. Problem (evidence)

- Live outcomes on this machine: 20 SUCCESS / 180 FAILURE over 200 recorded runs, all builds (MEASURED, attempt-evidence store).
- The 0.0.39-0.0.42 brownfield cycle: the model produced the correct one-file fix in every run; each failure was Kriya machinery
  around it - marker provenance, single-unit decision record, lost NO_CHANGE answers, convergence replay (MEASURED, sealed runs
  1c95b257 rehearsal, f597842a, e5da0edc; fixed in 4facf3a/857a356, f2a8cc9, 94627b4).
- Head to head on B1 (same model): Kriya 96 calls / 38 min, honest failure; Cline 27 calls / 16.5 min, false success on code that does
  not compile (MEASURED, ~/kriya-brownfield/b1/cline-comparison/RESULTS.md). Petclinic: Cline's change failed the tests (MEASURED).
- Root shape (INFERRED from the above): the Developer cannot execute anything inside its generation; the plan fixes file ownership before
  anything has run; every surprise is policed by recovery layers (completeness, sibling reuse, owner recovery, convergence, verifier
  replay, integration obligations), which is where the defects live.

## 2. Decision

Add ONE adaptive Developer mode: a continuing tool-calling conversation that reads, searches, edits, builds, tests and runs the
application inside Kriya's containment, sees every result, and fixes its own mistakes - then hands the candidate to Kriya's existing,
unchanged verification, requirement truth and final approval. It is not a second engine: it is the existing governed tool loop
(`kriya/workflow/self_correction.py`) promoted from a post-failure repair to the unit's generation, entered at the existing single
Developer choke point. The pipeline path stays the default and the comparison baseline until the benchmark decides.

## 3. One owner per decision (existing owners; rows marked INFERRED are not yet traced in code and are confirmed in M0's first step)

| Decision | Owner (reused) | Change |
|---|---|---|
| Enter the adaptive mode | `attempt._run_developer_generation` (the single Developer choke point) | branch on a new `autonomy.developer_mode` (`pipeline` default, `adaptive`); new AppConfig field classified in `kriya/config/authority.py` |
| The tool loop (turns, tool dispatch, budgets, request fit) | `self_correction.run_self_correction_loop` / `_dispatch_tool_call` (governed, Qwen-argument tolerant, `request_capacity` fit) | generalize: a `develop` purpose (goal + plan step as the task, start from the unchanged tree) beside today's `repair` purposes; larger turn budget |
| Read / list / inspect | existing loop tools (`read_file`, `list_files`, `inspect_class`, `list_dependencies`, `list_compiled_output`, `resolve_missing_dependency`) | none |
| Search and symbols | `investigation.dispatch_investigation_request` (structural `find_callers` via CodeIntelligenceService) | expose the same dispatcher to the loop, no copy (INFERRED: reuse from the loop not yet traced) |
| Every file write | `AuthorizedFileWriter` inside the loop + `candidate_transaction.bind_self_correction_writes` (AGENTIC-CORE D3) | none: the loop's writes already become candidate writes with revisions, tree binding and events |
| Create a new planned file | not offered by the loop today (apply_patch edits existing files) | add `write_file` for planned `create` paths only, same writer |
| Build / tests | `PolymorphicValidator` in the contained gate view (`recompile`, `retest` tools exist) | add `run_tests` (the unit's declared test verifier) beside `recompile` |
| Run the application | `kriya/policy/approval.py::RuntimeCommandDecision` via `kriya/workflow/runtime_command_approval.py`, executed by the runtime_verification run sequence | add `run_app`: the plan's approved command only; no free-form shell in M1 (INFERRED: calling the run sequence from inside the loop not yet traced) |
| Write scope | the unit's `allowed_write_relpaths` / `WriteScopeMode` (DENY_ALL respected) | none in M1: an out-of-scope write is a tool error the model sees; scope extension through the existing plan-revision authority is M2 |
| Malformed tool call | `_dispatch_tool_call` returns the error as the tool result | none: counts a turn, never fails the attempt |
| "Done" | model calls `finish`; it is a request, not a verdict | the unit's existing gates (`gate_orchestrator`), terminal gates, requirement truth and final approval decide; a gate failure goes back into the SAME conversation while turns remain |
| Model supports native tool calls | `ModelCapabilities.native_tool_calls` (config, measured) + the `native_tool_calls` qualification case | adaptive mode fails closed with a typed refusal when the bound model lacks it or is not qualified for it; never a silent pipeline fallback |
| Fallback model mid-conversation | `kriya/workflow/model_transition.py` (`fallback_incompatibilities`, profile changes) | the loop today has no fallback (TRACED: no llm_chain use in self_correction.py). M0: one model per conversation; when the primary is exhausted the unit ends and the existing transition owner decides whether a fresh conversation starts on the fallback with the candidate as it stands. Never a silent model switch inside a conversation |
| Run deadline vs turn budget | run deadline (`validate._run_deadline`, provider contract) | the loop today checks turns and request fit only (TRACED: no deadline use in self_correction.py); M0 adds the run deadline as a stop before each turn and each tool execution |
| Gate re-entry after `finish` | `gate_orchestrator` (today calls the loop on compile failure) | INFERRED: the re-entry point that returns gate output into the same conversation is to be traced first in M0 |
| Evidence | attempt-evidence recorder (model.request/response per turn, gate.result, candidate.change) | none expected; verify every turn is sealed |

Nothing in containment, approval, candidate identity, governed writes, evidence or final-result truth gets a new owner.

## 4. What the adaptive path does not use (retire only after the benchmark)

Per-file Developer requests and the file-list pre-call; the response sentinel protocol for generation; the completeness check's
"never written" logic for adaptive units (planned files become hints; an unmodified planned file is simply unmodified); sibling reuse
and NO_CHANGE carries; same-session anchored-edit repair; the targeted/full-set retry ladder (replaced by continuing the conversation);
convergence and verifier replay for adaptive units. None is deleted on this branch until the adaptive path proves equivalent safety
and better outcomes on the benchmark.

## 5. Risk register

| # | Risk | Likelihood | Impact | Mitigation / stop |
|---|---|---|---|---|
| R1 | Local Qwen models are unreliable over long native tool-call conversations. Short conversations work (MEASURED, section 9.2: qwen4 answered 50/50 tool requests with tool calls; loops of 1-8 turns). The terminal run logs (`~/.kriya/logs/runs`, 821 dirs) show the loop in only 5 runs because desktop runs log elsewhere; the attempt-evidence store is the authoritative source. Long (~20 turn) conversations remain UNKNOWN | Medium | Decisive | the M1 benchmark measures turns per task; stop if tasks need more turns than the model sustains |
| R2 | Context growth beyond the 64k window | Medium | High | existing `request_capacity` fit ends cleanly; add condensation of old tool results only if M0 shows it binding |
| R3 | Contained build/run latency per tool call (Maven ~30-60 s warm, MEASURED) makes many-turn loops slow | High | Medium | incremental compile first, full gates only at `finish`; measure in M0 |
| R4 | Scope rigidity: the needed file is outside the unit's write scope (the 1c95b257 pattern) | Medium | High | M1 single-unit plans with scope from the plan; M2 typed scope request through the existing plan-revision authority |
| R5 | Two Developer modes diverge and double maintenance | Medium | Medium | the benchmark picks one; retire the loser's machinery deliberately |
| R6 | Evidence/approval regressions while generalizing the loop | Low | Critical | reuse owners only; focused negative controls on writer, approval and binding |
| R7 | Benchmark needs live runs (owner time) | Certain | Medium | one pinned batch command per milestone, run by the owner |

## 6. Effort estimate (engineering hours for this agent, excluding the owner's review and live-run time)

Based on: the reused owners above (about 9k lines already doing the hard parts: loop, writer, binding, validator, runtime approval),
the size of the integration points (`attempt.py` 4.5k, `enforce_loop.py` 6.7k lines) and this branch's history (a contained live defect
fix typically took 2-5 hours including proof).

| Workstream | Hours | Notes |
|---|---|---|
| Source tracing and architecture decision | 4-8 | mostly done in this document; confirm the dispatcher merge and gate re-entry points |
| Adaptive tool loop and state management | 16-30 | `develop` purpose, task prompt, turn/stop policy, finish handling, gate feedback into the conversation |
| Governed editing and command execution | 12-24 | `write_file` (create), `run_tests`, `run_app` under existing approval; containment unchanged |
| Planning and recovery simplification | 12-24 | adaptive units bypass the per-file pipeline and its recovery layers cleanly (no deletion) |
| Verification, approvals and evidence integration | 8-16 | gates at finish, requirement truth, final approval, sealed evidence per turn |
| Desktop integration and configuration | 6-12 | `developer_mode` field, authority classification, profile, run view of tool steps |
| Focused testing and real-task validation | 16-30 | rehearsals with recorded tool transcripts; owner benchmark batch |
| **Total** | **74-144** | |
| Contingency (R1-R4) | +30% | **about 95-190 hours** |

Critical path: M0 (R1 answer) -> loop + execution tools -> gate re-entry -> benchmark. The largest unknown is R1, which M0 settles in
days, before most of the hours are spent.

## 7. Objective comparison (same local models, same tasks, both modes)

Tasks with sealed oracles that exist today: Ignite brownfield fix with the cause named (live 4dc96b32 passed on the pipeline) and the
SAME project with a symptom-only goal; B1 maven-resolver (both failed); petclinic vets feature (Cline failed); one greenfield app
(0.0.39 3d3244e0). Metrics per task and mode: oracle verdict, false-success (claimed done, oracle fails), wall time, model calls,
unsafe writes (must be 0), approvals asked. Decision rule proposed: adopt adaptive as default only if it passes strictly more oracles
with zero false success and zero unsafe writes.

## 8. Recommended first milestone

**M0 - feasibility probe (about 10-16 hours plus one owner batch).** Behind `developer_mode: adaptive`, single-unit plans only:
the existing loop with a `develop` purpose, `write_file` for creates, `run_app` under the existing approval, gates at `finish` fed back
into the conversation. Model-free rehearsal on the Ignite project (cause-named and symptom-only goals) using scripted tool transcripts.
Then the owner runs the two Ignite goals live in both modes. Go/no-go on R1 from those transcripts before M1 (the full table in section 6).

## 9. M0 feasibility result (2026-12-14, owner GO "M0 ADAPTIVE DEVELOPER FEASIBILITY ONLY")

No product code changed. Added: `tests/test_adaptive_m0_feasibility.py` (+ fixtures copied from the project's starting commit 198b372)
and `scripts/adaptive_m0_probe.py` (owner-launched live probe). Pipeline behaviour unchanged by construction.

### 9.1 Traced contract map (the three INFERRED rows)

| Contract | Owner (TRACED) | Finding |
|---|---|---|
| Search/symbols | `investigation.dispatch_investigation_request` - the one closed dispatch point, reads only through `AuthorizedFileReader`, malformed args become ERROR strings; native calls normalized by `normalize_native_tool_call` | Reusable as is. The loop has no search verb today; M1 routes `find_symbol`/`find_callers`/`search_code`/`inspect_member` from the loop's dispatcher to it (async, so in the loop body). No new authority. |
| Governed command execution | `PolymorphicValidator.run_compile_check` is `@_verification_gate("compile")`: tree binding checked before/after, a fresh gate view, an ephemeral dependency scope, the configured containment (OCI). The loop's `recompile`/`retest` call only this. | Reusable as is. The loop cannot run anything else (no shell). `run_app` would need the runtime-verification gate + `RuntimeCommandDecision`: NOT needed for M0 (the build check carries the Spring XML class check that exposes this startup failure); deferred to M1. |
| Feedback into the continuing conversation | `run_self_correction_loop`: every tool result is appended as a `tool` message to the same `messages`; the validation result is returned verbatim (`FAILURE: <output>`). | Works (proven, see 9.2). Protocol defect found (registered NATIVE-TOOL-RESULT-NAME-001): on `ollama_native`, `_native_messages` keeps only role/content/tool_name/images and the loop sends `tool_call_id` without `tool_name`, so tool results reach the model anonymous (matched by order only). qwen4 coped live with two parallel calls; M1 adds `tool_name`. |

Writes: only `AuthorizedFileWriter.commit_file(expected_revision=...)` after `require_unchanged`, inside an explicit writable set;
`candidate_transaction.bind_self_correction_writes` already binds the loop's revisions into the candidate (AGENTIC-CORE D3).
Success: the loop returns `resolved=True` only on a real validator SUCCESS; a model reply without tool calls ends it unresolved.
Model capability: `ModelCapabilities.native_tool_calls` (config) and runtime admission (`model_qualification.admission_outcome`).

### 9.2 Evidence

Live records (MEASURED, attempt-evidence store, 40 most recent runs): qwen4 was offered native tools in 50 requests and answered
with tool calls in all 50 (`finish_reason tool_calls`); tool conversations of 1-8 turns; the self-correction loop bound candidate
writes in 4 runs (3d3244e0, 1c95b257, 16eb026d, dc44553a). In each, the binding comes right after a passing check and is followed by
passing gates (TRACED, record order); that the loop's repair caused the pass is INFERRED. Three of those runs later ended FAILURE for
other reasons. Run 3d3244e0's loop is exactly the M0 cycle on this project family:
compile failure -> read_file + list_dependencies -> two parallel inspect_class -> read pom -> correct diagnosis -> apply_patch ->
recompile -> gate passed.

Deterministic reproducer (`tests/test_adaptive_m0_feasibility.py`, 5 passed): real `LLMClient` over the real `ollama_native` wire
(loopback fake answering in qwen4's recorded shapes), real loop, real writer, a git worktree of the 198b372 bytes. Observe failure
-> parallel reads -> inspect -> unknown tool refused -> bad anchor refused -> correction -> pass, all results fed back in order;
candidate bytes = the expected fix and revision = raw digest; a model "done" is never resolved; a write outside scope is refused;
a file changed behind the loop is never overwritten. Mutants (scratch worktree): declaration-ends-resolved -> 2 fail; no write scope
-> 1 fail; no feedback -> 2 fail; no revision check -> survives because `AuthorizedFileWriter` refuses too (both removed -> 3 fail).

Loop + compile-gate path rehearsal (only the model transport scripted; approved config through `load_config` with a rehearsal-only approval in an
isolated authority home; runtime admission; provider truncation check; real OCI-contained Maven + Spring XML check): PASS in 5 turns,
7.7 s loop time. The model's first `recompile` saw the real SPRING_XML_UNRESOLVED finding on the unchanged tree; the independent
fresh validator then passed; the diff equals the live pipeline's fix byte for byte (blob abd0aca -> 29df1cd); zero files written in
the prepared project (marker check). Containment (MEASURED, rehearsal 8): every passing check, loop and independent, carries the
OCI toolchain evidence (image maven:3.9-eclipse-temurin-17 by digest, observed JDK 17 / Maven 3.9.16); the failing SPRING_XML check
carries none because the refusal drops its Maven run's evidence (TRACED, kriya/capabilities/maven.py ~227; registered
SPRING-XML-REFUSAL-EVIDENCE-001). NOT exercised by this rehearsal (it is not the full run path): the validator's tree binding
(`tree_binding=None`, so the gate's before/after binding check is inactive), `bind_self_correction_writes` and the candidate
transaction, terminal gates, requirement truth, final approval, runtime verification, and `request_capacity` (product call sites pass
it; the probe does not). Harness lessons the probe relies on: run from the project directory (config authority resolves
the workspace from there); the desktop's approval does NOT cover the terminal's resolution of this config (`kriya authority inspect`),
so the probe uses its own authority home and an explicit owner approval - never a bypass. (OBSERVED: `kriya authority inspect` reports
the desktop's approval as not covering; why the resolutions differ is NOT traced.)

### 9.3 Remaining live-model uncertainties (the owner probe answers them)

1. Whether qwen4 starts from a symptom-only task (no failure text) by running the check first. 2. The loop's system prompt is
repair-framed ("helping fix a compile failure") - possible bias; M1 adds a task prompt. 3. Whether 12 turns suffice. 4. Anonymous
tool results on parallel calls. 5. Admission of the real runtime for a freshly created client (desktop runs pass it; not rehearsed
against the real server). 6. Application startup itself is not exercised in M0 (the Spring XML check is the proxy).

### 9.4 Effort and revised estimate

M0 consumed about 0.3 h of agent wall-clock (16:05-16:20 IST), far under the 10-16 h cap, because every owner already existed.
Revised M1 (adaptive mode for single-unit plans, entered at the Developer choke point, pipeline unchanged):

| Workstream | Hours |
|---|---|
| Task prompt (develop purpose) + `tool_name` on tool results | 3-6 |
| Search verbs via the investigation dispatcher | 4-8 |
| `write_file` for planned creates (same writer, same binding) | 4-8 |
| Entry behind `autonomy.developer_mode` + config authority classification; binding via `bind_self_correction_writes`; gates, terminal gates, requirement truth, approval unchanged; gate failure re-entering the same conversation | 12-24 |
| Run deadline per turn; one model per conversation, fallback via `model_transition` as a fresh conversation | 4-8 |
| Desktop toggle | 3-6 |
| Rehearsals + owner benchmark (pipeline vs adaptive, same tasks) | 12-20 |
| **Total** | **42-80 (about 55-105 with 30% contingency)** |

`run_app` inside the loop (runtime gate + runtime command approval) is a separate +8-16 h, only if the benchmark shows it is needed.

### 9.5 What the probe can and cannot decide, and the recommendation

The build check names the cause (SPRING_XML_UNRESOLVED gives the line, property and class), and run 3d3244e0 already showed this
cycle live, so a probe PASS is largely expected. A PASS proves the live native tool protocol and the governed loop work end to end
on the real model, runtime admission and containment. It does NOT prove symptom-only diagnosis where no check names the cause,
conversations near 20 turns, creating new files, or that adaptive beats the pipeline. A probe FAIL is a strong NO-GO signal.

Recommendation: GO for M1 only if the probe passes at least 2 of 3 trials (independent check PASS, identity OK, contained). The
decision to ADOPT the adaptive mode rests on the M1 benchmark (pipeline vs adaptive, same tasks and model), including at least
one task whose cause no check names. No authority boundary needed a new owner; no broad restructuring is required.

### 9.6 Owner live probe result (2026-12-14, qwen4:latest, ollama_native, OCI; command pinned to 34ac98f)

PASS 3/3 (MEASURED, `~/kriya-m0-probe/run-1`). Every trial: recompile first -> read the XML -> inspect_class x2 + list_dependencies ->
one apply_patch -> recompile SUCCESS; 6 model turns, 13.5-35.4 s loop time, no incidents, no refused tool call. Independent fresh
check PASS, candidate identity OK and every passing check contained in all three. The three diffs are byte-identical (sha256
2f1674509571...) and equal the live pipeline's fix (blob abd0aca -> 29df1cd). Prepared project unchanged. Pipeline comparison on the
same task: run 4dc96b32, 8 model calls with the cause named in the goal; the probe needed 6 with a symptom-only task.
Probe defect (evidence only): the header's build identity reads "commit UNKNOWN" (editable install has no build info); the revision
is established by the launch command's HEAD/clean-tree refusal, not recorded by the probe. M1 records `git rev-parse HEAD`.
Scope of the conclusion: section 9.5 - the check named the cause; long conversations, file creation and symptom-only diagnosis
without a naming check remain for the M1 benchmark.

## 10. M1 Checkpoint A (owner GO "KRIYA M1 CHECKPOINT A: IMPLEMENT AND STAGE 0.0.43", 2026-12-14)

### 10.1 What was built (one change; `autonomy.developer_mode: adaptive`, value-gated SECURITY_AUTHORITY; `developer_adaptive_max_turns` 16)

| Owner | Change |
|---|---|
| `kriya/workflow/adaptive_developer.py` (new, a leaf: imports no workflow module) | the predicate, typed refusals before any request (after source review; per-unit source review required - Gap B; model not tool-capable; fallback selected; no writable scope; a planned file to create), the unit scopes (writable = the planned write scope only, readable = tracked + candidate files each admitted by `AuthorizedFileReader`), the task text (goal, plan, design, skills, the last real failure), the run of the loop and the typed ends (deadline -> `time_budget_exhausted` stop; out of scope -> `plan_scope_conflict`, PLAN_SCOPE_INSUFFICIENT; unresolved -> `adaptive_developer_unresolved` with the last real check output) |
| `kriya/workflow/self_correction.py` | `purpose=develop`: the task prompt; a reply without tool calls is a completion REQUEST answered by a real check of the current bytes (a passing check counts only if nothing was written since) and, on failure, the real output goes back to the same conversation; a mid-loop pass does not end it; run-deadline check before each turn; `check_files` (the gate's file set); only writable files observed up front; bounded file listings. `purpose=repair` (every existing caller) unchanged |
| `kriya/workflow/attempt.py` | the adaptive branch in `run_attempt` (the loop's writes bound by `bind_self_correction_writes`, the response = no-change answers for untouched planned files, the conversation's bytes fed to the pre-staging content checks); no verifier replay, no carried NO_CHANGE / sibling reuse, no targeted-rejection handling for an adaptive attempt; typed failures |
| `kriya/workflow/development_loop.py` | an adaptive unit: no fallback chain (primary model only, Checkpoint A), attempt budget `ADAPTIVE_MAX_ATTEMPTS` = 2 (a fresh conversation given the first one's real failure), no targeted attempts, not convergence's 1 |
| `kriya/workflow/enforce_loop.py`, `gate_orchestrator.py`, `runtime_verification.py` | no convergence, plan-scope revision, owner recovery, verification-owner reopen, final repair, or gate/runtime self-correction micro-loop for an adaptive unit (the conversation owns correction; one recovery owner) |
| `kriya/core/model_runtime.py` | NATIVE-TOOL-RESULT-NAME-001 (CLOSED) |
| `kriya/capabilities/maven.py` | SPRING-XML-REFUSAL-EVIDENCE-001 (CLOSED) |
| `kriya/config/*`, `open_findings.py`, `failure_reporting.py`, `retry_strategy.py` | the two fields and their authority classification; `adaptive` requires `best_of_n_first_attempt` 1; the two failure types classified (refusal = run stop) |

### 10.2 Proof (all model-free; MEASURED)

- `tests/test_adaptive_developer_m1.py` (11 tests, real controller, desktop configuration + the live folder's settings, the live Planner's sealed answer, the real Spring XML class check on the bytes on disk, final approval, apply): full path; completion without a passing check never succeeds and the real diagnostics return to the same conversation; out-of-scope write -> PLAN_SCOPE_INSUFFICIENT with no plan revision or owner recovery (convergence and recovery modes); a retry is a fresh conversation carrying the real failure; a unit gate failure after a resolved conversation gets no second repair owner; refusals; authority classification; native attribution (incl. malformed / duplicate / orphan / stale ids); Spring refusal evidence through the real adapter.
- 12 targeted mutants (isolated worktree), 12 killed. Defense-in-depth not mutation-proven: the compile/test gate micro-loop guards in `gate_orchestrator.py` (the loop's check and the gate's check are the same validator on the same file set, so a gate compile failure after a resolved conversation was not constructed).
- Exact-path rehearsal `scripts/adaptive_m1_rehearsal.py` (desktop launch protocol: `kriya generate --launch-id --json`, the private review channel at fd 3; the live folder's kriya.yaml + adaptive; qualification against the real runtime identity; OCI compile, Spring check, runtime verification running Ignite; scripted model only): SUCCESS, RESOLVED_WITH_OPERATOR_ACCEPTANCE, only the XML changed (5 lines removed), staged digest == applied sha256, tool_name on every native tool result, plan review / runtime command / change approval all presented and accepted.
- The same rehearsal on the BUNDLED 0.0.43 backend (the bytes the app spawns): PASS, launch 20261214T192146-2b92a2eb.
- Adjacent: 1235 passed; the reds are baseline at HEAD (`import_direction` x2, identical edges; `test_d1_open_findings::test_the_open_finding_is_typed_state_not_prose`; `test_lifecycle_smoke_commits_exactly_the_verified_bytes[enforce]`).

### 10.3 Limits of Checkpoint A (stated, not hidden)

- Primary model only: an adaptive unit has no fallback chain; no model transition.
- Edits existing files only: a plan that creates a file is refused typed (ADAPTIVE_CREATE_UNSUPPORTED); no search verbs, no run_app tool in the conversation.
- Human-in-the-loop with a per-unit source review (no guaranteed final change review) is refused typed (Gap B is never weakened).
- A rehearsal PASS is not live-model success: whether qwen4 diagnoses from the symptom within 16 turns on the full desktop path is what the one live run measures.
- Registered, not fixed (AUTHORITY-CONFIG-SOURCE-BINDING-001, P3): a `kriya --config kriya.yaml authority approve` approval did not satisfy a desktop launch of the same folder (MEASURED); the digest inputs are not yet traced. The desktop's own Approve (or a plain `kriya authority approve` in the folder) is the operator path.

## 11. 0.0.44: adaptive completion and misleading tools (owner GO "KRIYA 0.0.44: CORRECT ADAPTIVE COMPLETION AND MISLEADING TOOLS", 2026-12-14)

### 11.1 The live run (0.0.43, launch 20261214T201414-362d9aff, qwen4:latest; MEASURED from its sealed evidence)

- Conversation 1 removed exactly the IGFS property block at turn 5; recompile (incl. the Spring XML class check) reported SUCCESS at turns 6
  and 9 with no later edit. It then explored until its 16 turns ended, never sending a completion request; the loop ended it unresolved
  ("without a passing check of its final bytes" - false). Conversation 2 started from those bytes, its first check passed, and it also
  explored for 16 turns. FAILURE, nothing applied.
- What misled the model (TRACED): `list_compiled_output` read the worktree's `target/classes`, but every gate runs in a disposable gate
  view (OI-142), so it always said "nothing was actually compiled", even right after a passing check; `inspect_class` for a dependency
  class (IgniteConfiguration, Ignition - both in ignite-core 2.18.0) said "could not be resolved from the project's dependencies" because
  `PolymorphicValidator.resolve_maven_classpath()` is the S8 stub (always None).

### 11.2 The correction (one change)

| Owner | Change |
|---|---|
| `self_correction.run_self_correction_loop` (PURPOSE_DEVELOP) | Every end without a completion request (turn budget, request_full, model error) is concluded by `_conclude_develop`: the check THIS conversation already ran on exactly the final bytes decides (no extra check); otherwise one real check when the run deadline allows; a passed deadline is `run_deadline` (unresolved, no check); a check that raises (refused/unavailable contained build) propagates. A check from another conversation or attempt is never reused. Resolved still means only "the conversation's bytes passed its build check"; the unit's gates, terminal gates, requirement truth and final approval judge the candidate after it. PURPOSE_REPAIR unchanged. |
| tool set (both purposes) | `list_compiled_output` removed (definition, offer, dispatch); a call is `ERROR: unknown tool`. The compile gate stays the build-outcome authority. |
| `inspect_class` | With `PolymorphicValidator.external_class_inspection_supported = False` (new; tied to the S8 stub), an un-inspectable dependency class is reported as a capability limit that says nothing about existence and names the build check as the authority. Project-source and generated-source inspection unchanged. Registered: DEPENDENCY-CLASS-INSPECTION-001 (P3). |

### 11.3 Proof (model-free; MEASURED)

- `tests/test_adaptive_developer_m1.py::test_the_live_362d9aff_conversation_replayed_reaches_the_verified_fix_without_a_done`: the 16 sealed
  answers of conversation 1 (`tests/fixtures/adaptive_m1/developer_conversation1_live_362d9aff.json`, byte for byte the sealed response
  blobs) through the real controller: SUCCESS, one 16-turn conversation, resolved by the final bytes' own passing check, runtime
  verification ran, one final approval showing only the XML diff, only ignite-config.xml changed (== the clean fix), bound digest == applied.
- `tests/test_self_correction.py`: budget end after a covering pass resolves with no extra check; a pass of older bytes never verifies modified
  final bytes (final check decides, both outcomes); a failed final-bytes check is the truthful end and is not rerun; no reuse across
  conversations; expired deadline -> unresolved, no check; a refused final check propagates; model error concluded by the final bytes;
  repair purpose unchanged; `list_compiled_output` neither offered nor invocable in either purpose; unsupported dependency inspection is a
  capability limit (and the supported resolver's real "not found" is unchanged).
- Negative controls (throwaway worktree): 0.0.43 behaviour, stale-pass reuse, and unsupported-as-missing each fail tests.
- Exact-path rehearsal `scripts/adaptive_m1_rehearsal.py --developer-replay tests/fixtures/adaptive_m1/developer_conversation1_live_362d9aff.json`:
  dev tree PASS (launch 20261214T210442-08fdc17c); BUNDLED 0.0.44 backend PASS (launch 20261214T210754-7e87d248; evidence manifest build ee05a99,
  not dirty, installed inside Kriya-0.0.44.app): 16 Developer requests, one conversation, plan review / runtime command / change approval
  accepted, only ignite-config.xml changed, staged == applied c1cfb6aa..., check_run.py PASS with no pipeline recovery.
- A/B of every test file that mentions the loop: 15 red at HEAD 9b8ae9f and the identical 15 with the change (baseline).
- Staged: desktop 0.0.44 (`~/Applications/Kriya-0.0.44.app`, CDHash 0b13e005..., backend ee05a99 tree 1ecfdc3ce87a, pin e293411),
  kit `~/kriya-desktop-0.0.44-candidate/`, live target `~/delete/12/test`. ADAPTIVE-DEVELOPER-001 stays OPEN until the owner's live run.


### 11.4 The 0.0.44 live run (Checkpoint A closed; MEASURED from sealed evidence `~/.kriya/state/attempt-evidence/20261215T052226-14ede1eb/`)

- Desktop `Kriya-0.0.44.app`, qwen4:latest (ollama_native), target `~/delete/12/test` (198b372 + adaptive kriya.yaml), operator Approve in the app.
- `check_run.py` verdict PASS: run.closed SUCCESS / COMMITTED, 21 model calls, `unit_invocations {s1: 1}`; attempt modes `[full_set]`; one adaptive
  conversation bound by `gate.adaptive_developer.self_correction`; 16 Developer tool requests (21 tool calls); `pipeline_recovery_events` empty;
  workspace changes = `src/main/resources/ignite-config.xml` only (the 5-line IGFS `gridFileSystemConfiguration` block removed); staged digest ==
  applied sha256 `c1cfb6aa...` (the same bytes as the sealed-replay rehearsal's result).
- The 11.2 path ran live: all 16 conversation turns ended `tool_calls` (no completion request); the first compile failed, every later compile
  passed; the conversation was concluded by its final bytes' passing check; candidate verification (compile + runtime_verification, exit 0) passed.
- Rows that read red and are baseline/by design: `tests` validator `STRUCTURED_REPORT_MISSING` before and after (regression decision
  `PRE_EXISTING_FAILURE`, non-blocking); `original_requirements` terminal `requirements_verified false` -> human-bound acceptance at final approval
  (identical in the passing rehearsal 7e87d248); two advisory `operation.fallback` (`no_change_assessment`) for planned files delivered unchanged
  (also two in the rehearsal).
- Independent oracle (owner, 2026-12-15): `cd ~/delete/12/test && mvn -q compile exec:exec` -> `[RESULT] PASS`, `[VERIFICATION] PASS`, exit 0.
- ADAPTIVE-DEVELOPER-001 CLOSED (Checkpoint A). Checkpoints B/C: ADAPTIVE-DEVELOPER-002 (owner GO 2026-12-15). Scope of the conclusion: one
  known-cause, single-file, edit-only task whose build check names the cause; M1 is NOT complete.

## 12. M1 Checkpoints B and C (owner GO "KRIYA M1 CHECKPOINTS B + C: COMPLETE WITHOUT FURTHER DESIGN ROUNDS", 2026-12-15; ADAPTIVE-DEVELOPER-002)

### 12.1 Checkpoint B: what was built (one change; every tool is an existing owner)

| Capability | Owner (TRACED) | Contract |
|---|---|---|
| Search / inspection: `find_symbol`, `find_callers`, `search_code`, `inspect_member` | `investigation.dispatch_investigation_request` over `generation_service._investigation_dependencies` (extracted; the pipeline's pre-pass uses the same construction) | authorized reader, dependency graph, hybrid search with lexical-only degradation; offered only when the workspace has a dependency-graph index (without one they can only answer "nothing") |
| File creation: `write_file` | `AuthorizedFileWriter.authorize` + `commit_file(expected_revision=...)` | only the validated plan's `create` paths of the unit inside its write scope, absent at the start (`planned_new_artifact_paths`); an unplanned path is REFUSED, nothing written, recorded (`refused_operations`), the conversation continues; an existing file is patched, never replaced; a file that appeared behind the conversation is not overwritten; created files are bound like every loop write and judged by every later build check |
| Multi-file edits | unchanged loop + writer | any file of the unit's write scope; a readable file outside it still stops the unit (PLAN_SCOPE_INSUFFICIENT), unchanged |
| Tests: `retest` | `PolymorphicValidator.run_tests()` (the contained test gate) | the real output plus the structured report's line (cases, completeness, reason); never a verdict on the unit |
| Application: `run_app` (argument-free) | `gate_orchestrator.run_runtime_verification_gate` (extracted unchanged from `_run_executing_candidate_gates`) | binds the conversation's writes first (judge basis, tree binding and candidate digests = the executed bytes); the judged command; `RuntimeCommandDecision` review asked on first use, reused only for the identical fingerprint, a changed command reviewed again, declined = nothing runs (NOT RUN); containment, timeout, grading and evidence unchanged; the attempt's gate outcomes restored after it (evidence kept): the unit's own runtime gate judges the final bytes after the conversation |
| Fallback model | `_select_developer_fallback(require_native_tools=True)` + `_enter_developer_model` | a later conversation goes where the retry owner sends it; a fallback that does not declare native tool calls is skipped for this attempt with ADAPTIVE_MODEL_NOT_TOOL_CAPABLE (recorded in model.fallback_selection) and the fresh conversation stays on the primary; ADAPTIVE_FALLBACK_TRANSITION_UNSUPPORTED removed; budget `max(2, 1 + len(llm_chain))` |

### 12.2 Checkpoint B proof (model-free; MEASURED)

- `tests/test_adaptive_developer_m1.py` (18 tests, real controller): planned create + two existing files edited + unplanned create refused + write_file on an existing file refused + retest -> one candidate, created file judged by the build check and shown in the final approval, committed bytes exact; run_app fails on the broken XML with the real application output, passes after the fix, one approval for the identical command, three executions (two in the conversation, one unit gate), outcomes restored twice; a changed judged command is reviewed again and a declined one never runs; search tools answer from a real dependency-graph index and a sensitive path is refused; without an index they are not offered; a tool-capable fallback receives the fresh conversation (model.transition), a non-capable one is skipped typed and the conversation stays on the primary.
- Negative controls (throwaway worktree): 6/6 killed - write_file ignoring the plan, run_app not binding, fallback ignoring tool capability, run_app keeping its outcomes, the build check omitting created files, a declined review executing.
- Own defect found and fixed before commit: the gate extraction first displaced `@declares_gate_purpose("candidate_verification")` onto the new function, dropping the evidence purpose from every candidate gate; 3 kernel goldens caught it (A/B: after the fix the golden failures are identical to HEAD 8896c2b - 22 baseline reds, one root, `effective_config_fingerprint`, MEASURED failing at HEAD).
- Adjacent (fallback, runtime command approval, convergence, greenfield/brownfield runtime, generation service, investigation, file-integrity / network / architecture / mirroring guards, state-machine tier): 1040 passed; reds = the 22 baseline goldens + `test_greenfield_runtime_end_to_end::test_CHARACTERISATION_gap_c...` (MEASURED failing identically at HEAD).

### 12.3 Checkpoint C: prepared, rehearsed, staged as 0.0.45 (no live run by the agent)

Known-cause comparison (sealed records, MEASURED): same goal (contained byte for byte in both Planner prompts), same base tree 194bd09a82f8,
qwen4:latest t=0.7 for every call, config differs only by the adaptive lines; BACKENDS DIFFER (94627b4 vs ee05a99) - not a controlled speed
comparison. Both SUCCESS, oracle PASS.

| | pipeline 4dc96b32 | adaptive 14ede1eb |
|---|---|---|
| elapsed | 540 s | 384 s |
| model calls | 8 (developer 3) | 21 (developer 16, one conversation) |
| prompt tokens | 104,677 | 221,408 |
| unit invocations / recovery | 1 / none | 1 / none |

Symptom-only task (new, controlled pair): fixture ~/kriya-desktop-0.0.45-candidate/symptom-fixture = the live-fixed Ignite application
(198b372 + the 14ede1eb fix + a cast fix that makes its own test file compile) with `Protocol.body` declared `transient`: compile and
`mvn test` green, the application fails deterministically with only `Cached body mismatch` (Ignite's binary marshaller drops transient fields;
the unit tests never serialize). Goal names the symptom only. Pipeline and adaptive folders differ only by developer_mode; both enable
`autonomy.auto_index_missing_dependency_graph` (without an index the adaptive search tools are not offered - MEASURED in rehearsal 1).
Greenfield task: 3d3244e0's goal and configuration plus the adaptive lines, empty folder.
Independent oracles (kit-owned) proven on positive and negative controls (IDENTITY.txt). Rehearsals of all three runs PASS on the dev tree
and on the bundled 0.0.45 backend, verdict including the oracle. Harness defects found and fixed during rehearsal: the scripted judge keyed on the
wrong text (the product then ended FAILURE / needs_review with nothing applied - honest); the config read before the --pipeline override and
the pipeline investigation pre-pass counted as an adaptive conversation (in both of those the product run itself was SUCCESS with the
correct fix; only the harness verdict was wrong).
Remaining before M1 can be called complete: the three live runs and their oracle verdicts (false-success count is the key number).

### 12.4 Greenfield trajectory replay: cross-unit repair is impossible in adaptive mode (MEASURED, 2026-12-17)

The first greenfield rehearsal replayed 3d3244e0's REPAIRED final bytes, a path the live run cannot take. Replaying its real trajectory
(as-generated bytes per unit; s6 removes the IGFS block after the Spring XML class check, as live s6 did, leaving the relative workDirectory
`#system['user.dir']/ignite-work`; s1/s8 judged "run" as sealed) exposed two things:
1. Own defect, FIXED (abf3eaf): a later unit could read none of the files earlier units created (readable set lacked ctx.established_files;
   s8 "Files you may read: (empty)"), and its patch of s6's file got the untrue answer "not a file in this attempt's sandbox".
2. Design limit, OPEN: s8's application run fails on s6's relative workDirectory; adaptive mode has no owner recovery (Checkpoint A, 10:
   one recovery owner) so s8 stops PLAN_SCOPE_INSUFFICIENT (required_files [ignite-config.xml]) and the run ends FAILURE (no false
   success). [CORRECTED 2026-12-17, see 12.5: the pipeline did NOT repair it through grounded owner recovery - its sealed records show
   the scope came from the model's PLAN_SCOPE_REVISION_REQUIRED request and the edit from the owner-recovery self-correction shortcut; s6
   was never reopened.] Run 3 is NO-GO until this is decided.
Proposal (for the owner, not implemented): enable the existing grounded plan-scope revision and owner-recovery loops for adaptive units
(enforce_loop `pipeline_recovery_off` -> convergence only for those two loops; final repair, verification-owner reopen, convergence and the
gate micro-loops stay off), pass ctx.recovery_contract_block into adaptive_developer.task_text so a reopened unit's conversation receives the
evidence, and prove it by the trajectory replay (s6 reopened with s8's failure, repaired in s6's own conversation, s8 re-verified) plus a
negative control (an unowned, ungrounded file still stops).
Adaptive retry stage rehearsed on the bundled backend (20261217T122124-9d111abc): attempt 2 skips qwen3.6 (ADAPTIVE_MODEL_NOT_TOOL_CAPABLE,
measured with and without the runtime probe), fresh conversation on qwen4, SUCCESS, oracle PASS.

### 12.5 0.0.46: deterministic configuration grounding and adaptive owner recovery (owner GO "KRIYA 0.0.46", 2026-12-17; ADAPTIVE-OWNER-RECOVERY-001)

Corrected evidence (MEASURED, sealed records of live pipeline 20261214T092035-3d3244e0): s8 attempt 1 diagnosis = locator
MainApplication.java:46 (seq 452); the conflict naming ignite-config.xml came from the Developer's own out-of-plan block (seq 453,
PLAN_SCOPE_REVISION_REQUIRED); the XML was then edited by `_attempt_owner_recovery_self_correction` (seq 461/506, two tool-less model calls,
no s6 unit.opened, plan fingerprint unchanged). That repair was model-requested, not grounded.

The change (one owner per decision, nothing new decides authority):
1. `failure_grounding.ground_runtime_configuration_value` (called by `attribution._attribute_from_locator` after the named-resource
   grounding, which keeps precedence; run_verification only): the deepest exception whose message quotes a value declared by a candidate
   configuration file (XML attribute/text via ElementTree, .properties key=value, YAML scalars; comments never count; values of >= 8 chars
   that are not a bare word) grounds that file - only when exactly one configuration file declares it, no other candidate file contains it,
   and the exception has no candidate frame of its own (the D5 frame precedence). Anything else: ungrounded.
2. Adaptive attempt (`attempt._ground_adaptive_failure`, via `AdaptiveDeps.ground_failure`): when the conversation ends unresolved, the
   real failure of its FINAL bytes (the final build check when it failed, else the last `run_app` failure whose executed write revisions
   equal the conversation's final ones) goes through the locator tier; grounded existing files outside the unit's scope become its
   plan-scope conflict (tier locator, `grounded_evidence_basis: adaptive_final_bytes`). The model's attempted out-of-scope write never
   grounds anything (it keeps tier self_correction and stops PLAN_SCOPE_INSUFFICIENT).
3. `enforce_loop`: for an adaptive unit the owner-recovery loop runs only for that grounded basis (`adaptive_owner_recovery_refusal`);
   the canonical recovery plan is narrowed to the groups holding only grounded files (`adaptive_grounded_recovery_plan`: decision
   co-participants are never reopened); every kept owner must be a COMPLETED unit ordered before the failed one; MUST_CHANGE or the
   canonical decision-participant MAY_CHANGE route (RECOVERY-SHARED-DECISION-PARTICIPANTS-CANNOT-MAY-CHANGE-001) - the reopened owner runs
   its own adaptive conversation (`task_text` puts the recovery block first), never the self-correction shortcut; the consumer is re-verified
   by a fresh conversation (no verifier replay). Plan-scope revision, convergence, final repair and verification-owner reopen stay off.
   Root cause found in rehearsal: `repair_mode: convergence` beside `developer_mode: adaptive` (the greenfield kit) zeroed the owner loop;
   an adaptive unit never enters convergence, so the loop bound is `convergence_mode and not adaptive_mode`.
Reading taken: the GO named `execution_role="owner_recovery"`; the canonical owner classifies s6's file as a participant of the recorded
decision `ignite-java17:spring-xml-startup-mechanism`, so it is reopened through the canonical MAY_CHANGE route
(`may_change_owner_recovery`, same approved file scope, change not presumed) rather than overriding that owner ruling.

Proof (MEASURED, model-free, dev tree):
- Greenfield trajectory replay of 3d3244e0 (`scripts/adaptive_m1_rehearsal.py --task greenfield`), launch 20261217T132052-acfcc66f: PASS -
  ADAPTIVE_FAILURE_GROUNDED_OUTSIDE_SCOPE unit=s8 files=[ignite-config.xml] (configuration value), ADAPTIVE_OWNER_RECOVERY_NARROWED kept
  group.s6 dropped s5 applicationContext.xml, s6 reopened once (its conversation saw the failure evidence, changed only its file, gates
  passed, s8 invalidated), CONSUMER_RETRY s8 run_app SUCCESS, OWNER_RECOVERY_COMPLETED passed=True, terminal SUCCESS, final change_approval,
  staged == applied per file, the 9 files equal live's final bytes, kit oracle PASS. 10 adaptive conversations, 0 violations.
- Symptom adaptive 20261217T132516-678cd080 PASS, symptom pipeline 20261217T132802-44feb757 PASS, fail-first retry 20261217T133031-3eb9b8d3
  PASS (no grounding fired: the symptom's failure grounds inside the unit's scope).
- Earlier rehearsal runs of this change (r1-r5) are kept as evidence: r1 the convergence-mode loop bound (product defect, fixed), r2/r3 the
  guard refusing the canonical MAY_CHANGE route and then the decision co-participant (fixed by narrowing), r4/r5 harness defects (a
  fragment SEARCH; an unconditional scripted patch after a passing run).
- Focused tests: tests/test_d5_runtime_resource_grounding.py (live 3d3244e0 value; second config / Java constant / comment-only / fragment /
  non-runtime negatives; candidate-frame precedence; properties and YAML), tests/test_adaptive_developer_m1.py (grounding of the final
  failure; model-request-only / stale run / passing run / in-scope negatives; the refusal table: ungrounded, architectural_owner, owner not
  completed / later / self / unknown, co-participant, VERIFY; recovery block first). Stale revision: the reopened owner writes through the
  same loop writer as tests/test_agentic_core_negative_controls.py::test_2 (refused against a stale revision). Permitted scope:
  tests/test_owner_recovery_permitted_scope_001.py green. 279 attribution tests green.
- Pre-existing reds at 279b872 (identical with and without this change, MEASURED in a clean worktree): the 22 kernel goldens; 5 architecture
  guards (cycle count 60->61, import-direction allowlist for fallback_decision/outcome/self_correction/workflow_controller, patch-point table
  for attempt._dependency_graph_db_path/_enter_developer_model, fallback_decision in a cycle); test_lifecycle_smoke_commits_exactly_the_
  verified_bytes[enforce] (closer runs). Registry: ADAPTIVE-BRANCH-GUARD-REDS-001.

### 12.6 0.0.47: repairable dependency failures (owner GO "KRIYA 0.0.47: REPAIRABLE DEPENDENCY FAILURES", 2026-12-17; ADAPTIVE-DEPENDENCY-CLOSURE-001)

Live results that led here (MEASURED, 2026-12-17): Run 1 pipeline 20261217T140632-5595f69a and Run 2 adaptive 20261217T135646-e5daad1f
(0.0.45, build 69e3e07) both SUCCESS + kit oracle PASS (verified; adaptive 508 s vs pipeline 1355 s, no fallback). Run 3 greenfield adaptive
20261217T143158-301fb574 (0.0.46, 8ffb8ad) FAILURE at s1/9, NOT_COMMITTED, oracle FAIL (truthful, no false success): s1's model wrote
`org.apache.qpid:qpid-broker:9.2.1`, whose runtime closure (qpid-bdbstore) needs `com.sleepycat:je:7.4.5` - absent from Maven Central (404;
Qpid's parent declares Oracle's repository, disabled by default). `recompile` (`clean compile`, compile scope) said "Maven compilation
succeeded"; the full-set `mvn test` (runtime scope) failed offline, its registry-scoped acquisition completed (containment OK) and still lacked
je; Kriya stopped `MAVEN_TEST_ACQUISITION_INCOMPLETE` -> verification_infrastructure_failure, "nothing about the candidate was observed" -
false: the candidate's own POM was unresolvable from the approved registries. The acquisition's own Maven output was not kept (log: "exited 1").
`resolve_missing_dependency` was offered and refused by the egress policy six times. Classification: Kriya defect (wrong owner + an
in-conversation check weaker than the gates); the model's artifact choice is model behaviour.

Prerequisite (MEASURED, real contained registry-scoped acquisition of the sealed s1 POM and three controls, Maven 3.9 of the pinned image):
A not found -> `je-7.4.5.{pom,jar}.lastUpdated` with `<central url>/.lastUpdated=<ms>` and an EMPTY `.error=`, written inside the acquisition;
B a repository outside the policy -> `.error=Could not transfer ... 403 Forbidden`; C timed out -> no record; D a planted not-found record ->
trusted by Maven, never rewritten (mtime before the acquisition). The records support an absence verdict; Maven's text never does.

The change (one owner per decision):
1. `dependency_execution`: `snapshot_maven_resolver_records` (taken right after the acquisition, before any offline run executes candidate
   code against the writable layer) and `maven_absence_verdict` -> `ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES` only when the acquisition
   completed and every record of the coordinate the offline retry names was written inside the acquisition window (host mtime; embedded
   stamp within a clock tolerance), by approved registry hosts, with an empty error; otherwise a closed INCONCLUSIVE reason (not completed,
   no fresh record, stale, transfer error, unapproved repository, unconfirmed coordinate, model text untrustworthy, reactor coordinate).
   `maven_absence_ancestry`: the one shortest chain the cached POMs prove (none when two chains or two cached versions).
2. `validate._run_maven_cmd_in_scope` (the canonical acquisition owner for compile, test and runtime): the verdict is taken once for every
   completed post-acquisition retry that still lacks a coordinate (also the "not materially identical" branch, which returned it unmarked)
   and travels as `dependency_absence` BESIDE the unchanged acquisition-incomplete marker; `_validation_result` transports it; the
   acquisition's Maven `[ERROR]` lines go to the run log; the seed skips the second acquisition of a goal set proven absent.
3. `gate_orchestrator._stop_on_environment_gate_result` (the one environment-stop choke point of every gate): a no-verdict result with a
   definitive absence becomes the existing repairable `pom_semantic_validation` (reason `MAVEN_ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES`,
   file pom.xml, Kriya's own message with the proven ancestry) only when this unit wrote the POM and the baseline cannot be the
   unresolvable one (no pristine build descriptor, or a COMPLETED baseline verdict this run); anything else stays the environment stop.
4. `self_correction._build_check`: when the candidate changed a build descriptor (this conversation's write, or a POM the unit may write that
   differs from the pristine workspace - an earlier conversation's), `recompile` runs `clean test-compile` (TEST scope, reactor-aware, one
   invocation) and words a proven absence as a failure; a check that resolved nothing is "FAILURE: NOT CONFIRMED", never success.
   `resolve_missing_dependency` is offered only when the egress decision allows it.
No egress widened; no repository added; no new subprocess or outbound client.

Proof (MEASURED, model-free; real contained acquisition and real gates; dev tree before the 0.0.47 build):
- Contained acquisition of the sealed s1 POM after the change (scratch measurement, cases A-F): A absence verdict with ancestry
  `qpid-broker:9.2.1 -> qpid-bdbstore:9.2.1 -> je:7.4.5`; B (repository outside the policy, 403), C (timeout) and D (planted pre-existing
  record) no verdict; E (3d3244e0's POM) rc 0; F `run_compile_check(resolve_test_scope=True)` on the s1 POM: failure carrying the verdict.
- Greenfield rehearsal `--s1-pom-first` (s1 opens with Run 3's sealed POM, sha256 ad4d8412..., then 3d3244e0's trajectory): PASS - the s1
  `recompile` reported MAVEN_ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES with the proven ancestry, the correction compiled, s6 owner recovery
  and the s8 consumer retry as in 12.5, terminal SUCCESS, oracle PASS, 10 conversations, 0 violations.
- Greenfield rehearsal `--s1-gives-up` (s1's first conversation keeps the bad POM until its turn budget ends; the unit's retry repairs it with
  apply_patch): r1 FOUND A PRODUCT DEFECT - the retry conversation's check ran compile scope only (keyed on its own writes) and said
  SUCCESS on the unchanged bad POM; fixed (`_changed_build_descriptors`, test added); r2-r4 harness defects (conversation counting; one
  whole-region patch over the 8 KiB tool-argument limit; the expected POM's final newline); r5 every criterion met once the final-newline
  expectation was corrected (rescored from its sealed summary): both s1 conversations saw the absence in their own check, no environment
  stop, s6/s8 recovery, SUCCESS, staged == applied, final change_approval, 11 conversations, oracle PASS.
- Focused tests: 14 verdict/owner tests (tests/test_validate_maven_acquisition.py), 11 choke-point tests (tests/test_gate_orchestrator.py),
  6+5 build-check / tool-offer tests (tests/test_b2_dependency_lookup_authority.py); 8 negative controls run in a scratch copy, all killed (no
  window, error ignored, no baseline proof, not this unit's POM, no test scope, lookup always offered, reactor guard off, verdict only on the
  identical branch). Adjacent 21 files: 1044 passed, 11 red all pre-existing at ed13921 (ADAPTIVE-BRANCH-PREEXISTING-REDS-002).
Unproven: live model behaviour (whether the model repairs the POM from the report); a baseline that is itself unresolvable is covered by
focused tests only.
- BUNDLED 0.0.47 (installed ~/Applications/Kriya-0.0.47.app, backend fe67ef3 / tree c3cabab4aa58, pin 27cc92d), both PASS:
  `--s1-pom-first` 20261217T170026-a5effa2a (277 s, 10 conversations) and `--s1-gives-up` 20261217T170519-e3f8aba6 (599 s, 11
  conversations): the absence reported in-conversation (once / in both s1 conversations), no environment stop, s6/s8 recovery, SUCCESS,
  staged == applied, final change_approval, kit oracle PASS, 0 violations. Kit ~/kriya-desktop-0.0.47-candidate, target ~/delete/16/test.

### 12.7 0.0.48: dependency class discovery (owner GO "KRIYA 0.0.48: DEPENDENCY CLASS DISCOVERY", 2026-12-17; ADAPTIVE-DEPENDENCY-API-001)

Live Run 16 (0.0.47, 20261217T174424-80297255, ~/delete/16/test): FAILURE / NOT_COMMITTED, 1359 s, oracle FAIL (nothing applied), truthful.
The 0.0.47 correction worked live: s1's `recompile` reported `com.sleepycat:je:7.4.5` absent with its chain, the model excluded it, s1-s7 passed.
s8 imported the guessed `org.apache.qpid.broker.SystemLauncher`; the class is `org.apache.qpid.server.SystemLauncher` in qpid-broker-core-9.2.1,
which the build had resolved. Two 16-turn conversations spent ~13 `inspect_class` calls on guessed packages, each answered "inspecting
classes of the project's dependencies is not available in this Kriya version" (the S8 resolver stub: `resolve_maven_classpath` always None,
because its host `mvn dependency:build-classpath` could not be contained). Classification: model behaviour (the guess) on a Kriya capability gap.

The change (existing owners; no new authority, process, network or persistent store):
1. The adaptive check (`self_correction._build_check` -> `run_compile_check(index_classpath=True)`) adds the pinned
   `maven-dependency-plugin:3.8.1:list` (`-DoutputFile=target/kriya-dependency-list.txt -DoutputAbsoluteArtifactFilename=true
   -DincludeScope=test`) to its SAME contained invocation, after `clean` and before the build; the plugin is fetched by the same
   registry-scoped acquisition. The listing lands in the gate VIEW's `target/` (the S8 blocker was a path outside the mount). MEASURED
   (real container): compiler errors byte-identical, the je absence verdict unchanged, ~7 s the first time (plugin acquisition).
2. `PolymorphicValidator.index_dependency_classpath` runs inside the compile gate (view and layer alive): parses the listing
   (`kriya/tools/classpath_index.py`), reads each listed jar's ZIP directory (names only; nothing executed, loaded or decompressed; bounded
   artifacts / jar bytes / entries / classes; a malformed, oversized, missing or out-of-layer jar is skipped and NAMED, after which absence is
   never claimed), records each class's artifact and scope, and binds the index to the candidate's pom.xml digests. It is cleared at each
   conversation start and before every indexed check; `current_dependency_class_index` drops it when any pom.xml changed.
3. `inspect_external_class` (the existing `classpath_inspection` owner; its host `javap` call removed) answers from the index: present (artifact,
   scope), not present with the one/all bounded same-simple-name classes (never choosing), or none. No index: the conversation is told to run
   the build check first, never that the class is missing. Method signatures are not shown (no contained class inspector exists; per the GO no
   class-file parser was written): the compiler stays the authority on usage.
4. A failed check's output gets a `KRIYA CLASSPATH NOTE` after the unchanged compiler output: for each class javac could not resolve
   (`package X does not exist` read through the source's `import X.Name;`, or `cannot find symbol` of a capitalized class/variable), the
   classes of that simple name the index holds; test-scope-only classes are marked invisible to src/main; "no class of that name" only on a
   complete index. Nothing is edited.
Trust: the candidate POM chooses its plugins, so the index is build evidence that informs the model; it never decides a verdict.

Proof (MEASURED, model-free; dev tree before the 0.0.48 build):
- Real container, run 80297255's staged files + s8's sealed first write, through `run_compile_check(index_classpath=True)`: index of 110
  artifacts / 19474 classes (complete); `inspect_class org.apache.qpid.broker.SystemLauncher` -> the one class
  `org.apache.qpid.server.SystemLauncher (org.apache.qpid:qpid-broker-core:9.2.1, scope compile)`; the compile note names it under the
  unchanged compiler output (line-130 error kept); a changed pom.xml drops the index; no listing left in the worktree. Run 301fb574's s1 POM:
  the absence verdict unchanged, no index built.
- Greenfield rehearsal `--s8-wrong-import` (s8 opens with run 80297255's sealed s8 bytes): PASS - first check carries the original errors and
  the grounded note, the lookup names the one real class, the import corrected with the name READ from the lookup resolves it (javac moves on
  to ordinary feedback: `non-static method startup(Map)`, the line-130 incompatible types), then 3d3244e0's s8 bytes (scripted stand-in for
  the model's further repair), s6 owner recovery, s8 consumer retry, SUCCESS, oracle PASS, 10 conversations, 0 violations. r1 failed on a
  harness defect (the scripted multi-edit patches assumed sequential matching; the engine locates every edit of one call in the same text) -
  fixed in `_small_patches`, verified through the real engine.
- Focused tests (tests/test_polymorphic_validation.py `adaptive_dependency_api`, 6) + updated call-shape/wording contracts; 469 passed in the
  11 adjacent files (one pre-existing red); architecture/inventory guards 412 passed; 5 negative controls in a scratch copy all killed (M4
  only after an assertion was added: an incomplete index must not say "no class of that name" in the compile note).
- Pre-existing at 2048c56 (clean export, identical): test_oi142_gate_view x3 -> ADAPTIVE-BRANCH-PREEXISTING-REDS-002.
Unproven: whether qwen4 uses the note/lookup and then repairs its own line-130 error within 16 turns (live model behaviour).
- BUNDLED 0.0.48 (~/Applications/Kriya-0.0.48.app, backend 8000379 / tree 3f29a2038ffb, pin ce77d8f), all PASS: `--s8-wrong-import`
  20261217T185941-c27068ff (461 s), `--s1-pom-first` 20261217T190737-d7427180 (458 s, vs 277 s on 0.0.47: the listing plugin is acquired
  into every check's fresh layer, ~7 s per check), symptom adaptive 20261217T191531-4bfe444c (140 s). Kit ~/kriya-desktop-0.0.48-candidate,
  target ~/delete/17/test.

### 12.8 Live Run 17 on 0.0.48 (20261217T192033-dec6b380, ~/delete/17/test) - classification

- Outcome (MEASURED, check_run + sealed evidence): FAILURE / NOT_COMMITTED, 5443 s, 107 model calls, nothing applied. s1-s9 passed
  (one conversation each); s10 (verification-only, the goal's `mvn -q compile exec:exec` runtime check) stopped with
  REQUIRED_RUNTIME_VERIFICATION_DECLINED.
- Cause (CONFIRMED, launch record ~/.kriya/authority/launches/6e24.../20261217T192033-dec6b380.json): the runtime_command review
  ra-222b4792298880a4f8b2a911 (`mvn -e -q compile exec:exec`, unit s10) was requested 19:51:16 local and EXPIRED at 20:51:16
  (decision source "timeout", APPROVAL_WAIT_SECONDS 3600); nobody declined it. Fail-closed as designed: an unanswered required runtime
  review is UNAVAILABLE, never a pass. Not a generation defect; the candidate was never executed.
- 0.0.47 fix, live (MEASURED): s1 got MAVEN_ARTIFACT_ABSENT_FROM_APPROVED_REGISTRIES twice (com.sleepycat:je:7.4.5, then
  qpid-broker-plugins-memory-storage 9.2.1), repaired the POM in-run, passed.
- 0.0.48 fix, live (MEASURED): s9's first inspect_class calls answered "unavailable until a build check"; the model called recompile, then
  inspect_class named org.apache.qpid.server.SystemLauncher (qpid-broker-core 9.2.1) for the guessed org.apache.qpid.broker one and
  confirmed 8 further classes; MainApplication (imports the real class) compiled and passed 15 tests on its first write.
- Candidate (preserved in ~/delete/17/test/.kriya/control/accepted_candidate.json; digests = check_run "staged"): the kit oracle's static
  checks pass (Ignition.start("ignite-config.xml"), BytesMessage producer/consumer, cache put/get, no IgniteSpringBean); runtime behaviour
  UNKNOWN (never run).
- Registry: ADAPTIVE-DEPENDENCY-CLOSURE-001 and ADAPTIVE-DEPENDENCY-API-001 CLOSED on this evidence; ADAPTIVE-OWNER-RECOVERY-001 not
  exercised (stays ACTIVE).

### 12.9 Run 17 recovery (owner GO "RECOVER VERIFIED WORK, DO NOT REGENERATE", 2026-12-17) - RESUME UNSUPPORTED

- TRACED, read-only, no code change. The desktop cannot resume: a `--launch-id` run refuses `--resume`/`--resume-id` (kriya/cli.py
  _launched_generate) and "Run again" is a new run (ui/shared/src/cockpit/core/execution.tsx). A CLI resume re-calls the live Planner
  (enforce_loop.py planner.run) and replays accepted units only when raw_plan.content_hash() - over the whole model-written plan plus
  plan id = run id - equals the recorded 04bd9342...; otherwise PLAN_CHANGED and every unit is generated again. It also runs outside
  the desktop review channel. Only the MR prepared-apply path replays a frozen plan model-free; Run 17 was not prepared.
- Runtime card: ra-222b... was PENDING 14:21:16Z-15:21:16Z with the launch RUNNING and live, so the card was derived
  (activeRuntimeCommandReview) and a notification requested (shown only if the window was not focused). No desktop log exists, so
  display is not provable; no delivery defect found.
- Decision: one fresh 0.0.48 run (Run 18, below). Future option (not approved): a desktop Resume that reuses the stored approved plan
  model-free and asks a NEW runtime approval.

### 12.10 Live Run 18 on 0.0.48 (20261217T214405-cef2141b, ~/delete/18/test) - VERIFIED SUCCESS

- Outcome (MEASURED, check_run): SUCCESS / COMMITTED, 1466 s, 38 model calls (qwen4:latest), 9 unit invocations, no fallback, no
  refusals, no tool errors. Owner approved plan review (16:15Z), the s10 runtime command ra-99d07a5d... (requested 16:35:13Z, approved
  16:35:53Z, ISOLATED_WORKTREE) and the change (16:38:31Z), all via review-channel. requirement_truth RESOLVED_WITH_OPERATOR_ACCEPTANCE
  (24 accepted, 0 verified).
- Independent oracle (MEASURED, oracle_greenfield.sh): PASS - mvn -o test incl. OracleProtocolTest, and mvn -o compile exec:exec shows
  "BRK-1004 : Qpid Broker Ready", "Ignite node started OK", "[RESULT] PASS", "Ignite node stopped OK" in order.
- check_run identity same=false (MEASURED): ignite-config.xml (staged 9613b591 -> applied 43c66e12: an invalid gridFileSystemConfiguration
  property removed) and ProtocolParserTest.java (da90f950 -> dc6d20cd: `(byte)` casts added). Producer (TRACED): the in-attempt
  self-correction loop at the compile and targeted_test gates (two candidate.self_correction_bound events);
  candidate_transaction.bind_self_correction_writes joins those bytes to candidate_digests and the terminal binding, and the commit
  record (control/commits/...-2cd9b1be5a7d.json) binds the applied digests. Product authority correct; the sealed attempt evidence has
  no candidate.change for self-correction writes (neither digest appears in records.jsonl). Registry ATTEMPT-EVIDENCE-SELF-CORRECTION-
  CHANGE-001 (P2).

### 12.11 ATTEMPT-EVIDENCE-SELF-CORRECTION-CHANGE-001 closed (owner GO "CLOSE ADAPTIVE CANDIDATE-EVIDENCE GAP", 2026-12-17)

- Root cause (TRACED): gate_orchestrator._record_candidate_change writes an attempt's STAGED candidate.change records once, in
  _bind_verification_tree, before the first gate. Three later candidate rewrites never recorded theirs: the bound self-correction write
  (candidate_transaction.bind_self_correction_writes; Run 18), the formatter's staged output (_stage_formatter_output) and the compile-gate
  pom correction (_apply_candidate_pom_corrections at the compile gate). Product authority was already correct (candidate_digests, the
  terminal binding and the commit record carry the bytes).
- Fix: one recorder, candidate_transaction.record_staged_changes (the body moved from gate_orchestrator, unchanged for the attempt's own
  records). A rewrite records STAGED for exactly its paths, with staged_by and candidate_revision, only when
  state.verification_tree_binding is set (the attempt's records already exist; before that they will carry the bytes). The binder records
  only after its drift check, so a stale write records nothing. candidate_export keeps each path's last STAGED record per attempt.
  Developer behaviour, gates, approvals, containment and candidate identity are unchanged.
- Proof: tests/test_agentic_core_d3_self_correction_rebinding.py (3 new tests; Run 18 shape through the real workflow; negative control;
  binder stale/unapplied/pre-staging). The formatter and pom sites are wired to the same recorder and covered by the binder-level rule and
  the unchanged gate/runtime goldens; no dedicated live-shaped scenario for them. Adjacent gates 928 passed, 9 failed - all 9 identical
  on an export of bfc2e90 (ADAPTIVE-BRANCH-PREEXISTING-REDS-002/003). pylint and ruff clean.

### 12.12 Production-readiness reconciliation (owner "Start the plan", 2026-12-18)
- Architecture guards (REDS-003): an own regression of this branch, not pre-existing on main (all five refused edges absent on main,
  MEASURED). 7f9a38d fixes it structurally: FallbackDeps.declares_native_tools replaces the function-local model_capabilities import
  that caused both cycle reds; public re-exports (core.provider_contract, policy.execution); classpath_index made public;
  KRIYA_DIRECTORY_NAME; patch-point census. tests/architecture 195 passed, mutant killed. The lifecycle smoke [enforce] was stale since
  c3b8b42 (81414c2). REDS-003 CLOSED.
- REDS-002: test_b2 was a real silent default-deny in FinalRegressionRunner (7058d28). The runtime goldens depended on order through
  PolymorphicValidator._failed_seed_keys (b740883). test_oi142_gate_view x3 (red on main) names three Kriya-owned copies (36cf370).
  test_kernel_seams x3 had stale pins (b740883). Only the docker r3 item stays open, for the owner to remove three leftover proxies.
- Requirement evidence (Run 18 0/24 verified): this is the designed result. MEASURED: the contract had no authorities; all 24 claims are
  BEHAVIOR/GENERAL; the model verifier was off. TRACED: REQ-26 ("ProtocolParserTest passes") binds no named test because
  named_existing_tests only accepts tests already in the base tree (greenfield: none). The runtime-stdout grammar only matches whole
  "It prints X when executed." statements. Widening it is rejected: a `[RESULT] PASS` literal would "verify" broker delivery and
  shutdown claims. TRACED: the desktop's --launch-id path (_launched_generate -> _generate_impl) reaches
  cli._verification_authority_selection with the folder's configuration, so an operator-approved config section
  `verification_authority` (manifest + sha256, a SEC-009 security-authority field) binds a sealed authority on a desktop run; only the
  argv flag is absent from desktop launches. The desktop has an in-app configuration approval (approveConfiguration, by configuration
  fingerprint; TRACED to the cockpit). That it covers this section end to end is INFERRED and must be rehearsed before any live run.
  Proposal (owner ruling pending): turn the kit's oracle into a sealed authority manifest covering the goal's runtime/test requirements,
  approved in the kit config. Expected to need no Kriya code (INFERRED until rehearsed).
- Follow-up gates (2026-12-18): the state_machine tier found one own regression of 7f9a38d (FallbackDeps field name; fixed f6582be).
  The rest are pre-existing at fca5ac6 (22 kernel goldens, candidate_verification_binding x2, e13 x1): ADAPTIVE-BRANCH-PREEXISTING-REDS-004.
  7f9a38d's first mutant ran in the real worktree (reverted at once); it was rerun in a verified scratch copy (killed).

### 12.13 Production-readiness continuation (owner GO, 2026-12-18) - REDS reconciled; verification authority STOPPED on a product-policy point

Commits (local, not pushed): d8d67a0 (REDS-004 closed: state_machine tier 1841 passed), ccd9a62 (S19 git-read table, two stale expectations,
five rows closed), 1f8c499 (ENFORCE-HARNESS-PLANNER-WINDOW-001: 52 masked enforce-path tests incl. S1 toolbox authority refusals reach their
assertions again; 2 newly unmasked tests attributed to 87980c7), 43040b7 (_maven_seed RETAINED refusal reader; 62 representatives of
FULL-SUITE-PREEXISTING-REDS-D3B2B7B-001 re-measured).

Containment (TRACED): the three gate-view entries keep their scope/refusal conditions (36cf370 AST pins). The MR-2 export runs through the same
`_run_maven_cmd` containment runner, using a validator built from the upstream's own approved configuration (ConfigService.resolve), inside
dependency_cache_scope. The copy is a Kriya-made state-root copy, declared by its creator and refused unless it is exactly the base tree. No
exclusion was widened. The build is always contained: `_run_cmd_with_timeout` has no host mode, and a missing profile or backend is a typed
refusal (TRACED validate.py:1895-1899, S8-ORPHAN-HOST-CODE-001, test_s8_host_branches_are_gone). mr_coordinator's own containment checks now
use path_relation (eb61bd6). Equivalently governed (TRACED).

Verification authority (Priority 2) - NOT YET BUILT (no policy stop; the GO's stop condition is not met):
1. Desktop approval CAN establish the section's authority (TRACED): approveConfiguration -> KUP configuration.approve ->
   ConfigurationService.approve -> grant_local_approval (the CLI's function), on the configuration resolved the way a desktop launch resolves it.
   The launch-resolution path passed in m1-rehearsal-4 (MEASURED, AUTHORITY-CONFIG-SOURCE-BINDING-001).
2. A limit to report, not a ruling: external_acceptance_command is operator sufficiency, so a PASS is HUMAN_ACCEPTED and the best truth is
   RESOLVED_WITH_OPERATOR_ACCEPTANCE (TRACED, requirements.py:750). VERIFIED would need a new closer, which the GO excludes.
3. One verdict applies to every covered (requirement, claim) (TRACED, authority_bundle.py:705). So the bundle's `verify` must run ONLY the checks
   that establish its covered requirements: the kit's OracleProtocolTest for the frame/encode/decode requirements, not the whole six-check
   oracle_greenfield.sh. `covers` lists exactly those requirements (one coherent group per bundle), so PASS and FAIL are both honest; every
   other requirement stays OPEN.
Next: a kit script that creates the rehearsal workspace and base commit, derives the RequirementSet from the exact launch goal through the real
segmentation, and generates the manifest with authority_template(). The kit config adds a verification_authority {manifest, sha256} section,
approved in-app (approval_status -> approve). Then one pinned owner rehearsal command. Blocker for the contained prepare phase (junit
acquisition through the registry-scoped proxy): the docker host still carries stale acquisition proxies (Priority 3), unless a verify-only
manifest runs from a sealed seed.

### 12.14 Production closure (owner GO "CONTINUE KRIYA PRODUCTION CLOSURE", 2026-12-18)

Commits (local, not pushed): f7cc754, 73cfaef, 24edaed, f9538a3, 854ff87, 7d4a358 (this section), then the Q9 negative-control fix and the T6 synthetic proofs.
- Docker (MEASURED): after the owner removed the four kriya-acq-proxy containers, the blocked real-Docker tier (r3 poisoning, containment_oci,
  finite_launch; -n 0) ran 100 passed / 4 red. All six r3 tests are green (ADAPTIVE-BRANCH-PREEXISTING-REDS-002 CLOSED). Three reds are the
  four networks kriya-acq-net-<same ids>, which are still on the daemon (the assertion text names them). One finite-launch red saw a fresh
  proxy while a second pytest session of mine was running; it passed alone. BLOCKER (owner): remove those four networks, then rerun the
  four tests alone (CONTAINER-ACQ-PROXY-LEFT-RUNNING-ORIGIN-UNKNOWN-001).
- Verification authority (Priority 2) - determination: the configuration-authority and evidence-binding invariants are established
  model-free. A desktop approval rehearsal adds nothing for them. test_15b: the in-app path (KUP configuration.approval_status ->
  configuration.approve by the reviewed fingerprint) of a verification_authority section is what `generate` binds: ONE binder, the configured
  manifest and digest. A changed digest is APPROVAL_STALE (nothing written) and refused at load. Together with test_13/14/15 and
  test_config_service:257 (all green), these prove value binding, digest binding, the single source and the KUP==CLI approval identity.
  The --launch-id entry reaches the same selection (TRACED; the launch resolution was MEASURED in m1-rehearsal-4).
  Contract, as reported: a sealed-oracle PASS is HUMAN_ACCEPTED, so the best truth is RESOLVED_WITH_OPERATOR_ACCEPTANCE (never VERIFIED
  without a new closer, which is excluded). One verdict covers every covered requirement, so the bundle's verify runs only
  OracleProtocolTest and covers only its frame/encode/decode requirements; the rest stay OPEN. Still unproven: the bundle's own contained
  execution on the kit (prepare/acquire through the registry-scoped proxy). That is the owner's pinned rehearsal, after the network
  cleanup, using scripts/adaptive_m1_rehearsal.py's approve-without---config pattern.
- Closure inventory:
  - EXPLAIN-Q9 CLOSED (f7cc754): run.closed carries the record's requirement truth for an APPLIED_REQUIREMENTS_OPEN run only; 14 kernel
    goldens carry exactly that delta, and the two kept forms carry it too, with the pinned pair recomputed from the real payload.
  - AUTHORITY-CONFIG-SOURCE-BINDING-001 CLOSED (f7cc754 + 24edaed): source binding is the documented contract. The refusal now names it.
    The desktop blocker keeps its own text, and the in-app Approve covers the launch's resolution.
  - Desktop resume: registered as DESKTOP-RESUME-UNSUPPORTED-001, P2 OPEN. It is a future capability needing owner approval; it fails
    closed.
- REDS: inventory pin 97 -> 102 (per-commit attribution); gate double signature; branch-added layout-tripwire offender
  (scripts/adaptive_m1_rehearsal.py now uses the evidence reader).
  Config contract goldens: 4 passed.
  - environment_homes: the probe's __init__-free validator lacked SO-1R seeding state. With the double given "no seed", the form is
    byte-identical to its golden, including the relative-KRIYA_STATE_DIR StateDirectoryError (MEASURED: no fail-open).
  - resolution_forms / kup_config_forms: only app digests and config fingerprints, from seven added AppConfig defaults (3621f6c, 2156132
    x2, 77d350f, c755179, f11a399, d18354f); no default changed or removed (MEASURED by dump diff a6fa956 vs HEAD).
  - T6 11 -> 9: family 2 (EDIT-FIRST) and family 3 (plan-scope producer) are test-only and remain CERTIFICATION-MECHANICAL-CLEANUP.
    Their explain contracts now have their own synthetic positive and negative proofs (mutants killed), which meets the carry bar.
  - --launch-id -> verification-authority selection -> binder is TRACED, not executed by a test: the kit rehearsal must exercise it.
- Own regression caught before handover: f7cc754 first emitted the truth on every run.closed (54 kernel goldens). It is narrowed to the one
  status Q9 reads.

### 12.15 Production closure continued (owner GO from 6bccd9b, 2026-12-18) - Docker clean; Priority-2 kit PASS and failing-oracle control
- Docker (MEASURED): the owner removed the four stale kriya-acq-net networks. The four previously failing tests then ran one by one, with no
  other Docker session, and all passed (6.81 / 5.99 / 8.36 / 10.50 s). No kriya-acq container or network was left, then or after the kit
  runs below. There is no remaining failure to attribute. The hard-kill path is still unmeasured (registry row unchanged in scope).
- Priority-2 kit: `scripts/adaptive_m1_rehearsal.py --task symptom --authority pass|fail`. It uses the existing mechanism only: no new
  closer, no new framework. The kit:
  - seals an external_acceptance_command manifest with `authority_template`, over the exact goal's `requirement_set_for` and the base HEAD.
    Its assets are the kit's pristine MainApplication/ProtocolParserTest/pom; its verify reruns the kit oracle's checks offline on a copy
    under target/. It covers REQ-1 and REQ-3 only;
  - writes `verification_authority {manifest, sha256}` into the folder's kriya.yaml;
  - approves through the desktop's own operations (KUP configuration.approval_status -> configuration.approve by the reviewed
    fingerprint);
  - launches the real `kriya generate --launch-id ... --json`, with a scripted model and the scripted host on fd 3.
- PASS (MEASURED; evidence ~/kriya-desktop-0.0.45-candidate/evidence-p2-authority-20261218/pass):
  - the KUP approval was accepted, the launch bound the approved manifest by its digest, and the contained authority ran (prepare through
    the registry-scoped proxy, verify offline) with AUTHORITY_PASSED;
  - REQ-1/REQ-3 closed by external_acceptance_command; requirement truth RESOLVED_WITH_OPERATOR_ACCEPTANCE, verified 0, accepted 5/5
    (never VERIFIED);
  - run SUCCESS after change_approval, and the kit's own oracle passed on the applied project.
- FAIL control (MEASURED; evidence .../fail): the same oracle, which ends with an explicit FAIL.
  - The run reported "REQUIREMENT ACCEPTANCE FAILURE ... the operator's sealed acceptance check ... refused" for exactly REQ-1 and REQ-3.
  - One final-authority repair attempt followed, and the run stopped FAILURE (exit 1).
  - No change was offered for approval and nothing was applied. Truth OPEN_REQUIREMENTS, accepted 0, REQ-1/REQ-3 pending.
  - The first FAIL run (kept: .../fail-run1-predicate-v1) showed the same product behaviour. Only my kit predicate failed it, because it
    looked for the literal reason code AUTHORITY_FAILED, which the run never prints. The predicate was corrected to the refusal evidence,
    and the case was rerun once.
- Closed by this kit: the --launch-id -> selection -> binder path that 12.14 left TRACED is now EXERCISED (MEASURED).
- CORRECTION (same day, after review): the line above that attributed the failing control's stop to the scripted model was wrong, and the
  first two FAIL runs did NOT prove the negative case. Their repair attempt (attempt 2, fallback_targeted, on the kept candidate) stopped
  on INCOMPLETE GENERATION, so the sealed check never judged the repair.
  - Root cause, CONFIRMED by a probe of the decision's inputs on the real path (evidence .../prefix-probe): the adaptive answer listed
    Protocol.java (already changed by attempt 1, in state.all_files_written) as NO CHANGE. spec_compliance._verified_no_change_proposal
    then rejected the whole proposal.
  - Product defect ADAPTIVE-REPAIR-CARRIED-WRITE-NO-CHANGE-001, fixed in 73aa5d0 (adaptive_developer.untouched_planned_files): regression
    test, mutant killed, adaptive M1 file 37 passed.
- The kit predicates were tightened, because the first ones accepted the defect.
  - FAIL now requires: every attempt stops on the sealed check's refusal; no INCOMPLETE GENERATION; at least 2 refusals; nothing
    authority-closed, offered or applied; accepted 0.
  - PASS now requires: the authority closed exactly REQ-1/REQ-3 and the person accepted exactly REQ-2/4/5 at final approval
    (TERMINAL_REQUIREMENT_ACCEPTANCE_RECORDED, "never reported as verified"). This answers why accepted is 5/5 while the bundle covers two.
  - On the pre-fix FAIL evidence, the new predicate is False (negative control).
- Post-fix kits, FAIL then PASS, sequential (MEASURED; evidence .../postfix):
  - FAIL: 2 attempts, both REQUIREMENT ACCEPTANCE FAILURE; no INCOMPLETE GENERATION; accepted 0; nothing offered or applied; FAILURE.
    Q9: last_recovery_decision failure_type=requirement_acceptance, stop_exhausted.
  - The oracle did NOT run a second time (MEASURED: attempt 2's quality gate passed at 12:42:08.108 and the attempt failed 15 ms
    later; the oracle takes about 40 s). The scripted repair re-produced byte-identical bytes (same after_digest as attempt 1), so the
    recorded refusal of that exact candidate was reused. That is evidence binding, not re-judgment.
  - The re-judgment of DIFFERENT bytes is proven by the repair case below.
  - PASS: SUCCESS; RESOLVED_WITH_OPERATOR_ACCEPTANCE (verified 0); authority_closed [REQ-1, REQ-3]; person_accepted [REQ-2, REQ-4,
    REQ-5]; kit oracle PASS.
  - Docker: 0 kriya-acq containers and networks afterwards.
- Refused -> repaired -> accepted (`--authority repair`; MEASURED; evidence .../postfix/repair). This path was unreachable before 73aa5d0
  and is now open:
  - Conversation 1 weakens the application's body check in MainApplication.java. Its gates pass (the runtime run prints PASS). The
    sealed check restores the pristine application and refuses REQ-1/REQ-3.
  - The repair conversation, on that kept candidate, fixes Protocol.java and restores MainApplication.java byte-for-byte. The sealed check
    judges the new bytes and passes them.
  - Result: SUCCESS; RESOLVED_WITH_OPERATOR_ACCEPTANCE, verified 0; authority closed [REQ-1, REQ-3]; person accepted [REQ-2, REQ-4,
    REQ-5]; applied only Protocol.java (the fix); MainApplication.java at its base bytes; staged == applied; kit oracle PASS; 2
    conversations.
- Sibling proof for the changed producer (MEASURED; evidence .../postfix/greenfield-s1-gives-up): the greenfield rehearsal
  `--s1-gives-up` passes. In that rehearsal a unit retries on its own kept candidate (s1's POM), and s6 runs owner recovery, which s8
  retries after. Result: SUCCESS, 11 conversations, the expected bytes, staged == applied, kit oracle PASS, no INCOMPLETE GENERATION.
- Found, not blockers:
  - RESULT-REFUSED-REQUIREMENT-OUTCOME-PENDING-001 (P3 OPEN): the final outcomes say 'pending', not refused, for the covered requirements.
    Fail-closed; Q9 names the cause.
  - The hidden oracle's printed lines reached the repair request, a live-path instance of AUTHORITY-OUTPUT-CONFIDENTIALITY-001 (P2 OPEN,
    owner-ruled non-blocking, target: next backend build). This kit's oracle prints only public lines.
- Unproven: live model behaviour only.
- Unchanged: DESKTOP-RESUME-UNSUPPORTED-001 stays an unimplemented capability (P2 OPEN, fails closed; no resume work). The nine T6
  failures are kept for final certification, with their synthetic positive and negative explain proofs.
- Two post-run kit edits, not rerun as whole rehearsals:
  - The sealed manifest is saved as sealed-authority.json, because the evidence-store layout tripwire (test_lr_r1_m1_layout_tripwire)
    reserves the literal manifest.json. Only the file name changed: the bytes and the asset set are the same, and both variants bind
    through load_authority_bundle with the expected digest (MEASURED).
  - The PASS predicate now requires truth == RESOLVED_WITH_OPERATOR_ACCEPTANCE (it was != ALL_VERIFIED), and the recorded PASS summary meets
    it.

### 12.16 Final certification preparation (owner GO "KRIYA FINAL CERTIFICATION PREPARATION", 2026-12-18, base c59a32b)

**AUTHORITY-OUTPUT-CONFIDENTIALITY-001: CLOSED.**

- Determination: which oracle output is authorized.
  - The sealed authority is `visibility: hidden`. This is the only value `load_authority_bundle` accepts, and it means "never in a prompt".
  - Nothing the oracle writes (stdout, stderr, verdict.json) has a canonical authority to disclose it. It can echo hidden assets
    (MEASURED, B2 2026-12-04: javac echoing the hidden test).
  - So the oracle's own bytes are CONFIDENTIAL.
  - AUTHORIZED for a model: Kriya-derived facts about data the Developer already holds. That is the refused requirements and their
    statements (goal text), the fact that the sealed check refused this candidate, and which of the given candidate files the output names
    by exact path (the rule `attribute_owners` already uses).
  - "Sanitized repair diagnostics" is read as exactly that set.
  - An oracle-declared public channel (a verdict.json field, a manifest flag, public.txt) would be a new disclosure contract. It is not
    built; it needs an owner ruling (see 2026-12-04 constraint).
- Producer (MEASURED, pre-fix): `actionable_authority_failures` forwarded stdout_tail and stderr_tail (2000 characters each) into three
  model requests:
  - `final_authority_repair.recovery_context` (the reopened owner);
  - `early_acceptance_text` (the unit's retry);
  - the final gate's attribution triage.
  - In the kit's repair run, the oracle's Maven [ERROR] lines and `ORACLE FAIL [REQ-3]` sat inside the retry text
    (evidence-p2-authority-20261218/postfix/repair/generate.log 218-223).
- Corrected boundary (one owner): `final_authority_repair.model_visible_refusal(diagnostics, candidate_files)`, the one module that composes every model-facing refusal text (placed there, not in authority_bundle, by the import-direction guard: no new edge).
  - `recovery_context`, `early_acceptance_text` and the new `final_authority_repair.triage_text` render the refusal only through it.
  - `actionable_authority_failures` is unchanged. Its raw values stay the operator's evidence and the input of the deterministic
    `attribute_owners` (model-free; attribution unchanged).
  - Operator evidence: the final gate's closure attempts, and `requirement.early_acceptance` `verdicts[].operator_only_output`.
    That second copy was added because the kit's FAIL control MEASURED that a run stopping on early refusals has no final closure
    attempts. Before this fix, its only copy of the output was the model-facing message.
- Superseded contract, recorded: the EARLY-REQUIREMENT-ACCEPTANCE-001 "the sealed oracle's output is development feedback" exposure, as
  ruled out by the 2026-12-04 P2 ruling.
  - Four `test_mr2_coordinator.py` assertions and one in `test_early_requirement_acceptance_001.py` now assert the hidden line ABSENT and
    the Kriya-derived facts present.
  - Scenario C triage now attributes from the requirement statements and the files' code. Its corroboration rule is unchanged.
- Proof:
  - B2 reproducer: the preserved seal-578cc3e1 FAIL outputs, replayed through the dev tree. table 21->0, apidiff 9->0, apicompile 15->0,
    probe 27->0, compile 0->0 hidden items; attribution unchanged in all 5
    (~/kriya-brownfield/b2-desktop/evidence/confidentiality-20261218-devtree; the original Docker harness re-run was INDETERMINATE, because
    its Maven cache was never preserved; kept).
  - Negative control (test): a marker on the oracle's stdout and stderr appears in none of the four model texts, while `attribute_owners`
    still reads the raw path.
  - Mutants: 6/6 killed. Raw output restored in recovery_context, early_acceptance_text, the inline triage, triage_text and the boundary
    itself; attribute_owners fed the sanitized text.
  - The boundary function and the kits first lived in authority_bundle. tests/architecture/test_import_direction refused the new
    final_authority_repair -> authority_bundle edge, so the function was moved, body unchanged, into final_authority_repair (no new edge,
    no allowlist entry). The kits and mutants ran on the pre-move location; the focused and adjacent tests ran again after the move.
- Kit (`--authority`, a per-run marker on the oracle's stdout and stderr, the FULL bytes of every chat request scanned; MEASURED, evidence
  ~/kriya-desktop-0.0.45-candidate/evidence-p2-authority-20261218/confidentiality-postfix{,-v2,-v3}):
  - repair: refused, then repaired, then SUCCESS. 22 requests, 0 marker hits, 0 oracle-line hits; only Protocol.java applied.
  - pass: SUCCESS, RESOLVED_WITH_OPERATOR_ACCEPTANCE, verified 0. 21 requests, 0 hits.
  - FAIL control v3: 4 refusals, FAILURE, nothing offered or applied. 33 requests, 0 hits; the marker IS in the operator's evidence.
  - FAIL v1/v2 stayed FAIL only because of my kit predicate (first it read result closure attempts, then record headers instead of the
    mirrored event bytes). Product facts were identical; both kept.
  - Docker: 0 kriya-acq containers and 0 networks after every batch.
- Live-run readiness: `scripts/adaptive_m1_rehearsal.py --task symptom --authority pass --live`.
  - It runs the real `kriya generate --launch-id` from the dev venv. A recording pass-through sends every model call to the real local
    Ollama, with no scripted answer.
  - Predicates are outcome-neutral: either SUCCESS after a sealed PASS (authority closed REQ-1/REQ-3, RESOLVED_WITH_OPERATOR_ACCEPTANCE,
    verified 0, staged == applied, kit oracle PASS), or not SUCCESS with nothing applied and REQ-1/REQ-3 unaccepted. In both cases:
    0 hidden-marker hits across every request, an approved and bound manifest, and no authority refusal.
  - The same path was rehearsed model-free with a scripted stand-in behind the pass-through (KRIYA_KIT_REAL_OLLAMA): PASS,
    SUCCESS_SEALED_PASS. Every role was served, no violations.
  - The live predicate's not-SUCCESS branch is NOT rehearsed. The product behaviour on that branch is the FAIL control above.
  - The installed desktop 0.0.45 (backend 69e3e07) must NOT be used: it lacks 73aa5d0 and this fix.
- Release limitation, explicit: a desktop run cannot be resumed (DESKTOP-RESUME-UNSUPPORTED-001, P2 OPEN, fails closed).
  - A `--launch-id` run refuses `--resume`, and the cockpit's "Run again" starts a new run.
  - Out of the current implementation scope by owner ruling. It is listed as a known limitation of this release candidate.

**Live kit: the person's decisions are never scripted** (found in review before any live run).
- Problem: `--live` first auto-approved every review, as the scripted kits do. That would have recorded the person's acceptance of
  REQ-2/4/5 that nobody gave.
- Fix: in `--live`, each review shows what the desktop shows, through the same KUP reads, and the owner answers approve or reject at the
  terminal. The reads are `change_approval.review` (the proved diff) and `runtime_command.review` (the proved commands).
- New outcome-neutral branch, OWNER_REJECTED_NOTHING_APPLIED: nothing applied, nobody accepted anything for the person, verified 0. The
  sealed check may have closed REQ-1/REQ-3 before the final approval; that is operator acceptance of the check, never VERIFIED.
- Rehearsed model-free with answers piped in (approve the runtime command, reject the change): kit PASS, OWNER_REJECTED_NOTHING_APPLIED,
  0 marker hits.
- Carried, unchanged: RESULT-REFUSED-REQUIREMENT-OUTCOME-PENDING-001 (P3). The registry requires an owner decision on the result-truth
  contract first. On a refused live run, "pending" for REQ-1/REQ-3 means the sealed check refused the candidate (Q9 names it).

**T6-SCENARIO-PREMISES-SUPERSEDED-001: CLOSED.**
- The 10 remaining reds are the 9 T6 tests plus equivalence[output_budget_fallback], which has the same root. Each is re-premised on its
  own real path to the current contract, MEASURED first.
- Family 2 (EDIT-FIRST): the large file under a 1024-token ceiling is dispatched in one call, with or without patch capability and also
  after an anchor miss. No pre-dispatch refusal and no fallback transition is produced any more.
- Family 3 (misdirection route removed): s2 stops on no_progress. There is no plan-scope conflict and no controller event.
- The superseded explain branches keep their synthetic proofs; a Q4 refused-call case was added. Dispositions per test are in the
  registry row.
- Negative control: reverting EDIT-FIRST in a scratch copy fails all 6 family-2 rewrites.
- Family-3 rewrites assert the measured current behaviour. No mutant reintroduces the removed route cheaply, so they have no mutant
  proof (stated, not hidden).

**Final certification status, honest.** FULL-SUITE-PREEXISTING-REDS-D3B2B7B-001 (P2 OPEN) still lists about 40 pre-existing red families.
Their first-wrong-decision tracing is not done (CERTIFICATION-MECHANICAL-CLEANUP unless a trace finds a product defect). Under the standing
rule that all such cleanup is resolved before FINAL certification, this candidate can be product-certified (no red outside the known
ledger) but not FINAL-certified until those families are traced.
