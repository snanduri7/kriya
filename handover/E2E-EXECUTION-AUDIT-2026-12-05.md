# End-to-end execution correctness and performance audit (2026-12-05)

Owner directive "END-TO-END EXECUTION CORRECTNESS + MEASURED PERFORMANCE OPTIMIZATION". Base: branch `agentic-core` at fa4f3a3, staged app 0.0.9 with bundled backend ec3d249.

**Sources (read-only):**
- Scenario D attempt evidence:
  - live-1: `~/.kriya/state/attempt-evidence/20261204T101049-a8844365` (backend e754519, installed app 0.0.4);
  - live-4: `~/.kriya/state/attempt-evidence/20261204T205757-a6c4684c` (backend e841b97).
- Current source at fa4f3a3.

**Method:**
- No model call.
- The scripts are in the session scratchpad, which is not kept:
  - `calls.py`: per-call table;
  - `prefix.py`: byte-level longest shared prefix against every earlier request, plus identical-request detection;
  - `gaps.py`: non-model gaps;
  - `pdiff.py`: planner request diff.
- Every number below can be recomputed from `records.jsonl` and the blobs: `model.result.elapsed_seconds`, `model.response.provider_metadata.prompt_eval_ms`, `gate.result.duration_seconds` and the gap before each `approval.decision` event.

**Labels:** MEASURED, TRACED, INFERRED, UNKNOWN (ENGINEERING_RULES section 2).

## 1. Lifecycle and authority flow

This section covers the boundaries traced in this session and in s10. Anything not read in either is marked UNKNOWN; there was no new sweep.

| # | Boundary (upstream owner -> consumer) | Identity / freshness | Retry may repeat? | Model-visible? | Status |
|---|---|---|---|---|---|
| 1 | Run admission: `run_coordinator.begin_mutating_run` -> everything | run_id, workspace id, Kriya source identity read once | n/a | no | TRACED |
| 2 | Config + authority: `resolve_config_state` -> `AppConfig` -> durable approval | config digest; production seal checked twice by one predicate | n/a | no | TRACED (Track A) |
| 3 | Generation clock: `claim_run_generation_clock` -> llm/embedding/validator/attempt admission | paused inside every `human_wait()` (approval, runtime-command review, verifier repair/semantic, skill gap/conflict callbacks, web lookup) | n/a | no | TRACED; MEASURED (live-1 waits 1262 s excluded, s8 refusal reconciles) |
| 4 | Skills: `stage_analysis` 1.1-1.3 -> convention prompt | skills digests pinned by kit; conflict check per unit until SKILL-CONFLICT-RECHECK-001 | YES before the fix: byte-identical checker requests per unit | yes (rules in every Developer/Planner request) | MEASURED, FIXED |
| 5 | Planner -> plan validation -> repair | plan fingerprint; repair carries MUST PRESERVE + MUST FIX + exact corrections | each repair is a full new request (prefix reuse 8.6-10.6 KB of 98-124 KB) | yes | MEASURED |
| 6 | Plan -> unit Developer request (`generation_manifest`, `planning_request`) | unit's own planned files only | n/a | yes | MEASURED gap: no plan-wide file inventory (DEVELOPER-PLAN-FILE-INVENTORY-001) |
| 7 | Developer response -> parse/adoption -> `candidate_transaction` (whole-file authority, D1) | revision-bound digests; permitted-file authority per request (ec3d249) | identical repair request now refused (P6, 1ecbe4a) | n/a | TRACED (s10) |
| 8 | Candidate -> compile/tests gates (OCI) | candidate tree | per attempt | gate output tail is model-visible on failure | MEASURED (live-4: compile 33 s for 10 runs, tests 26 s for 9) |
| 9 | Unit review (Reviewer, pre-approval) -> change approval (human) -> apply | the review is reused at the terminal ("no second Reviewer call") | n/a | review is model text: evidence, not authority | TRACED |
| 10 | Failure -> recovery coordinator / owner recovery (permitted scope) | persisted approved owner subtask | bounded by retry budgets + no-progress classifier | yes (original failure + latest feedback as separate facts) | TRACED (s10), contained check PASS for the XML repair |
| 11 | Runtime verification (s7): judgment model call -> `mvn exec` (killed at 90 s) -> grading | deadline-bound | per recovery | stdout tail visible | TRACED |
| 12 | Terminal: final regression -> sealed authority oracle (own 1800 s timeout) -> terminal approval (paused) -> commit | oracle binds the manifest digest; no model call after s7 | n/a | oracle public view only on FAIL (`project_oracle_output_is_model_visible`) | TRACED |
| 13 | Resume, milestone path, brownfield baseline | - | - | - | UNKNOWN here (not on the D greenfield path; not re-read) |

## 2. Planning: call by call, and why 714 s vs 4.4 min

| Run | Call | Input (msg bytes / tokens) | Prefill s | Generate s (approx.) | Output tokens | Shared prefix with previous planner request | Repair reason (MUST FIX) |
|---|---|---|---|---|---|---|---|
| live-1 | 1 | 93,296 / 21,042 | 58.0 | 102 | 3,455 | - | - |
| live-1 | 2 | 124,212 / 27,088 | 109.4 | 147 | 3,572 | 8,590 B | skill integration decision `ignite-java17:spring-xml-startup-mechanism` spans s7/s8, not recorded |
| live-1 | 3 | 124,303 / 27,149 | 140.0 | 156 | 3,562 | 10,564 B | the relationship it added had consumer s7 before provider s8 |
| live-4 | 1 | 93,296 / 21,042 | 58.2 | 56 | 1,938 | - | - |
| live-4 | 2 | 109,857 / 24,377 | 75.9 | 61 | 1,953 | 8,590 B | s4 must require `maven-project-setup` and depend on s1 |

**Explanation of 714 s vs 260 s (MEASURED):**
- Live-1 needed two repairs, live-4 one.
- Live-1's plans were about 1.8x longer: 3.5k vs 1.9k output tokens at about 23 tok/s, and generation dominates.
- Live-1's repair prompts were larger (124 KB vs 110 KB): an 11-unit plan plus a 13.4 KB MUST PRESERVE list.
- Prefill grows superlinearly with prompt size: 58 s at 21k tokens, 140 s at 27k.

**Repair content (MEASURED):** both repairs carried exact, actionable facts:
- subtask ids;
- the capability;
- the provider file;
- "add s1 to s4.depends_on".

**Repair content (INFERRED):** live-1's second repair was partly predictable. The integration-decision rule asked the model to add the relationship but never said the provider must already be upstream. The validator enforced that ordering one step later, so a cheaper boundary existed: the first repair text.

**Prefix reuse (MEASURED, TRACED):**
- The repair request puts "Repair the previous structured engineering plan..." at byte 0 of the user message.
- So only the 8.4 KB system message is shared with the first request.
- The goal and roughly 60 KB of Skill text follow that header and are re-prefilled.
- This is new evidence for the held PLANNER-PREFIX-REUSE-001. It was not changed.

Below the plan contract, the Developer does not see the plan's other files. See section 4, D1.

## 3. Reconciled time and measured waste

### Live-4

All figures are MEASURED.

| Component | Seconds | Notes |
|---|---|---|
| Wall time, run open to last record | 3,254 | |
| Model calls, total | 2,716 (83%) | |
| - Developer, 16 calls | 1,847 | prefill 1,290, generate about 557 |
| - Skill Conflict Checker, 30 calls | 338 | 27 byte-identical repeats; FIXED |
| - Planner, 2 calls | 260 | |
| - Reviewer, 8 calls | 181 | |
| - Run verifier, 10 calls | 77 | |
| - Unattributed | 12 | |
| Gates (OCI Maven: pom_validate 114, compile 33, tests 26, runtime 68) | 241 | |
| Human approval waits (8) | 61 | excluded from the budget |
| Probable runtime-command review | ≤ 92 | INFERRED; excluded |
| Remainder (orchestration, git worktree, indexing) | about 140-230 | |
| **Counted (budget) time** | **about 3,100-3,190** | |

### Live-1

All figures are MEASURED.

| Component | Seconds |
|---|---|
| Wall time | 3,465 |
| Human approval waits (7) | 1,262 |
| **Counted time** (3,465 - 1,262) | **2,203** |

Against its 2,400 s budget, live-1 had about 197 s left. That matches the recorded s8 refusal (199 s < 210 s required).

The owner's earlier "1,267 s" is this live-1 approval total; the 5 s difference comes from where the gaps are measured.

Live-1's model time was 1,658 s and its gates 509 s. Gate cost per unit has since fallen about 8x (live-4), so that cost does not count as outstanding.

### Top measured waste on the current 0.0.9 path

1. **Developer prefill: 1,290 s in live-4 (40% of counted time).**
   - Consecutive Developer requests share 31-400 bytes, because the file path sits in the system prompt at about byte 150.
   - The ~60 KB of identical Skill text follows unit-specific context.
   - Where a long prefix was shared, prefill fell sharply:
     - calls 51→52: 85 KB shared, 78 s → 37 s;
     - calls 63→64: 100 KB shared, 102 s → 33 s.
   - The KV cache survives intervening requests: repeated checker calls prefilled in 20-40 ms. It does evict after very large prompts: calls 44-46 took 7-14 s.
   - Achievable saving: INFERRED, bounded at about 35-60% of Developer prefill. Not measured, because it needs a prompt-order change: DEVELOPER-PREFIX-REUSE-001, held for a ruling.
2. **Skill Conflict Checker repeats: 290 s in live-4, about 200 s in live-1.** FIXED in this change (SKILL-CONFLICT-RECHECK-001).
3. **Planner repair prefix: about 60-70% of each repair's prefill** (live-4 76 s; live-1 249 s). Held: PLANNER-PREFIX-REUSE-001.
4. **Already fixed in 0.0.9, not counted:**
   - the identical s6 repair requests, calls 64-66 (P6, 1ecbe4a);
   - the live-1 Maven gate cost.

## 4. Correctness findings, separated from model mistakes

| ID | First wrong or wasteful decision | Owner | Evidence | Cost | Smallest correction | Authority / security risk | Class | Priority |
|---|---|---|---|---|---|---|---|---|
| D1 DEVELOPER-PLAN-FILE-INVENTORY-001 | s1 writes pom.xml's `exec.mainClass` without seeing that the approved plan puts the entrypoint at `src/main/java/com/example/MainApp.java` (s6) | `generation_manifest` / `planning_request` (Developer request assembly) | MEASURED: 0 occurrences of `MainApp` in the s1 request; the manifest lists only pom.xml; the model chose `com.example.ProtocolApp` | live-4: s7 #1 + s1 recovery, about 9 counted min | Render the approved plan's planned files (path, owning subtask, "context only, not yours to write") in every Developer request | Low: plan paths are already model-authored and model-visible; grants no write scope (negative control needed) | CONFIRMED PRODUCT CONTRACT GAP (that the model would use it is INFERRED) | 1, needs ruling |
| P1 DEVELOPER-PREFIX-REUSE-001 | Developer prompt order puts per-file content before identical Skill text | `agent.py` Developer system/user assembly | MEASURED (above) | up to about 7-13 min per D-sized run (INFERRED bound) | Stable instructions + Skills first; file path and per-attempt content last; content byte-identical | Model-visible ordering change; Skills stay complete | MEASURED PERFORMANCE WASTE | 2, needs ruling |
| P2 SKILL-CONFLICT-RECHECK-001 | Same checker question asked for every unit | `stage_analysis` 1.3 | MEASURED 27 identical requests | 290 s in live-4 | Per-run memo (done) | None: the per-unit resolution is unchanged | MEASURED PERFORMANCE WASTE | DONE |
| P3 PLANNER-PREFIX-REUSE-001 | Repair header at user-message byte 0 | planner repair assembly | MEASURED | 76-249 s per run | Repair section after goal + Skills | Model-visible | MEASURED PERFORMANCE WASTE (held earlier) | 3, ruling |
| C1 SKILL-CONFLICT-FALSE-POSITIVE-001 | Checker flags non-conflicts on every call | `check_skill_conflicts` | MEASURED 30/30 calls spurious | none on the desktop (declined); interactive CLI could delete a Skill rule | Characterize; never let a model-flagged conflict remove a rule without a shared-setting check | Skill-authority risk on the CLI only; live-5 has no stored resolution (MEASURED) | CONTRACT RISK | 4 |
| M1 | `MainApp` never closes the `ClassPathXmlApplicationContext` (the comment claims it does) | model | MEASURED contained check (REQ-5 exit 124) | s7 hang + repair | none in Kriya (the goal states the requirement; the s7 gate kills at 90 s and fails truthfully) | - | MODEL BEHAVIOUR | - |
| M2 | `igniteNode` bean missing from the XML | model | MEASURED live-4 | owner recovery (now accepted by ec3d249) | - | - | MODEL BEHAVIOUR | - |
| I1 | Approval before compile/tests | policy | TRACED | none counted | - | - | INTENTIONAL POLICY | - |

**What the top items would change:**
- **D1** changes the s1 decision "what class does the build file launch" from a guess to the plan's file. Proof: replay the live-4 s1 request with the inventory, show `MainApp.java` is present, and show that a write to it is still refused.
- **P1** changes nothing the model is told, only the order. Proof: the same request pair measured before and after for `prompt_eval_ms`, with the Skill text byte-identical.

## 5. Budget policy: proof and implications

Implemented: GEN-BUDGET-LONG-TASK-001.

| Case | Result | Proof |
|---|---|---|
| Default production | 3600 | `test_runtime_profile_production_expands_to_sealed_safe_posture` |
| Explicit 1..7200 | accepted by the seal | `test_runtime_profile_production_accepts_an_explicit_generation_budget_up_to_two_hours` |
| AppConfig validator | 7200 accepted, 7201 refused | `test_runtime_profile_production_model_validator_refuses_a_budget_above_two_hours`, `test_direct_production_app_config_accepts_only_a_bounded_deadline` |
| null, 0, bool, 7201 | refused | `test_runtime_profile_production_rejects_contradictory_overrides` |
| 7200 (production) in a repository config | runs only after the operator's durable approval | `test_a_production_two_hour_budget_runs_only_with_the_operators_approval` |
| 7201 | refused before any approval | `test_a_production_budget_above_two_hours_is_refused_before_any_approval` |
| Human waits, model deadline | unchanged; existing tests pass | `tests/test_w37_human_wait_clock.py`, `test_w35_typed_boundaries.py` (27 passed) |

Mutants: 3 killed (maximum widened by one; `<=` → `<`; maximum = ceiling).

**Total-runtime implications (TRACED):**
- The budget bounds counted generation time only.
- Wall time also includes:
  - human waits, unbounded apart from each review's own `APPROVAL_WAIT_SECONDS=3600`;
  - the terminal oracle, own timeout 1800 s, not deadline-bound;
  - the final regression, with its own gate timeouts;
  - commit.
- So a 7200 s run can last about 2 h of model and gate time, plus waits, plus up to about 30 min for the oracle.
- Retry counts, the 120 s admission reserve and the no-progress classifier are unchanged. A longer budget lets a run reach those limits; it does not lift them.

## 6. Remaining blockers and status

See the hand-off message: GO/NO-GO for one D run depends on the owner's ruling on D1 and P1 before the single candidate is built.
