"""ADAPTIVE-DEVELOPER-001 (owner GO 2026-12-14, M1 Checkpoint A) and ADAPTIVE-DEVELOPER-002 (owner GO 2026-12-15, Checkpoint B): one
unit's Developer as ONE governed tool conversation.

Checkpoint B widened what the conversation may do, each through its existing owner: create the files the validated plan marks ``create``
for this unit (``write_file``, the same AuthorizedFileWriter and revision binding), search and inspect the repository (``find_symbol``,
``find_callers``, ``search_code``, ``inspect_member``: the investigation dispatcher and its authorized reader), run the project's tests
(``retest``: the validator's contained test gate) and run the application (``run_app``: the runtime-verification gate itself - its judged
command, RuntimeCommandDecision review, containment, deadline and evidence; no command text from the model). A later conversation may go
to a configured fallback model: the retry owner's fallback selection, which skips (attempt-scoped, typed) a fallback without native tool
calls.

``autonomy.developer_mode: adaptive`` (value-gated, kriya/config/authority.py). In place of the pipeline's per-file generation,
``run_attempt`` gives the unit to the existing tool loop (kriya/workflow/self_correction.py, PURPOSE_DEVELOP): the model reads,
edits through the loop's AuthorizedFileWriter inside the unit's planned write scope, runs the contained build check
(PolymorphicValidator, the same validator the unit's gates build), sees every real result and corrects. Its "done" is only a
completion request: the loop answers it with a real check of the current bytes. Everything after the conversation is the
unchanged attempt: the loop's writes are bound into the candidate (candidate_transaction.bind_self_correction_writes), the
candidate transaction, completeness, the unit's gates, terminal gates, requirement truth, final approval and commit judge it.

What it never does: write outside the unit's planned scope (a needed file outside it stops the unit, PLAN_SCOPE_INSUFFICIENT);
widen any scope; fall back to pipeline generation or pipeline recovery (targeted fix, sibling reuse, no-change carry,
convergence, verifier replay, same-session edit repair - see the guards in attempt.py and enforce_loop.py); execute
model-authored content where human-in-the-loop requires a per-unit source review first (Gap B): there it refuses with a typed
reason. Attempt budgets stay with the retry owner; a fresh attempt is a fresh conversation given the last real failure.
"""

import os
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

DEVELOPER_MODE_ADAPTIVE = "adaptive"

# The tool loop's purposes and the incidents of a develop conversation (kriya/workflow/self_correction.py imports them from here, so this
# module stays a leaf of kriya.workflow: it imports no workflow module, and no import cycle runs through it).
PURPOSE_REPAIR, PURPOSE_DEVELOP = "repair", "develop"
INCIDENT_BUDGET_EXHAUSTED, INCIDENT_RUN_DEADLINE = "turn_budget_exhausted", "run_deadline"

# Typed refusals of an adaptive attempt (reason codes; the attempt raises them as deterministic stops, never a fallback).
ADAPTIVE_REQUIRES_FINAL_CHANGE_REVIEW = "ADAPTIVE_REQUIRES_FINAL_CHANGE_REVIEW"
ADAPTIVE_MODEL_NOT_TOOL_CAPABLE = "ADAPTIVE_MODEL_NOT_TOOL_CAPABLE"
ADAPTIVE_NO_WRITABLE_SCOPE = "ADAPTIVE_NO_WRITABLE_SCOPE"
ADAPTIVE_CREATE_UNSUPPORTED = "ADAPTIVE_CREATE_UNSUPPORTED"
ADAPTIVE_AFTER_SOURCE_REVIEW = "ADAPTIVE_AFTER_SOURCE_REVIEW"
ADAPTIVE_REFUSALS = frozenset({
    ADAPTIVE_REQUIRES_FINAL_CHANGE_REVIEW, ADAPTIVE_MODEL_NOT_TOOL_CAPABLE, ADAPTIVE_NO_WRITABLE_SCOPE, ADAPTIVE_CREATE_UNSUPPORTED, ADAPTIVE_AFTER_SOURCE_REVIEW,
})
# The failure types an adaptive attempt raises (classified in kriya/workflow/open_findings.py; the refusal is a run stop in
# retry_strategy, the unresolved conversation consumes one attempt of the retry owner's budget).
ADAPTIVE_REFUSED_FAILURE = "adaptive_developer_refused"
ADAPTIVE_UNRESOLVED_FAILURE = "adaptive_developer_unresolved"

ADAPTIVE_CONVERSATION_EVENT = "developer.adaptive_conversation"
# The unit's attempt budget in adaptive mode (kriya/workflow/development_loop.py): the first conversation and ONE fresh conversation given
# the first one's real failure. Each conversation has autonomy.developer_adaptive_max_turns turns.
ADAPTIVE_MAX_ATTEMPTS = 2
# The gate label the loop's writes are bound under (candidate_transaction.bind_self_correction_writes: source
# "gate.adaptive_developer.self_correction").
ADAPTIVE_BINDING_GATE = "adaptive_developer"

_TASK_SECTION_CHARS = 12000
_LAST_CHECK_CHARS = 4000


def adaptive_enabled(config: Any) -> bool:
    """The one reader of the mode (fail closed: anything but the exact value is the pipeline)."""
    return getattr(getattr(config, "autonomy", None), "developer_mode", None) == DEVELOPER_MODE_ADAPTIVE


class AdaptiveRefusal(Exception):
    """A typed refusal to run an adaptive attempt; ``reason_code`` is one of ADAPTIVE_REFUSALS."""

    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(f"{reason_code}: {message}")
        self.reason_code = reason_code
        self.message = message


@dataclass(frozen=True)
class AdaptiveScope:
    readable: List[str]
    writable: List[str]
    # Files the validated plan has this unit CREATE, inside its write scope, absent when the conversation starts (write_file only).
    creatable: Tuple[str, ...] = ()


@dataclass(frozen=True)
class AdaptiveTools:
    """The conversation's tools beyond the loop's own, each answered by an existing owner (resolved by attempt.py)."""

    schemas: List[Dict[str, Any]]
    handlers: Dict[str, Callable[[Dict[str, Any], Dict[str, str]], Awaitable[str]]]
    # ADAPTIVE-OWNER-RECOVERY-001: the conversation's last real application run, as its tool recorded it ("run_app": {"failure": the gate's
    # Failure or None, "written": the conversation's write revisions the run executed}); read by ``ground_failure`` when it ends unresolved.
    executions: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AdaptiveDeps:
    """The attempt's own owners, resolved by attempt._adaptive_deps() at call time (nothing here is a new authority)."""

    new_candidate_validator: Callable[[Any], Any]
    resolve_candidate_toolchain: Callable[[Any, Any, Any], None]
    as_developer: Callable[[Any], Any]
    request_capacity: Callable[[Any], Any]
    record_scope_conflict: Callable[[Any, Any, Any, str], None]
    bind_writes: Callable[[Any, Any, Any, str], None]
    load_loop: Callable[[], Any]
    run_deadline: Callable[[Any], Optional[float]]
    tracked_files: Callable[[str], List[str]]
    read_allowed: Callable[[str, str], bool]
    # ADAPTIVE-DEVELOPER-002: the plan's validated creates for this unit; the conversation's model (the retry owner's selection, entered
    # through the Developer model entry: model.transition, qualification-based substitution); its tools beyond the loop's own.
    planned_creates: Callable[[Any], List[str]]
    model_kwargs: Callable[[Any, Any], Dict[str, Any]]
    tool_capable: Callable[[Any, Optional[str]], bool]
    extra_tools: Callable[[Any, Any, Any], AdaptiveTools]
    # ADAPTIVE-OWNER-RECOVERY-001: canonical deterministic attribution of the unresolved conversation's last real failure of its final bytes
    # (the final build check, else the last application run); the grounded files outside the unit's write scope, recorded as the unit's
    # grounded plan-scope conflict - or [] (nothing grounded outside the scope: the conversation's own outcome stands).
    ground_failure: Callable[[Any, Any, Any, AdaptiveTools], List[str]]


def refusal_before_conversation(ctx: Any) -> Optional[AdaptiveRefusal]:
    """Why this attempt may not run adaptively, if it may not (checked before any model request or execution). The context
    fields are read directly: a renamed field fails loudly, never silently disabling a guard."""
    if ctx.post_source_review_guard is not None:
        return AdaptiveRefusal(ADAPTIVE_AFTER_SOURCE_REVIEW, (
            "the candidate's source was already reviewed and approved; the adaptive Developer never edits after that review"))
    if ctx.defer_execution_until_source_review_enabled:
        return AdaptiveRefusal(ADAPTIVE_REQUIRES_FINAL_CHANGE_REVIEW, (
            "human-in-the-loop requires a per-unit source review before any build of model-authored content in this run "
            "(no guaranteed final review of the complete change); the adaptive Developer builds while it works, so it "
            "does not run here"))
    if ctx.kernel.config.llm.capabilities.native_tool_calls is not True:
        return AdaptiveRefusal(ADAPTIVE_MODEL_NOT_TOOL_CAPABLE, (
            "the bound Developer model is not declared native-tool-call capable (llm.capabilities.native_tool_calls)"))
    return None


def adaptive_scope(deps: AdaptiveDeps, ctx: Any, state: Any) -> AdaptiveScope:
    """Writable: the unit's planned scope only (ALLOWLIST: its allowed paths; UNRESTRICTED top-level generation: its planned
    files; DENY_ALL: nothing). Readable: the worktree's tracked files, this run's candidate files and the files earlier units of the
    run established, each admitted by the
    authorized reader's own decision (sensitive and out-of-scope paths never reach the model)."""
    from kriya.policy.filesystem import WriteScopeMode

    mode = ctx.write_scope_mode
    if mode == WriteScopeMode.DENY_ALL:
        writable: List[str] = []
    elif mode == WriteScopeMode.ALLOWLIST:
        writable = sorted(set(ctx.allowed_write_relpaths))
    elif mode == WriteScopeMode.UNRESTRICTED:
        writable = sorted(set(ctx.architect_files))
    else:
        raise AdaptiveRefusal(ADAPTIVE_NO_WRITABLE_SCOPE, f"unknown write scope mode {mode!r}")
    # ctx.established_files: what earlier units of THIS run created or changed (untracked in a greenfield run) - the unit's build check
    # already judges them (check_files), so the conversation must be able to read them too.
    candidates = (set(deps.tracked_files(ctx.worktree_path)) | set(state.all_files_written) | set(ctx.architect_files)
                  | set(ctx.established_files or ()))
    readable = sorted(path for path in candidates
                      if os.path.isfile(os.path.join(ctx.worktree_path, path)) and deps.read_allowed(ctx.worktree_path, path))
    # A create is the validated plan's (its ``create`` action for this unit), inside the write scope, and absent now. Without a structured
    # plan (top-level generation) the Architect's planned files are the plan. The writer's own authorization still decides each write.
    planned = set(deps.planned_creates(ctx)) if ctx.structured_plan is not None else set(ctx.architect_files)
    creatable = sorted(path for path in planned & set(writable)
                       if not os.path.lexists(os.path.join(ctx.worktree_path, path)))
    return AdaptiveScope(readable=readable, writable=sorted(path for path in writable if path in set(readable)), creatable=tuple(creatable))


def _bounded(text: str) -> str:
    text = text or ""
    return text if len(text) <= _TASK_SECTION_CHARS else text[:_TASK_SECTION_CHARS] + "\n... (truncated)"


def task_text(ctx: Any, state: Any) -> str:
    """The unit's task as the pipeline Developer receives it - goal, plan, design, the skills' decisions - plus, on a fresh
    attempt, the last real failure (the retry owner's evidence, never a guess)."""
    sections = [f"Goal:\n{_bounded(ctx.goal)}", f"Plan for this unit:\n{_bounded(ctx.plan)}"]
    if ctx.recovery_contract_block:
        # ADAPTIVE-OWNER-RECOVERY-001: why this unit runs again (a later unit's grounded failure in this unit's file, or the pending
        # re-verification after an owner's repair) - the governing instruction of this conversation, first, as the pipeline gives it.
        sections.insert(0, f"Why this unit is running again (Kriya's recovery requirement):\n{_bounded(ctx.recovery_contract_block)}")
    if ctx.design:
        sections.append(f"Design:\n{_bounded(ctx.design)}")
    if ctx.skills_prompt:
        sections.append(f"Project rules and decisions you must follow:\n{_bounded(ctx.skills_prompt)}")
    if state.error_context:
        sections.append(f"The previous attempt failed with this real result:\n{_bounded(state.error_context)}")
    return "\n\n".join(sections)


def check_files(ctx: Any, state: Any, scope: AdaptiveScope) -> List[str]:
    """The files the conversation's build check judges: the set the unit's compile gate judges (its candidate files and the
    run's established files) plus the unit's writable files - never the whole readable repository."""
    return sorted(set(state.all_files_written) | set(ctx.established_files) | set(scope.writable))
    # (files the conversation creates join the check as they are written: self_correction's check covers every file it wrote)


async def run_adaptive_generation(deps: AdaptiveDeps, state: Any, ctx: Any, record_event: Callable[[Dict[str, Any]], None],
                                  planned_existing: Sequence[str]) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    """Run the unit's conversation and return the attempt's response for the unchanged candidate transaction, with the
    conversation's final text of each file it wrote (for the attempt's pre-staging content checks).

    The loop's writes are bound into the candidate here (they are already on disk through AuthorizedFileWriter; a later
    file-integrity check compares the sandbox against exactly these revisions); the response therefore names only the planned
    existing files the conversation left unchanged, as no-change answers, so completeness and the gates judge exactly what
    happened. Typed outcomes, raised as :class:`AdaptiveOutcome` for the attempt to turn into its failure:
    a passed run deadline (a stop), a needed file outside the planned scope (PLAN_SCOPE_INSUFFICIENT, recorded through the
    attempt's existing reporter), and a conversation that ended without a passing check of its final bytes."""
    scope = adaptive_scope(deps, ctx, state)
    missing = sorted(path for path in ctx.architect_files
                     if not os.path.lexists(os.path.join(ctx.worktree_path, path)) and path not in set(scope.creatable))
    if missing:
        raise AdaptiveRefusal(ADAPTIVE_CREATE_UNSUPPORTED, (
            f"the unit's planned file(s) {', '.join(missing[:10])} do not exist and are not a validated 'create' of this unit inside its "
            "write scope; the adaptive Developer creates only what the plan authorizes"))
    if not scope.writable and not scope.creatable:
        raise AdaptiveRefusal(ADAPTIVE_NO_WRITABLE_SCOPE, "the unit's planned write scope holds no file to edit or create")
    model = deps.model_kwargs(state, ctx)
    if not deps.tool_capable(ctx.kernel.config, model.get("model_override")):
        raise AdaptiveRefusal(ADAPTIVE_MODEL_NOT_TOOL_CAPABLE, (
            f"the model selected for this conversation ({model.get('model_override')}) is not declared native-tool-call capable"))
    validator = deps.new_candidate_validator(ctx)
    deps.resolve_candidate_toolchain(state, ctx, validator)
    config = ctx.kernel.config
    tools = deps.extra_tools(state, ctx, validator)
    run_loop = deps.load_loop()
    result = await deps.as_developer(run_loop(
        llm=ctx.developer.llm,
        worktree_path=ctx.worktree_path,
        validator=validator,
        files_in_scope=scope.readable,
        writable_files=scope.writable,
        compile_error_output=task_text(ctx, state),
        active_code_context="",
        max_turns=config.autonomy.developer_adaptive_max_turns,
        model_override=model.get("model_override"),
        base_url_override=model.get("base_url_override"),
        api_key_override=model.get("api_key_override"),
        extra_body_override=model.get("extra_body_override"),
        authorized_semantic_regions=ctx.authorized_semantic_regions,
        strict_existing_java_files=config.autonomy.semantic_region_enforcement_required,
        baseline_contents=state.all_original_contents,
        request_capacity=deps.request_capacity(config, model.get("binding")),
        purpose=PURPOSE_DEVELOP,
        deadline=deps.run_deadline(config),
        check_files=check_files(ctx, state, scope),
        creatable_files=list(scope.creatable),
        extra_tools=tools.schemas,
        tool_handlers=tools.handlers,
    ))
    # Whatever the outcome, the conversation's writes are part of the candidate from here on (AGENTIC-CORE D3).
    deps.bind_writes(state, ctx, result, ADAPTIVE_BINDING_GATE)
    incidents = [dict(incident) for incident in result.incidents]
    record_event({
        "resolved": bool(result.resolved), "turns_used": result.turns_used,
        "max_turns": config.autonomy.developer_adaptive_max_turns,
        "written": sorted(result.written_revisions), "scope_conflict_files": list(result.scope_conflict_files),
        "incidents": incidents, "tools": [entry.get("tool") for entry in result.transcript],
        "readable_files": len(scope.readable), "writable_files": scope.writable, "creatable_files": list(scope.creatable),
        "model": model.get("model_override") or config.llm.model,
        "offered_tools": sorted(tools.handlers), "refused_operations": list(result.refused_operations),
    })
    if not result.resolved:
        if any(incident.get("type") == INCIDENT_RUN_DEADLINE for incident in incidents):
            raise AdaptiveOutcome("time_budget_exhausted", "the run's generation deadline passed during the adaptive conversation",
                                  result.final_compile_output)
        grounded = deps.ground_failure(state, ctx, result, tools)
        if grounded:
            # The failure of the final bytes is deterministically grounded in another unit's existing file: the unit stops with a grounded
            # plan-scope conflict for its owner's recovery (kriya/workflow/enforce_loop.py). A model's attempted write never grounds this.
            raise AdaptiveOutcome("plan_scope_conflict", (
                "PLAN_SCOPE_DEFECT: the real failure of this unit's final bytes is grounded in file(s) outside its planned write scope: "
                + ", ".join(grounded[:10])), (getattr(state, "plan_scope_conflict", None) or {}).get("raw_evidence") or result.final_compile_output)
        if result.scope_conflict_files:
            deps.record_scope_conflict(state, ctx, result, ADAPTIVE_BINDING_GATE)
            raise AdaptiveOutcome("plan_scope_conflict", (
                "PLAN_SCOPE_INSUFFICIENT: the adaptive Developer needs to change file(s) outside the unit's planned write scope: "
                + ", ".join(sorted(result.scope_conflict_files)[:10])), result.final_compile_output)
        # The retry owner carries the failure MESSAGE into the next attempt (state.error_context): it names the real last check result,
        # so the fresh conversation starts from evidence, not from a summary.
        last_check = (result.final_compile_output or "").strip()
        if len(last_check) > _LAST_CHECK_CHARS:
            last_check = "... " + last_check[-_LAST_CHECK_CHARS:]
        raise AdaptiveOutcome(ADAPTIVE_UNRESOLVED_FAILURE, (
            f"the adaptive conversation ended after {result.turns_used} of {config.autonomy.developer_adaptive_max_turns} turn(s) "
            "without a passing build check of its final bytes"
            + (f". The last build check reported:\n{last_check}" if last_check else "")), result.final_compile_output)
    written = set(result.written_revisions)
    untouched = [{"filepath": path, "content": None, "edits": None}
                 for path in untouched_planned_files(planned_existing, written, scope.writable, state.all_files_written)]
    return untouched, {path: result.modified_files[path] for path in sorted(written)}


def untouched_planned_files(planned_existing: Sequence[str], written_now: Any, writable: Sequence[str],
                            candidate_written: Any) -> List[str]:
    """The planned existing files this attempt answers as NO CHANGE: in the unit's write scope, not written by this conversation, and
    not already changed by the unit's candidate. ADAPTIVE-REPAIR-CARRIED-WRITE-NO-CHANGE-001 (MEASURED 2026-12-18, Priority-2 kit, FAIL
    control): after the sealed acceptance check refused a candidate whose gates had passed, the targeted repair conversation ran on that
    kept candidate and did not rewrite Protocol.java (attempt 1 had fixed it). Answering it NO CHANGE contradicted the candidate
    (state.all_files_written holds it), so spec_compliance._verified_no_change_proposal rejected the whole proposal ("a file the unit wrote
    and now calls unchanged is not an assessment of the base"), and the correct no-change answers for the two other files became
    INCOMPLETE GENERATION before the acceptance check could judge the repair. A file the candidate already changed is delivered by the
    candidate, never assessed as unchanged."""
    scope, now, carried = set(writable), set(written_now), set(candidate_written)
    return [path for path in planned_existing if path in scope and path not in now and path not in carried]


class AdaptiveOutcome(Exception):
    """A typed end of an adaptive conversation that is not a candidate: ``failure_type`` is the attempt failure it becomes."""

    def __init__(self, failure_type: str, message: str, evidence: str) -> None:
        super().__init__(message)
        self.failure_type = failure_type
        self.message = message
        self.evidence = evidence or ""
