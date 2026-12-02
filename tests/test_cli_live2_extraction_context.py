"""Live CLI B1 release run 2 (kriya-0.1.0-local.1 at ed3fc84, Ollama 0.40.19, run 20261130T220314-7475f5d7): NO_CANDIDATE.

MEASURED (attempt evidence, read-only): every unit passed its gates, then the sealed B1 authority refused the integrated candidate -
``ORACLE FAIL [EQUIVALENCE] ConfigUtils.parseCommaSeparatedUniqueNames returns an immutable list for input null`` (and the candidate's
``split("\\s*,\\s*")`` trims what the original ``split(",")`` keeps). Three Kriya defects on one path:
- CLI-LIVE2-QUALIFIED-MEMBER-ID-001: s1's Developer asked ``inspect_member`` for
  ``org.eclipse.aether.util.ConfigUtils.parseCommaSeparatedNames`` (the form GOAL-NAMED CALLERS prints) and was told "no member"
  while ``ConfigUtils.parseCommaSeparatedNames`` was listed as known (context_source.boundaries_matching_member_id is exact-only);
- CLI-LIVE2-EXTRACTION-ORIGINAL-SOURCE-001: s1 creates the class the logic moves into; ConfigUtils.java belonged to s2, so none of
  s1's three Developer requests held either original body - the model re-wrote the logic from scratch;
- CLI-LIVE2-DUPLICATE-SUITE-001: the write-less verification unit s4 ran the 2300-test suite twice on identical bytes (~182 s), part
  of why the final-authority repair had 102 s left against the 210 s it needed.
"""
import os
from pathlib import Path

import pytest

from kriya.code_intel.service import CodeIntelligenceService
from kriya.workflow.context_source import SourceDerivationCache, member_boundaries_for, resolve_qualified_member_id
from kriya.workflow.goal_facts import (
    ORIGINAL_SOURCE_HEADER,
    OriginalMemberSource,
    developer_goal_original_source,
    goal_named_original_members,
    render_original_members,
)
from kriya.workflow.investigation import InvestigationDependencies, InvestigationRequest, dispatch_investigation_request
from kriya.workflow.verification_coordinator import SuiteRunIdentity, record_suite_run, reusable_suite_result

FIXTURES = Path(__file__).resolve().parent / "fixtures"
CU = "maven-resolver-util/src/main/java/org/eclipse/aether/util/ConfigUtils.java"
PARSER = "maven-resolver-util/src/main/java/org/eclipse/aether/util/ConfigUtilsParser.java"
BASE = (FIXTURES / "b1_run6" / "ConfigUtils.java").read_text()          # maven-resolver ef1d769 (sha256 a4860a28...), the live base
# The live s1 tool call, byte for byte (record seq 46, call_wdym4ouk).
RECORDED_ARGUMENTS = {"path": CU, "member_id": "org.eclipse.aether.util.ConfigUtils.parseCommaSeparatedNames"}
GOAL = ("In the maven-resolver-util module, move the logic of ConfigUtils.parseCommaSeparatedNames and "
        "ConfigUtils.parseCommaSeparatedUniqueNames (package org.eclipse.aether.util) into a new public utility class in the same "
        "module, with two public static methods that take a String and return List<String> and behave exactly as the existing "
        "methods do for every input, including null and blank input.")
NULL_AND_WHITESPACE = ('commaSeparatedNames.split(",")', ".filter(s -> !s.trim().isEmpty())", "return Collections.emptyList();",
                       ".stream().distinct().collect(toList())", "import static java.util.stream.Collectors.toList;")


def _workspace(tmp_path, source=BASE):
    (tmp_path / CU).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / CU).write_text(source)
    return tmp_path


async def _no_search(_query):
    return []


def _deps(root):
    return InvestigationDependencies(workspace_path=str(root), worktree_path=None, dependency_graph_db_path=str(root / "dg.db"),
                                     search_code=_no_search, source_cache=SourceDerivationCache())


async def _inspect(root, member_id, path=CU):
    return await dispatch_investigation_request(_deps(root), InvestigationRequest("inspect_member", {"path": path, "member_id": member_id}))


# --- A: qualified member resolution (canonical owner kriya/workflow/context_source.py, consumed by investigation) ---

@pytest.mark.asyncio
async def test_the_recorded_s1_lookup_now_returns_the_original_body(tmp_path):
    text, items = await dispatch_investigation_request(_deps(_workspace(tmp_path)), InvestigationRequest("inspect_member", RECORDED_ARGUMENTS))
    assert not text.startswith("ERROR"), text
    assert f"=== {CU}::ConfigUtils.parseCommaSeparatedNames (lines 413-420) ===" in text
    assert 'commaSeparatedNames.split(",")' in text and "return Collections.emptyList();" in text
    assert [(i.member_id, i.start_line, i.end_line, i.is_exact) for i in items] == [("ConfigUtils.parseCommaSeparatedNames", 413, 420, True)]


@pytest.mark.asyncio
async def test_a_qualified_lookup_is_identical_to_the_exact_one(tmp_path):
    root = _workspace(tmp_path)
    for member in ("parseCommaSeparatedUniqueNames", "getObject"):   # getObject is overloaded: both forms return every overload
        qualified = await _inspect(root, f"org.eclipse.aether.util.ConfigUtils.{member}")
        exact = await _inspect(root, f"ConfigUtils.{member}")
        assert qualified[0] == exact[0] and len(qualified[1]) == len(exact[1]) >= 1
    assert ".stream().distinct().collect(toList())" in (await _inspect(root, "ConfigUtils.parseCommaSeparatedUniqueNames"))[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("member_id, why", [
    ("org.eclipse.aether.ConfigUtils.parseCommaSeparatedNames", "qualified with a package other than"),     # wrong package
    ("util.ConfigUtils.parseCommaSeparatedNames", "qualified with a package other than"),                   # partial package (no suffix match)
    ("aether.util.ConfigUtils.parseCommaSeparatedNames", "qualified with a package other than"),
    ("org.eclipse.aether.util.ConfigUtils.parseCommaSeparatedNamez", "has no member 'ConfigUtils.parseCommaSeparatedNamez'"),
    ("org.eclipse.aether.util.ConfigUtilsX.parseCommaSeparatedNames", "has no member 'ConfigUtilsX.parseCommaSeparatedNames'"),
])
async def test_a_mismatched_qualified_name_is_refused_with_its_reason(tmp_path, member_id, why):
    text, items = await _inspect(_workspace(tmp_path), member_id)
    assert text.startswith(f"ERROR: no member '{member_id}' found in '{CU}'") and why in text and items == []
    assert "Arrays.stream" not in text


def test_a_file_without_a_trustworthy_package_resolves_nothing_qualified(tmp_path):
    broken = BASE.replace("package org.eclipse.aether.util;", "package org.eclipse.aether.util")   # a parse error: package untrusted
    boundaries = member_boundaries_for(CU, broken) or []
    qualified = "org.eclipse.aether.util.ConfigUtils.parseCommaSeparatedNames"
    assert resolve_qualified_member_id(CU, broken, boundaries, qualified).member_id is None
    assert resolve_qualified_member_id(CU, BASE, member_boundaries_for(CU, BASE), qualified).member_id == "ConfigUtils.parseCommaSeparatedNames"
    py = "def helper():\n    return 1\n"
    assert resolve_qualified_member_id("pkg/mod.py", py, member_boundaries_for("pkg/mod.py", py), "pkg.mod.helper").member_id is None
    assert resolve_qualified_member_id("pkg/mod.py", py, member_boundaries_for("pkg/mod.py", py), "helper").member_id == "helper"


# --- B: original source for the unit that must reproduce it (canonical owner kriya/workflow/goal_facts.py) ---

def _view(root):
    service = CodeIntelligenceService(str(root), str(root / "ci.db"))
    service.refresh()
    return service


def test_s1_gets_the_authentic_original_bodies_with_null_and_whitespace_behaviour(tmp_path):
    root = _workspace(tmp_path)
    service = _view(root)
    try:
        members = goal_named_original_members(service.current_view(), GOAL, str(root), [PARSER])
    finally:
        service.close()
    assert [(m.path, m.member_id, m.start_line, m.end_line) for m in members] == [
        (CU, "ConfigUtils.parseCommaSeparatedNames", 413, 420), (CU, "ConfigUtils.parseCommaSeparatedUniqueNames", 428, 430)]
    lines = BASE.splitlines()
    assert members[0].body == "\n".join(lines[412:420]) and members[1].body == "\n".join(lines[427:430])   # byte-exact source
    rendered = render_original_members(members)
    assert rendered.count(ORIGINAL_SOURCE_HEADER) == 1 and "READ-ONLY" in rendered
    for fragment in NULL_AND_WHITESPACE:
        assert fragment in rendered, fragment
    assert rendered.count("import declarations (verbatim)") == 1   # the owner's imports once, before its first member


def test_a_unit_that_may_write_the_owner_gets_nothing_and_scope_is_never_changed(tmp_path):
    root = _workspace(tmp_path)
    service = _view(root)
    scope = (CU,)
    try:
        assert goal_named_original_members(service.current_view(), GOAL, str(root), scope) == []   # s2: the owner contract shows it
    finally:
        service.close()
    assert scope == (CU,)
    assert developer_goal_original_source(GOAL, str(root), str(root / "ci.db"), None) == ("", [])   # no allow-list: no "outside"


def test_the_original_comes_from_the_workspace_never_the_candidate_worktree(tmp_path):
    """A final-authority repair of s1 runs after s2 rewrote ConfigUtils.java in the run's worktree; the workspace still holds
    the original, which is what behaviour must be preserved against."""
    root = _workspace(tmp_path / "ws")
    worktree = tmp_path / "wt"
    (worktree / CU).parent.mkdir(parents=True)
    (worktree / CU).write_text(BASE.replace('return Arrays.stream(commaSeparatedNames.split(","))', "return ConfigUtilsParser.x("))
    _view(root).close()
    text, members = developer_goal_original_source(GOAL, str(root), str(root / "ci.db"), [PARSER])
    assert len(members) == 2 and 'commaSeparatedNames.split(",")' in text and "ConfigUtilsParser.x(" not in text


def test_a_denied_read_contributes_nothing(tmp_path):
    root = _workspace(tmp_path / "ws")
    service = _view(root)
    try:
        assert len(goal_named_original_members(service.current_view(), GOAL, str(root), [PARSER])) == 2   # control: readable
        outside = tmp_path / "outside.java"
        outside.write_text(BASE)
        os.remove(root / CU)
        os.symlink(outside, root / CU)                 # resolves outside the workspace: the read authority denies it
        assert goal_named_original_members(service.current_view(), GOAL, str(root), [PARSER]) == []
    finally:
        service.close()


def test_only_the_users_authoritative_goal_names_what_is_fetched(tmp_path):
    from kriya.agents.contracts import AUTHORITATIVE_GOAL_SECTION_HEADER, PLANNED_IMPLEMENTATION_SECTION_HEADER

    root = _workspace(tmp_path)
    _view(root).close()
    composed = (f"{AUTHORITATIVE_GOAL_SECTION_HEADER}\nRename nothing.\n{PLANNED_IMPLEMENTATION_SECTION_HEADER}\n"
                "Planner text: ConfigUtils.parseCommaSeparatedNames")
    assert developer_goal_original_source(composed, str(root), str(root / "ci.db"), [PARSER]) == ("", [])
    text, members = developer_goal_original_source(GOAL, str(root), str(root / "ci.db"), [PARSER])
    assert len(members) == 2 and text


def test_a_member_past_the_size_bound_is_named_never_cut():
    big = OriginalMemberSource("A.java", "A.big", 1, 2, "r" * 16, "x" * 13000)
    small = OriginalMemberSource("A.java", "A.small", 3, 4, "r" * 16, "small body")
    rendered = render_original_members([big, small])
    assert "x" * 100 not in rendered and "small body" in rendered and "Omitted (size bound): A.java::A.big" in rendered


# --- C1: the duplicate suite of a write-less unit (canonical owner kriya/workflow/verification_coordinator.py) ---

def _git_tree(root):
    import subprocess

    root.mkdir(parents=True, exist_ok=True)
    (root / "Tracked.java").write_text("class Tracked {}\n")
    (root / ".gitignore").write_text("target/\n")
    for argv in (["git", "init", "-q"], ["git", "add", "-A"], ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base"]):
        subprocess.run(argv, cwd=root, check=True, capture_output=True)
    (root / "NewFromEarlierUnit.java").write_text("class NewFromEarlierUnit {}\n")   # s1's artifact: untracked, not this unit's candidate
    return root


IDENTITY = SuiteRunIdentity(subtask_id="s4", attempt=1, regression_comparison=True, java_home_override=None,
                            toolchain_declaration_mutable=False, dependency_lookup_allowed=False)
RESULT = {"success": False, "output": "Tests run: 2300, Failures: 3", "regression_comparison": True,
          "test_execution": {"gate_id": "1df519d2", "runner": "maven", "completeness": "COMPLETE"}}


def test_an_identical_attempt_reuses_the_exact_result_and_ignored_output_does_not_matter(tmp_path):
    root = _git_tree(tmp_path / "wt")
    recorded = record_suite_run(IDENTITY, RESULT, str(root), str(root), [])
    (root / "target").mkdir()
    (root / "target" / "surefire.xml").write_text("<x/>")      # build output under an ignored root
    reused, why = reusable_suite_result(recorded, IDENTITY)
    assert reused == RESULT and reused is not recorded.result and "identical" in why


@pytest.mark.parametrize("change", ["tracked", "earlier_unit_file", "new_file"])
def test_a_changed_tree_is_never_reused(tmp_path, change):
    root = _git_tree(tmp_path / "wt")
    recorded = record_suite_run(IDENTITY, RESULT, str(root), str(root), [])
    {"tracked": lambda: (root / "Tracked.java").write_text("class Tracked { int x; }\n"),
     "earlier_unit_file": lambda: (root / "NewFromEarlierUnit.java").write_text("class NewFromEarlierUnit { int y; }\n"),
     "new_file": lambda: (root / "Another.java").write_text("class Another {}\n")}[change]()
    reused, why = reusable_suite_result(recorded, IDENTITY)
    assert reused is None and "tree changed" in why


@pytest.mark.parametrize("field, value", [("subtask_id", "s3"), ("attempt", 2), ("regression_comparison", False),
                                          ("java_home_override", "/jdk17"), ("toolchain_declaration_mutable", True),
                                          ("dependency_lookup_allowed", True)])
def test_a_different_command_environment_or_attempt_is_never_reused(tmp_path, field, value):
    import dataclasses

    root = _git_tree(tmp_path / "wt")
    recorded = record_suite_run(IDENTITY, RESULT, str(root), str(root), [])
    reused, why = reusable_suite_result(recorded, dataclasses.replace(IDENTITY, **{field: value}))
    assert reused is None and why == f"identity differs: {field}"


def test_a_reused_result_names_the_executed_suite_run_it_is(tmp_path):
    """The recorded run keeps its TestExecutionReport gate_id (the id of its gate.result evidence); a reuse returns that exact
    result, so the reuse event can name its source (development_loop: details.source_gate_id)."""
    root = _git_tree(tmp_path / "wt")
    recorded = record_suite_run(IDENTITY, RESULT, str(root), str(root), [])
    assert recorded.gate_id == "1df519d2"
    reused, _ = reusable_suite_result(recorded, IDENTITY)
    assert reused["test_execution"]["gate_id"] == recorded.gate_id


@pytest.mark.parametrize("execution", [None, {}, {"gate_id": ""}, "not-a-report"])
def test_a_suite_result_without_an_execution_identity_is_never_reused(tmp_path, execution):
    """Fail closed: same unit attempt, command, inputs and tree, but no test-execution identity - the suite runs again."""
    root = _git_tree(tmp_path / "wt")
    result = {k: v for k, v in RESULT.items() if k != "test_execution"}
    if execution is not None:
        result["test_execution"] = execution
    recorded = record_suite_run(IDENTITY, result, str(root), str(root), [])
    reused, why = reusable_suite_result(recorded, IDENTITY)
    assert reused is None and why == "the recorded suite result carries no test-execution identity (gate_id)"


def test_a_recorded_identity_that_no_longer_matches_its_result_is_never_reused(tmp_path):
    import dataclasses

    root = _git_tree(tmp_path / "wt")
    recorded = dataclasses.replace(record_suite_run(IDENTITY, RESULT, str(root), str(root), []), gate_id="another-run")
    reused, why = reusable_suite_result(recorded, IDENTITY)
    assert reused is None and "gate_id" in why


def test_no_recorded_suite_means_the_suite_runs():
    assert reusable_suite_result(None, IDENTITY) == (None, "no verification-only suite result in this attempt")


# --- the live2 timing through the existing admission (attempt._ensure_generation_time_budget, unchanged) ---

def test_live2_timing_the_final_repair_is_refused_before_and_admitted_once_the_duplicate_suite_is_gone():
    """MEASURED (live2 log 04:52:14): s1's final-authority repair was refused with 102.3 s remaining against 210.0 s required
    (90 s per file + the 120 s gate reserve, the release configuration's values). The duplicate s4 suite it no longer runs took
    183.375 s (gate.result seq 360). Replayed through the real admission, which this change does not touch."""
    import time
    import types

    from _strict_doubles import strict_config, strict_kernel

    from kriya.workflow.attempt import _ensure_generation_time_budget
    from kriya.workflow.failure import QualityGateFailure
    from kriya.workflow.state import GenerationState

    cfg = strict_config(autonomy={"generation_time_budget_seconds": 2400, "generation_gate_reserve_seconds": 120,
                                  "generation_seconds_per_file_estimate": 90})
    ctx = types.SimpleNamespace(kernel=strict_kernel(cfg))

    def state_with(remaining):
        state = GenerationState()
        state.budget_started_monotonic = time.monotonic() - (2400 - remaining)
        return state
    with pytest.raises(QualityGateFailure, match=r"refusing to start a 1-file generation pass with 10[0-9]\.\ds remaining; .*requires 210\.0s"):
        _ensure_generation_time_budget(state_with(102.3), ctx, file_count=1)
    _ensure_generation_time_budget(state_with(102.3 + 183.375), ctx, file_count=1)   # admitted: no exception
