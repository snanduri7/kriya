"""The plan's dependency graph, read from its own depends_on / provides / requires (PLAN-DEPENDENCY-COMPLETION-001).

One owner for the graph rules validate_plan refuses by and plan normalization completes by - moved here unchanged from plan_validation so
plan_normalization can share them without joining an import cycle. Pure; imports only plan_schema.
"""
from __future__ import annotations

from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from kriya.workflow.plan_schema import Subtask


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


def capability_providers_of(subtasks: Sequence[Subtask]) -> Dict[str, List[str]]:
    """capability -> the ids of the subtasks whose ``provides`` declares it, in plan order (one entry per declaration). The one provider map
    semantic-dependency validation and its deterministic completion (plan_normalization.complete_semantic_dependency_edges) both read."""
    providers: Dict[str, List[str]] = {}
    for st in subtasks:
        for capability in st.provides:
            providers.setdefault(capability, []).append(st.id)
    return providers


def semantic_dependency_gap(
    consumer: Subtask, providers: Sequence[str], transitive_deps: Mapping[str, "set[str]"],
) -> Optional[Tuple[str, str]]:
    """``(reason_code, provider)`` when ``consumer`` requires a capability whose ONE provider it does not declare in depends_on, else None.
    SEMANTIC_DEPENDENCY_EDGE_CONFLICT when that provider already depends (transitively) on the consumer - the edge would close a cycle;
    otherwise SEMANTIC_DEPENDENCY_EDGE_MISSING. No provider or several providers is not a gap here (UNPROVIDED / ambiguity are their own
    refusals). PLAN-DEPENDENCY-COMPLETION-001: the single rule validate_plan refuses by and plan normalization completes by."""
    if len(providers) != 1 or providers[0] in consumer.depends_on:
        return None
    if consumer.id in transitive_deps.get(providers[0], set()):
        return "SEMANTIC_DEPENDENCY_EDGE_CONFLICT", providers[0]
    return "SEMANTIC_DEPENDENCY_EDGE_MISSING", providers[0]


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


