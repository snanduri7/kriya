"""Live CLI B1 release run (kriya-0.1.0-local.1, 2026-11-28, run 20261128T080047-6e5fbebe): s2 stopped the run.

MEASURED (attempt evidence, replayed model-free): the s2 Developer reply (tests/fixtures/cli_live1_s2/
captured_s2_developer_response.txt, the recorded blob e5b6c6e6..., byte-exact) holds three edits of ConfigUtils.java. Edits 2
and 3 (the two delegating method bodies) match the file exactly; edit 1 anchored on a package/import header that only the
established s1 artifact ConfigUtilsParser.java has. Four Kriya defects on one path turned that into a stop:
- PACKING-HEADER-AUTHENTICITY-001: the attempt-1 package listed only the imports the member uses, as if it were the file's
  header (ConfigUtils' real imports - ArrayList, Collection, Map, RepositorySystemSession - were never shown);
- WHOLE-TARGET-OVER-OPTIONAL-CONTEXT-001: ConfigUtils.java (~4.9k allocator tokens) was not shown whole because a 39k-char
  read-only neighbor (graph context) had been subtracted first; the request then used 32k of 48.9k;
- MISDIRECTION-HEADER-EVIDENCE-001: the misdirected-edit verdict named the out-of-scope ConfigUtilsParser.java on header
  boilerplate although the reply's other edits matched their own file;
- MISDIRECTION-RECOVERY-OWNER-001: the verdict set plan_scope_conflict, reopening completed s1 seven times
  (VERIFIED_NO_CHANGE_REFUSED) instead of retrying s2.
"""
from pathlib import Path

import _edit_protocol_harness as harness
import pytest
from test_workflow import GenerationState, _minimal_attempt_ctx, developer_double, handle_attempt_failure, run_attempt

from kriya.agents.response_protocol import EDITS, parse_structured
from kriya.code_intel.service import CodeIntelligenceService
from kriya.policy.filesystem import WriteScopeMode
from kriya.workflow.attribution import find_misdirected_edit_target
from kriya.workflow.context_budget import build_known_target_context, estimate_tokens
from kriya.workflow.edit_safety import apply_anchored_edits
from kriya.workflow.failure import Failure, QualityGateFailure

FIXTURES = Path(__file__).resolve().parent / "fixtures"
CU = "maven-resolver-util/src/main/java/org/eclipse/aether/util/ConfigUtils.java"
PARSER = "maven-resolver-util/src/main/java/org/eclipse/aether/util/ConfigUtilsParser.java"
CAPTURED = (FIXTURES / "cli_live1_s2" / "captured_s2_developer_response.txt").read_text()
PARSER_SOURCE = (FIXTURES / "cli_live1_s2" / "ConfigUtilsParser.java").read_text()
BASE = (FIXTURES / "b1_run6" / "ConfigUtils.java").read_text()          # maven-resolver ef1d769, the live s2 base
REAL_IMPORTS = ("import java.util.ArrayList;", "import java.util.Collection;", "import java.util.Map;",
                "import org.eclipse.aether.RepositorySystemSession;")


def _captured_edits():
    parsed = parse_structured(CAPTURED, CU, patch_allowed=True)
    assert parsed.kind == EDITS and len(parsed.edits) == 3
    return parsed.edit_dicts()


# --- C: attribution (canonical owner kriya/workflow/attribution.py) ---

def test_captured_s2_reply_is_no_misdirection_and_its_mismatch_stays_a_mismatch():
    edits = _captured_edits()
    others = {PARSER: PARSER_SOURCE}
    assert find_misdirected_edit_target(edits, BASE, others, writable=[CU]) is None
    assert find_misdirected_edit_target(edits, BASE, others) is None            # unrestricted scope: still contradictory
    with pytest.raises(ValueError, match="matched 0 times"):                      # never forced to apply
        apply_anchored_edits(BASE, edits, "")
    corrected = apply_anchored_edits(BASE, edits[1:], "")                         # the two correct pairs apply exactly
    assert corrected.count("@Deprecated\n    public static List<String> parseCommaSeparated") == 2


def test_misdirection_negative_controls():
    edits = _captured_edits()
    header_only = edits[0]
    body_only_in_parser = {"search": "public final class ConfigUtilsParser {",
                           "replace": "public final class ConfigUtilsParser { // x"}
    others = {PARSER: PARSER_SOURCE}
    # a real, unambiguous wrong-file edit inside the write scope is still redirected
    assert find_misdirected_edit_target([body_only_in_parser], BASE, others, writable=[CU, PARSER]) == PARSER
    assert find_misdirected_edit_target([body_only_in_parser], BASE, others) == PARSER
    # attribution never expands write authority: the same evidence outside the scope names nothing
    assert find_misdirected_edit_target([body_only_in_parser], BASE, others, writable=[CU]) is None
    assert find_misdirected_edit_target([body_only_in_parser], BASE, others, writable=[]) is None
    # package/import boilerplate alone identifies no file, even in scope and with no contradicting edit
    assert find_misdirected_edit_target([header_only], BASE, others, writable=[CU, PARSER]) is None
    # one SEARCH found in two candidates is ambiguous: no verdict
    twin = {PARSER: PARSER_SOURCE, "Twin.java": PARSER_SOURCE}
    assert find_misdirected_edit_target([body_only_in_parser], BASE, twin) is None
    # a matched sibling edit contradicts the redirection
    assert find_misdirected_edit_target([edits[1], body_only_in_parser], BASE, others) is None


@pytest.mark.asyncio
async def test_captured_reply_through_the_real_attempt_is_an_in_scope_anchored_failure(tmp_path, bound_workspace):
    (tmp_path / PARSER).parent.mkdir(parents=True)
    (tmp_path / PARSER).write_text(PARSER_SOURCE)
    (tmp_path / CU).write_text(BASE)
    state = GenerationState()
    developer = developer_double()
    developer.run_generation = harness.AsyncMock(return_value=[{"filepath": CU, "edits": _captured_edits()}])
    ctx = _minimal_attempt_ctx(tmp_path, developer=developer, architect_files=[CU], expected_files_upfront=[CU],
                               architect_basename_to_path={"ConfigUtils.java": CU}, established_files=[PARSER])
    ctx.write_scope_mode = WriteScopeMode.ALLOWLIST
    ctx.allowed_write_relpaths = [CU]
    with pytest.raises(QualityGateFailure) as exc_info:
        await run_attempt(state, ctx)
    assert exc_info.value.failure.type == "anchored_edit"
    assert exc_info.value.failure.likely_files == [CU]
    assert not any(g["type"] == "misdirected_edit" for g in state.gate_outcomes)
    assert (tmp_path / CU).read_text() == BASE and (tmp_path / PARSER).read_text() == PARSER_SOURCE


@pytest.mark.asyncio
async def test_an_unambiguous_edit_of_an_out_of_scope_earlier_file_is_still_no_redirection(tmp_path, bound_workspace):
    """The transaction passes the subtask's write scope to the verdict: a SEARCH found only in s1's file names nothing
    while s2 may write only ConfigUtils.java (attribution never expands write authority)."""
    (tmp_path / PARSER).parent.mkdir(parents=True)
    (tmp_path / PARSER).write_text(PARSER_SOURCE)
    (tmp_path / CU).write_text(BASE)
    state = GenerationState()
    developer = developer_double()
    developer.run_generation = harness.AsyncMock(return_value=[{"filepath": CU, "edits": [
        {"search": "public final class ConfigUtilsParser {", "replace": "public final class ConfigUtilsParser { // x"}]}])
    ctx = _minimal_attempt_ctx(tmp_path, developer=developer, architect_files=[CU], expected_files_upfront=[CU],
                               architect_basename_to_path={"ConfigUtils.java": CU}, established_files=[PARSER])
    ctx.write_scope_mode = WriteScopeMode.ALLOWLIST
    ctx.allowed_write_relpaths = [CU]
    with pytest.raises(QualityGateFailure) as exc_info:
        await run_attempt(state, ctx)
    assert exc_info.value.failure.type == "anchored_edit" and exc_info.value.failure.likely_files == [CU]
    assert (tmp_path / PARSER).read_text() == PARSER_SOURCE


# --- D: recovery ownership (retry_strategy) ---

@pytest.mark.asyncio
async def test_a_misdirected_edit_never_reopens_a_completed_earlier_subtask(tmp_path):
    state = GenerationState()
    state.attempt_number, state.last_attempt_mode = 1, "full_set"
    state.all_files_written = {CU}
    ctx = _minimal_attempt_ctx(tmp_path, max_retries=4)
    ctx.allowed_write_relpaths = [CU]
    ctx.established_files = [PARSER]
    exc = QualityGateFailure(Failure(type="misdirected_edit", message="MISDIRECTED EDIT: found inside " + PARSER,
                                     likely_files=[CU, PARSER]))
    should_break = await handle_attempt_failure(state, ctx, exc)
    assert state.plan_scope_conflict is None          # no plan-scope revision, no cross-owner reopening
    assert should_break is False                      # the failed subtask retries under its own budgets


# --- A: truthful source context (kriya/code_intel/packing.py) ---

def _service(tmp_path):
    (tmp_path / CU).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / CU).write_text(BASE)
    service = CodeIntelligenceService(str(tmp_path), str(tmp_path / "ci.db"))
    service.refresh()
    return service


def test_the_member_package_shows_the_real_file_header_verbatim(tmp_path):
    service = _service(tmp_path)
    try:
        target = next(s for s in service.find_symbol("ConfigUtils.parseCommaSeparatedNames"))
        package = service.build_context(target.symbol_id)
    finally:
        service.close()
    lines = BASE.splitlines()
    first = lines.index("package org.eclipse.aether.util;") + 1
    last = max(i for i, line in enumerate(lines) if line.startswith("import ")) + 1
    assert package.source_header_span == (first, last)
    assert package.source_header == lines[first - 1:last]                  # byte-for-byte, blank lines included
    rendered = package.render()
    assert f"#### File header (verbatim current source, lines {first}-{last} of {CU}, read-only)" in rendered
    assert "\n".join(lines[first - 1:last]) in rendered
    assert all(imp in rendered for imp in REAL_IMPORTS)
    assert not any(line.startswith(("import ", "package ")) for line in package.header)   # signatures only
    assert "#### Enclosing declarations (signatures only - NOT verbatim source, read-only)" in rendered
    # the live failure: the used-imports subset rendered as one contiguous header is not in the output any more
    assert "import java.util.Arrays;\nimport java.util.Collections;\nimport java.util.List;\nimport static" not in rendered


def test_an_unreadable_header_region_falls_back_to_the_complete_labelled_import_list():
    from kriya.code_intel.packing import _verbatim_import_region

    assert _verbatim_import_region(b"package a;\nimport b.C;\nclass A {}\n", 3) == ((1, 2), ["package a;", "import b.C;"])
    assert _verbatim_import_region(b"class A {}\n", 1) is None                     # nothing to show verbatim
    assert _verbatim_import_region(b"from x import (\n  a,\n", 3) is None          # unbalanced: never a partial region
    assert _verbatim_import_region(b"\xff\xfe", 1) is None


# --- B: whole-file first attempt within the request (context_budget.build_known_target_context) ---

def _known_target(tmp_path, limit, displaceable):
    (tmp_path / CU).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / CU).write_text(BASE)
    rendered, package = build_known_target_context(
        [CU], str(tmp_path), str(tmp_path), limit, member_hints={CU: ["ConfigUtils.parseCommaSeparatedNames"]},
        exact_member_budget=4000, whole_when_fits=True, displaceable_tokens=displaceable)
    return rendered, {(item.path, item.tier) for item in package.relevant_files if item.reason != "known_target_member_exact"}


GRAPH_TOKENS = estimate_tokens("x" * 39187)   # the live run's graph neighborhood (RepositorySystemSession.java, tier full)


def test_a_target_that_fits_the_request_is_shown_whole_over_optional_neighborhood_context(tmp_path):
    limit = estimate_tokens(BASE) // 2                         # what the live attempt left after the neighborhood
    rendered, tiers = _known_target(tmp_path / "before", limit, 0)
    assert (CU, "full") not in tiers and BASE not in rendered
    rendered, tiers = _known_target(tmp_path / "after", limit, GRAPH_TOKENS)
    assert (CU, "full") in tiers
    assert BASE in rendered and all(imp in rendered for imp in REAL_IMPORTS)


def test_a_target_larger_than_the_displaceable_room_keeps_its_bounded_member_view(tmp_path):
    limit = estimate_tokens(BASE) // 4
    rendered, tiers = _known_target(tmp_path, limit, estimate_tokens(BASE) // 4)   # still short of the whole file
    assert (CU, "full") not in tiers
    assert "public static List<String> parseCommaSeparatedNames(String commaSeparatedNames) {" in rendered


# --- the captured reply through the REAL direct workflow (Developer scripted at the transport seam) ---

SCRIPTED_CORRECTION = CAPTURED.split('<<<KRIYA:EDIT path="')[0] + "".join(
    '<<<KRIYA:EDIT path="' + block for block in CAPTURED.split('<<<KRIYA:EDIT path="')[2:])   # SCRIPTED: edits 2-3 only


@pytest.mark.usefixtures("requirements_closed", "complete_change_approved")
def test_real_workflow_retries_s2_with_the_genuine_imports_and_completes(tmp_path, monkeypatch):
    assert SCRIPTED_CORRECTION.count("<<<KRIYA:EDIT") == 2 and "import org.eclipse.aether.util.ConfigUtilsParser;" not in SCRIPTED_CORRECTION
    real_workspace = harness.make_workspace

    def make_workspace(tmp, source, target):     # the s2 base: ConfigUtils.java plus s1's committed ConfigUtilsParser.java
        workspace = real_workspace(tmp, source, target)
        (workspace / PARSER).write_text(PARSER_SOURCE)
        harness._git(workspace, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
        harness._git(workspace, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "s1")
        return workspace

    monkeypatch.setattr(harness, "make_workspace", make_workspace)
    run = harness.run_edit_protocol(tmp_path, monkeypatch, [CAPTURED, SCRIPTED_CORRECTION], window=65536, source=BASE,
                                    target=CU, goal=("In maven-resolver-util keep ConfigUtils.parseCommaSeparatedNames and "
                                                     "ConfigUtils.parseCommaSeparatedUniqueNames as @Deprecated methods that "
                                                     "only delegate to ConfigUtilsParser."))
    assert run.result.get("quality_gates_passed") is True, run.result.get("status")
    assert not any(e.kind == "attempt.failed" and "MISDIRECTED" in str(e.message) for e in run.events)
    first_system, first_user = run.developer[0]
    assert all(imp in first_user for imp in REAL_IMPORTS)            # the genuine header was shown from attempt 1
    assert any(all(imp in user for imp in REAL_IMPORTS) for _s, user in run.developer[1:])   # and on the repair/retry
    final = (run.workspace / CU).read_text()
    assert final.count("@Deprecated") >= 2 and "ConfigUtilsParser.parseCommaSeparatedUniqueNames(" in final
    assert (run.workspace / PARSER).read_text() == PARSER_SOURCE      # the earlier subtask's file is untouched
