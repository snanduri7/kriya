"""EXECUTION-UNIT-SELECTION-001: which validated plan units execute as ONE governed change set.

MEASURED (B1 Run 9, plan 20261124T210342-00aa4fde): the Planner split one five-file refactor into three dependent units
(create the parser class; deprecate-and-delegate in ConfigUtils; migrate the three callers). Each unit then paid the whole
per-unit stack - investigation, compile twice, spec compliance, the full regression suite, review - s1 897 s and s2 614 s
for 77 changed lines, and s3 ran out of the run budget. The units were steps of one atomic refactor, not boundaries.

This module is the controller's execution-unit decision, made AFTER the plan is validated in the Planner's own form and
BEFORE it is approved and persisted: a pure, deterministic transform of the validated plan, never an authority of its own.
It merges the units into one only when every unit boundary is provably not a boundary - all of:

- one dependency component: every unit is reachable from every other through depends_on (an unrelated unit is a scope);
- same execution and approval class: every unit is a MODEL implementation unit (no TOOL, no VERIFICATION role), and the
  run is not human-in-the-loop (whose per-unit approval events are boundaries that matching classes never waive);
- no intermediate verification boundary: no unit that another unit depends on declares a verifier other than compile or
  judgment, and none requires runtime execution;
- code-level contracts only: every ``requires`` is provided inside the plan, and no integration relationship VERIFIES;
- one consistent file action per path (a creation stays a creation; DELETE next to another action stays separate);
- it fits the Developer: at most MAX_COALESCED_FILES planned files, and the existing ones' bytes within the budget the
  configured context window gives.

Anything else keeps the Planner's units unchanged, with the typed reason. The merged unit keeps the Planner's work as
ORDERED STEPS (each original description, in topological order), the union of planned files (order kept, never widened),
acceptance criteria, invariants, requirements, verifications, provides, ownership justifications and mutation targets,
and the identities of every original criterion and invariant with the units that carried them (``attribution``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from kriya.workflow.plan_schema import (
    EngineeringPlan,
    ExecutionMethod,
    ExecutionRole,
    FileAction,
    IntegrationRelationshipKind,
    PlannedFile,
    Subtask,
    VerificationMethodType,
    VerifierKind,
)

MAX_COALESCED_FILES = 8
# bytes of existing planned source per context-window token: half the window at ~4 bytes per token, so the merged unit's
# sources leave the other half to the instructions, the design, the retrieved context and the answer.
_SOURCE_BYTES_PER_PROMPT_TOKEN = 2

COALESCED = "COALESCED"
SINGLE_UNIT = "SINGLE_UNIT"
APPROVAL_BOUNDARY_PER_UNIT = "APPROVAL_BOUNDARY_PER_UNIT"
NOT_AN_IMPLEMENTATION_UNIT = "NOT_AN_IMPLEMENTATION_UNIT"
INTERMEDIATE_VERIFICATION_BOUNDARY = "INTERMEDIATE_VERIFICATION_BOUNDARY"
NOT_ONE_DEPENDENCY_COMPONENT = "NOT_ONE_DEPENDENCY_COMPONENT"
EXTERNAL_REQUIREMENT = "EXTERNAL_REQUIREMENT"
VERIFICATION_RELATIONSHIP = "VERIFICATION_RELATIONSHIP"
CONFLICTING_FILE_ACTIONS = "CONFLICTING_FILE_ACTIONS"
EXCEEDS_DEVELOPER_CONTEXT = "EXCEEDS_DEVELOPER_CONTEXT"
RESUMED_UNIT_STATES = "RESUMED_UNIT_STATES"
UNIT_SELECTION_REASONS = frozenset({
    RESUMED_UNIT_STATES,
    COALESCED, SINGLE_UNIT, APPROVAL_BOUNDARY_PER_UNIT, NOT_AN_IMPLEMENTATION_UNIT, INTERMEDIATE_VERIFICATION_BOUNDARY,
    NOT_ONE_DEPENDENCY_COMPONENT, EXTERNAL_REQUIREMENT, VERIFICATION_RELATIONSHIP, CONFLICTING_FILE_ACTIONS,
    EXCEEDS_DEVELOPER_CONTEXT,
})
_INTERMEDIATE_SAFE_VERIFIERS = frozenset({VerifierKind.COMPILE, VerifierKind.JUDGMENT})


@dataclass(frozen=True)
class UnitSelection:
    """The decision: the plan to execute (the input itself when not coalesced), the typed reason, the original unit ids
    in execution order, and - when coalesced - which original units carried each criterion / invariant id."""

    plan: EngineeringPlan
    reason: str
    source_unit_ids: Tuple[str, ...]
    detail: str = ""
    attribution: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)

    @property
    def coalesced(self) -> bool:
        return self.reason == COALESCED

    def summary(self) -> Dict[str, object]:
        return {"decision": "coalesced" if self.coalesced else "kept", "reason": self.reason, "detail": self.detail,
                "source_unit_ids": list(self.source_unit_ids),
                "executed_unit_ids": [unit.id for unit in self.plan.subtasks],
                "attribution": {key: list(value) for key, value in self.attribution.items()}}


def _connected(units: Sequence[Subtask]) -> bool:
    ids = {unit.id for unit in units}
    neighbours: Dict[str, set] = {unit.id: set() for unit in units}
    for unit in units:
        for dependency in unit.depends_on:
            if dependency in ids:
                neighbours[unit.id].add(dependency)
                neighbours[dependency].add(unit.id)
    seen, stack = set(), [units[0].id]
    while stack:
        current = stack.pop()
        if current not in seen:
            seen.add(current)
            stack.extend(neighbours[current] - seen)
    return seen == ids


def _boundary(plan: EngineeringPlan, ordered: Sequence[Subtask], human_in_the_loop: bool) -> Optional[Tuple[str, str]]:
    if human_in_the_loop:
        # The reason code is kept (recorded identity); its explanation states only what holds in every human-in-the-loop run. Since
        # APPROVAL-CONSOLIDATION-001 (87980c7) a contained run reviews the complete change once, so a unit no longer carries its own
        # approval there; the grouping decision itself is unchanged (owner DECISION 0.0.25, 2026-12-11).
        return APPROVAL_BOUNDARY_PER_UNIT, "the run is human-in-the-loop: planned units are kept as the person reviewed them in the plan, never merged"
    for unit in ordered:
        if (unit.execution_method != ExecutionMethod.MODEL or unit.execution_role != ExecutionRole.IMPLEMENTATION
                or unit.tool_name):
            return NOT_AN_IMPLEMENTATION_UNIT, f"unit {unit.id!r} is not a model implementation unit"
    if not _connected(ordered):
        return NOT_ONE_DEPENDENCY_COMPONENT, "the units are not one dependency component"
    upstream = {dependency for unit in ordered for dependency in unit.depends_on}
    for unit in ordered:
        for method in unit.verification:
            if method.requires_runtime_execution:
                return INTERMEDIATE_VERIFICATION_BOUNDARY, f"unit {unit.id!r} requires runtime verification"
            if unit.id in upstream and method.type == VerificationMethodType.TOOL and (
                    method.verifier_kind not in _INTERMEDIATE_SAFE_VERIFIERS
                    and (method.verifier_kind is not None or (method.tool_name or "") != "compile")):
                return (INTERMEDIATE_VERIFICATION_BOUNDARY,
                        f"unit {unit.id!r}, which later units depend on, declares a {method.verifier_kind or method.tool_name} verifier")
    provided = {item for unit in ordered for item in unit.provides}
    external = sorted({item for unit in ordered for item in unit.requires if item and item not in provided})
    if external:
        return EXTERNAL_REQUIREMENT, f"required but not provided inside the plan: {external}"
    if any(relationship.kind == IntegrationRelationshipKind.VERIFIES for relationship in plan.integration_relationships):
        return VERIFICATION_RELATIONSHIP, "the plan declares a VERIFIES integration relationship"
    return None


def _merged_files(ordered: Sequence[Subtask]) -> Tuple[Optional[List[PlannedFile]], str]:
    merged: Dict[str, PlannedFile] = {}
    for unit in ordered:
        for planned in unit.planned_files:
            previous = merged.get(planned.path)
            if previous is None:
                merged[planned.path] = planned
            elif FileAction.DELETE in (previous.action, planned.action) and previous.action != planned.action:
                return None, f"{planned.path}: {previous.action.value} and {planned.action.value}"
            # a creation followed by a modification stays the creation (the file does not exist before the change)
    return list(merged.values()), ""


def _ordered_union(lists: Sequence[Sequence[str]]) -> List[str]:
    return list(dict.fromkeys(item for values in lists for item in values))


def select_execution_units(plan: EngineeringPlan, order: Sequence[str], *, workspace_path: str,
                           human_in_the_loop: bool, developer_prompt_tokens: int,
                           resumed_unit_ids: Sequence[str] = ()) -> UnitSelection:
    """``developer_prompt_tokens``: the prompt room of one Developer request (context_budget.request_capacity - the same
    window, admission ceiling and output reserve every Developer request is fitted against; 0 = unknown, keeps the units).
    ``order``: the plan's validated topological order (the controller's own topological_subtask_order).
    ``resumed_unit_ids``: the unit ids a resumed ControlState recorded states for - a resume that executed these units
    separately keeps them separate (a recorded state of a merged-away unit is never transferred to the merged unit)."""
    by_id = {unit.id: unit for unit in plan.subtasks}
    ordered = [by_id[unit_id] for unit_id in order if unit_id in by_id]
    ids = tuple(unit.id for unit in ordered)
    if len(ordered) < 2:
        return UnitSelection(plan, SINGLE_UNIT, ids)
    if set(resumed_unit_ids) - {ids[0]}:
        return UnitSelection(plan, RESUMED_UNIT_STATES, ids,
                             f"the resumed run recorded states for units {sorted(resumed_unit_ids)}")
    boundary = _boundary(plan, ordered, human_in_the_loop)
    if boundary is not None:
        return UnitSelection(plan, boundary[0], ids, boundary[1])
    files, conflict = _merged_files(ordered)
    if files is None:
        return UnitSelection(plan, CONFLICTING_FILE_ACTIONS, ids, conflict)
    existing_bytes = sum(os.path.getsize(os.path.join(workspace_path, planned.path)) for planned in files
                         if os.path.isfile(os.path.join(workspace_path, planned.path)))
    budget = max(developer_prompt_tokens, 0) * _SOURCE_BYTES_PER_PROMPT_TOKEN
    if len(files) > MAX_COALESCED_FILES or existing_bytes > budget:
        return UnitSelection(plan, EXCEEDS_DEVELOPER_CONTEXT, ids,
                             f"{len(files)} planned files, {existing_bytes} existing source bytes (budget {budget})")

    first = ordered[0]
    steps = "\n".join(f"Step {index} (planned unit {unit.id}): {unit.description}" for index, unit in enumerate(ordered, 1))
    verification, seen = [], set()
    for unit in ordered:
        for method in unit.verification:
            key = (method.type, method.tool_name, method.verifier_kind, method.description)
            if key not in seen:
                seen.add(key)
                verification.append(method)
    provided = _ordered_union([unit.provides for unit in ordered])
    merged = Subtask.model_validate({
        "id": first.id,
        "description": "One cohesive change, carried out as these ordered steps of the validated plan:\n" + steps,
        "execution_method": ExecutionMethod.MODEL,
        "execution_role": ExecutionRole.IMPLEMENTATION,
        "depends_on": [],
        "planned_files": files,
        "acceptance_criteria_ids": _ordered_union([unit.acceptance_criteria_ids for unit in ordered]),
        "verification": verification,
        "provides": provided,
        "requires": [item for item in _ordered_union([unit.requires for unit in ordered]) if item not in provided],
        "relevant_global_invariant_ids": _ordered_union([unit.relevant_global_invariant_ids for unit in ordered]),
        "requirement_ids": _ordered_union([unit.requirement_ids for unit in ordered]),
        "ownership_justification": {key: value for unit in ordered for key, value in unit.ownership_justification.items()},
        "mutation_targets": [target for unit in ordered for target in unit.mutation_targets],
    })
    remap = {unit.id: first.id for unit in ordered}
    relationships = [relationship.model_copy(update={
        "producer_subtask_ids": _ordered_union([[remap.get(i, i) for i in relationship.producer_subtask_ids]]),
        "consumer_subtask_ids": _ordered_union([[remap.get(i, i) for i in relationship.consumer_subtask_ids]]),
    }) for relationship in plan.integration_relationships]
    coalesced = plan.model_copy(update={
        "subtasks": [merged],
        "refactor_baseline": remap.get(plan.refactor_baseline or "", plan.refactor_baseline),
        "integration_relationships": relationships,
    })
    attribution: Dict[str, Tuple[str, ...]] = {}
    for unit in ordered:
        for item in (*unit.acceptance_criteria_ids, *unit.relevant_global_invariant_ids, *unit.requirement_ids):
            attribution[item] = tuple(dict.fromkeys((*attribution.get(item, ()), unit.id)))
    return UnitSelection(coalesced, COALESCED, ids, f"{len(ordered)} units, {len(files)} planned files, "
                         f"{existing_bytes} existing source bytes", attribution)
