"""Deterministic PlanValidator - MA6.2 of the MA6 structured-execution
implementation plan. The one place an EngineeringPlan (kriya/workflow/
plan_schema.py, MA6.1) goes from "syntactically well-formed" to
"execution-authorized." Never delegates structural validity to an LLM/
Reviewer (MA6 invariant 1) - every check here is a deterministic graph/
filesystem/registry lookup, same spirit as kriya/workflow/triage.py's own
"never asked of a model" ImpactVector components.

canonicalize_planned_file_actions() (PRV-05 run #10, 2026-08-28) takes the
same "never ask a model for what Kriya can derive" principle one step
further: called by the caller BEFORE validate_plan(), it returns a corrected
copy of the plan with each planned file's create/modify action normalized
against real repository state, rather than rejecting the plan and spending
a bounded repair attempt asking the Planner to reproduce metadata that is
fully mechanical.

validate_plan() checks, in order: unique subtask ids, all depends_on
references resolve, the dependency graph is acyclic, every planned file
either already exists or is explicitly marked `action=create`, every
acceptance criterion is covered by at least one subtask (and every
subtask's acceptance_criteria_ids resolve to a real criterion),
extension_points are present for enhancement/milestone plans (exempted
for a genuinely empty workspace - MA7.8 fix, nothing established yet
means no real insertion point could exist for any plan to name; ALSO
exempted when the caller passes resuming_own_established_progress=True -
MA5.9/subtask-resume fix, 2026-08-24 - established content that is
Kriya's OWN prior subtask output for the SAME resumed goal is not the
foreign pre-existing work this rule exists to protect, and requiring a
justification the fresh re-plan has no way to know it needs previously
sent a resumed run down the legacy whole-goal fallback, which regenerated
and broke an already-working, already-completed file),
refactor_baseline is set for refactor plans, every TOOL-tagged
subtask/verification/acceptance-criterion tool_name resolves to a real
registered tool, every MODEL subtask's own verification requirements each
have a real Kriya evidence-production path (PRV-11, 2026-08-30 - see
VerificationMethod.has_evidence_producer's own docstring, kriya/workflow/
plan_schema.py; gated on require_model_planned_files, same as the
model_subtask_unscoped check it sits beside), every planned file lands
inside the supplied context package (when one is supplied), and - reusing
kriya.workflow.triage's own MA2.4 `EngineeringTriageService.
recompute_from_files` machinery rather than inventing new heuristics - the
plan's real touched-file set is used to recompute risk, which can only
ESCALATE the caller's EngineeringRoute (MA6 invariant 5), never silently
continue under a stale, lighter profile.
"""
from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from kriya.workflow.file_resolution import TOOL_MANIFEST_BASENAMES
from kriya.workflow.file_resolution import build_manifest_order_rule as build_manifest_order_rule
from kriya.workflow.obligations import (
    ObligationAuthority,
    ObligationKind,
    ObligationLedger,
    ObligationRecord,
    ObligationStatus,
)
from kriya.workflow.plan_schema import (
    BUILTIN_QUALITY_GATE_VERIFIERS,
    EngineeringPlan,
    ExecutionMethod,
    ExecutionRole,
    FileAction,
    FileOwnershipRelation,
    Subtask,
    VerifierKind,
)
from kriya.workflow.planner_validation import validate_tool_capability_membership
from kriya.workflow.static_checks import StackContract, validate_stack_contract_artifacts
from kriya.workflow.triage import ChangeKind, EngineeringRoute, EngineeringTriageService, _workspace_appears_empty


@dataclass(frozen=True)
class PlanValidationResult:
    """valid=False means the plan is NOT execution-authorized - a caller
    (WorkflowController, MA6.8) must never hand a Subtask from a failed
    validation to SubtaskExecutor (MA6.5). escalated_route is only set when
    both `route` and `triage_service` were supplied to validate_plan() -
    it is the caller's job to actually adopt it (e.g. store it back onto
    ControlState), validate_plan() never mutates anything itself."""

    valid: bool
    errors: List[str] = field(default_factory=list)
    reason_codes: List[str] = field(default_factory=list)
    escalated_route: Optional[EngineeringRoute] = None
    evidence: List[Dict[str, Any]] = field(default_factory=list)


_AMBIENT_TOOL_REQUIREMENTS = frozenset({
    "java", "javac", "maven", "mvn", "gradle", "python", "pip", "pytest",
    "node", "nodejs", "npm", "yarn", "pnpm", "ruby", "bundler", "go", "cargo", "rustc",
})
# PLANNER-BUILD-MANIFEST-ORDER-001: the tool -> manifest table lives with file classification so the Planner prompt (planning_request) can
# render the same table without importing this module (that edge put planning_request in an import cycle); the same dict object here.
_TOOL_MANIFEST_BASENAMES = TOOL_MANIFEST_BASENAMES
_PREREQUISITE_CAPABILITY_MARKERS = (
    "build", "project", "config", "depend", "tool", "framework", "plugin", "test",
)



def _planned_artifact_prerequisite_evidence(subtasks: List[Subtask]) -> List[Dict[str, Any]]:
    """Resolve grounded environment-tool -> planned-manifest relationships.

    ARTIFACT AVAILABILITY FLOWS FORWARD (PLAN-VALIDATOR-CREATOR-INFERRED-AS-CONSUMER-001, measured in replacement Scenario-A run 20261110T060714-704ab94f). A subtask that plans an artifact
    EARLIER in the dependency order is where that artifact comes into being; a subtask that plans the SAME artifact path LATER (downstream through depends_on - the sequential ownership
    chain ``_forms_sequential_ownership_chain`` already accepts) evolves what already exists. That later owner can never be the prerequisite PROVIDER for the earlier one: inferring it would demand
    an edge from the origin to its own successor, i.e. a dependency cycle. The distinction cannot be read from the declared create/modify action - the controller canonicalizes every action
    against the repository before validation (a greenfield turns each `modify` into `create`) - so it is read from the plan's own dependency order over the same artifact path.

    Deliberately narrow: only a manifest path the CONSUMER ITSELF plans is excluded, and only for an owner downstream of it. A reverse edge between different artifacts is NOT hidden: the record is
    kept and, when the edge it would need closes a cycle, carries ``depends_on_edge_creates_cycle`` so validation reports a typed conflict instead of an add-edge repair."""
    records: List[Dict[str, Any]] = []
    upstream_of = _transitive_dependencies(subtasks)
    for consumer in subtasks:
        consumer_paths = {planned.path for planned in consumer.planned_files}
        for artifact in consumer.planned_files:
            environment = {item.lower() for item in artifact.environment_requirements if item}
            # Compatibility with plans produced while requires_capabilities
            # ambiguously admitted ambient tool names.
            environment |= {
                item.lower() for item in artifact.requires_capabilities
                if item.lower() in _AMBIENT_TOOL_REQUIREMENTS
            }
            for tool in sorted(environment):
                manifests = _TOOL_MANIFEST_BASENAMES.get(tool, set())
                if not manifests:
                    continue
                providers = []
                for owner in subtasks:
                    if owner.id == consumer.id:
                        continue
                    owner_files = [
                        pf.path for pf in owner.planned_files
                        if os.path.basename(pf.path).lower() in manifests
                    ]
                    if consumer.id in upstream_of.get(owner.id, set()):
                        # The owner is DOWNSTREAM of the consumer: an artifact the consumer itself plans is the owner's LATER stage of it, not a prerequisite the consumer consumes from it.
                        owner_files = [path for path in owner_files if path not in consumer_paths]
                    if not owner_files:
                        continue
                    tool_capabilities = [cap for cap in owner.provides if tool in cap.lower()]
                    capabilities = tool_capabilities or [
                        cap for cap in owner.provides
                        if any(marker in cap.lower() for marker in _PREREQUISITE_CAPABILITY_MARKERS)
                    ]
                    if len(capabilities) == 1:
                        providers.append((owner, owner_files[0], capabilities[0]))
                if len(providers) != 1:
                    continue
                owner, provider_file, capability = providers[0]
                record: Dict[str, Any] = {
                    "consumer_subtask": consumer.id,
                    "consumer_file": artifact.path,
                    "prerequisite_capability": capability,
                    "provider_subtask": owner.id,
                    "provider_file": provider_file,
                    "missing_requires_edge": capability not in consumer.requires,
                    "missing_depends_on_edge": owner.id not in consumer.depends_on,
                }
                if record["missing_depends_on_edge"] and consumer.id in upstream_of.get(owner.id, set()):
                    # The provider already depends (transitively) on the consumer: the edge this prerequisite needs would close a cycle. Present only when true.
                    record["depends_on_edge_creates_cycle"] = True
                records.append(record)
    return records


def _stack_dependent_verification_prerequisite_evidence(
    plan: EngineeringPlan, workspace_path: str, stack_contract: Optional[StackContract],
) -> List[Dict[str, Any]]:
    """Reuses this module's own _AMBIENT_TOOL_REQUIREMENTS/_TOOL_MANIFEST_
    BASENAMES tables and EngineeringPlan.classify_file_ownership() - the
    SAME machinery _planned_artifact_prerequisite_evidence() above already
    uses for a PlannedFile's own environment_requirements - to close the
    one case that machinery cannot reach: PRV-17 (2026-09-03), a live
    incident where a validated plan scheduled `python manage.py test
    customers.tests` (a TEST-kind VerificationMethod, an action, not a
    generated file) with NO current/past-ordered subtask planning a Python
    dependency manifest - because _planned_artifact_prerequisite_evidence()
    only ever fires when a PLANNED FILE explicitly declares environment_
    requirements, and nothing here forces (or even prompts) a Planner to
    attach that declaration to a VERIFICATION action rather than a file.
    The Planner's own system prompt already tells it to name ambient tools
    in environment_requirements (kriya/agents/agent.py) - this is a
    deterministic backstop for when that declaration doesn't happen,
    mirroring VerificationMethod's own existing self-heal precedent
    (requires_runtime_execution auto-corrects from verifier_kind=
    APPLICATION_RUNTIME rather than trusting the prompt alone).

    Fires only when stack_contract names a real, external FRAMEWORK
    (stack_contract.frameworks non-empty - a bare language with no named
    framework, e.g. "write a Python script", never needs an external
    dependency manifest at all) whose language resolves to a known ambient
    tool with known manifest basenames. Java is deliberately excluded by
    construction here (not a _TOOL_MANIFEST_BASENAMES key under the bare
    "java" language name - only "maven"/"mvn"/"gradle" are) - Java's own
    build-manifest gap already has a separate, established mechanism
    (_detect_missing_build_manifest, kriya/workflow/attribution.py); this
    function must never duplicate or race that one.

    A prerequisite counts as satisfied when the manifest either already
    exists in the real workspace (an established, brownfield environment -
    requirement 1 of the invariant) or is planned by a subtask CURRENT or
    PAST_ORDERED relative to the verification-owning consumer (requirement
    2 - "provided by the current/past ordered plan"), via classify_file_
    ownership()'s existing DAG reasoning. A manifest planned only by a
    FUTURE_ORDERED or UNRELATED subtask does not satisfy it - the Planner
    must establish the manifest before the verification consumer, or order
    its owner ahead of it, exactly the invariant's own required behavior."""
    if stack_contract is None or not stack_contract.frameworks or not stack_contract.languages:
        return []
    tool = stack_contract.languages[0].lower()
    manifests = _TOOL_MANIFEST_BASENAMES.get(tool, set())
    if not manifests:
        return []
    if any(os.path.exists(os.path.join(workspace_path, m)) for m in manifests):
        return []
    manifest_paths = [
        pf.path for st in plan.subtasks for pf in st.planned_files
        if os.path.basename(pf.path).lower() in manifests
    ]
    records: List[Dict[str, Any]] = []
    for consumer in plan.subtasks:
        needs_stack_runtime = any(
            vm.verifier_kind in (VerifierKind.TEST, VerifierKind.APPLICATION_RUNTIME)
            for vm in consumer.verification
        )
        if not needs_stack_runtime:
            continue
        satisfied = any(
            plan.classify_file_ownership(consumer.id, manifest_path)
            in (FileOwnershipRelation.CURRENT, FileOwnershipRelation.PAST_ORDERED)
            for manifest_path in manifest_paths
        )
        if satisfied:
            continue
        records.append({
            "consumer_subtask": consumer.id,
            "required_tool": tool,
            "candidate_manifests": sorted(manifests),
        })
    return records


def _acyclic(subtasks: List[Subtask]) -> bool:
    """Kahn's algorithm over the depends_on graph (edge: dependency -> its
    dependent). Unknown depends_on ids are skipped here on purpose - a
    dangling reference is already reported as its own error by
    validate_plan(); this function only answers "is the graph of KNOWN
    edges acyclic," so one bad reference doesn't also mask an unrelated
    real cycle (or vice versa) behind a single conflated error."""
    id_set = {st.id for st in subtasks}
    indegree: Dict[str, int] = {st.id: 0 for st in subtasks}
    children: Dict[str, List[str]] = {st.id: [] for st in subtasks}
    for st in subtasks:
        for dep in st.depends_on:
            if dep not in id_set:
                continue
            children[dep].append(st.id)
            indegree[st.id] += 1

    queue = [sid for sid, deg in indegree.items() if deg == 0]
    visited = 0
    while queue:
        current = queue.pop()
        visited += 1
        for nxt in children[current]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    return visited == len(subtasks)


def _transitive_dependencies(subtasks: List[Subtask]) -> Dict[str, "set[str]"]:
    """id -> the set of every OTHER subtask id it depends on, directly or
    transitively (its own id never included). Assumes the graph is already
    known-acyclic (callers check that separately) - a cycle would recurse
    forever here. Memoized per call since real plans reuse the same
    upstream subtask across many downstream dependents."""
    by_id = {st.id: st for st in subtasks}
    memo: Dict[str, "set[str]"] = {}

    def resolve(subtask_id: str) -> "set[str]":
        if subtask_id in memo:
            return memo[subtask_id]
        memo[subtask_id] = set()  # cycle guard - real cycles are rejected elsewhere
        result: "set[str]" = set()
        for dep in by_id[subtask_id].depends_on if subtask_id in by_id else []:
            if dep not in by_id:
                continue
            result.add(dep)
            result |= resolve(dep)
        memo[subtask_id] = result
        return result

    return {st.id: resolve(st.id) for st in subtasks}


def _forms_sequential_ownership_chain(
    owner_ids: List[str], transitive_deps: Dict[str, "set[str]"],
) -> bool:
    """True when every pair of co-owners is dependency-ORDERED - one
    transitively depends on the other, in either direction - so the whole
    set forms a single, unambiguous evolutionary sequence for that file.
    Found live, PRV-05 (2026-08-28 rerun): a real dependency-migration plan
    legitimately had TWO strictly sequential stages both declare
    JsonService.java (an early "identify usages" stage, then a later
    "migrate to the new API" stage depending on it through the chain in
    between) - genuinely safe, since the later stage can only ever run
    after the earlier one's output already exists, with no ordering
    ambiguity about which edit happens first. Two co-owners with NO
    dependency relationship between them (parallel, or in unrelated
    branches) are NOT covered by this - that shape is the real "which one
    wins" ambiguity this whole check exists to catch, unchanged."""
    for i in range(len(owner_ids)):
        for j in range(i + 1, len(owner_ids)):
            a, b = owner_ids[i], owner_ids[j]
            if b not in transitive_deps.get(a, set()) and a not in transitive_deps.get(b, set()):
                return False
    return True


def canonicalize_planned_file_actions(
    plan: EngineeringPlan, workspace_path: str,
) -> "tuple[EngineeringPlan, List[str]]":
    """Deterministically corrects each planned file's create/modify action
    against real repository state, returning a corrected copy of `plan`
    (the input is never mutated - see below) to hand to validate_plan(),
    rather than rejecting a wrong action and asking the Planner to
    reproduce baseline-existence metadata Kriya can look up exactly itself.

    Found live, PRV-05 run #10 (2026-08-28, Hardened): the local planner
    model declared action=modify for a test file that did not yet exist,
    and reproduced the byte-identical wrong value across two full repair
    rounds despite build_structured_plan_repair_prompt's PLANNED_FILE_ACTION_
    MISMATCH guidance naming the exact subtask, path, and required fix each
    time - confirmed not a baseline-authority disagreement (the repository_
    evidence handed to the planner was consistent and correct throughout,
    never listing the file) and not a shifting-obligation issue (the same
    single obligation failed identically all three revisions), so spending
    bounded repair attempts asking the model to get this one field right is
    pointless - it is fully determined by os.path.exists() and needs no
    model judgment at all.

    action=delete is deliberately left untouched - it is the Planner's own
    declared intent to remove something, never silently invented by this
    function - so a delete of a path that does not exist stays a real,
    unfixable validation error requiring a genuine repair, not silent
    normalization into a plan the Planner never actually asked for.

    Returns a deep copy rather than mutating `plan` in place: in real
    production use build_engineering_plan_from_planner_output() always
    hands back a freshly-parsed object, so this distinction is invisible -
    but a caller (or test double) that reuses one EngineeringPlan instance
    across multiple calls must not have an earlier call's baseline-derived
    correction silently leak into a later one made against different repo
    state."""
    corrected_plan = plan.model_copy(deep=True)
    corrections: List[str] = []
    for st in corrected_plan.subtasks:
        for pf in st.planned_files:
            if pf.action == FileAction.DELETE:
                continue
            exists = os.path.exists(os.path.join(workspace_path, pf.path))
            correct_action = FileAction.MODIFY if exists else FileAction.CREATE
            if pf.action != correct_action:
                corrections.append(
                    f"subtask {st.id!r} planned file {pf.path!r}: normalized action "
                    f"{pf.action.value!r} -> {correct_action.value!r} (baseline_exists={exists})"
                )
                pf.action = correct_action
    return corrected_plan, corrections


def _cites_deterministic_criterion(subtask: Subtask, criteria_by_id: Dict[str, Any]) -> bool:
    """PLAN-EXECUTABILITY-001: whether ``subtask`` cites an acceptance
    criterion a builtin quality-gate tool runs (the set PRV-11's
    VerificationMethod.has_evidence_producer accepts for a tool verifier).
    A judgment criterion is never one: the plan schema forbids its tool_name."""
    return any(
        (criterion := criteria_by_id.get(criterion_id)) is not None
        and criterion.tool_name in BUILTIN_QUALITY_GATE_VERIFIERS
        for criterion_id in subtask.acceptance_criteria_ids
    )


PLAN_VALIDATION_SOURCE = "plan_validation.validate_plan"


def _retire_superseded_plan_obligations(
    ledger: ObligationLedger, recorded_before: Dict[str, int], revision: object, *, live_ids,
) -> None:
    """PLAN-OBLIGATION-SUPERSEDED-001: a terminal plan obligation belongs to
    the plan draft that recorded it. One this round neither recorded nor
    still holds (``live_ids``: seeded-once ids whose element is still
    planned) names an element a repaired draft dropped, so it stops being
    terminal-required. Its history stays, and a later draft that plans the
    element again records it terminal-required again. Only unresolved
    records are retired; SATISFIED ones never block the terminal gate, and
    the SATISFIED->dropped regression passes above own those."""
    recorded_now = ledger.record_counts()
    for oid, count in recorded_now.items():
        if count != recorded_before.get(oid, 0) or oid in live_ids:
            continue
        rec = ledger.current(oid)
        if (
            rec is None or rec.source != PLAN_VALIDATION_SOURCE
            or not rec.terminal_required or rec.status == ObligationStatus.SATISFIED
        ):
            continue
        ledger.record(replace(
            rec, revision=revision, terminal_required=False,
            description=f"{rec.description} (superseded: no longer part of the plan)",
            evidence={**rec.evidence, "superseded_between_revisions": True},
        ))


PLANNED_FILE_ACTION_MISMATCH = "PLANNED_FILE_ACTION_MISMATCH"


def planned_file_action_mismatch_error(subtask_id: str, path: str, action: str) -> str:
    """The ONE message of the canonical rule: a planned file that does not exist is created, never modified or deleted (and the reverse is the existing collision authority's)."""
    return f"subtask {subtask_id!r} planned file {path!r} (action={action}) does not exist on disk and is not marked action=create"


def planned_file_action_mismatches(structured_plan: Any, present_paths: Iterable[str]) -> List[str]:
    """The PLANNED_FILE_ACTION_MISMATCH errors of a parsed structured plan against the paths the project holds NOW (the Current Project View's membership): every planned file whose action is
    not ``create`` while its path is absent. Used by the direct (legacy-planner) path, which never reaches ``validate_plan``; the rule is the same one (owner ruling 2026-11-07: a MODIFY of
    an absent file is never silently turned into a CREATE - measured: run 20261107T182659-f963bb85 planned ``MODIFY app.py`` beside an existing ``main.py``)."""
    present = set(present_paths)
    errors: List[str] = []
    for subtask in getattr(structured_plan, "subtasks", None) or ():
        for planned in subtask.planned_files:
            if planned.action != FileAction.CREATE and planned.path not in present:
                errors.append(planned_file_action_mismatch_error(subtask.id, planned.path, planned.action.value))
    return errors


INTEGRATION_DECISION_SELECTION_MISSING = "INTEGRATION_DECISION_SELECTION_MISSING"
INTEGRATION_DECISION_SELECTION_INVALID = "INTEGRATION_DECISION_SELECTION_INVALID"
INTEGRATION_DECISION_CONFLICT = "INTEGRATION_DECISION_CONFLICT"


def integration_decision_findings(relationships: Sequence[Any]) -> List[Tuple[str, str]]:
    """Structural findings (reason code, message) about the cross-subtask decisions the plan records
    (SHARED-DECISION-AUTHORITY-001). Cheap and exact, never semantic:

    - a relationship that declares ``alternatives`` records a choice, so it must name at least two distinct, non-blank
      alternatives and exactly one ``selected_alternative`` equal to one of them (a declared choice with no selection
      is MISSING; a malformed menu or a selection outside it is INVALID);
    - one relationship id is one decision: two entries with the same id and different selections are a CONFLICT.
    A relationship that records no ``alternatives`` is a plain integration relationship and is not examined here."""
    findings: List[Tuple[str, str]] = []
    selections: Dict[str, str] = {}
    conflicted: Set[str] = set()
    for rel in relationships:
        selected = rel.selected_alternative
        if rel.id in selections and selections[rel.id] != selected and rel.id not in conflicted:
            conflicted.add(rel.id)
            findings.append((
                INTEGRATION_DECISION_CONFLICT,
                f"integration relationship {rel.id!r} records two different selections "
                f"({selections[rel.id]!r} and {selected!r}); one relationship id is one decision",
            ))
        selections.setdefault(rel.id, selected)
        if not rel.alternatives:
            continue
        distinct = set(rel.alternatives)
        if "" in distinct or len(distinct) != len(rel.alternatives) or len(distinct) < 2:
            findings.append((
                INTEGRATION_DECISION_SELECTION_INVALID,
                f"integration relationship {rel.id!r} declares alternatives {list(rel.alternatives)!r}; a choice "
                "needs at least two distinct, non-blank alternatives",
            ))
        elif not selected:
            findings.append((
                INTEGRATION_DECISION_SELECTION_MISSING,
                f"integration relationship {rel.id!r} declares alternatives {list(rel.alternatives)!r} but "
                "selects none; the plan must select exactly one before implementation",
            ))
        elif selected not in distinct:
            findings.append((
                INTEGRATION_DECISION_SELECTION_INVALID,
                f"integration relationship {rel.id!r} selects {selected!r}, which is not one of its alternatives "
                f"{list(rel.alternatives)!r}",
            ))
    return findings


INTEGRATION_DECISION_REQUIRED_MISSING = "INTEGRATION_DECISION_REQUIRED_MISSING"


def decision_participant_subtasks(plan: EngineeringPlan, selectors: Sequence[str]) -> List[str]:
    """The subtasks a skill-declared integration decision binds in THIS plan: those that plan at least one file matching one of the
    decision's participant globs, in plan order. Derived from the declaration and ``planned_files`` only - never from what a Planner's
    relationship names, and never from the filesystem. Matching is ``fnmatch.fnmatchcase`` over the plan-relative POSIX path
    (case-sensitive; ``*`` and ``?`` also match ``/``; ``[...]`` is a character class); no regex, nothing fuzzy."""
    def planned_paths(subtask: Any) -> List[str]:
        paths = [planned.path.replace("\\", "/") for planned in subtask.planned_files]
        return [path[2:] if path.startswith("./") else path for path in paths]
    return [subtask.id for subtask in plan.subtasks
            if any(fnmatch.fnmatchcase(path, selector) for path in planned_paths(subtask) for selector in selectors)]


def required_integration_decision_findings(plan: EngineeringPlan, required: Optional[Sequence[Mapping[str, Any]]]) -> List[Tuple[str, str]]:
    """SKILL-INTEGRATION-DECISION-AUTHORITY-001: ``(reason_code, message)`` for each integration decision an applicable skill declares
    (``id``, ``alternatives``, ``participants``) that this plan must record and does not record correctly. A decision whose participants
    match files of fewer than two subtasks binds nothing here. Otherwise exactly one relationship carries the decision id, its
    alternatives are exactly the declared ids, and its producers and consumers are exactly the derived subtasks (so a relationship over
    a subset does not satisfy it). Whether its selection is one of its alternatives is ``integration_decision_findings``'s check."""
    findings: List[Tuple[str, str]] = []
    for declared in required or ():
        decision_id, alternatives = declared["id"], list(declared["alternatives"])
        participants = decision_participant_subtasks(plan, declared["participants"])
        if len(participants) < 2:
            continue
        described = (f"integration decision {decision_id!r} (declared by skill {declared.get('skill')!r}; alternatives {alternatives!r}) "
                     f"spans subtasks {participants!r}, which plan files matching {list(declared['participants'])!r}")
        recorded = [rel for rel in plan.integration_relationships if rel.id == decision_id]
        if not recorded:
            findings.append((INTEGRATION_DECISION_REQUIRED_MISSING, f"{described}, and the plan records no integration relationship with that id"))
            continue
        if len(recorded) > 1:
            findings.append((INTEGRATION_DECISION_SELECTION_INVALID, f"{described}, and the plan records it {len(recorded)} times instead of once"))
            continue
        rel = recorded[0]
        if sorted(rel.alternatives) != sorted(alternatives) or len(rel.alternatives) != len(alternatives):
            findings.append((INTEGRATION_DECISION_SELECTION_INVALID,
                             f"{described}, and its relationship lists alternatives {list(rel.alternatives)!r} instead of exactly the declared ids"))
        named = sorted(set(rel.producer_subtask_ids) | set(rel.consumer_subtask_ids))
        if named != sorted(participants):
            findings.append((INTEGRATION_DECISION_REQUIRED_MISSING,
                             f"{described}, and its relationship names subtasks {named!r} instead of exactly those"))
    return findings


INTEGRATION_DECISION_PARTICIPANTS_NORMALIZED = "PLAN_INTEGRATION_DECISION_PARTICIPANTS_NORMALIZED"


def skill_decision_record_ids(plan: EngineeringPlan, required: Optional[Sequence[Mapping[str, Any]]]) -> Set[str]:
    """SKILL-DECISION-RECORD-001: the ids of the plan's relationships that ARE an applicable skill's declared design decision, recorded
    correctly - a decision record, not an artifact relationship.

    A design decision says which ONE of the skill's alternatives every participating unit implements; it does not say one unit's file
    is used by another's. The artifact semantics of producer/consumer (providers upstream through depends_on; each consumer file names
    each producer file - the runtime plan.integration.* reference obligation) therefore do not apply to it, and the Planner's
    producer/consumer split of its participants carries no meaning (the skill prompt asks only for the participating units). Live
    (QpidSpringJmsProtocol, 2026-12-11, run 20261211T122546-0f20c60b): all three answers recorded the decision with a valid selection
    over the derived units s4/s6 but named the later unit the producer; the artifact ordering rule refused each and planning failed.

    Authoritative, never the model's marker alone: the id is a decision an APPLICABLE skill declares and binds >= 2 units of this plan;
    exactly one relationship carries it; its alternatives are exactly the declared ids; its selection is one of them; and the units it
    names are exactly the derived participants. Anything else - another id, a malformed or partial record - keeps every artifact rule."""
    ids: Set[str] = set()
    for declared in required or ():
        decision_id, alternatives = declared["id"], list(declared["alternatives"])
        participants = decision_participant_subtasks(plan, declared["participants"])
        recorded = [rel for rel in plan.integration_relationships if rel.id == decision_id]
        if len(participants) < 2 or len(recorded) != 1:
            continue
        rel = recorded[0]
        if (sorted(rel.alternatives) != sorted(alternatives) or len(rel.alternatives) != len(alternatives)
                or integration_decision_findings([rel])
                or sorted(set(rel.producer_subtask_ids) | set(rel.consumer_subtask_ids)) != sorted(participants)):
            continue
        ids.add(decision_id)
    return ids


def normalize_integration_decision_participants(
    plan: EngineeringPlan, required: Optional[Sequence[Mapping[str, Any]]],
) -> Tuple[EngineeringPlan, List[Dict[str, Any]]]:
    """SKILL-INTEGRATION-DECISION-PARTICIPANTS-001: ``plan`` with each skill-declared decision's relationship naming exactly the subtasks
    ``decision_participant_subtasks`` derives, when that derived membership is the ONLY thing wrong with it; one record per change.

    Live (Scenario C, 2026-12-03, run 20261203T102036-47376f88): the Planner recorded the declared decision with the right id, exactly the
    declared alternatives and a valid selection, but named units s4 and s5 while the plan's own files bind s4, s5 and s7 (App.java planned
    in two units); the identical plan came back from the repair round and planning failed with no unit run. Which subtasks a declared
    decision binds is not a Planner choice: it is derived here, from the declaration's participant globs and the plan's planned files
    only, and the validator demands exactly that set. The Planner's own choices are the selection and the decision record itself.

    Changed only when ALL hold (otherwise the plan is returned unchanged and validate_plan refuses it for repair, exactly as before):
    the decision binds >= 2 subtasks; exactly one relationship carries its id; its alternatives are exactly the declared ids; its
    selection is one of them (``integration_decision_findings`` finds nothing); and every subtask it names exists. Named
    non-participants are removed and missing participants are added (as consumers - for a decision record the producer/consumer split
    carries no meaning and no ordering rule, SKILL-DECISION-RECORD-001, ``skill_decision_record_ids``). Nothing else in the plan is
    touched - no subtask, dependency, file, selection or alternative. Pure: no I/O, no model."""
    plan, records = complete_integration_decision_records(plan, required)
    relationships = list(plan.integration_relationships)
    known = {st.id for st in plan.subtasks}
    for declared in required or ():
        decision_id, alternatives = declared["id"], list(declared["alternatives"])
        participants = decision_participant_subtasks(plan, declared["participants"])
        if len(participants) < 2:
            continue
        indices = [index for index, rel in enumerate(relationships) if rel.id == decision_id]
        if len(indices) != 1:
            continue                                      # absent or recorded twice: the Planner's record to repair
        rel = relationships[indices[0]]
        if sorted(rel.alternatives) != sorted(alternatives) or len(rel.alternatives) != len(alternatives):
            continue
        if integration_decision_findings([rel]):
            continue                                      # no valid selection: nothing to normalize around
        named = set(rel.producer_subtask_ids) | set(rel.consumer_subtask_ids)
        if named - known or sorted(named) == sorted(participants):
            continue                                      # an unknown id is the validator's typed refusal; an exact set needs nothing
        producers = [sid for sid in rel.producer_subtask_ids if sid in participants]
        consumers = [sid for sid in rel.consumer_subtask_ids if sid in participants]
        consumers.extend(sid for sid in participants if sid not in named)
        relationships[indices[0]] = rel.model_copy(update={"producer_subtask_ids": producers, "consumer_subtask_ids": consumers})
        records.append({
            "reason_code": INTEGRATION_DECISION_PARTICIPANTS_NORMALIZED, "decision_id": decision_id, "skill": declared.get("skill"),
            "selected_alternative": rel.selected_alternative, "derived_participants": list(participants),
            "before": {"producers": list(rel.producer_subtask_ids), "consumers": list(rel.consumer_subtask_ids)},
            "after": {"producers": producers, "consumers": consumers},
        })
    if relationships == list(plan.integration_relationships):
        return plan, records
    return EngineeringPlan.model_validate(
        plan.model_copy(update={"integration_relationships": relationships}).model_dump(mode="json")), records


INTEGRATION_DECISION_RECORD_COMPLETED = "PLAN_INTEGRATION_DECISION_RECORD_COMPLETED"


def _alternative_named_in(alternative_id: str, statement: str) -> bool:
    """Whether the Planner's own statement names this alternative id: the id itself or its words (``-``/``_`` read as spaces), whole words,
    case-insensitive. Literal matching only - nothing fuzzy, no synonyms."""
    text = statement.lower()
    forms = {alternative_id.lower(), re.sub(r"[-_]+", " ", alternative_id.lower()).strip()}
    return any(form and re.search(r"(?<![a-z0-9])" + re.escape(form) + r"(?![a-z0-9])", text) for form in forms)


def complete_integration_decision_records(
    plan: EngineeringPlan, required: Optional[Sequence[Mapping[str, Any]]],
) -> Tuple[EngineeringPlan, List[Dict[str, Any]]]:
    """PLANNER-DECISION-RECORD-COMPLETION-001: complete the parts of a skill-declared decision's record that are not a Planner choice.

    Live (QpidSpringJmsProtocol, 2026-12-11, run 20261211T095325-cf961d66): both repair answers recorded the declared decision id over the right
    units and stated the choice in their own words ("Use direct ignition start mechanism ...") but left ``alternatives`` and
    ``selected_alternative`` empty; the run ended PLANNING_ERROR after two ~3.5-minute repair rounds (INTEGRATION_DECISION_SELECTION_INVALID).

    * ``alternatives`` is the skill's declared menu, never a Planner choice: when the one relationship carrying the decision id lists NONE, it is
      set to exactly the declared ids. A non-empty list that differs is left for the validator's refusal.
    * ``selected_alternative`` IS the Planner's choice and Kriya never makes it: when it is blank and the Planner's own
      ``relationship_statement`` names exactly ONE declared alternative (``_alternative_named_in``), that alternative is recorded as its
      selection. None or more than one named: unchanged, refused for repair exactly as before.
    One record per change (before/after, the statement it was read from). Pure: no I/O, no model; validate_plan still decides."""
    records: List[Dict[str, Any]] = []
    relationships = list(plan.integration_relationships)
    for declared in required or ():
        decision_id, alternatives = declared["id"], list(declared["alternatives"])
        indices = [index for index, rel in enumerate(relationships) if rel.id == decision_id]
        if len(indices) != 1 or len(decision_participant_subtasks(plan, declared["participants"])) < 2:
            continue
        rel = relationships[indices[0]]
        update: Dict[str, Any] = {}
        if not rel.alternatives:
            update["alternatives"] = list(alternatives)
        elif sorted(rel.alternatives) != sorted(alternatives):
            continue
        if not (rel.selected_alternative or "").strip():
            named = [alternative for alternative in alternatives if _alternative_named_in(alternative, rel.relationship_statement or "")]
            if len(named) == 1:
                update["selected_alternative"] = named[0]
        # The producer/consumer split is never rewritten here: for a decision record it carries no ordering
        # (SKILL-DECISION-RECORD-001, ``skill_decision_record_ids``).
        if not update:
            continue
        relationships[indices[0]] = rel.model_copy(update=update)
        records.append({
            "reason_code": INTEGRATION_DECISION_RECORD_COMPLETED, "decision_id": decision_id, "skill": declared.get("skill"),
            "before": {"alternatives": list(rel.alternatives), "selected_alternative": rel.selected_alternative},
            "after": {key: update.get(key, getattr(rel, key)) for key in ("alternatives", "selected_alternative")},
            "selection_read_from_statement": rel.relationship_statement if "selected_alternative" in update else None,
        })
    if not records:
        return plan, records
    return EngineeringPlan.model_validate(
        plan.model_copy(update={"integration_relationships": relationships}).model_dump(mode="json")), records



# PLAN-INVARIANT-SCOPE-CONTRADICTION-001 (B1 Run 9, MEASURED): the Planner declared gi1 "All changes must be contained
# within the maven-resolver-util module ..." while its own unit s3 planned files in maven-resolver-impl, and validation
# accepted the plan. Global invariants are not write authority (TRACED: they feed spec compliance, the semantic verifier and
# process-boundary prompts, never a write scope), so the risk is a FALSE requirement judgment of correct work - and a
# contradictory plan must not be approved or merged. Only an EXPLICIT restriction is recognised: in one sentence, the
# changes themselves ("changes" / "modifications" / "edits") restricted ("contained / confined / limited / restricted
# to / within", "only within") to a token that is literally a module directory or path prefix of the plan's own files. Ambiguous
# wording is never read as a scope (no new authority).
PLAN_INVARIANT_SCOPE_CONTRADICTION = "PLAN_INVARIANT_SCOPE_CONTRADICTION"
_SCOPE_RESTRICTION_RE = re.compile(
    r"\b(?:changes|modifications|edits)\b[^.;]*?\b(?:(?:contained|confined|limited|restricted)\s+(?:to|with\s*in|in)|"
    r"only\s+(?:with\s*in|in|to))\s+(?:the\s+)?[`'\"]?([A-Za-z0-9_.][A-Za-z0-9_.\-/]*[A-Za-z0-9_])[`'\"]?",
    re.IGNORECASE)
_SCOPE_TOKEN_RE = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.\-/]*[A-Za-z0-9_]")


def invariant_scope_contradictions(plan: EngineeringPlan) -> List[Tuple[str, str, List[str]]]:
    """(invariant id, the restricted scope, the planned files outside it) for every global invariant whose statement
    explicitly restricts all changes to a module or path that the plan's own planned files leave."""
    planned = [pf.path.replace("\\", "/") for st in plan.subtasks for pf in st.planned_files]
    if not planned:
        return []
    found = []
    for invariant in plan.global_invariants:
        statement = invariant.statement or ""
        for match in _SCOPE_RESTRICTION_RE.finditer(statement):
            # the restricted clause runs to the end of its sentence; every token in it that is literally a module or path
            # prefix of the plan's files is part of the allowed scope ("within the util and impl modules": both)
            clause = re.split(r"[.;]", statement[match.start(1):], maxsplit=1)[0]
            scopes = [token.strip("/") for token in _SCOPE_TOKEN_RE.findall(clause)
                      if any(path == token.strip("/") or path.startswith(token.strip("/") + "/") for path in planned)]
            if not scopes or scopes[0] != match.group(1).strip("/"):
                continue        # the restricted token is not literally a scope of this plan's files: never guessed
            outside = sorted({path for path in planned
                              if not any(path == scope or path.startswith(scope + "/") for scope in scopes)})
            if outside:
                found.append((invariant.id, " and ".join(scopes), outside))
                break
    return found

# INVARIANT-SCOPE-RECONCILIATION-001: the two confinement shapes whose clause can be cut out of a model-authored invariant
# exactly - "<subject> must be confined to <scope> and must not ..." (the rest stands on its own) and a statement that is only the
# confinement. Any other shape is not cut: its contradiction stays a validation error.
INVARIANT_SCOPE_CLAUSE_EXCLUDED = "INVARIANT_SCOPE_CLAUSE_EXCLUDED"
INVARIANT_EXCLUDED = "INVARIANT_EXCLUDED"
_CONFINEMENT_CLAUSE_RE = re.compile(
    r"\b(?:must|should|shall|will)\s+(?:only\s+)?be\s+(?:confined|contained|limited|restricted)\s+(?:to|with\s*in|in)\s+"
    r"[^.;]*?\s+and\s+(?=(?:must|should|shall|will|may|do|does)\b)", re.IGNORECASE)
_CONFINEMENT_ONLY_RE = re.compile(
    r"^\s*(?:all\s+)?(?:changes|modifications|edits)\s+(?:must|should|shall|will)\s+(?:only\s+)?be\s+"
    r"(?:confined|contained|limited|restricted)\s+(?:to|with\s*in|in)\s+[^.;]*[.;]?\s*$", re.IGNORECASE)


def reconcile_invariant_scope(plan: EngineeringPlan, *, goal: str,
                              authorized_paths: Iterable[str]) -> Tuple[EngineeringPlan, List[Dict[str, Any]]]:
    """INVARIANT-SCOPE-RECONCILIATION-001 (B1 run 10, MEASURED: the live Planner repeated gi1 "All changes must be confined to the
    maven-resolver-util module ..." verbatim through both bounded repairs while the goal required migrating callers in
    maven-resolver-impl; the plan was refused). A global invariant is Planner-authored, advisory text - never write authority.
    When its confinement clause is contradicted ONLY by planned files the GOAL independently authorizes (``authorized_paths``:
    goal_facts.goal_authorized_caller_paths), and the goal itself states no confinement, the clause is cut out of the effective
    plan - the invariant keeps its id and the rest of its statement, or is excluded when it was only the confinement - and a
    typed disposition keeps the original text for audit. Called BEFORE validate_plan (the canonicalize_planned_file_actions
    pattern). Everything else is left exactly as it was, so validate_plan still refuses it: a file outside the clause that the
    goal does not authorize, an explicit user confinement, a shape this cannot cut exactly."""
    contradictions = invariant_scope_contradictions(plan)
    if not contradictions or _SCOPE_RESTRICTION_RE.search(goal or ""):
        return plan, []
    authorized = {path.replace("\\", "/") for path in authorized_paths}
    effective: Dict[str, Optional[str]] = {}
    dispositions: List[Dict[str, Any]] = []
    by_id = {invariant.id: invariant for invariant in plan.global_invariants}
    for invariant_id, scope, outside in contradictions:
        unauthorized = [path for path in outside if path not in authorized]
        statement = by_id[invariant_id].statement or ""
        if unauthorized:
            continue
        if _CONFINEMENT_ONLY_RE.match(statement):
            remaining, disposition = None, INVARIANT_EXCLUDED
        else:
            cut = _CONFINEMENT_CLAUSE_RE.search(statement)
            if cut is None or scope.split(" and ")[0] not in statement[cut.start():cut.end()]:
                continue
            remaining = (statement[:cut.start()] + statement[cut.end():]).strip()
            disposition = INVARIANT_SCOPE_CLAUSE_EXCLUDED
        effective[invariant_id] = remaining
        dispositions.append({"invariant_id": invariant_id, "disposition": disposition, "original_statement": statement,
                             "effective_statement": remaining, "excluded_scope": scope, "goal_authorized_files": outside,
                             "reason_code": PLAN_INVARIANT_SCOPE_CONTRADICTION})
    if not effective:
        return plan, []
    invariants = [invariant.model_copy(update={"statement": effective[invariant.id]})
                  if invariant.id in effective and effective[invariant.id] is not None else invariant
                  for invariant in plan.global_invariants
                  if not (invariant.id in effective and effective[invariant.id] is None)]
    excluded = {invariant_id for invariant_id, remaining in effective.items() if remaining is None}
    subtasks = [subtask.model_copy(update={"relevant_global_invariant_ids": [
        invariant_id for invariant_id in subtask.relevant_global_invariant_ids if invariant_id not in excluded]})
        for subtask in plan.subtasks] if excluded else list(plan.subtasks)
    return plan.model_copy(update={"global_invariants": invariants, "subtasks": subtasks}), dispositions


async def validate_plan(
    plan: EngineeringPlan,
    *,
    workspace_path: str,
    available_tool_names: Optional[Iterable[str]] = None,
    plannable_tool_names: Optional[Iterable[str]] = None,
    route: Optional[EngineeringRoute] = None,
    triage_service: Optional[EngineeringTriageService] = None,
    context_files: Optional[Iterable[str]] = None,
    resuming_own_established_progress: bool = False,
    require_model_planned_files: bool = False,
    require_semantic_contracts: bool = False,
    runtime_verification_required: bool = False,
    stack_contract: Optional[StackContract] = None,
    immutable_test_files: Optional[Iterable[str]] = None,
    frozen_files: Optional[Iterable[str]] = None,
    delegating_shims: Optional[Mapping[str, str]] = None,
    required_new_types: Optional[Sequence[Any]] = None,
    documentation_paths: Optional[Iterable[str]] = None,
    obligation_ledger: Optional[ObligationLedger] = None,
    revision: object = None,
    known_requirement_ids: Optional[Iterable[str]] = None,
    required_integration_decisions: Optional[Sequence[Mapping[str, Any]]] = None,
    out_of_scope_requirement_ids: Optional[Iterable[str]] = None,
    write_scope: Optional[Sequence[str]] = None,
) -> PlanValidationResult:
    """available_tool_names=None SKIPS the tool-registry check entirely -
    only safe for contexts guaranteed not to contain TOOL-tagged subtasks
    (e.g. a schema-only unit test). Every real caller (WorkflowController,
    MA6.8) must pass the kernel's real registered tool names
    (`kernel.registry.list_components("tool")`) so MA6 invariant 3's
    "an unregistered tool_name must be REJECTED at validation time" is
    actually enforced, not silently bypassed by omission.

    plannable_tool_names (S18, OI-127): the names the planned-tool governance
    resolution admits (kriya/workflow/subtask_executor.plannable_tool_names,
    which also supplies available_tool_names); a TOOL subtask naming a
    registered but non-plannable tool is PLANNED_TOOL_NOT_PLANNABLE. Every
    production caller passes both, from the one snapshot.

    context_files=None similarly skips the "planned files match context"
    check - only meaningful once a caller has an actual ContextPackage
    (MA6.4) to compare against.

    route+triage_service must both be supplied together to get risk
    recomputation; either alone is treated as "recomputation not
    requested" (no error - a caller validating a plan in isolation, before
    a route even exists, is a legitimate use).

    resuming_own_established_progress=True (default False) tells the
    extension_points check that whatever real content the workspace
    already has was produced by an EARLIER, genuinely-completed subtask of
    the SAME plan being resumed (kriya/workflow/workflow_controller.py's
    subtask-spanning resume, 2026-08-24) - not pre-existing, foreign work a
    plan needs to justify extending. The caller is responsible for that
    judgment (a persisted ControlState showing at least one completed
    subtask); this function only trusts the flag it's given.

    obligation_ledger/revision (PRV-05 run #8, MA8 - kriya/workflow/
    obligations.py): purely an optional side effect, added without
    changing any check's own pass/fail logic - when supplied, four
    specific PLAN_STRUCTURAL_VALIDITY constraints (the ones demonstrated
    live in run #8: refactor_baseline non-blank, planned-file action vs
    disk existence, planned-file ownership, and MODEL-subtask scope) are
    recorded as DETERMINISTIC ObligationRecords with stable, field-derived
    ids (never derived from the error text itself), SATISFIED or VIOLATED,
    tagged with `revision` (the caller's own repair-attempt counter). This
    lets the caller's repair loop detect a regression - a constraint that
    was SATISFIED on a prior call and comes back VIOLATED on this one -
    and tell the next repair prompt to preserve it, not just fix whatever
    is currently broken."""
    recorded_before = obligation_ledger.record_counts() if obligation_ledger is not None else {}
    errors: List[str] = []
    reason_codes: List[str] = []
    evidence: List[Dict[str, Any]] = []

    if require_semantic_contracts and not plan.global_invariants:
        errors.append("authoritative multi-stage planning requires non-empty global_invariants")
        reason_codes.append("PLAN_GLOBAL_INVARIANTS_MISSING")
    if require_semantic_contracts and len(plan.subtasks) > 1:
        missing_contracts = [
            st.id for st in plan.subtasks if not st.provides and not st.requires
        ]
        if missing_contracts:
            errors.append(
                f"subtask(s) {missing_contracts!r} declare neither provides nor requires; "
                "authoritative multi-stage plans require explicit semantic contracts"
            )
            reason_codes.append("SUBTASK_SEMANTIC_CONTRACT_MISSING")
        missing_invariant_projection = [
            st.id for st in plan.subtasks if not st.relevant_global_invariant_ids
        ]
        if missing_invariant_projection:
            errors.append(
                f"subtask(s) {missing_invariant_projection!r} receive no relevant_global_invariants"
            )
            reason_codes.append("SUBTASK_GLOBAL_INVARIANTS_MISSING")

    for invariant_id, scope, outside in invariant_scope_contradictions(plan):
        errors.append(
            f"global invariant {invariant_id!r} restricts all changes to {scope!r}, but the plan's own planned files "
            f"{outside!r} lie outside it - the invariant contradicts the plan"
        )
        reason_codes.append(PLAN_INVARIANT_SCOPE_CONTRADICTION)

    if runtime_verification_required:
        runtime_owner_ids = sorted({
            st.id for st in plan.subtasks
            if any(vm.requires_application_runtime for vm in st.verification)
        })
        if not runtime_owner_ids:
            errors.append(
                "the authoritative request requires observable application-runtime evidence, "
                "but no subtask owns an application_runtime verifier; compile/test verifiers "
                "cannot own process exit, process termination, or process stdout/stderr evidence"
            )
            reason_codes.append("APPLICATION_RUNTIME_OWNER_MISSING")
    elif require_model_planned_files:
        # PLAN-VERIFICATION-SCOPE-001: the request does not require runtime
        # evidence, so a runtime verifier the deterministic normalization
        # (plan_normalization.scope_verification_to_requirements) could not
        # safely remove is a Planner-invented obligation - refused before any
        # unit runs it.
        unjustified_runtime_ids = sorted({
            st.id for st in plan.subtasks
            if any(vm.requires_application_runtime for vm in st.verification)
        })
        if unjustified_runtime_ids:
            errors.append(
                f"subtask(s) {unjustified_runtime_ids!r} declare application-runtime verification, but the "
                "request requires no runtime evidence - no requirement, user request or Kriya verification "
                "policy calls for running the application; use compile/test verification instead"
            )
            reason_codes.append("PLAN_VERIFICATION_SCOPE_UNJUSTIFIED")

    stack_violation = validate_stack_contract_artifacts(
        stack_contract, (pf.path for st in plan.subtasks for pf in st.planned_files),
    )
    if stack_violation:
        errors.append(stack_violation)
        reason_codes.append("AUTHORITATIVE_STACK_SUBSTITUTION")

    # PLAN-TEST-IMMUTABILITY-SCOPE-001 (BACKEND-READINESS-004 cohort, T5): when
    # the goal's own verification contract carries a TEST_IMMUTABILITY claim
    # ("every existing test must keep passing unchanged"), a plan that
    # schedules a MODIFY/DELETE of an existing test file can only end at the
    # terminal gate's test-immutability refusal, after every model call was
    # spent. Refused here, before any unit runs, with the repair guidance
    # "new tests go in a new file". A CREATE of a new path is never affected.
    immutable = set(immutable_test_files or ())
    if immutable:
        immutable_edits = sorted({
            f"{st.id}:{pf.path}" for st in plan.subtasks for pf in st.planned_files
            if pf.path in immutable and pf.action != FileAction.CREATE
        })
        if immutable_edits:
            errors.append(
                "the goal requires existing tests to keep passing unchanged (TEST_IMMUTABILITY), but the plan "
                f"schedules an edit or deletion of existing test file(s) {immutable_edits!r}; those tests are "
                "immutable in this run - add new tests in a new test file, never by editing or deleting an existing one"
            )
            reason_codes.append("PLAN_EDITS_IMMUTABLE_TEST")

    # ENFORCE-PARTIAL-NO-CHANGE-001 / OD-3 (BACKEND-FINAL-CLOSURE-005): the
    # goal froze named files (FILE_IMMUTABILITY, "Do not modify README.md.").
    # A plan that schedules ANY action on one - modify, delete, or a create
    # that would overwrite it - can only end at the terminal closer's
    # VIOLATED; refused here, before any unit runs, with repair guidance.
    # PLAN-DOCUMENTATION-UNIT-VERIFICATION-001: the documentation files the sealed contract's predicate judges
    # (never a code file under a docs directory), materialised once - a one-shot iterable must not void the
    # exemption after the first subtask.
    judged_documentation = frozenset(documentation_paths or ())
    frozen = set(frozen_files or ())
    if frozen:
        frozen_edits = sorted({
            f"{st.id}:{pf.path}" for st in plan.subtasks for pf in st.planned_files if pf.path in frozen
        })
        if frozen_edits:
            errors.append(
                "the goal requires the named file(s) to remain unchanged (FILE_IMMUTABILITY), but the plan schedules "
                f"a change of frozen file(s) {frozen_edits!r}; those files are frozen in this run - make the change "
                "in the files the goal asks to change and keep every frozen file out of planned_files"
            )
            reason_codes.append("PLAN_EDITS_FROZEN_FILE")

    # PLAN-TARGET-GROUNDING-001 (c): a manifest edit aimed at a delegating shim (setup.py holding only a bare setup()
    # call) whose delegate (pyproject.toml, with a static [project] table) contains a name the goal writes - and that
    # delegate is planned by no subtask - cannot hold the change the goal describes (python-slugify: the shim was planned
    # and the sealed authority refused it after a full unit). Refused here with the exact delegate named.
    if delegating_shims:
        from kriya.workflow.goal_facts import shim_plan_errors

        offenders = shim_plan_errors(
            [(st.id, pf.path, pf.action.value) for st in plan.subtasks for pf in st.planned_files], dict(delegating_shims))
        if offenders:
            delegates = sorted({delegating_shims[entry.split(":", 1)[1]] for entry in offenders})
            errors.append(
                f"subtask(s) {sorted(set(offenders))!r} plan to edit a delegating shim: its only statement is a bare "
                f"setup() call, so it declares nothing itself; the packaging metadata and the name the goal writes live "
                f"in {delegates!r}, which no subtask plans - plan the change in {delegates!r} and keep the shim out of "
                "planned_files")
            reason_codes.append("PLAN_TARGETS_DELEGATING_SHIM")

    # PLAN-NEW-TYPE-FILE-001 (B1 run 6): the operator's goal requires a new public top-level Java type, and Java places one in its own file - a plan that creates no such
    # file cannot satisfy its own goal (run 6: "Create a new public utility class" planned as `modify ConfigUtils.java`, accepted, then 20 minutes of a Developer unable
    # to create the class). The obligation comes from the goal (goal_facts.required_new_java_types), never from this plan's prose; refused here, before any Developer runs.
    if required_new_types:
        from kriya.workflow.goal_facts import new_type_plan_errors

        unmet = new_type_plan_errors(
            [(st.id, pf.path, pf.action.value, st.execution_role.value) for st in plan.subtasks for pf in st.planned_files], list(required_new_types))
        for need in unmet:
            where = f"under {need.source_root}" if need.source_root else "under a main source root (.../src/main/java/)"
            named = f"named {need.name} (file {need.name}.java)" if need.name else "(the goal names no type: choose its name and use it consistently)"
            errors.append(
                f"the goal requires a new public top-level Java {need.kind} ({need.statement!r}), {named}; Java declares a public top-level type in its own "
                f"file, and no implementation subtask plans action 'create' for a new .java file {where} - add that create to the planned_files of the subtask "
                "that introduces the type")
        if unmet:
            reason_codes.append("PLAN_NEW_TYPE_FILE_UNPLANNED")

    # Repair Guidance audit (2026-09-07, before P7): these three structural
    # checks had NO reason code at all - not merely unwired, genuinely
    # invisible to the entire reason-code-based repair-guidance system.
    # Any errors.append() below with no matching reason_codes.append()
    # silently falls through to the generic PLAN_VALIDATION_FAILED
    # catch-all at this function's own return (only when no OTHER check
    # also fired a real code, which happens to have been true every time
    # this exact path has fired live so far - but that was luck, not a
    # guarantee). Found by direct code reading during the bounded audit,
    # not a live incident - fixed here to close the gap before it becomes
    # one, the same "explicit, testable repair contract for every code"
    # bar every other check in this function already meets.
    ids = [st.id for st in plan.subtasks]
    duplicate_ids = sorted({sid for sid in ids if ids.count(sid) > 1})
    if duplicate_ids:
        errors.append(f"duplicate subtask ids: {duplicate_ids}")
        reason_codes.append("DUPLICATE_SUBTASK_ID")
    id_set = set(ids)

    for st in plan.subtasks:
        for dep in st.depends_on:
            if dep not in id_set:
                errors.append(f"subtask {st.id!r} depends_on unknown subtask id {dep!r}")
                reason_codes.append("SUBTASK_DEPENDS_ON_UNKNOWN_ID")

    graph_is_acyclic = _acyclic(plan.subtasks)
    if not graph_is_acyclic:
        errors.append("subtask dependency graph contains a cycle")
        reason_codes.append("SUBTASK_DEPENDENCY_CYCLE")

    file_owners: Dict[str, List[str]] = {}
    capability_providers: Dict[str, List[str]] = {}
    for st in plan.subtasks:
        for planned_file in st.planned_files:
            file_owners.setdefault(planned_file.path, []).append(st.id)
        for capability in st.provides:
            capability_providers.setdefault(capability, []).append(st.id)
    # A file with 2+ owners is ambiguous UNLESS every pair of co-owners is
    # dependency-ORDERED (one transitively depends on the other) - a
    # genuinely sequential evolutionary ownership (e.g. a dependency-
    # migration plan's "identify usages" stage and its later "migrate to
    # the new API" stage both legitimately touching the same file, in a
    # fixed, unambiguous order) is not the same hazard as two independent/
    # parallel subtasks racing to write the same path. Found live, PRV-05
    # (2026-08-28 rerun) - see _forms_sequential_ownership_chain's own
    # docstring for the exact incident. Skipped entirely when the graph is
    # already known-cyclic (that's its own separate, more fundamental
    # error - a "sequential" judgment is meaningless without a real order).
    transitive_deps = _transitive_dependencies(plan.subtasks) if graph_is_acyclic else {}
    ambiguous_files = {
        path: owners for path, owners in file_owners.items()
        if len(owners) != 1 and not (transitive_deps and _forms_sequential_ownership_chain(owners, transitive_deps))
    }
    if ambiguous_files:
        errors.append(f"planned file ownership must be unique: {ambiguous_files}")
        reason_codes.append("AMBIGUOUS_PLANNED_FILE_OWNERSHIP")
    if obligation_ledger is not None:
        for path, owners in file_owners.items():
            obligation_ledger.record(ObligationRecord(
                id=f"plan.file.{path}.ownership", kind=ObligationKind.PLAN_STRUCTURAL_VALIDITY,
                status=(
                    ObligationStatus.VIOLATED if path in ambiguous_files else ObligationStatus.SATISFIED
                ),
                authority=ObligationAuthority.DETERMINISTIC,
                description="planned file path must be owned by exactly one subtask, or a "
                            "dependency-ordered sequential chain of subtasks",
                source="plan_validation.validate_plan", revision=revision,
                evidence={"path": path, "owners": list(owners)},
                owner_subtask_id=owners[0] if len(owners) == 1 else None,
                terminal_required=True,
            ))
    ambiguous_capabilities = {
        capability: providers
        for capability, providers in capability_providers.items()
        if len(providers) != 1
    }
    if ambiguous_capabilities:
        errors.append(
            "semantic capabilities must have exactly one provider: " + "; ".join(
                f"{capability!r} is provided by subtask(s) {providers!r}"
                for capability, providers in ambiguous_capabilities.items()
            )
        )
        reason_codes.append("AMBIGUOUS_SUBTASK_CAPABILITY_PROVIDER")
    if obligation_ledger is not None:
        # PRV-17 (2026-09-07, P7): records the SAME ambiguity check above as
        # a per-capability SUBTASK_SEMANTIC_CONTRACT fact - see that kind's
        # own docstring (obligations.py) for the live oscillation this
        # closes. A capability that silently vanishes from every subtask's
        # `provides` between repair rounds (rather than staying ambiguous or
        # unambiguous) is caught below, after the main subtask loop, by
        # re-recording VIOLATED against this same id when the capability key
        # is absent from `capability_providers` entirely.
        for capability, providers in capability_providers.items():
            obligation_ledger.record(ObligationRecord(
                id=f"plan.capability.{capability}.provider",
                kind=ObligationKind.SUBTASK_SEMANTIC_CONTRACT,
                status=(
                    ObligationStatus.VIOLATED if capability in ambiguous_capabilities
                    else ObligationStatus.SATISFIED
                ),
                authority=ObligationAuthority.DETERMINISTIC,
                description=f"capability {capability!r} must be provided by exactly one subtask",
                source="plan_validation.validate_plan", revision=revision,
                evidence={
                    "relation": "provides", "capability": capability,
                    "providers": list(providers),
                    "subtask_id": providers[0] if len(providers) == 1 else None,
                },
                owner_subtask_id=providers[0] if len(providers) == 1 else None,
                terminal_required=True,
            ))

    # PRV-06 (2026-08-28): checked by id, never by re-matching free text -
    # see GlobalInvariant's own docstring (plan_schema.py) for why a
    # literal-string-equality check between two independently-generated
    # natural-language fields is the wrong contract (non-convergent across
    # bounded repair when a compound invariant naturally decomposes at the
    # subtask level).
    invariant_ids = {gi.id for gi in plan.global_invariants}
    for st in plan.subtasks:
        unknown_ids = sorted(set(st.relevant_global_invariant_ids) - invariant_ids)
        if unknown_ids:
            errors.append(
                f"subtask {st.id!r} references unknown global invariant id(s): {unknown_ids}; "
                f"declared ids are {sorted(invariant_ids)}"
            )
            reason_codes.append("UNKNOWN_GLOBAL_INVARIANT")
        if obligation_ledger is not None:
            for ref_id in st.relevant_global_invariant_ids:
                # Same DETERMINISTIC PLAN_STRUCTURAL_VALIDITY recording
                # pattern as file ownership above, one record per (subtask,
                # referenced id) pair - id derived from the two already-
                # stable strings, not the invariant's free-text statement.
                # Lets the repair loop's own relevant_for_preservation()
                # surface "this subtask's reference already resolved" as a
                # MUST PRESERVE item on the next repair round, closing the
                # same regression-prevention gap PRV-05 run #8 found for
                # planned-file metadata (see build_structured_plan_repair_
                # prompt's own must_preserve docstring).
                obligation_ledger.record(ObligationRecord(
                    id=f"plan.subtask.{st.id}.invariant_ref.{ref_id}",
                    kind=ObligationKind.PLAN_STRUCTURAL_VALIDITY,
                    status=(
                        ObligationStatus.VIOLATED if ref_id in unknown_ids else ObligationStatus.SATISFIED
                    ),
                    authority=ObligationAuthority.DETERMINISTIC,
                    description=f"subtask {st.id!r} references a declared global invariant id",
                    source="plan_validation.validate_plan", revision=revision,
                    evidence={"subtask_id": st.id, "invariant_id": ref_id},
                    owner_subtask_id=st.id,
                    terminal_required=True,
                ))
        for requirement in st.requires:
            providers = capability_providers.get(requirement, [])
            requirement_violated = False
            if not providers:
                errors.append(
                    f"subtask {st.id!r} requires {requirement!r} but no subtask provides it"
                )
                reason_codes.append("SUBTASK_REQUIREMENT_UNPROVIDED")
                requirement_violated = True
            elif len(providers) == 1 and providers[0] not in st.depends_on:
                if st.id in transitive_deps.get(providers[0], set()):
                    # The provider already depends (transitively) on this subtask: the missing edge would close a cycle, so no add-edge repair may be offered (typed conflict, still a failure).
                    errors.append(
                        f"subtask {st.id!r} requires {requirement!r} from {providers[0]!r}, but {providers[0]!r} already depends "
                        f"(directly or transitively) on {st.id!r}: the dependency edge this requirement needs would close a cycle; "
                        f"restructure which subtask provides {requirement!r} or the task decomposition instead of adding it"
                    )
                    reason_codes.append("SEMANTIC_DEPENDENCY_EDGE_CONFLICT")
                else:
                    errors.append(
                        f"subtask {st.id!r} requires {requirement!r} from {providers[0]!r} "
                        "but does not declare that provider in depends_on"
                    )
                    reason_codes.append("SEMANTIC_DEPENDENCY_EDGE_MISSING")
                requirement_violated = True
            if obligation_ledger is not None:
                # PRV-17 (2026-09-07, P7): same SUBTASK_SEMANTIC_CONTRACT
                # kind as the provides recording above, for the `requires`
                # side - see obligations.py's own docstring for the live
                # incident. Recorded only for requirement strings PRESENT
                # this round; a requirement that silently disappears from
                # st.requires entirely (rather than staying present-but-
                # unresolved) is caught by the post-pass below, since this
                # per-entry loop never iterates over what isn't there.
                obligation_ledger.record(ObligationRecord(
                    id=f"plan.subtask.{st.id}.requires.{requirement}",
                    kind=ObligationKind.SUBTASK_SEMANTIC_CONTRACT,
                    status=(
                        ObligationStatus.VIOLATED if requirement_violated else ObligationStatus.SATISFIED
                    ),
                    authority=ObligationAuthority.DETERMINISTIC,
                    description=f"subtask {st.id!r} requires {requirement!r} with a real "
                                "provider correctly declared in depends_on",
                    source="plan_validation.validate_plan", revision=revision,
                    evidence={
                        "relation": "requires", "subtask_id": st.id,
                        "requirement": requirement, "providers": list(providers),
                    },
                    owner_subtask_id=st.id,
                    terminal_required=True,
                ))

        # PRV-12: artifact prerequisites are enforced only when the planned
        # artifact explicitly declares them. This deliberately does not infer
        # that every test needs every build descriptor (or infer technology
        # from a filename). The artifact's structured semantics establish the
        # need; the subtask-level requires/provides DAG remains execution
        # authority.
        #
        # A requirement satisfied by THIS SAME subtask's own `provides` (it
        # is the sole provider - the same predicate revise_plan_for_grounded_
        # scope_owner()'s own requires/provides merge already uses at
        # workflow_controller.py, "if item not in failed.provides") needs no
        # `requires` edge: nothing to sequence, the capability and its
        # consumer execute together in the same subtask. `capability_
        # providers` (built once above) - not a bare `st.provides` membership
        # check - so an AMBIGUOUS multi-provider capability (already its own
        # separate AMBIGUOUS_SUBTASK_CAPABILITY_PROVIDER error) is never
        # silently treated as self-satisfied here. Found live, P2 production-
        # validation run 3 (2026-09-05, spring-ignite-demo): a grounded-owner
        # merge folded a downstream test subtask's sole planned_file (whose
        # own requires_capabilities still named the now-absorbing subtask's
        # OWN capability) into the absorbing subtask - whose merged
        # `requires` correctly DROPS that same capability once it's self-
        # provided, making every merge of this exact (and common) shape
        # unvalidatable before this fix.
        for planned_file in st.planned_files:
            for requirement in planned_file.requires_capabilities:
                if requirement.lower() in _AMBIENT_TOOL_REQUIREMENTS:
                    continue
                if not requirement:
                    errors.append(
                        f"subtask {st.id!r} planned artifact {planned_file.path!r} declares "
                        "a blank requires_capabilities entry"
                    )
                    reason_codes.append("PLANNED_ARTIFACT_PREREQUISITE_INVALID")
                    continue
                if requirement not in st.requires and capability_providers.get(requirement) != [st.id]:
                    errors.append(
                        f"subtask {st.id!r} planned artifact {planned_file.path!r} requires "
                        f"capability {requirement!r}, but the consumer subtask does not declare "
                        "that capability in requires"
                    )
                    reason_codes.append("PLANNED_ARTIFACT_PREREQUISITE_UNDECLARED")
            # PRV-11 preservation extension (2026-09-06, Production
            # Validation P2): a preserved_references target is only ever
            # legal when NO subtask actually plans to modify it - a target
            # that is both declared preserved AND owned for modification
            # (by this same subtask or any other) is a genuine plan-
            # authoring contradiction, not something one interpretation can
            # silently win. Checked here (every planned file, against the
            # already-computed file_owners map) rather than in find_missing_
            # grounded_production_artifacts, because that function's own
            # UNOWNED branch only ever sees `target not in owned_paths` -
            # an owned target never reaches it, so the conflict would be
            # invisible if checked there instead.
            for preserved_target in planned_file.preserved_references:
                if preserved_target in file_owners:
                    errors.append(
                        f"subtask {st.id!r} planned artifact {planned_file.path!r} declares "
                        f"{preserved_target!r} as a preserved reference, but {preserved_target!r} "
                        f"is itself planned for modification by {file_owners[preserved_target]!r}"
                    )
                    reason_codes.append("PRESERVED_REFERENCE_CONFLICTS_WITH_OWNERSHIP")

    if obligation_ledger is not None:
        # PRV-17 (2026-09-07, P7): the per-entry requires/provides recording
        # above only ever records an id for a requirement/capability that is
        # PRESENT this round - a requirement string silently dropped from
        # st.requires entirely (not replaced, not left-but-unresolved, just
        # gone) never reaches that loop at all, so its previously-SATISFIED
        # record would otherwise sit unchanged and stale, hiding the exact
        # regression obligations.py's SUBTASK_SEMANTIC_CONTRACT kind exists
        # to catch. This closing pass explicitly re-records VIOLATED against
        # each such id, which is what makes ObligationLedger.record()'s
        # existing SATISFIED->VIOLATED regression detection fire for a
        # silent drop exactly like it already does for any other same-
        # authority regression - no new detection mechanism, only ensuring
        # every previously-tracked id gets a fresh record every round.
        current_requires_pairs = {
            (st.id, requirement) for st in plan.subtasks for requirement in st.requires
        }
        for oid in obligation_ledger.ids_by_kind(ObligationKind.SUBTASK_SEMANTIC_CONTRACT):
            rec = obligation_ledger.current(oid)
            if rec is None or rec.status != ObligationStatus.SATISFIED:
                continue
            relation = rec.evidence.get("relation")
            if relation == "requires":
                pair = (rec.evidence.get("subtask_id"), rec.evidence.get("requirement"))
                if pair in current_requires_pairs:
                    continue
                obligation_ledger.record(ObligationRecord(
                    id=oid, kind=ObligationKind.SUBTASK_SEMANTIC_CONTRACT,
                    status=ObligationStatus.VIOLATED,
                    authority=ObligationAuthority.DETERMINISTIC,
                    description=f"subtask {pair[0]!r} previously validated requires "
                                f"{pair[1]!r} is no longer declared by that subtask",
                    source="plan_validation.validate_plan", revision=revision,
                    evidence={**rec.evidence, "dropped_between_revisions": True},
                    owner_subtask_id=pair[0],
                    # terminal_required=False (unlike the live per-round
                    # recording above): this id's own requirement string may
                    # have been legitimately renamed/retired, in which case
                    # nothing will ever re-satisfy THIS exact id again - the
                    # unconditional final-gate check this drives
                    # (ObligationLedger.unresolved_terminal_obligations())
                    # must not permanently fail a run over an obligation that
                    # is no longer a live requirement of the final plan.
                    # record()'s SATISFIED->VIOLATED regression detection
                    # (this record's actual purpose) fires regardless of
                    # terminal_required - only the final aggregation gate
                    # reads that flag.
                    terminal_required=False,
                ))
            elif relation == "provides":
                capability = rec.evidence.get("capability")
                if capability in capability_providers:
                    continue
                obligation_ledger.record(ObligationRecord(
                    id=oid, kind=ObligationKind.SUBTASK_SEMANTIC_CONTRACT,
                    status=ObligationStatus.VIOLATED,
                    authority=ObligationAuthority.DETERMINISTIC,
                    description=f"capability {capability!r} previously validated as provided "
                                f"by {rec.owner_subtask_id!r} is no longer provided by any subtask",
                    source="plan_validation.validate_plan", revision=revision,
                    evidence={**rec.evidence, "dropped_between_revisions": True},
                    owner_subtask_id=rec.owner_subtask_id,
                    # See the requires-side comment above: a legitimately
                    # renamed/retired capability must not permanently fail
                    # the final terminal-obligations gate.
                    terminal_required=False,
                ))

    prerequisite_records = _planned_artifact_prerequisite_evidence(plan.subtasks)
    evidence.extend(prerequisite_records)
    for record in prerequisite_records:
        if record.get("depends_on_edge_creates_cycle"):
            # A typed conflict, never an add-edge instruction and never silence: the provider already depends on the consumer, so the dependency this prerequisite needs would be a cycle.
            errors.append(
                f"planned prerequisite consumer {record['consumer_subtask']!r} file {record['consumer_file']!r} needs "
                f"{record['prerequisite_capability']!r} from provider {record['provider_subtask']!r} file {record['provider_file']!r}, "
                f"but {record['provider_subtask']!r} already depends (directly or transitively) on {record['consumer_subtask']!r}: "
                "the dependency edge this prerequisite needs would close a cycle; restructure which subtask owns the artifact or provides the capability instead of adding it"
            )
            reason_codes.append("SEMANTIC_DEPENDENCY_EDGE_CONFLICT")
            continue
        if record["missing_requires_edge"]:
            errors.append(
                f"planned prerequisite consumer {record['consumer_subtask']!r} file "
                f"{record['consumer_file']!r} must require {record['prerequisite_capability']!r} "
                f"provided by {record['provider_subtask']!r} file {record['provider_file']!r}"
            )
            reason_codes.append("PLANNED_ARTIFACT_PREREQUISITE_UNDECLARED")
        if record["missing_depends_on_edge"]:
            errors.append(
                f"planned prerequisite consumer {record['consumer_subtask']!r} file "
                f"{record['consumer_file']!r} must depend_on provider "
                f"{record['provider_subtask']!r} for {record['prerequisite_capability']!r} "
                f"from {record['provider_file']!r}"
            )
            reason_codes.append("SEMANTIC_DEPENDENCY_EDGE_MISSING")

    # PRV-17 (2026-09-03): a stack-dependent (Django/Spring/... - any named
    # framework, never language/ecosystem-specific by construction) TEST or
    # APPLICATION_RUNTIME verification consumer needs its language's real
    # dependency manifest established or ordered ahead of it - the same
    # "planned prerequisite" question _planned_artifact_prerequisite_
    # evidence() above answers for a PlannedFile's own declared environment_
    # requirements, generalized to a VERIFICATION action, which structurally
    # cannot declare environment_requirements today (that field lives on
    # PlannedFile, not VerificationMethod) and so had no deterministic
    # backstop at all before this fix.
    for record in _stack_dependent_verification_prerequisite_evidence(
        plan, workspace_path, stack_contract,
    ):
        evidence.append(record)
        errors.append(
            f"subtask {record['consumer_subtask']!r} runs {record['required_tool']!r}-dependent "
            f"verification, but no current/past-ordered subtask plans (or the workspace already "
            f"establishes) a dependency manifest ({'/'.join(record['candidate_manifests'])}) to "
            "provision it"
        )
        reason_codes.append("VERIFICATION_PREREQUISITE_MANIFEST_MISSING")

    # Correctness Continuity Part C (PRV-06, 2026-08-29) - see
    # IntegrationRelationship's own docstring (plan_schema.py). Checked by
    # id, never inferred from free text, same discipline as the global-
    # invariant reference check just above.
    subtask_ids = {st.id for st in plan.subtasks}
    # SHARED-DECISION-AUTHORITY-001: a recorded cross-subtask decision is structurally well formed or the plan is
    # repaired - never resolved by order or "last wins", and never left for the Developers to choose.
    for code, message in integration_decision_findings(plan.integration_relationships):
        errors.append(message)
        reason_codes.append(code)
    # SKILL-INTEGRATION-DECISION-AUTHORITY-001: a decision an applicable skill declares is recorded once, over exactly the subtasks
    # it binds in this plan, or the plan is repaired - before any Developer runs.
    for code, message in required_integration_decision_findings(plan, required_integration_decisions):
        errors.append(message)
        reason_codes.append(code)
    # SKILL-DECISION-RECORD-001: an applicable skill's correctly recorded design decision is a decision record - every participant
    # implements its selection, handed to each one's Developer (planning_request.integration_contracts_for) - not an artifact
    # relationship: neither the provider-upstream ordering rule nor the terminal file-reference obligation below applies to it.
    decision_record_ids = skill_decision_record_ids(plan, required_integration_decisions)
    for rel in plan.integration_relationships:
        unknown_producer_ids = sorted(set(rel.producer_subtask_ids) - subtask_ids)
        unknown_consumer_ids = sorted(set(rel.consumer_subtask_ids) - subtask_ids)
        if unknown_producer_ids or unknown_consumer_ids:
            errors.append(
                f"integration relationship {rel.id!r} references unknown subtask id(s): "
                f"producers={unknown_producer_ids} consumers={unknown_consumer_ids}"
            )
            reason_codes.append("INTEGRATION_RELATIONSHIP_UNKNOWN_SUBTASK")
            continue
        if rel.id in decision_record_ids:
            continue
        for consumer_id in rel.consumer_subtask_ids:
            upstream = _transitive_dependencies(plan.subtasks).get(consumer_id, set())
            missing_upstream = sorted(
                producer_id for producer_id in rel.producer_subtask_ids
                if producer_id != consumer_id and producer_id not in upstream
            )
            if missing_upstream:
                errors.append(
                    f"integration relationship {rel.id!r} consumer {consumer_id!r} can execute "
                    f"before provider(s) {missing_upstream!r}; providers must be upstream through "
                    "depends_on or integration must be owned by a later subtask"
                )
                reason_codes.append("PLANNED_ARTIFACT_PROVIDER_NOT_UPSTREAM")
        obligation_id = f"plan.integration.{rel.id}"
        if obligation_ledger is not None and obligation_ledger.current(obligation_id) is None:
            # Seeded exactly once per relationship id - a later re-call of
            # this function (e.g. a subsequent plan-repair iteration on the
            # SAME plan) must never clobber a status a later, real
            # deterministic reference check (workflow_controller.py, after
            # the consumer subtask actually completes) already recorded.
            # Part C7: PENDING + terminal_required is sufficient by itself -
            # obligations.py's own unresolved_terminal_obligations() (MA8
            # spec §42/43 generic backstop, already wired at this run's
            # terminal aggregation) fails the whole run on anything
            # terminal_required that never leaves PENDING, with zero new
            # gate to wire by hand.
            obligation_ledger.record(ObligationRecord(
                id=obligation_id,
                kind=ObligationKind.CROSS_SUBTASK_INTEGRATION,
                status=ObligationStatus.PENDING,
                authority=ObligationAuthority.DETERMINISTIC,
                description=rel.relationship_statement,
                source="plan_validation.validate_plan", revision=revision,
                evidence={
                    "kind": rel.kind.value,
                    "producer_subtask_ids": list(rel.producer_subtask_ids),
                    "consumer_subtask_ids": list(rel.consumer_subtask_ids),
                    "participating_artifacts": list(rel.participating_artifacts),
                    "acceptance_condition": rel.acceptance_condition,
                },
                owner_subtask_id=(
                    rel.consumer_subtask_ids[0] if len(rel.consumer_subtask_ids) == 1 else None
                ),
                terminal_required=True,
            ))

    criteria_by_id = {ac.id: ac for ac in plan.acceptance_criteria}
    for st in plan.subtasks:
        # execution_role=verification is EXEMPT here, not weakened: Subtask's
        # own model_validator (plan_schema.py) already requires a
        # verification-role subtask to have zero planned_files AND at least
        # one concrete verifier - this rule exists to catch an
        # IMPLEMENTATION-role model subtask with no modification scope
        # (a genuinely unbounded write), a different failure than "this
        # subtask is intentionally non-mutating." Found live, PRV-05
        # (2026-08-28): a real, needed regression-verification subtask (zero
        # files by design, a populated `verification` list) had no legal
        # encoding before execution_role existed - see ExecutionRole's own
        # docstring for the full incident.
        model_subtask_unscoped = (
            st.execution_method == ExecutionMethod.MODEL
            and st.execution_role != ExecutionRole.VERIFICATION
            and not st.planned_files
        )
        if require_model_planned_files and model_subtask_unscoped:
            errors.append(
                f"subtask {st.id!r} uses execution_method=model but declares no planned_files; "
                "authoritative execution requires a non-empty modification scope"
            )
            reason_codes.append("MODEL_SUBTASK_MISSING_PLANNED_FILES")
        # Only recorded when require_model_planned_files is actually the
        # active policy - otherwise this constraint isn't being enforced at
        # all this call, and a SATISFIED record would be a fabricated signal
        # (regression detection would then fire falsely once a caller DOES
        # start enforcing it).
        if obligation_ledger is not None and require_model_planned_files and (
            st.execution_method == ExecutionMethod.MODEL
            and st.execution_role != ExecutionRole.VERIFICATION
        ):
            obligation_ledger.record(ObligationRecord(
                id=f"plan.subtask.{st.id}.model_subtask_scope", kind=ObligationKind.PLAN_STRUCTURAL_VALIDITY,
                status=ObligationStatus.VIOLATED if model_subtask_unscoped else ObligationStatus.SATISFIED,
                authority=ObligationAuthority.DETERMINISTIC,
                description="a MODEL implementation subtask must declare a non-empty planned_files scope",
                source="plan_validation.validate_plan", revision=revision,
                evidence={"subtask_id": st.id, "planned_files": [pf.path for pf in st.planned_files]},
                owner_subtask_id=st.id,
                terminal_required=True,
            ))
        # PRV-11 (2026-08-30): every terminal verification requirement must
        # have SOME real Kriya evidence-production path, or the plan is
        # authorized to reach execution while carrying an obligation nothing
        # can ever satisfy - see VerificationMethod.has_evidence_producer's
        # own docstring for the live incident and why this deliberately does
        # NOT try to infer intent from description wording (that would move
        # the Planner's own ambiguity into either this validator or the
        # executor, and the executor is explicitly out of scope for this
        # fix). Gated on require_model_planned_files, same as
        # model_subtask_unscoped just above - both are "is this MODEL
        # subtask's own execution contract complete" checks, both meaningful
        # only when the caller is enforcing that contract at all.
        # PLAN-DOCUMENTATION-UNIT-VERIFICATION-001 (BACKEND-FINAL-CLOSURE-005,
        # P4-T5-r2 / P5-T5 measured twice): a subtask that only edits the
        # documentation a sealed contract judges deterministically (the
        # DOCUMENTATION claim's referent, closed by the documentation-entries
        # predicate at the terminal gate) had no legal verification shape - a
        # judgment item has no evidence producer, a runtime item is
        # unjustified, and no verifier at all was "acceptance path missing";
        # the Planner circled through every rejection. Its evidence producer
        # IS the sealed predicate: such a unit declares no verification.
        documentation_only = bool(
            judged_documentation and st.planned_files
            and all(pf.path in judged_documentation for pf in st.planned_files)
        )
        if require_model_planned_files and st.execution_method == ExecutionMethod.MODEL:
            for vm in st.verification:
                if not vm.has_evidence_producer:
                    hint = (
                        f" This subtask edits only documentation the sealed verification contract judges "
                        f"deterministically ({[pf.path for pf in st.planned_files]!r}): declare verification: [] "
                        "for it - the contract's documentation predicate is its evidence."
                        if documentation_only else
                        " The requirement cannot remain judgment-only if satisfying it requires application "
                        "execution; revise the verification method to an executable verifier appropriate to the "
                        "requirement (verifier_kind=compile/test for build/test evidence, or "
                        "verifier_kind=application_runtime with requires_runtime_execution=true when only "
                        "running the application can prove it)."
                    )
                    errors.append(
                        f"subtask {st.id!r} verification requirement {vm.description!r} "
                        f"(verifier_kind={vm.verifier_kind.value if vm.verifier_kind else None!r}, "
                        f"requires_runtime_execution={vm.requires_runtime_execution!r}, "
                        f"tool_name={vm.tool_name!r}) has no executable or deterministic evidence "
                        "producer - no execution mechanism Kriya has can ever confirm this "
                        "requirement passed." + hint
                    )
                    reason_codes.append("VERIFICATION_EVIDENCE_PATH_MISSING")
            # PLAN-EXECUTABILITY-001: a mutation unit that declares no
            # verifier at all (and cites no builtin quality-gate criterion)
            # can only ever be judged by a model - reject it before any
            # Developer attempt. A declared verifier without an evidence
            # producer is PRV-11's defect just above, reported once there.
            # Judgment criteria beside a real verifier stay valid (every
            # measured live plan, the judge-verified successes included).
            # A documentation-only unit (above) is judged by the sealed
            # contract's own deterministic predicate, never by a model.
            if (st.planned_files and not st.verification and not documentation_only
                    and not _cites_deterministic_criterion(st, criteria_by_id)):
                errors.append(
                    f"subtask {st.id!r} changes files {[pf.path for pf in st.planned_files]!r} but "
                    "has no deterministic verifier - no compile, test or runtime check Kriya can run "
                    "would ever show this work unit is complete"
                )
                reason_codes.append("MUTATION_UNIT_ACCEPTANCE_PATH_MISSING")

        for pf in st.planned_files:
            full_path = os.path.join(workspace_path, pf.path)
            action_mismatch = not os.path.exists(full_path) and pf.action != FileAction.CREATE
            if action_mismatch:
                errors.append(planned_file_action_mismatch_error(st.id, pf.path, pf.action.value))
                reason_codes.append(PLANNED_FILE_ACTION_MISMATCH)
            if obligation_ledger is not None:
                obligation_ledger.record(ObligationRecord(
                    id=f"plan.file.{pf.path}.action_consistency", kind=ObligationKind.PLAN_STRUCTURAL_VALIDITY,
                    status=ObligationStatus.VIOLATED if action_mismatch else ObligationStatus.SATISFIED,
                    authority=ObligationAuthority.DETERMINISTIC,
                    description="a planned file's action must be create when it does not yet exist "
                                "on disk, modify/delete when it does",
                    source="plan_validation.validate_plan", revision=revision,
                    evidence={"subtask_id": st.id, "path": pf.path, "action": pf.action.value},
                    owner_subtask_id=st.id,
                    terminal_required=True,
                ))

    acceptance_ids = {ac.id for ac in plan.acceptance_criteria}
    covered_ids = set()
    for st in plan.subtasks:
        for acid in st.acceptance_criteria_ids:
            if acid not in acceptance_ids:
                errors.append(f"subtask {st.id!r} references unknown acceptance_criteria id {acid!r}")
            else:
                covered_ids.add(acid)
    uncovered = sorted(acceptance_ids - covered_ids)
    if uncovered:
        errors.append(f"acceptance criteria not covered by any subtask: {uncovered}")

    # PRD-020: a subtask may only map itself to the user's original
    # requirements Kriya derived (kriya/workflow/requirements.py); an id the
    # Planner invents is rejected. A requirement no subtask maps to is not
    # an error here - it stays terminally active whatever the plan says.
    if known_requirement_ids is not None:
        known_requirements = set(known_requirement_ids)
        for st in plan.subtasks:
            unknown = [rid for rid in st.requirement_ids if rid not in known_requirements]
            if unknown:
                errors.append(f"subtask {st.id!r} references unknown requirement id(s) {unknown}")
                reason_codes.append("PLAN_REQUIREMENT_ID_UNKNOWN")

    # MR-2 requirement ownership: a statement the operator dispositioned OUT_OF_SCOPE for this run is another repository's work. A subtask
    # CLAIMS implementation ownership by listing it in its requirement_ids (or a mutation target's); naming the other repository's work in a
    # description or a dependency is context and is not refused here.
    if out_of_scope_requirement_ids:
        out_of_scope = set(out_of_scope_requirement_ids)
        for st in plan.subtasks:
            claimed = set(st.requirement_ids) | {rid for target in st.mutation_targets for rid in target.requirement_ids}
            owned_elsewhere = sorted(claimed & out_of_scope)
            if owned_elsewhere:
                errors.append(f"subtask {st.id!r} claims implementation of requirement(s) {owned_elsewhere}, which the operator dispositioned "
                              "OUT_OF_SCOPE for this repository: another repository of the coordinated change implements them")
                reason_codes.append("PLAN_REQUIREMENT_OUT_OF_SCOPE")

    # MR-2 early write scope: the operator-authorized write scope of this repository's part (the MR manifest's write_paths, handed to the run;
    # never from the plan). Every file a subtask plans to create, modify or delete - and every mutation target - lies within it, decided BEFORE
    # any Developer call with the platform's canonical containment (filesystem identity, not string prefixes). The final writer's own
    # enforcement is unchanged; this only refuses a plan that could never be applied.
    if write_scope is not None:
        from kriya.platform.filesystem_semantics import PathRelation, path_relation

        roots = [os.path.join(workspace_path, scope) for scope in write_scope]

        def _within_scope(relpath: str) -> bool:
            if not relpath or os.path.isabs(relpath) or ".." in relpath.replace("\\", "/").split("/"):
                return False
            target = os.path.join(workspace_path, relpath)
            return any(path_relation(root, target) is PathRelation.WITHIN for root in roots)

        for st in plan.subtasks:
            outside = sorted({pf.path for pf in st.planned_files if not _within_scope(pf.path)}
                             | {target.file for target in st.mutation_targets if not _within_scope(target.file)})
            if outside:
                errors.append(f"subtask {st.id!r} plans to change {outside}, outside this repository's operator-authorized write scope "
                              f"{list(write_scope)}")
                reason_codes.append("PLAN_WRITE_SCOPE_EXCEEDED")

    # MA7.8 fix (2026-08-24, real live-validation finding, protocol_encoder_java):
    # a genuinely EMPTY workspace (zero commits, nothing established) has
    # no real insertion point ANY plan could name - requiring
    # extension_points there asks for something that structurally cannot
    # exist yet, not for a justification the Planner failed to give. Reuses
    # triage.py's own _workspace_appears_empty() (the SAME real check
    # EngineeringTriageService.classify() already uses for its own
    # "repo empty / brand new" signal) rather than a second, driftable
    # emptiness heuristic. A workspace with ANY established content still
    # requires a real extension_points justification, unchanged - this is
    # a narrow exemption for the true first-plan-ever case, not a general
    # loosening of MA3's own physical-topology-preservation intent.
    if (
        plan.kind in (ChangeKind.ENHANCEMENT, ChangeKind.MILESTONE)
        and not _workspace_appears_empty(workspace_path)
        and not resuming_own_established_progress
    ):
        extension_points_missing = not plan.extension_points
        if extension_points_missing:
            errors.append(
                f"plan kind={plan.kind.value} requires at least one extension_points entry "
                "(a real insertion point the new capability attaches to) but none were given"
            )
            reason_codes.append("EXTENSION_POINT_REQUIRED")
        if obligation_ledger is not None:
            # PRV-11 (2026-08-31): was previously never recorded at all, so a
            # repair round satisfying THIS check (or, more precisely,
            # already satisfying it and getting distracted fixing something
            # else) had no must_preserve protection against a LATER repair
            # attempt silently dropping extension_points again - found live,
            # the exact same "fixes one thing, regresses another already-
            # satisfied constraint" shape refactor_baseline's own recording
            # below was built to prevent, just never extended to this check.
            obligation_ledger.record(ObligationRecord(
                id="plan.extension_points.non_empty", kind=ObligationKind.PLAN_STRUCTURAL_VALIDITY,
                status=ObligationStatus.VIOLATED if extension_points_missing else ObligationStatus.SATISFIED,
                authority=ObligationAuthority.DETERMINISTIC,
                description=f"a {plan.kind.value}-kind plan against a non-empty brownfield "
                            "workspace must set at least one extension_points entry (a real "
                            "existing insertion point the new capability attaches to)",
                source="plan_validation.validate_plan", revision=revision,
                evidence={"extension_points": list(plan.extension_points)},
                terminal_required=True,
            ))

    if plan.kind == ChangeKind.REFACTOR:
        refactor_baseline_missing = not (plan.refactor_baseline or "").strip()
        if refactor_baseline_missing:
            errors.append(
                "plan kind=refactor requires a non-blank refactor_baseline to order "
                "equivalence verification against"
            )
            reason_codes.append("REFACTOR_BASELINE_MISSING")
        if obligation_ledger is not None:
            obligation_ledger.record(ObligationRecord(
                id="plan.refactor_baseline.non_blank", kind=ObligationKind.PLAN_STRUCTURAL_VALIDITY,
                status=ObligationStatus.VIOLATED if refactor_baseline_missing else ObligationStatus.SATISFIED,
                authority=ObligationAuthority.DETERMINISTIC,
                description="a refactor-kind plan must set a non-blank refactor_baseline "
                            "(the subtask id whose output orders equivalence verification)",
                source="plan_validation.validate_plan", revision=revision,
                evidence={"refactor_baseline": plan.refactor_baseline},
                terminal_required=True,
            ))

    # PLANNER-ROBUST-001 P2 (2026-09-19): delegates to the ONE shared
    # tool-capability membership check (kriya/workflow/planner_validation.py)
    # the legacy run_generation_workflow() path's own classify_plan_
    # completeness() also calls - "ONE PLAN CONTRACT -> ONE VALIDATION
    # SEMANTICS -> MULTIPLE ORCHESTRATORS". Previously this block appended
    # only to `errors`, with no dedicated reason code at all - a real
    # unregistered tool_name fell through to the PLAN_VALIDATION_FAILED
    # catch-all, indistinguishable from any other not-yet-classified
    # validation defect. UNREGISTERED_TOOL_NAME is a new, real reason code
    # this pass adds (see _CODES_WITH_TARGETED_GUIDANCE in
    # tests/test_workflow_controller_enforce.py).
    capability_result = validate_tool_capability_membership(
        plan, available_tool_names=available_tool_names, plannable_tool_names=plannable_tool_names)
    errors.extend(capability_result.errors)
    if "PLANNED_TOOL_NOT_PLANNABLE" in capability_result.reason_codes:
        # S18 (OI-127): a registered tool the planned-tool governance resolution does not admit (literal for the
        # reason-code completeness scan, as below).
        reason_codes.append("PLANNED_TOOL_NOT_PLANNABLE")
    if "UNREGISTERED_TOOL_NAME" in capability_result.reason_codes:
        # Literal `reason_codes.append("...")` kept HERE (not merely
        # `.extend(capability_result.reason_codes)`) deliberately -
        # tests/test_workflow_controller_enforce.py's own
        # _scan_structured_plan_reason_codes() regex-scans this module's
        # source text directly for exactly this call shape; extracting the
        # membership CHECK to planner_validation.py must never also make
        # the reason code invisible to that completeness tripwire.
        reason_codes.append("UNREGISTERED_TOOL_NAME")

    if context_files is not None:
        context_set = set(context_files)
        for st in plan.subtasks:
            for pf in st.planned_files:
                if pf.path not in context_set:
                    errors.append(
                        f"subtask {st.id!r} planned file {pf.path!r} is outside the supplied context package"
                    )

    escalated_route: Optional[EngineeringRoute] = None
    if route is not None and triage_service is not None:
        all_planned_files = sorted({pf.path for st in plan.subtasks for pf in st.planned_files})
        escalated_route = await triage_service.recompute_from_files(
            route=route, workspace_path=workspace_path, planned_files=all_planned_files
        )

    if obligation_ledger is not None:
        _retire_superseded_plan_obligations(
            obligation_ledger, recorded_before, revision,
            # a decision record has no reference obligation: one an earlier draft seeded for the same id is retired, never left pending
            live_ids={f"plan.integration.{rel.id}" for rel in plan.integration_relationships if rel.id not in decision_record_ids},
        )

    if errors and not reason_codes:
        reason_codes.append("PLAN_VALIDATION_FAILED")
    return PlanValidationResult(
        valid=not errors,
        errors=errors,
        reason_codes=list(dict.fromkeys(reason_codes)),
        escalated_route=escalated_route,
        evidence=evidence,
    )
