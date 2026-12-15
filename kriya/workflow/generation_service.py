"""The Developer request assembly and generation of one attempt (full modularization W4, E6).

Moved verbatim from ``kriya/workflow/attempt.py``:

- ``_run_developer_generation`` / ``_run_developer_generation_as_developer``: every Developer generation (attributed to
  the developer role, PRD-018): the model the call goes to and its request profile (``_enter_developer_model``,
  PRD-017), the qualified retry identity (``_require_qualified_retry_identity``, MODEL-EVIDENCE-HARDENING-001), the
  generation time budget, the opt-in read-only investigation pre-pass (``_maybe_run_developer_investigation``,
  DEV-INV-001), the edit capabilities, the request fit (DEVELOPER-PROMPT-FIT-001), the grounded output expectations
  (PRD-016) and the anchored-patch retry when a whole file cannot fit, and the call's timing and prompt-composition
  record;
- the request profile of a Developer call (``_developer_request_profile``) and the llm_chain entry it goes to
  (``_chain_binding``);
- the optional Developer sections (``_developer_optional_sections``: the planned files' current source,
  ``_planned_source_context``, the graph context and the fenced learned reference);
- the attempt-1 known-target package (``_target_package_with_goal_member_fallback``,
  ``_target_package_with_window_reserve``).

``kriya/workflow/attempt.py`` keeps every one of these names (a forwarder that builds ``GenerationDeps`` at call time,
or a re-export) so a test patch on ``kriya.workflow.attempt`` keeps intercepting the moved code: every collaborator the
bodies looked up in attempt.py's globals arrives in ``GenerationDeps``, resolved through ``kriya.workflow.attempt``
when the forwarder runs (``deps._enter_developer_model`` IS ``kriya.workflow.attempt._enter_developer_model``, and so
on, including ``logger`` and ``time``). Collaborators from the kernel's all-import cycle (``context_budget``,
``authority_escalation``, ``edit_capability``, ``prompt_composition``, ``model_transition``, ``investigation``,
``graph_retrieval``, ``memory.*``, the PROVIDER modules ``core.role_metrics``/``model_capabilities``/
``model_qualification``/``token_budget``) arrive the same way; the bodies' function-local imports of them are loaders
(``deps.load_*``), defined in attempt.py and called where the bodies imported them. This module never imports
``kriya.workflow.attempt``, ``workflow``, ``workflow_controller`` or ``kriya.cli``, nor any all-import-cycle module.

``RunState`` is the attempt's ``kriya.workflow.state.GenerationState`` and ``AttemptCtx`` its
``kriya.workflow.attempt.AttemptContext``; both are spelled ``Any`` (kriya/workflow/stage_context.py says why the
state module is not imported; AttemptContext lives in attempt.py, OI-46).
"""
import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from kriya.core.attempt_evidence import scope as attempt_evidence_scope
from kriya.workflow.failure import Failure, QualityGateFailure
from kriya.workflow.run_events import EventAuthority, RunEvent

RunState = Any    # kriya.workflow.state.GenerationState
AttemptCtx = Any  # kriya.workflow.attempt.AttemptContext


@dataclass(frozen=True)
class GenerationDeps:
    """What the moved generation code may use, resolved through ``kriya.workflow.attempt`` by
    ``attempt._generation_deps()`` when a forwarder runs. Every field is required: a builder that omits one fails at
    construction, never at the first use."""

    logger: Any                               # kriya.workflow.attempt.logger
    time: Any                                 # kriya.workflow.attempt.time (the module: a patch on it is honoured)
    # context_budget / authority_escalation / edit_capability / prompt_composition / core.token_budget
    DeveloperRequestFit: Any
    OptionalSection: Any
    # context_source (all-import cycle): SO-INVESTIGATION-SKIP-001's current member boundaries
    member_boundaries_for: Callable[..., Any]
    boundaries_matching_member_id: Callable[..., Any]
    allocation_window: Callable[..., Any]
    investigation_evidence_char_budget: Callable[..., Any]
    build_code_context: Callable[..., Any]
    fenced_reference_section: Callable[..., Any]
    REASON_MINIMUM_AUTHORITY_UNFIT: str
    _reserve_graph_context_budget: Callable[..., Any]
    build_known_target_context: Callable[..., Any]
    grant_member_hints: Callable[..., Any]
    exact_window_reserve: Callable[..., Any]
    OutputBudgetUnsatisfiableError: Any
    prompt_composition: Callable[..., Any]
    # attempt.py's own names (forwarders of the moved functions included: a patch on any of them is honoured)
    _chain_binding: Callable[..., Any]
    _dependency_graph_db_path: Callable[..., Any]
    _escalation_authorized_paths: Callable[..., Any]
    _preserve_member_exact_precision: Callable[..., Any]
    _record_authority_expansions: Callable[..., Any]
    _resolve_known_target_member_hints: Callable[..., Any]
    _resolve_retry_member_hints: Callable[..., Any]
    _filtered_candidates: Callable[..., Any]
    _planned_source_context: Callable[..., Any]
    _goal_named_member_hints: Callable[..., Any]
    _target_package_with_window_reserve: Callable[..., Any]
    _code_intelligence_for: Callable[..., Any]
    _decide_edit_capabilities: Callable[..., Any]
    _ensure_generation_time_budget: Callable[..., Any]
    _enter_developer_model: Callable[..., Any]
    _grounded_output_expectations: Callable[..., Any]
    _lower_output_protocol_retry: Callable[..., Any]
    _maybe_run_developer_investigation: Callable[..., Any]
    _require_qualified_retry_identity: Callable[..., Any]
    _run_developer_generation_as_developer: Callable[..., Any]
    _developer_request_profile: Callable[..., Any]
    _patch_required_files: Callable[..., Any]
    _candidate_deps: Callable[..., Any]
    _substitute_for_required_patch: Callable[..., Any]
    # the bodies' function-local imports, done where they were done
    load_model_role: Callable[[], Any]
    load_resolve_request_profile: Callable[[], Any]
    load_model_entry: Callable[[], Tuple[Any, Any]]
    load_retry_identity: Callable[[], Tuple[Any, Any]]
    load_resolve_model_capability_profile: Callable[[], Any]
    load_investigation: Callable[[], Tuple[Any, Any, Any]]
    load_investigation_search: Callable[[], Tuple[Any, Any, Any, Any]]


PLANNED_SOURCE_HEADER = "=== Planned File Current Source (this subtask's approved files) ==="
# The initial rendering keeps every planned file whole whenever it can; the
# request fit (DEVELOPER-PROMPT-FIT-001) is what decides the real room.
_PLANNED_SOURCE_UNBOUNDED_TOKENS = 1 << 40


def _record_regeneration_delivery(state: RunState, semantics: Any, regeneration: Any, result: Any, model: Any) -> None:
    """VERIFIER-SEMANTIC-REGENERATION-OPERATION-001: the delivery evidence of one semantic regeneration, kept apart from the work grant (work
    ledger), the provider requests (model.request records) and the retry families (RetryBudgets): whether a protocol-correction re-send was
    made, and whether a candidate verifier (a valid whole-file answer) was produced."""
    for entry in result or ():
        if isinstance(entry, dict) and entry.get("filepath") == regeneration.path:
            details = semantics.note_delivery(entry)
            state.record_event(RunEvent(
                kind="verifier_semantic.regeneration_delivery", attempt=state.attempt_number,
                source="generation_service._record_regeneration_delivery", authority=EventAuthority.AUTHORITATIVE,
                message=("A candidate verifier was produced by the one semantic regeneration." if details["candidate_produced"]
                         else "The semantic regeneration's answer was not a candidate verifier."),
                details={"path": regeneration.path, "reviewed_sha256": regeneration.sha256, "model": model, **details},
            ))


def _investigation_dependencies(deps: GenerationDeps, state: RunState, ctx: AttemptCtx, db_path: str, shown_whole: Any,
                                InvestigationDependencies: Any) -> Any:
    """The investigation dispatcher's dependencies for this attempt (the authorized reader's roots, the dependency graph, the hybrid search
    with EMBEDDING-CONTRACT-001's lexical-only degradation, the captured generated sources). One construction for the pipeline's
    investigation pre-pass and the adaptive Developer's search tools (ADAPTIVE-DEVELOPER-002)."""
    async def _search_code(query: str) -> List[Dict[str, Any]]:
        from kriya.memory.project_store import project_store_path

        vector_index_path = project_store_path(ctx.kernel.config, "vector_index.db")  # C-05
        if vector_index_path is None:
            return []
        from types import SimpleNamespace

        configured_client, run_deadline, LocalVectorStore, semantic_query_embedding = deps.load_investigation_search()

        store = LocalVectorStore(vector_index_path)
        try:
            # EMBEDDING-CONTRACT-001: an unavailable semantic leg is recorded,
            # and only the lexical leg answers - never a zero-vector search.
            availability = SimpleNamespace(semantic_unavailable=None)
            query_emb, fingerprint = await semantic_query_embedding(
                configured_client(ctx.kernel.config), store, query, availability,
                run_deadline(ctx.kernel.config),
            )
            if availability.semantic_unavailable:
                state.record_event(RunEvent(
                    kind="retrieval.semantic_unavailable", attempt=state.attempt_number,
                    source="investigation.search_code", authority=EventAuthority.ADVISORY,
                    message=f"semantic search unavailable ({availability.semantic_unavailable}); lexical only",
                    details={"reason_code": availability.semantic_unavailable},
                ))
            return store.query_hybrid(
                query, query_emb, top_k=5, model_name=ctx.kernel.config.embedding.model,
                dimensions=len(query_emb) if query_emb else 0, fingerprint=fingerprint,
            )
        finally:
            store.close()

    from kriya.core.attempt_evidence.generated_sources import current_snapshot

    return InvestigationDependencies(
        workspace_path=ctx.workspace_path, worktree_path=ctx.worktree_path,
        dependency_graph_db_path=db_path, search_code=_search_code,
        source_cache=ctx.source_cache, generated_sources=current_snapshot(), shown_whole=tuple(shown_whole),
    )


async def _maybe_run_developer_investigation(
    deps: GenerationDeps, state: RunState, ctx: AttemptCtx, kwargs: Dict[str, Any], active_model: str,
) -> None:
    """DEV-INV-001 (2026-09-19): opt-in (default OFF via autonomy.
    developer_investigation_enabled) bounded, read-only pre-pass that lets
    the Developer request additional repository evidence BEFORE this
    attempt's real generation call - see kriya/workflow/investigation.py for
    the full turn-loop/protocol/governance machinery this only wires up.

    Mutates only kwargs["existing_code_context"] (appending rendered
    evidence text, the same way retrieval-sourced Graph RAG context is
    already appended in workflow.py) and, for a genuinely member-exact
    result only, state.known_target_context_items (via the SAME
    _preserve_member_exact_precision() merge D1's own retry-projection path
    already uses below - never a second, independently-invented merge rule)
    - never touches kwargs otherwise, never calls ctx.developer.run_generation
    itself, never writes to disk. Flag OFF (the default): returns
    immediately before any of this, byte-identical to pre-DEV-INV-001
    behavior.

    Available for every brownfield attempt (every call through
    _run_developer_generation, every attempt/retry) when enabled - the one
    exception is a workspace with no dependency-graph index at all yet
    (this module's own `_dependency_graph_db_path` existence check, the
    same operational "has this workspace ever been indexed" signal
    workflow.py's own auto_index_missing_dependency_graph gate already
    uses): with no index, find_symbol/find_callers/search_code can only
    ever report "nothing found," so running the loop at all would just
    burn turns for no benefit - retains existing (no-investigation) flow
    for that case rather than activating on tier/is_exact signals, per the
    task's own explicit instruction not to gate on those.

    Also computes known_target_member_hints (2026-09-19) - which member_id
    is CURRENTLY believed relevant, per declared target path - and passes
    it to run_investigation_loop so its own mutation-readiness check can
    require member-level relevance, not merely "some exact member in the
    right file" (see that function's own docstring)."""
    autonomy_cfg = ctx.kernel.config.autonomy
    if not autonomy_cfg.developer_investigation_enabled:
        return
    db_path = deps._dependency_graph_db_path(ctx)
    if not os.path.exists(db_path):  # ":memory:" (no index for this project) does not exist either
        return
    configured_max = max(0, autonomy_cfg.developer_investigation_max_turns)
    used_so_far = state.investigation_turns_used_by_attempt.get(state.attempt_number, 0)
    remaining = configured_max - used_so_far
    if remaining <= 0:
        return
    # DEVELOPER-INVESTIGATION-REACH-001 (live run 20261127T152011-6e966c75: the pre-pass was skipped on all 13 attempts as
    # TARGETS_SHOWN_WHOLE / TARGET_MEMBERS_SHOWN_EXACT while the change needed a generated interface's default methods, outside the
    # target): the target being visible never means its dependencies are. Those findings no longer suppress the pre-pass; they tell the
    # loop which files not to fetch again (the B1 run 6 / MR-2 run 7 waste they were added for: re-inspecting the file being edited).
    shown_whole = _targets_already_shown_whole(deps, state, ctx, kwargs) or []

    resolve_model_capability_profile = deps.load_resolve_model_capability_profile()
    InvestigationDependencies, render_investigation_evidence, run_investigation_loop = deps.load_investigation()

    capability_profile = resolve_model_capability_profile(ctx.kernel.config, active_model)

    investigation_deps = _investigation_dependencies(deps, state, ctx, db_path, shown_whole, InvestigationDependencies)
    # MUTATION_RELEVANCE_GATE for readiness (2026-09-19, VAL-001 G1 follow-
    # up): "an exact member exists in the right file" is NOT the same claim
    # as "an exact member exists for the region this attempt actually
    # cares about" - G1's own add_node/walk_calls shape proved that
    # distinction matters. run_investigation_loop's own mutation-readiness
    # check needs to know which member_id(s), if any, are CURRENTLY
    # believed relevant for each declared target - reuses the SAME two
    # already-proven resolvers this module's own retry-context preparation
    # already calls (_resolve_known_target_member_hints for SOURCE 1/
    # Graph-RAG grounding, _resolve_retry_member_hints for SOURCE 2/3
    # failure-grounded escalation), never a new resolver or data model.
    # Both are safe to call unconditionally: _resolve_retry_member_hints
    # itself returns {} with no state.last_failure yet (attempt 1).
    known_target_files_list = list(kwargs.get("known_target_files") or [])
    known_target_member_hints: Dict[str, List[str]] = {}
    for hints_source in (
        deps._resolve_known_target_member_hints(ctx, known_target_files_list),
        deps._resolve_retry_member_hints(ctx, state, known_target_files_list),
    ):
        for path, member_ids in hints_source.items():
            existing = known_target_member_hints.setdefault(path, [])
            for member_id in member_ids:
                if member_id not in existing:
                    existing.append(member_id)
    shown_exact = _target_members_already_shown_exact(deps, state, ctx, kwargs, known_target_member_hints)
    if shown_whole or shown_exact:
        state.record_event(RunEvent(
            kind="investigation.targets_already_shown", attempt=state.attempt_number,
            source="generation_service._maybe_run_developer_investigation", authority=EventAuthority.ADVISORY,
            message="the writable targets (or their relevant members) are already in this request; the pre-pass still runs, for what they depend on",
            details={"targets_shown_whole": list(shown_whole), "members_shown_exact": shown_exact or {}},
        ))
    result = await run_investigation_loop(
        llm=ctx.developer.llm, capabilities=capability_profile.capabilities, deps=investigation_deps,
        task_description=str(kwargs.get("task_description") or ""),
        design_context=str(kwargs.get("design_context") or ""),
        existing_code_context=str(kwargs.get("existing_code_context") or ""),
        max_turns=remaining,
        known_target_files=kwargs.get("known_target_files"),
        known_target_member_hints=known_target_member_hints,
        model_override=kwargs.get("model_override"),
        base_url_override=kwargs.get("base_url_override"),
        api_key_override=kwargs.get("api_key_override"),
        extra_body_override=kwargs.get("extra_body_override"),
        attempt_number=state.attempt_number,
        # DEVELOPER-AUX-LOOP-PROMPT-FIT-001: the same fit the Developer
        # request gets - the binding it goes to and the optional sections
        # placed in existing_code_context.
        request_fit=deps.DeveloperRequestFit(
            ctx.kernel.config, deps._chain_binding(ctx, kwargs.get("model_override")),
            kwargs.get("optional_sections") or (),
        ),
    )
    state.investigation_turns_used_by_attempt[state.attempt_number] = used_so_far + result.turns_used
    for event in result.events:
        state.record_event(event)
    if not result.evidence:
        return
    # PRD-028: investigation evidence is always shown (read-only context),
    # but a member becomes edit authority only through a GRANTED expansion.
    member_items = {item.path: item for item in result.evidence if item.tier == "member_exact" and item.member_id}
    _granted, expansions = deps.grant_member_hints(
        {path: [item.member_id] for path, item in member_items.items()},
        workspace_path=ctx.workspace_path, worktree_path=ctx.worktree_path,
        authorized_paths=deps._escalation_authorized_paths(ctx, list(kwargs.get("known_target_files") or [])),
        evidence={"source": "developer_investigation", "attempt": state.attempt_number},
    )
    deps._record_authority_expansions(state, expansions)
    for path in _granted:
        state.known_target_context_items[path] = deps._preserve_member_exact_precision(
            state, path, member_items[path],
        )
    rendered = render_investigation_evidence(
        result.evidence,
        char_budget=deps.investigation_evidence_char_budget(
            deps.allocation_window(ctx.kernel.config, deps._chain_binding(ctx, kwargs.get("model_override"))),
        ),
    )
    if rendered:
        kwargs["existing_code_context"] = str(kwargs.get("existing_code_context") or "") + rendered
        # DEVELOPER-PROMPT-FIT-001: optional evidence, re-rendered smaller
        # when the request does not fit.
        kwargs["optional_sections"] = tuple(kwargs.get("optional_sections") or ()) + (deps.OptionalSection(
            "investigation", rendered,
            lambda budget: render_investigation_evidence(result.evidence, char_budget=budget * 4),
        ),)


def _developer_request_profile(deps: GenerationDeps, ctx: AttemptCtx, model_override: Optional[str]) -> Any:
    """PRD-017: the request profile of a Developer call with ``model_override``
    (None = the primary)."""
    resolve_request_profile = deps.load_resolve_request_profile()

    binding = deps._chain_binding(ctx, model_override) or ctx.kernel.config.llm
    return resolve_request_profile(ctx.kernel.config, binding)


def _enter_developer_model(deps: GenerationDeps, state: RunState, ctx: AttemptCtx, kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """PRD-017: resolve the request profile of the model this Developer call
    goes to and return the call's kwargs. A fallback that cannot serve this
    call is replaced by the next configured one that can
    (_substitute_for_required_patch), or the attempt ends with the typed
    FALLBACK_MODEL_INCOMPATIBLE failure before any request (terminal). A
    change of profile from the previous call is recorded field by field
    (the model.transition run event)."""
    fallback_incompatibilities, profile_changes = deps.load_model_entry()

    model_override = kwargs.get("model_override")
    profile = deps._developer_request_profile(ctx, model_override)
    is_fallback = deps._chain_binding(ctx, model_override) is not None
    reasons = fallback_incompatibilities(
        ctx.kernel.config, profile, patch_required_files=deps._patch_required_files(state, ctx, kwargs),
    ) if is_fallback else []
    requested_model = profile.model
    requested_digest = profile.digest
    try:
        if reasons:
            kwargs, profile = deps._substitute_for_required_patch(state, ctx, kwargs, profile, reasons)
    except BaseException:
        attempt_evidence_scope.record_fallback_decision({
            "phase": "call", "fallback": is_fallback, "requested": requested_model,
            "requested_profile_digest": requested_digest, "requested_rejection": list(reasons),
            "selected": None, "profile_digest": None})
        raise
    attempt_evidence_scope.record_fallback_decision({
        "phase": "call", "fallback": is_fallback, "requested": requested_model,
        "requested_profile_digest": requested_digest, "requested_rejection": list(reasons),
        "selected": profile.model, "profile_digest": profile.digest})
    previous = state.last_developer_request_profile
    if previous is None or previous.digest != profile.digest:
        changes = profile_changes(previous, profile)
        state.record_event(RunEvent(
            kind="model.transition",
            attempt=state.attempt_number,
            source="attempt._run_developer_generation",
            authority=EventAuthority.ADVISORY,
            message=(
                f"Developer request profile for {profile.model}"
                + ("" if previous is None else f" (was {previous.model}): {', '.join(sorted(changes))} changed")
            ),
            details={
                "initial": previous is None,
                "fallback": is_fallback,
                "from": previous.to_dict() if previous is not None else None,
                "to": profile.to_dict(),
                "changes": changes,
            },
        ))
    state.last_developer_request_profile = profile
    state.last_developer_call_attempt = state.attempt_number
    # The model this attempt's generation actually went to (read by the
    # attempt's own bookkeeping and the next attempt's triage).
    state.last_model_override = kwargs.get("model_override")
    state.last_base_url_override = kwargs.get("base_url_override")
    state.last_api_key_override = kwargs.get("api_key_override")
    state.last_extra_body_override = kwargs.get("extra_body_override")
    return kwargs


def _require_qualified_retry_identity(deps: GenerationDeps, state: RunState, ctx: AttemptCtx,
                                      kwargs: Dict[str, Any]) -> None:
    """MODEL-EVIDENCE-HARDENING-001: a Developer retry carrying a
    retry_temperature that differs from the called model's own temperature
    executes a distinct inference identity. Under the production runtime
    profile that exact identity must be QUALIFIED; otherwise the attempt ends
    with the typed terminal RETRY_INFERENCE_IDENTITY_NOT_QUALIFIED before any
    request - it never runs under the normal identity's qualification.
    Outside production it is recorded (the profile), never refused."""
    from kriya.core.model_admission import qualification_required  # leaf module: imports nothing of Kriya

    QUALIFIED, RETRY_INFERENCE_IDENTITY_NOT_QUALIFIED = deps.load_retry_identity()

    profile = state.last_developer_request_profile
    config = ctx.kernel.config
    if (kwargs.get("retry_temperature") is None or profile is None or profile.retry_qualification is None
            or profile.retry_qualification == QUALIFIED or not qualification_required(config)):
        # MODEL-QUALIFICATION-ADVISORY-001: only a configuration that requires qualified bindings refuses here; under
        # advisory admission the retry identity is admitted (or refused as incompatible) at dispatch (admit_dispatch).
        return
    message = (f"{RETRY_INFERENCE_IDENTITY_NOT_QUALIFIED}: the production runtime profile requires the Developer "
               f"retry identity of {profile.model} (retry_temperature {config.llm.retry_temperature}, inference "
               f"settings {profile.retry_inference_settings_digest}) to be QUALIFIED; it is "
               f"{profile.retry_qualification}. Qualify it with `kriya model qualify --model {profile.model}`; "
               "nothing was sent to the model.")
    details = {"reason_code": RETRY_INFERENCE_IDENTITY_NOT_QUALIFIED, "model": profile.model,
               "retry_temperature": config.llm.retry_temperature,
               "retry_inference_settings_digest": profile.retry_inference_settings_digest,
               "retry_qualification": profile.retry_qualification}
    state.record_event(RunEvent(
        kind="model.retry_identity_not_qualified", attempt=state.attempt_number,
        source="attempt._run_developer_generation", authority=EventAuthority.ADVISORY,
        message=message, details=details,
    ))
    deps.logger.error(message)
    raise QualityGateFailure(Failure(
        type="retry_identity_not_qualified", message=message, raw_output=message, source="orchestrator",
        attempt=state.attempt_number, diagnostics=details,
    ))


def _chain_binding(ctx: AttemptCtx, model_override: Optional[str]) -> Any:
    """The llm_chain entry a Developer call with ``model_override`` goes to,
    or None for the primary model."""
    if not model_override:
        return None
    return next((fallback for fallback in ctx.chain if fallback.model == model_override), None)


def _planned_source_context(
    deps: GenerationDeps, ctx: AttemptCtx, exclude: Any, budget: int = _PLANNED_SOURCE_UNBOUNDED_TOKENS,
) -> str:
    """GRAPHIFY-OVERSIZE-REQUEST-001: the current source of a bounded enforce
    subtask's planned files (ctx.planned_source_files), through
    build_code_context's own tiers (full -> skeleton -> signatures, anything
    left over named as omitted) instead of verbatim mandatory text. A path
    the attempt already represents through a more authoritative producer
    (``exclude``: attempt-1 known targets, files written this run) is left
    out, never shown twice. Registered first among the optional Developer
    sections, so it stays whole whenever the request fits and degrades
    rather than making the request unsendable."""
    paths = deps._filtered_candidates(ctx.planned_source_files, exclude)
    if not paths:
        return ""
    body = deps.build_code_context(paths, [], ctx.worktree_path, budget, cache=ctx.source_cache)
    return f"\n\n{PLANNED_SOURCE_HEADER}\n{body}" if body else ""


def _mandatory_request_text(kwargs: Dict[str, Any]) -> str:
    """The request's code context without its optional sections (the fitter may trim those; the rest is always sent)."""
    mandatory = str(kwargs.get("existing_code_context") or "")
    for section in tuple(kwargs.get("optional_sections") or ()):
        if section.text:
            mandatory = mandatory.replace(section.text, "", 1)
    return mandatory


def _target_members_already_shown_exact(deps: GenerationDeps, state: RunState, ctx: AttemptCtx, kwargs: Dict[str, Any],
                                        member_hints: Dict[str, List[str]]) -> Optional[Dict[str, List[str]]]:
    """SO-INVESTIGATION-SKIP-001 (MR-2 run 7, MEASURED: the investigation pre-pass of s1/s2 cost 168 s - a 16k-token first call and a follow-up
    - for targets too large to be shown whole while the members the change is about were already in the request): the hinted members per target
    when EVERY writable target has at least one believed-relevant member (localization, the external-callee floor, failure grounding) and every
    overload of every such member is in the always-sent request text byte for byte (decided on current bytes, like
    ``_targets_already_shown_whole``); else None (the pre-pass runs as before). A target with no hint, an unreadable target, a member with no
    current boundary, or a failure-implicated file outside the targets keeps the investigation."""
    from kriya.repository.snapshot import read_shown_text

    targets = list(dict.fromkeys(kwargs.get("known_target_files") or ()))
    if not targets or any(path not in targets for path in (getattr(state, "last_implicated_files", None) or ())):
        return None
    mandatory = _mandatory_request_text(kwargs)
    shown: Dict[str, List[str]] = {}
    for path in targets:
        members = list(member_hints.get(path) or ())
        if not members:
            return None
        full = os.path.join(ctx.worktree_path, path)
        if not os.path.exists(full):
            full = os.path.join(ctx.workspace_path, path)
        try:
            content = read_shown_text(full)[0]
        except OSError:
            return None
        boundaries = deps.member_boundaries_for(path, content) or []
        lines = content.splitlines(keepends=True)
        for member in members:
            matched = deps.boundaries_matching_member_id(boundaries, member)
            if not matched or any("".join(lines[b.start_line - 1:b.end_line]) not in mandatory for b in matched):
                return None
        shown[path] = members
    return shown


def _targets_already_shown_whole(deps: GenerationDeps, state: RunState, ctx: AttemptCtx, kwargs: Dict[str, Any]) -> Optional[List[str]]:
    """DEVELOPER-CONTEXT-AUTHORITY-001 (B1 run 6, MEASURED: 13 investigation calls, 623 s - 42% of the Developer's model time - every one
    inspect_member on the file being edited, five of them while its complete source was already in the request): the writable targets
    when EVERY one's current bytes are already in this request, else None (the pre-pass runs as before). Decided on bytes, never on a
    tier label: the mandatory text, or the planned_source section when the request holds it whole within 90% of its capacity (the fitter
    gives planned_source room first and trims it only when the mandatory text alone leaves too little). A new file (nothing to show
    yet), an unreadable target, or a failure-implicated file outside the targets keeps the investigation."""
    targets = list(dict.fromkeys(kwargs.get("known_target_files") or ()))
    if not targets or any(path not in targets for path in (getattr(state, "last_implicated_files", None) or ())):
        return None
    sections = tuple(kwargs.get("optional_sections") or ())
    code_context = str(kwargs.get("existing_code_context") or "")
    mandatory = _mandatory_request_text(kwargs)
    shown = [mandatory]
    planned = next((section for section in sections if section.kind == "planned_source" and section.text), None)
    if planned is not None and planned.text in code_context:
        capacity = deps.DeveloperRequestFit(
            ctx.kernel.config, deps._chain_binding(ctx, kwargs.get("model_override")), sections).capacity()
        fixed = mandatory + str(kwargs.get("task_description") or "") + str(kwargs.get("design_context") or "")
        if capacity.count(fixed) + capacity.count(planned.text) <= capacity.tokens * 9 // 10:
            shown.append(planned.text)
    from kriya.repository.snapshot import read_shown_text

    for path in targets:
        full = os.path.join(ctx.worktree_path, path)
        if not os.path.exists(full):
            full = os.path.join(ctx.workspace_path, path)
        try:
            content = read_shown_text(full)[0]
        except OSError:
            return None
        if not content.strip() or not any(content in text for text in shown):
            return None
    return targets


def _developer_optional_sections(
    deps: GenerationDeps, ctx: AttemptCtx, graph_context: str, graph_exclude: Any, learned_reference: str,
    planned_source: str = "", new_java_files: Tuple[str, ...] = (),
) -> Tuple[Any, ...]:
    """The optional sections an attempt branch placed in its Developer
    context (DEVELOPER-PROMPT-FIT-001): the planned files' current source
    and the graph context, each rebuilt smaller from the same candidates when
    the request does not fit, and the fenced learned reference, trimmed at
    whole entries."""
    sections: List[Any] = []
    if planned_source:
        sections.append(deps.OptionalSection(
            "planned_source", planned_source, lambda budget: deps._planned_source_context(ctx, graph_exclude, budget)))
    if graph_context:
        sections.append(deps.OptionalSection("graph_context", graph_context, lambda budget: deps.build_code_context(
            deps._filtered_candidates(ctx.matched_files, graph_exclude),
            deps._filtered_candidates(ctx.related_files, graph_exclude),
            ctx.worktree_path, budget, cache=ctx.source_cache, new_java_files=new_java_files,
        )))
    reference = deps.fenced_reference_section(learned_reference)
    if reference is not None:
        sections.append(reference)
    return tuple(sections)


def _target_package_with_goal_member_fallback(
    deps: GenerationDeps, ctx: AttemptCtx, paths: List[str], limit: int, prompt_window: int, member_hints: Dict[str, List[str]],
    whole_when_fits: bool = False, displaceable_tokens: int = 0,
) -> Tuple[str, Any, Optional[Dict[str, Any]]]:
    """KNOWN-TARGET-GOAL-NAMED-MEMBER-HINT-001: the attempt-1 package, rebuilt
    once with the goal's own named members of a target as member hints when -
    and only when - that target's whole source was omitted as
    minimum_authority_unfit (its minimum unit, the whole file, exceeds the
    protected room: P4-T2's Element.java). A target that fits whole, or that
    already has a hint, is never demoted to a member-only view. Returns
    (rendered, package, fallback evidence or None)."""
    rendered, package = deps._target_package_with_window_reserve(ctx, paths, limit, prompt_window, member_hints, whole_when_fits,
                                                                 displaceable_tokens)
    unfit = sorted({
        entry["path"] for entry in package.omitted
        if entry.get("reason") == deps.REASON_MINIMUM_AUTHORITY_UNFIT and entry["path"] not in member_hints
    })
    if not unfit:
        return rendered, package, None
    goal_hints = {path: names for path, names in deps._goal_named_member_hints(ctx, unfit).items() if names}
    if not goal_hints:
        return rendered, package, None
    merged = {**member_hints, **goal_hints}
    rendered, package = deps._target_package_with_window_reserve(ctx, paths, limit, prompt_window, merged, whole_when_fits,
                                                                 displaceable_tokens)
    return rendered, package, {"unfit_targets": unfit, "goal_member_hints": goal_hints,
                               "tiers": [{"path": item.path, "member_id": item.member_id, "tier": item.tier}
                                         for item in package.relevant_files]}


def _target_package_with_window_reserve(
    deps: GenerationDeps, ctx: AttemptCtx, paths: List[str], limit: int, prompt_window: int, member_hints: Dict[str, List[str]],
    whole_when_fits: bool = False, displaceable_tokens: int = 0,
) -> Tuple[str, Any]:
    """build_known_target_context at its full budget; when a target is not
    shown whole and exact there, exact windows may be added to the request
    (CONTEXT-EDIT-PROTOCOL-001), so it is rebuilt with their reserve held
    back and the windows never push the request past its capacity."""
    # Code Intelligence R1 slice 2: T0 (a grounded member's exact current
    # body) has its own room, computed without skills, learned reference or
    # optional context - none of them can evict it.
    exact_member_budget = deps._reserve_graph_context_budget(prompt_window, ctx.design, ctx.plan)
    service = deps._code_intelligence_for(ctx) if member_hints else None
    try:
        rendered, package = deps.build_known_target_context(
            paths, ctx.workspace_path, ctx.worktree_path, limit, member_hints=member_hints, cache=ctx.source_cache,
            exact_member_budget=exact_member_budget, code_intelligence=service, whole_when_fits=whole_when_fits,
            displaceable_tokens=displaceable_tokens,
        )
        shown_whole = {item.path for item in package.relevant_files if item.tier == "full" and item.is_exact}
        if set(paths) <= shown_whole:
            return rendered, package
        return deps.build_known_target_context(
            paths, ctx.workspace_path, ctx.worktree_path, max(0, limit - deps.exact_window_reserve(prompt_window)),
            member_hints=member_hints, cache=ctx.source_cache, exact_member_budget=exact_member_budget,
            code_intelligence=service, whole_when_fits=whole_when_fits, displaceable_tokens=displaceable_tokens,
        )
    finally:
        if service is not None:
            service.close()


async def _run_developer_generation(
    deps: GenerationDeps, state: RunState, ctx: AttemptCtx, **kwargs,
) -> List[Dict[str, str]]:
    """Every Developer generation goes through here; its model calls are
    attributed to the developer role (PRD-018)."""
    model_role = deps.load_model_role()

    with model_role("developer"):
        return await deps._run_developer_generation_as_developer(state, ctx, **kwargs)


OWNER_RECOVERY_SCOPE_SUFFIX = "role=owner_recovery"
REPAIR_REQUEST_UNCHANGED_TYPE = "repair_request_unchanged"


PERMITTED_SOURCE_SHOWN_REASON = "permitted_file_current_source_shown"


def _record_permitted_sources_shown(state: RunState, ctx: AttemptCtx, kwargs: Dict[str, Any]) -> None:
    """OWNER-RECOVERY-PERMITTED-SCOPE-001: a permitted (unrequested) file whose COMPLETE current source is in this request's mandatory text is
    recorded as shown whole and exact, at its current revision - the same record the retry prompt builders make for the files they render in
    full (attempt._record_all_files_written_as_exact_context). Whole-file replacement authority stays D1's
    (candidate_transaction._validate_actual_mutation_authority): it reads this record and the file's current revision. A permitted file not
    shown whole gets no record, so a whole-file answer for it is refused there and only an anchored edit can apply.
    MEASURED, D live-4: applicationContext.xml's exact current bytes were in the s6 recovery request (the established-file block).
    The record lives only as long as the invocation that showed the source: every record this function made earlier is withdrawn first, so
    a later request that does not carry the file (a retry, a trimmed context, another invocation) never inherits whole-file authority for it.
    A target's record (any other reason) is never touched."""
    for path in [path for path, item in state.known_target_context_items.items()
                 if getattr(item, "reason", None) == PERMITTED_SOURCE_SHOWN_REASON]:
        del state.known_target_context_items[path]
    optional = kwargs.get("optional_files") or ()
    if not optional:
        return
    from kriya.repository.snapshot import read_shown_text
    from kriya.workflow.context_package import make_context_item

    mandatory = str(kwargs.get("existing_code_context") or "")
    for section in kwargs.get("optional_sections") or ():
        if getattr(section, "text", ""):
            mandatory = mandatory.replace(section.text, "", 1)
    for path in optional:
        try:
            content, revision = read_shown_text(os.path.join(ctx.worktree_path, path))
        except OSError:
            continue
        if content.strip() and content in mandatory:
            state.known_target_context_items[path] = make_context_item(
                path=path, content=content, reason=PERMITTED_SOURCE_SHOWN_REASON, source_type="named_in_request",
                trust_level="repository", tier="full", is_exact=True, revision=revision,
            )


def _previous_attempt_request_digests(state: RunState) -> Dict[str, str]:
    """OWNER-RECOVERY-PERMITTED-SCOPE-001 (owner ruling 3): the per-file request digests an EARLIER attempt of this invocation sent.
    Requests of the current attempt (another generation pass, a best-of-n sample) are never compared with each other."""
    recorded = getattr(state, "developer_request_digests", None)
    if not recorded or recorded[0] >= state.attempt_number:
        return {}
    return dict(recorded[1])


def _remember_attempt_request_digests(state: RunState, ctx: AttemptCtx) -> None:
    sent = getattr(ctx.developer, "file_request_digests", None)
    if not isinstance(sent, dict) or not sent:
        return
    recorded = getattr(state, "developer_request_digests", None)
    merged = dict(recorded[1]) if recorded and recorded[0] == state.attempt_number else {}
    merged.update(sent)
    state.developer_request_digests = (state.attempt_number, merged)


async def _dispatch_unless_unchanged(state: RunState, ctx: AttemptCtx, kwargs: Dict[str, Any]) -> Any:
    """The Developer generation; a request identical to an earlier attempt's is not sent (owner ruling 3). Its typed outcome is an
    ADVISORY failure: it never replaces the unresolved failure or the latest feedback (so the next request cannot differ from this one
    by the refusal's own text), charges the attempt like any no-progress attempt, and the existing retry/escalation authority decides
    what comes next - another mode or model changes the request; nothing else is sent again."""
    from kriya.agents.contracts import UnchangedRepairRequestError
    from kriya.workflow.failure import FileLocation

    try:
        return await ctx.developer.run_generation(**kwargs)
    except UnchangedRepairRequestError as unchanged:
        message = str(unchanged)
        state.record_event(RunEvent(
            kind="developer.request_unchanged", attempt=state.attempt_number, source="generation_service",
            authority=EventAuthority.AUTHORITATIVE, message=message,
            details={"file": unchanged.filepath, "request_digest": unchanged.digest, "dispatched": False},
        ))
        raise QualityGateFailure(Failure(
            type=REPAIR_REQUEST_UNCHANGED_TYPE, message=message, raw_output=message, source="orchestrator", authority="advisory",
            file_locations=[FileLocation(filepath=unchanged.filepath)], likely_files=[unchanged.filepath],
            attempt=state.attempt_number, diagnostics={"reason_code": "REPAIR_REQUEST_UNCHANGED"},
        )) from unchanged


def _write_scope_kwargs(ctx: AttemptCtx, known_target_files: Optional[List[str]]) -> Dict[str, Any]:
    """OWNER-RECOVERY-PERMITTED-SCOPE-001: the Developer's view of this invocation's approved write scope, for a known-target generation.

    ``write_scope`` (an ALLOWLIST invocation): a well-formed block naming a file outside it is refused typed PLAN_SCOPE_REVISION_REQUIRED
    instead of INVALID_EDIT_PROTOCOL (owner ruling 5); the refusal itself is unchanged. ``optional_files`` (an owner recovery only): the
    permitted files the invocation does not request - change-set siblings the response MAY answer, never required (owner rulings 1, 4).
    Every other invocation: no optional file, so its batch and its prompts are unchanged."""
    from kriya.policy.filesystem import WriteScopeMode

    if not known_target_files or getattr(ctx, "write_scope_mode", None) != WriteScopeMode.ALLOWLIST:
        return {}
    allowed = list(getattr(ctx, "allowed_write_relpaths", None) or ())
    if not allowed:
        return {}
    out: Dict[str, Any] = {"write_scope": allowed}
    if str(getattr(ctx, "execution_scope", "") or "").endswith(OWNER_RECOVERY_SCOPE_SUFFIX) \
            and getattr(ctx, "verifier_repair", None) is None:
        targets = set(known_target_files)
        optional = [path for path in allowed if path not in targets]
        if optional:
            out["optional_files"] = optional
    return out


def _refuse_second_verifier_repair_answer(state: RunState, ctx: AttemptCtx) -> None:
    """ENFORCE-VERIFIER-REPLAY-TEST-DEFECT-NEVER-REPAIRED-001: an authorized verifier repair is ONE Developer generation pass. Every generation of
    every kind (first, targeted, fallback-targeted, full-set, missing-file, another model) goes through this entry, so the second one is refused
    here whatever asked for it. Raised as a deterministic gate failure the retry strategy stops on (VERIFIER_REPAIR_FAILED)."""
    if getattr(ctx, "verifier_repair", None) is None:
        return
    if ctx.developer_generation_passes >= 1:
        from kriya.workflow.failure import Failure, QualityGateFailure
        from kriya.workflow.verifier_repair import REFUSED_SECOND_ANSWER, VERIFIER_REPAIR_REFUSED_TYPE

        message = (f"{REFUSED_SECOND_ANSWER}: the authorized verifier repair already used its one Developer answer; no further answer is "
                   "requested.")
        raise QualityGateFailure(Failure(
            type=VERIFIER_REPAIR_REFUSED_TYPE, message=message, raw_output=message, source="orchestrator", attempt=state.attempt_number,
            diagnostics={"reason_code": REFUSED_SECOND_ANSWER},
        ))
    ctx.developer_generation_passes += 1


EDIT_REPAIR_OUTCOMES = ("accepted", "still_refused", "answer_not_edits", "not_dispatched", "capability_stale",
                        "time_budget")


def _edit_repair_turns(ctx: AttemptCtx) -> int:
    turns = getattr(ctx.kernel.config.autonomy, "developer_edit_repair_turns", 0)
    return turns if isinstance(turns, int) and not isinstance(turns, bool) and turns > 0 else 0


def _record_sent_requests(state: RunState, capabilities: Any, request_fit: Any) -> None:
    """P3-A: what this invocation really sent, for the anchor check (also re-recorded when the invocation ends)."""
    for path in capabilities:
        state.edit_capability_sent[path] = tuple(request_fit.fitted)


def _repair_time_admitted(deps: GenerationDeps, state: RunState, ctx: AttemptCtx) -> bool:
    """A repair turn is one more per-file request inside the attempt the budget already admitted (and the work ledger
    already granted): it runs only while the run's generation time budget still holds one file's estimate plus the gate
    reserve. No second grant - a repair turn is not a new attempt."""
    autonomy = ctx.kernel.config.autonomy
    budget = autonomy.generation_time_budget_seconds
    if budget is None:
        return True
    remaining = budget - (deps.time.monotonic() - state.budget_started_monotonic)
    return remaining >= autonomy.generation_seconds_per_file_estimate + autonomy.generation_gate_reserve_seconds


def _edit_repair_feedback(path: str, refusal: Any) -> str:
    return (f"Kriya refused it: {refusal.message}\n"
            f"Answer again for {path} with the same response protocol: anchored edits for {path} only, every SEARCH block "
            "copied verbatim from the EXACT CURRENT SOURCE below (the file as it is now, complete). Do not edit any other "
            "file.\n"
            f"=== EXACT CURRENT SOURCE: {path} ===\n{refusal.current}\n=== END EXACT CURRENT SOURCE: {path} ===\n")


async def _repair_refused_edits(deps: GenerationDeps, state: RunState, ctx: AttemptCtx, result: Any, kwargs: Dict[str, Any],
                                request_fit: Any, capabilities: Any, active_model: Any) -> Any:
    """AGENTIC-CORE SO-4 (CORE_DESIGN D2): same-session anchored-edit repair. Measured (B1 run 8, s1 attempts 2-3): one
    anchored edit whose SEARCH block was not in the file (ANCHOR_NOT_IN_FILE) or not in source the request showed
    (ANCHOR_OUTSIDE_AUTHORITATIVE_CONTEXT) refused the whole attempt, and the next attempt restarted investigation and
    generation from nothing. Here, at the one entry every Developer generation passes, each per-file anchored-edit answer
    the candidate staging WOULD refuse (candidate_transaction.edit_application_refusal: the same snapshot, anchor
    authority and edit engine, nothing recorded) is asked again in the same session - the same request on the same
    binding, the model's answer, the typed refusal and the exact current source - at most
    ``autonomy.developer_edit_repair_turns`` times. Everything after it (prose and masking checks, operation contracts,
    the transaction, the gates) judges the final answer unchanged, so a repair that does not converge is refused there
    with today's recording. Not attempted for a verifier repair's one answer, a verifier regeneration, an answer this
    invocation has no per-file request for, a stale edit capability or a spent time budget."""
    from kriya.workflow import candidate_transaction
    from kriya.workflow.edit_safety import content_revision

    turns = _edit_repair_turns(ctx)
    if (not turns or getattr(ctx, "verifier_repair", None) is not None or kwargs.get("verifier_regeneration") is not None
            or not isinstance(result, list)):
        return result
    records = getattr(ctx.developer, "file_requests", None)
    if not isinstance(records, dict) or not records:
        return result
    paths = [entry.get("filepath") for entry in result if isinstance(entry, dict)]
    shown = kwargs.get("existing_code_context")
    shown = shown if isinstance(shown, str) else ""
    candidate = deps._candidate_deps()
    repaired = list(result)
    for index, entry in enumerate(result):
        path = entry.get("filepath") if isinstance(entry, dict) else None
        if (not path or not entry.get("edits") or entry.get("protocol_error") or entry.get("redirect_to")
                or paths.count(path) != 1 or path not in records):
            continue
        used, reasons, outcome = 0, [], None
        while True:
            _record_sent_requests(state, capabilities, request_fit)
            refusal = candidate_transaction.edit_application_refusal(candidate, state, ctx, path, entry["edits"], shown)
            if refusal is None:
                outcome = "accepted" if used else None
                break
            if used >= turns:
                outcome = "still_refused"
                break
            capability = candidate._current_edit_capability(state, path)
            if capability is not None and capability.revision != content_revision(refusal.current):
                outcome = "capability_stale"
                break
            if not _repair_time_admitted(deps, state, ctx):
                outcome = "time_budget"
                break
            used += 1
            reasons.append(refusal.reason_code)
            deps.logger.info("Developer edit repair turn %d/%d for '%s': %s", used, turns, path, refusal.reason_code)
            answer = await ctx.developer.repair_file_edit(path, _edit_repair_feedback(path, refusal), request_fit)
            if answer is None:
                outcome = "not_dispatched"
                break
            if not answer.get("edits") or answer.get("protocol_error") or answer.get("redirect_to"):
                outcome = "answer_not_edits"
                break
            entry = answer
        _record_sent_requests(state, capabilities, request_fit)
        if outcome is None:
            continue
        repaired[index] = entry
        state.record_event(RunEvent(
            kind="developer.edit_repair", attempt=state.attempt_number, source="developer", authority=EventAuthority.ADVISORY,
            message=f"same-session edit repair for {path}: {outcome} after {used} turn(s)",
            details={"path": path, "outcome": outcome, "turns_used": used, "turns_allowed": turns, "refusals": reasons,
                     "model": active_model},
        ))
    return repaired


def _append_generated_contracts(state: RunState, ctx: AttemptCtx, kwargs: Dict[str, Any]) -> None:
    """GENERATED-CONTRACT-CONTEXT-001: every Developer request (first attempt, retry, fallback model, repair) carries the
    build-generated supertype contract of the Java files it may write, as MANDATORY reference text (kriya/workflow/
    generated_contracts.py). Appended once per request; never a target, a write scope or an optional section the fitter may trim."""
    # local: generation_service imports no tools module at load time
    from kriya.core.attempt_evidence.generated_sources import current_snapshot
    from kriya.workflow.generated_contracts import GENERATED_CONTRACTS_HEADER, render_generated_contracts

    snapshot = current_snapshot()
    shown = str(kwargs.get("existing_code_context") or "")
    if snapshot is None or GENERATED_CONTRACTS_HEADER in shown:
        return
    targets = list(dict.fromkeys(
        list(kwargs.get("known_target_files") or getattr(ctx, "expected_files_upfront", None) or ())
        + list(getattr(ctx, "allowed_write_relpaths", None) or ())
    ))
    section = render_generated_contracts(ctx.worktree_path, targets, snapshot, str(kwargs.get("task_description") or ""))
    if not section.text:
        return
    kwargs["existing_code_context"] = shown + section.text
    state.record_event(RunEvent(
        kind="context.generated_contracts", attempt=state.attempt_number, source="generation_service._append_generated_contracts",
        authority=EventAuthority.ADVISORY,
        message=f"build-generated contracts shown for {len(section.shown)} supertype(s) of the writable files (reference only)",
        details={"snapshot_digest": snapshot.digest, "snapshot_gate": snapshot.gate, "snapshot_truncated": snapshot.truncated,
                 "shown": section.shown, "notes": section.notes, "chars": len(section.text)},
    ))


async def _run_developer_generation_as_developer(
    deps: GenerationDeps, state: RunState, ctx: AttemptCtx, **kwargs,
) -> List[Dict[str, str]]:
    _refuse_second_verifier_repair_answer(state, ctx)
    targets = kwargs.get("known_target_files")
    file_count = len(targets or ctx.expected_files_upfront or state.all_files_written or [None])
    kwargs = deps._enter_developer_model(state, ctx, kwargs)
    deps._require_qualified_retry_identity(state, ctx, kwargs)
    _append_generated_contracts(state, ctx, kwargs)
    active_model = kwargs.get("model_override") or ctx.kernel.config.llm.model
    deps._ensure_generation_time_budget(
        state, ctx, file_count=file_count, active_model=active_model,
    )
    await deps._maybe_run_developer_investigation(state, ctx, kwargs, active_model)
    # VERIFIER-SEMANTIC-REGENERATION-OPERATION-001: only the generation that IS a verifier's one in-flight regeneration (its targets are exactly
    # that path) carries the policy owner's typed request: the complete reviewed verifier, the person's rationale, whole-file replacement as the
    # only outcome. Every other generation gets nothing. Decided before the edit capabilities, which read it. When the regeneration is in flight
    # and its exact subject cannot be shown, nothing generic is sent in its place.
    semantics = getattr(ctx, "verifier_semantic", None)
    regeneration = semantics.regeneration_request(kwargs.get("known_target_files")) if semantics is not None else None
    if regeneration is not None:
        kwargs["verifier_regeneration"] = regeneration
    elif semantics is not None and semantics.regeneration_in_flight(kwargs.get("known_target_files")):
        raise RuntimeError("VERIFIER_SEMANTIC_REGENERATION_SUBJECT_UNAVAILABLE: the verifier under regeneration is no longer the reviewed bytes "
                           "or has no bound rationale; no request was sent")
    kwargs.update(_write_scope_kwargs(ctx, kwargs.get("known_target_files")))
    _record_permitted_sources_shown(state, ctx, kwargs)
    capabilities = deps._decide_edit_capabilities(state, ctx, kwargs)
    # DEVELOPER-PROMPT-FIT-001: every request is fitted into the capacity of
    # the binding it is sent to, its optional sections shrinking first.
    request_fit = kwargs["request_fit"] = deps.DeveloperRequestFit(
        ctx.kernel.config, deps._chain_binding(ctx, kwargs.get("model_override")),
        kwargs.pop("optional_sections", None) or (),
    )
    if "expected_output_by_file" not in kwargs:
        # A target whose capability excludes the full file is always asked
        # for an anchored patch, to which the Developer applies no
        # expectation (CONTEXT-EDIT-PROTOCOL-001).
        kwargs["expected_output_by_file"] = deps._grounded_output_expectations(
            ctx, kwargs.get("known_target_files"), deps._chain_binding(ctx, kwargs.get("model_override")),
        )
    previous_digests = _previous_attempt_request_digests(state)
    if previous_digests:
        kwargs["previous_request_digests"] = previous_digests
    started = deps.time.monotonic()
    succeeded = False
    try:
        try:
            result = await _dispatch_unless_unchanged(state, ctx, kwargs)
        except deps.OutputBudgetUnsatisfiableError as refusal:
            retry_kwargs = (None if getattr(ctx, "verifier_repair", None) is not None      # the protocol fallback is a second Developer request
                            else deps._lower_output_protocol_retry(state, ctx, kwargs, refusal, active_model))
            if retry_kwargs is None:
                raise
            attempt_evidence_scope.record_authority_transition(
                "output_budget_protocol_fallback",
                {path: getattr(op, "value", op) for path, op in (retry_kwargs.get("operation_by_file") or {}).items()})
            result = await _dispatch_unless_unchanged(state, ctx, retry_kwargs)
        result = await _repair_refused_edits(deps, state, ctx, result, kwargs, request_fit, capabilities, active_model)
        succeeded = True
        if regeneration is not None:
            _record_regeneration_delivery(state, semantics, regeneration, result, active_model)
        return result
    finally:
        _remember_attempt_request_digests(state, ctx)
        # P3-A: what this invocation really sent, for the anchor check.
        for path in capabilities:
            state.edit_capability_sent[path] = tuple(request_fit.fitted)
        state.drain_budget_expansions(getattr(ctx.developer, "llm", None))
        duration = deps.time.monotonic() - started
        # R1 Deliverable 5 (2026-09-08) - observational only, read AFTER the
        # await above already returned/raised; never influences kwargs,
        # result, or control flow. ctx.developer.llm.last_call_metrics
        # reflects the LAST underlying LLMClient.complete() call
        # run_generation() made - for the common single-shot batch-JSON
        # path this is the whole attempt's real usage; for the iterative
        # per-file fallback path (kriya/agents/agent.py, one completion per
        # filepath) it is only the FINAL file's usage, not a sum across all
        # of them - documented as a known undercount in
        # docs/assurance/KRIYA_PERFORMANCE_TELEMETRY.md rather than silently
        # presented as exact.
        call_metrics = getattr(ctx.developer, "llm", None)
        last_call_metrics = getattr(call_metrics, "last_call_metrics", None) if call_metrics else None
        state.generation_timings.append({
            "duration_seconds": duration,
            "file_count": file_count,
            "succeeded": succeeded,
            "model": active_model,
            "prompt_tokens": (last_call_metrics or {}).get("prompt_tokens"),
            "completion_tokens": (last_call_metrics or {}).get("completion_tokens"),
            "tokens_estimated": (last_call_metrics or {}).get("tokens_estimated"),
            # VAL-001 G1-R3 (2026-09-18): same observational-only posture as
            # every other field here - None whenever the provider/SDK never
            # reported one (LLMClient.complete()'s own last_call_metrics
            # already carries that same honest None, never a fabricated
            # "stop").
            "finish_reason": (last_call_metrics or {}).get("finish_reason"),
            # PRD-013/015: the exact runtime the call went to and its
            # normalized protocol outcome (secret-free).
            "runtime_fingerprint": (last_call_metrics or {}).get("runtime_fingerprint"),
            "protocol_status": (last_call_metrics or {}).get("protocol_status"),
        })
        # Code Intelligence R1 slice 2: what this request spent its prompt on
        # (T0 member/header, sibling signatures, T1-T3, skills) and the
        # provider's measured prefill time - observational only.
        # Inside this finally block it must never raise over the call's own
        # outcome: it reads only plain strings and mappings.
        completion = (last_call_metrics or {}).get("completion")
        code_context = kwargs.get("existing_code_context")
        skills_text = getattr(ctx, "skills_prompt", "")
        state.record_event(RunEvent(
            kind="developer.prompt_composition", attempt=state.attempt_number, source="developer",
            authority=EventAuthority.ADVISORY,
            message="Developer prompt composition (estimated per section; provider-reported total).",
            details=deps.prompt_composition(
                code_context if isinstance(code_context, str) else "",
                skills_text if isinstance(skills_text, str) else "",
                prompt_tokens_reported=(last_call_metrics or {}).get("prompt_tokens"),
                provider_metadata=(completion.get("provider_metadata") if isinstance(completion, dict) else None),
                prefix_reuse=(completion.get("prefix_reuse") if isinstance(completion, dict) else None),
            ),
        ))
        state.record_event(RunEvent(
            kind="generation.completed" if succeeded else "generation.failed",
            attempt=state.attempt_number,
            source="developer",
            authority=EventAuthority.ADVISORY,
            message=(
                f"Developer generation {'completed' if succeeded else 'failed'} "
                f"for {file_count} file(s) in {duration:.2f}s."
            ),
            details={
                "duration_seconds": duration,
                "file_count": file_count,
                "model": active_model,
                "model_use": (last_call_metrics or {}).get("completion"),
            },
        ))


