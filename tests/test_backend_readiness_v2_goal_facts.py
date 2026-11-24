"""BACKEND-READINESS-V2, PLAN-TARGET-GROUNDING-001 (b)/(c): goal-named facts and the delegating-shim plan check.

Mechanisms measured on the frozen runs (handover/BACKEND-READINESS-V2/01): python-slugify (T4) - the Planner planned a
four-line ``setup.py`` shim whose own text says the metadata lives in ``pyproject.toml``, where the dependency the goal
names is declared; jsoup (T2) - the goal says ``Element.absUrl`` and only Element's supertype declares it. The fixtures
are small synthetic repositories with those shapes; nothing is keyed to a task, repository or file name.
"""
import asyncio
import copy
import json
import subprocess
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from _fake_embedding import StaticEmbedder
from test_backend_readiness_v2_localization import GOAL as MEMBER_GOAL
from test_backend_readiness_v2_localization import PATHS as JAVA_PATHS
from test_backend_readiness_v2_localization import _service

from kriya.analyzer.analyzer import RepositoryAnalyzer
from kriya.config import AppConfig
from kriya.workflow import goal_facts
from kriya.workflow.plan_schema import EngineeringPlan, ExecutionMethod, FileAction, PlannedFile, Subtask
from kriya.workflow.plan_validation import validate_plan
from kriya.workflow.triage import ChangeKind

SHIM = '"""Compatibility shim; metadata and build configuration live in pyproject.toml."""\nfrom setuptools import setup\n\nsetup()\n'
PYPROJECT = textwrap.dedent("""\
    [build-system]
    requires = ["setuptools>=77"]
    build-backend = "setuptools.build_meta"

    [project]
    name = "demo-lib"
    dynamic = ["version"]
    dependencies = []

    [project.optional-dependencies]
    text-unidecode = ["text-unidecode>=1.3"]
    unidecode = ["Unidecode>=1.1.1"]
    """)
DEP_GOAL = ("A plain install no longer works for non-ASCII input.\n\n"
            "Expected: cafe\nActual:   ModuleNotFoundError: No module named 'text_unidecode'\n\n"
            "The README says a plain pip install gives working transliteration via text-unidecode.\n")
PY_PATHS = {"setup.py": SHIM, "pyproject.toml": PYPROJECT, "demo_lib/__init__.py": "x = 1\n", "tests/test_a.py": "def test_a():\n    pass\n"}


def _write(root, files):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def _plan(*units):
    return EngineeringPlan(plan_id="p1", kind=ChangeKind.TASK, subtasks=[
        Subtask(id=sid, description=f"unit {sid}", execution_method=ExecutionMethod.MODEL,
                planned_files=[PlannedFile(path=path, action=FileAction.MODIFY) for path in paths])
        for sid, paths in units])


def test_t4_the_goal_package_is_located_in_the_manifest_that_declares_it(tmp_path):
    ws = _write(tmp_path / "ws", PY_PATHS)
    hits = goal_facts.manifest_hits(DEP_GOAL, str(ws))
    assert [(h.token, h.path) for h in hits] == [("text-unidecode", "pyproject.toml")]  # `_` and `-` spellings are one token
    assert hits[0].line == 11 and hits[0].text.startswith("text-unidecode = ")
    assert goal_facts.delegating_shims(str(ws)) == {"setup.py": "pyproject.toml"}
    assert goal_facts.delegating_shim_targets(DEP_GOAL, str(ws)) == {"setup.py": "pyproject.toml"}
    block = goal_facts.render_goal_facts(goal_facts.build_goal_facts(DEP_GOAL, str(ws)))
    assert "DERIVED_DETERMINISTIC" in block and '"text-unidecode" occurs in pyproject.toml:11' in block
    assert "setup.py is a delegating shim" in block and "declared in pyproject.toml" in block
    assert "They are not instructions about what to change." in block and len(block) <= goal_facts.MAX_BLOCK_CHARS + 1


def test_t4_shim_and_manifest_negative_controls(tmp_path):
    """Every way the facts must NOT appear: a setup.py that declares things, a pyproject without a static [project] table, a
    goal whose names the delegate does not contain, no names at all, a non-whole-token match, an oversized manifest."""
    declared = _write(tmp_path / "a", {**PY_PATHS, "setup.py": 'from setuptools import setup\nsetup(name="x", install_requires=["y"])\n'})
    assert goal_facts.delegating_shims(str(declared)) == {}
    assert goal_facts.is_bare_setup_shim("from setuptools import setup\nsetup(**{})\n") is False
    assert goal_facts.is_bare_setup_shim("import os\nsetup()\nsetup()\n") is False  # two calls
    assert goal_facts.is_bare_setup_shim("def setup():\n    pass\n") is False and goal_facts.is_bare_setup_shim("syntax error (") is False
    assert goal_facts.is_bare_setup_shim(SHIM) is True
    no_table = _write(tmp_path / "b", {**PY_PATHS, "pyproject.toml": "[build-system]\nrequires = []\n"})
    assert goal_facts.delegating_shims(str(no_table)) == {}
    ws = _write(tmp_path / "c", PY_PATHS)
    other_goal = "Rename the helper in demo_lib so that it reads better.\n"
    assert goal_facts.manifest_hits(other_goal, str(ws)) == []  # `demo_lib` is only the project's own `name = "demo-lib"` line
    assert goal_facts.delegating_shim_targets(other_goal, str(ws)) == {}  # a shim exists but the goal gives no reason to suspect it
    assert goal_facts.render_goal_facts(goal_facts.build_goal_facts(other_goal, str(ws))) == ""
    assert goal_facts.manifest_hits("The text-unidecoder module", str(ws)) == []  # whole-token only
    # a longer package name that merely contains the token is a different package
    other_pkg = _write(tmp_path / "f", {**PY_PATHS, "pyproject.toml": PYPROJECT.replace(
        'text-unidecode = ["text-unidecode>=1.3"]', 'flask-text-unidecode-plugin = ["flask-text-unidecode-plugin>=1"]')})
    assert goal_facts.manifest_hits(DEP_GOAL, str(other_pkg)) == []
    # `_` and `-` are one spelling in BOTH directions: an underscore-only goal finds the hyphenated declaration and back
    assert [h.line for h in goal_facts.manifest_hits("No module named 'text_unidecode'.", str(ws))] == [11]
    underscored = _write(tmp_path / "g", {**PY_PATHS, "pyproject.toml": PYPROJECT.replace(
        'text-unidecode = ["text-unidecode>=1.3"]', 'text_unidecode = ["text_unidecode>=1.3"]')})
    assert [h.line for h in goal_facts.manifest_hits("Install text-unidecode properly.", str(underscored))] == [11]
    noisy = _write(tmp_path / "e", {**PY_PATHS, "pyproject.toml": PYPROJECT + '# text-unidecode is optional\nIssues = "https://example.org/demo-lib/issues"\n'})
    assert [h.line for h in goal_facts.manifest_hits(DEP_GOAL + "See demo_lib issues.\n", str(noisy))] == [11]  # comment, link and name lines are not declarations
    big = _write(tmp_path / "d", {**PY_PATHS, "pyproject.toml": PYPROJECT + "# text-unidecode\n" + "x" * (300 * 1024)})
    assert goal_facts.manifest_hits(DEP_GOAL, str(big)) == []  # oversized manifest is not read


def test_t4_validate_plan_refuses_a_delegating_shim_target_with_the_exact_delegate(tmp_path):
    ws = _write(tmp_path / "ws", PY_PATHS)
    shims = goal_facts.delegating_shim_targets(DEP_GOAL, str(ws))

    def check(plan, mapping=shims):
        return asyncio.run(validate_plan(plan, workspace_path=str(ws), delegating_shims=mapping))

    wrong = check(_plan(("s1", ["setup.py"])))
    assert wrong.valid is False and "PLAN_TARGETS_DELEGATING_SHIM" in wrong.reason_codes
    assert "'pyproject.toml'" in "".join(wrong.errors) and "s1:setup.py" in "".join(wrong.errors)
    from kriya.workflow.planner_repair import PLANNER_POLICY_REJECTION_CODES, build_structured_plan_repair_prompt

    assert "PLAN_TARGETS_DELEGATING_SHIM" in PLANNER_POLICY_REJECTION_CODES
    assert "delegates" in build_structured_plan_repair_prompt("g", "{}", ["e"], ["PLAN_TARGETS_DELEGATING_SHIM"], 1)
    assert check(_plan(("s1", ["pyproject.toml"]))).valid is True  # the delegate itself
    assert check(_plan(("s1", ["setup.py"]), ("s2", ["pyproject.toml"]))).valid is True  # the delegate is planned too
    assert check(_plan(("s1", ["setup.py"])), mapping={}).valid is True  # no constraint -> the pre-existing behaviour
    assert check(_plan(("s1", ["demo_lib/__init__.py"]))).valid is True  # unrelated file


def test_t2_member_facts_name_the_declaring_supertype_and_stay_silent_otherwise(tmp_path):
    _root, service = _service(tmp_path)
    try:
        lines = goal_facts.member_facts(service, MEMBER_GOAL)
        assert len(lines) == 1
        assert lines[0].startswith("Element.absUrl: lib.nodes.Element (src/main/java/lib/nodes/Element.java) does not declare absUrl")
        assert "lib.nodes.Node.absUrl at src/main/java/lib/nodes/Node.java:" in lines[0]
        # declared by the owner itself, unknown owner, lower-case receiver: no fact
        assert goal_facts.member_facts(service, "Element.text() is wrong; doc.selectFirst(\"a\").absUrl(\"href\") too.") == []
        assert goal_facts.member_facts(service, "Nowhere.absUrl() is wrong.") == []
    finally:
        service.close()


def test_the_block_is_built_from_the_index_and_never_raises_into_planning(tmp_path):
    root, service = _service(tmp_path)
    service.close()
    db = str(tmp_path / "memory" / "dependency_graph.db")
    block = goal_facts.goal_facts_block(db, str(root), MEMBER_GOAL)
    assert "=== GOAL-NAMED FACTS" in block and "lib.nodes.Node.absUrl at" in block
    assert goal_facts.goal_facts_block(None, str(root), MEMBER_GOAL) == ""  # no index: no member facts, nothing else to say
    py = _write(tmp_path / "py", PY_PATHS)
    assert '"text-unidecode" occurs in pyproject.toml' in goal_facts.goal_facts_block(None, str(py), DEP_GOAL)  # manifest facts need no index
    with patch("kriya.workflow.graph_retrieval.open_code_intelligence", side_effect=RuntimeError("index unreadable")):
        assert goal_facts.goal_facts_block(db, str(py), DEP_GOAL) == ""  # evidence only: planning proceeds without it


def _git(repo, *args):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=repo, check=True, capture_output=True)


def _capture_enforce_planner(tmp_path, files, goal):
    """Runs the enforce controller's planning step against ``files`` and returns (planner requests, validate_plan mock)."""
    from kriya.workflow import workflow_controller as wc
    from kriya.workflow.plan_validation import PlanValidationResult
    from kriya.workflow.triage import EngineeringRoute, ExecutionWeight, ImpactVector, RiskClass

    repo = _write(tmp_path / "repo", files)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    cfg = AppConfig()
    cfg.paths.memory = str(tmp_path / "memory")
    cfg.paths.skills = str(tmp_path / "skills")
    embedder = StaticEmbedder([0.3, 0.4, 0.5])
    asyncio.run(RepositoryAnalyzer(str(repo)).index_repository(cfg, generate_conventions_skill=False, embedding_client=embedder))
    first = next(iter(files))
    plan = EngineeringPlan(plan_id="gf", kind=ChangeKind.TASK, subtasks=[Subtask(
        id="s1", description="change it", execution_method=ExecutionMethod.MODEL,
        planned_files=[PlannedFile(path=first, action=FileAction.MODIFY)])])
    we = MagicMock()
    we.engineering_triage.classify = AsyncMock(return_value=EngineeringRoute(
        kind=ChangeKind.TASK, impact=ImpactVector(), initial_risk_class=RiskClass.LOW,
        current_risk_class=RiskClass.LOW, max_observed_risk_class=RiskClass.LOW, execution_weight=ExecutionWeight.LIGHT))
    we.kernel = SimpleNamespace(config=cfg)
    requests = []

    async def planner(request, **kwargs):
        requests.append(request)
        return "plan"

    async def fake_run(**kwargs):
        return {"status": "success", "quality_gates_passed": True, "files": []}

    we.planner.run = planner
    we.run_generation_workflow = fake_run
    validate = AsyncMock(return_value=PlanValidationResult(valid=True))
    with patch.object(wc, "create_git_worktree", lambda workspace: workspace), \
         patch("kriya.memory.embedding.configured_client", return_value=embedder), \
         patch.object(wc, "parse_planner_structured_output", return_value=(MagicMock(), None)), \
         patch.object(wc, "build_engineering_plan_from_planner_output", return_value=plan), \
         patch.object(wc, "validate_plan", new=validate):
        asyncio.run(wc.WorkflowController(we).execute(goal, str(repo), migration_mode="enforce"))
    return requests, validate


@pytest.mark.parametrize("name", ["python_manifest", "java_inherited_member"])
def test_the_enforce_planner_request_carries_the_block_and_validation_gets_the_shim_mapping(tmp_path, name):
    if name == "python_manifest":
        requests, validate = _capture_enforce_planner(tmp_path, PY_PATHS, DEP_GOAL)
        assert '"text-unidecode" occurs in pyproject.toml:11' in requests[0] and "setup.py is a delegating shim" in requests[0]
        assert validate.call_args.kwargs["delegating_shims"] == {"setup.py": "pyproject.toml"}
    else:
        requests, validate = _capture_enforce_planner(tmp_path, JAVA_PATHS, MEMBER_GOAL)
        assert "=== GOAL-NAMED FACTS" in requests[0] and "lib.nodes.Node.absUrl at" in requests[0]
        assert "returns the result of Strings.resolve(...)" in requests[0]  # the delegate fact reaches the real Planner request
        assert validate.call_args.kwargs["delegating_shims"] == {}
    assert requests[0].startswith("Original product request:\n" + (DEP_GOAL if name == "python_manifest" else MEMBER_GOAL))


# -- PLAN-CALLER-EVIDENCE-001 (owner GO 2026-11-20): the callers of the members the goal names reach the Planner -----------------------------------
# MEASURED (Brownfield B1 run 2, maven-resolver ef1d769): the goal said "migrate every existing caller of the two ConfigUtils methods"; the Planner request held no caller
# of either, and the Planner planned two unrelated files. CodeIntelligenceService.callers_of recalls all four real call sites in the three caller files (owner
# characterization, 2026-11-20). The fixture is a small synthetic repository of that shape (no task, repository or file name is known to the code under test).
CONFIG = textwrap.dedent("""\
    package lib.util;

    import java.util.List;

    public final class Config {
        public static List<String> parseNames(String names) {
            return java.util.Arrays.asList(names.split(","));
        }

        public static List<String> parseUniqueNames(String names) {
            return parseNames(names);
        }
    }
    """)
LAYOUT = textwrap.dedent("""\
    package lib.impl;

    import java.util.List;
    import lib.util.Config;

    public class Layout {
        public List<String> build(String a, String b) {
            List<String> first = Config.parseUniqueNames(a);
            List<String> second = Config.parseUniqueNames(b);
            return first.isEmpty() ? second : first;
        }
    }
    """)
POST = LAYOUT.replace("class Layout", "class Post").replace("        List<String> second = Config.parseUniqueNames(b);\n", "").replace("second : first", "first : first")
CONFIG_TEST = textwrap.dedent("""\
    package lib.util;

    import java.util.List;
    import lib.util.Config;

    class ConfigTest {
        void parses() {
            List<String> names = Config.parseUniqueNames("a,b");
        }
    }
    """)
# The shape the assertions below count: two calls in Layout, ONE in Post, one in the test (the first version of POST kept both calls: its replace never matched).
assert [source.count("Config.parseUniqueNames(") for source in (LAYOUT, POST, CONFIG_TEST)] == [2, 1, 1] and "second" not in POST
CONFIG_PATH, LAYOUT_PATH, POST_PATH = "src/main/java/lib/util/Config.java", "src/main/java/lib/impl/Layout.java", "src/main/java/lib/impl/Post.java"
CONFIG_TEST_PATH = "src/test/java/lib/util/ConfigTest.java"
CALLER_PATHS = {CONFIG_PATH: CONFIG, LAYOUT_PATH: LAYOUT, POST_PATH: POST, CONFIG_TEST_PATH: CONFIG_TEST}
CALLER_GOAL = ("Move the logic of Config.parseUniqueNames and Config.parseNames into a new public class and migrate every existing caller of the two methods "
               "so that it calls the new class directly.")
FACTS_HEADER = ("\n=== GOAL-NAMED FACTS (DERIVED_DETERMINISTIC: read from the current repository files and the structural index, not model output; "
                "a name with no line here was not found) ===\n")
FACTS_FOOTER = "These say where the goal's names live. They are not instructions about what to change.\n"


def _lines_calling(source: str, call: str):
    return ",".join(str(number) for number, line in enumerate(source.splitlines(), 1) if call in line)


def test_the_block_names_every_calling_file_of_the_goal_named_methods_with_totals_and_completeness(tmp_path):
    """FIRST RED at 45f02ea: the block for this goal was empty (no caller evidence existed)."""
    root, service = _service(tmp_path, CALLER_PATHS)
    service.close()
    block = goal_facts.goal_facts_block(str(tmp_path / "memory" / "dependency_graph.db"), str(root), CALLER_GOAL)
    assert block.startswith("\n=== GOAL-NAMED CALLERS (DERIVED_DETERMINISTIC:") and "=== GOAL-NAMED FACTS" not in block
    assert (f"- callers of lib.util.Config.parseUniqueNames (declared {CONFIG_PATH}:{_lines_calling(CONFIG, 'parseUniqueNames(String')}): "
            "4 written call site(s) in 3 file(s) - 3 production, 1 test; 4 name the declaring type, 0 ambiguous. COMPLETE for the indexed members.") in block
    assert "syntax-level, not compiler-resolved) ===" in block.splitlines()[1]
    assert f"-   {LAYOUT_PATH}:{_lines_calling(LAYOUT, 'Config.parseUniqueNames(')} [production; names the declaring type]\n" in block
    assert f"-   {POST_PATH}:{_lines_calling(POST, 'Config.parseUniqueNames(')} [production; names the declaring type]\n" in block
    assert f"-   {CONFIG_TEST_PATH}:{_lines_calling(CONFIG_TEST, 'Config.parseUniqueNames(')} [test; names the declaring type]\n" in block
    assert block.index(POST_PATH) < block.index(CONFIG_TEST_PATH)                                    # production before test
    # the second method is called only inside its declaring type: stated, with its own totals
    assert "- callers of lib.util.Config.parseNames (declared" in block and "1 written call site(s) in 1 file(s) - 1 production, 0 test" in block
    assert f"-   {CONFIG_PATH}:{_lines_calling(CONFIG, 'return parseNames(')} [production; names the declaring type] (the declaring file)\n" in block
    assert block.rstrip("\n").endswith("a file is changed only when the plan names it in planned_files.")     # evidence, never permission
    assert len(block) <= goal_facts.MAX_CALLER_BLOCK_CHARS


def test_a_goal_name_that_is_not_an_indexed_callable_gets_no_caller_line(tmp_path):
    _root, service = _service(tmp_path, CALLER_PATHS)
    try:
        assert goal_facts.caller_facts(service, "Config.nothingHere() and Nowhere.parseNames() are wrong; lib.util.Config is a class.") == []
        assert goal_facts.caller_facts(service, "The names are parsed incorrectly.") == []
    finally:
        service.close()


class _View:
    """The real index for ``find_symbol``; ``callers_of`` answers with a prepared result and is counted."""

    def __init__(self, service, result):
        self._service, self._result, self.asked = service, result, []

    def find_symbol(self, name):
        return self._service.find_symbol(name)

    def callers_of(self, name):
        self.asked.append(name)
        return self._result(name) if callable(self._result) else self._result


def _site(path, line, classification, in_test=False):
    from kriya.code_intel import model as ci
    return ci.CallSite(path, line, "Config", classification, "test", None, "lib.Caller.call", "method", in_test)


def _prepared(tmp_path, build):
    """caller_facts over a prepared CallersResult for Config.parseUniqueNames (``build(ci, targets)``)."""
    from kriya.code_intel import model as ci
    _root, service = _service(tmp_path, CALLER_PATHS)
    try:
        targets = tuple(s for s in service.find_symbol("Config.parseUniqueNames") if s.is_callable)
        assert len(targets) == 1
        view = _View(service, build(ci, targets))
        return goal_facts.caller_facts(view, "Config.parseUniqueNames is slow."), view
    finally:
        service.close()


def test_a_query_that_enumerated_nothing_says_so_and_never_reads_as_no_callers(tmp_path):
    too_many, _ = _prepared(tmp_path / "a", lambda ci, targets: ci.CallersResult("q", ci.CALLERS_TOO_MANY_MENTIONS, targets, mention_count=512))
    assert len(too_many) == 1 and "NOT ENUMERATED - 512 indexed members mention this name, more than the 200 one answer reads" in too_many[0]
    assert 'This is not "no callers".' in too_many[0] and "COMPLETE" not in too_many[0]
    no_terms, _ = _prepared(tmp_path / "b", lambda ci, targets: ci.CallersResult("q", ci.CALLERS_NO_TERM_INDEX, targets))
    assert len(no_terms) == 1 and "NOT ENUMERATED - this index has no identifier-term table" in no_terms[0] and 'This is not "no callers".' in no_terms[0]
    other_language, _ = _prepared(tmp_path / "c", lambda ci, targets: ci.CallersResult("q", ci.CALLERS_UNSUPPORTED_LANGUAGE, targets))
    assert len(other_language) == 1 and "NOT ENUMERATED - call sites are read for Java only" in other_language[0]


def test_an_incomplete_enumeration_lists_what_it_found_and_names_what_it_could_not_read(tmp_path):
    lines, _ = _prepared(tmp_path, lambda ci, targets: ci.CallersResult(
        "q", ci.CALLERS_UNREADABLE_FILES, targets, (_site("src/main/java/lib/A.java", 3, ci.CALL_STRUCTURAL_CANDIDATE),), 2, ("src/main/java/lib/Gone.java",)))
    assert "1 written call site(s) in 1 file(s)" in lines[0]
    assert "INCOMPLETE - 1 mentioning file(s) could not be read in full (src/main/java/lib/Gone.java); their calls are not all known" in lines[0]
    assert "COMPLETE for the indexed members" not in lines[0]
    assert lines[1] == "  src/main/java/lib/A.java:3 [production; names the declaring type]"


def test_ambiguous_calls_are_listed_as_ambiguous_and_calls_on_another_type_are_counted_not_listed(tmp_path):
    lines, _ = _prepared(tmp_path, lambda ci, targets: ci.CallersResult("q", ci.CALLERS_COMPLETE, targets, (
        _site("src/main/java/lib/A.java", 3, ci.CALL_STRUCTURAL_CANDIDATE), _site("src/main/java/lib/B.java", 5, ci.CALL_AMBIGUOUS),
        _site("src/main/java/lib/B.java", 9, ci.CALL_STRUCTURAL_CANDIDATE), _site("src/main/java/lib/C.java", 7, ci.CALL_EXCLUDED)), 3))
    assert "3 written call site(s) in 2 file(s) - 3 production, 0 test; 2 name the declaring type, 1 ambiguous (nothing written decides the receiver)" in lines[0]
    assert "; 1 call(s) of the same name on another type are not counted. COMPLETE for the indexed members." in lines[0]
    assert lines[1:] == ["  src/main/java/lib/A.java:3 [production; names the declaring type]", "  src/main/java/lib/B.java:5,9 [production; mixed]"]
    none, _ = _prepared(tmp_path / "none", lambda ci, targets: ci.CallersResult("q", ci.CALLERS_COMPLETE, targets, (), 0))
    assert len(none) == 1 and "no written call found in the indexed members. COMPLETE for the indexed members." in none[0]


def test_the_listed_files_the_queried_names_and_the_block_are_bounded_and_every_omission_is_counted(tmp_path, monkeypatch):
    def many(ci, targets):
        sites = tuple(_site(f"src/{'test' if n < 3 else 'main'}/java/lib/F{n:02d}.java", n + 1, ci.CALL_STRUCTURAL_CANDIDATE, in_test=n < 3) for n in range(12))
        return ci.CallersResult("q", ci.CALLERS_COMPLETE, targets, sites, 12)
    lines, _ = _prepared(tmp_path / "files", many)
    assert "12 written call site(s) in 12 file(s) - 9 production, 3 test" in lines[0]
    assert len(lines) == 1 + 8 + 1 and all("[production;" in line for line in lines[1:9])               # production first; the three test files are the last of twelve
    assert lines[-1] == "  (+4 more file(s) with 4 call site(s) not listed)"

    monkeypatch.setattr(goal_facts, "_MAX_CALLER_NAMES", 1)
    _root, service = _service(tmp_path / "names", CALLER_PATHS)
    try:
        view = _View(service, service.callers_of)
        limited = goal_facts.caller_facts(view, CALLER_GOAL)
    finally:
        service.close()
    assert view.asked == ["Config.parseUniqueNames"]                                                    # the second name is never read ...
    assert limited[-1] == "(+1 more goal-named member(s): their callers were not read)"                 # ... and that is stated

    rendered = goal_facts.render_caller_facts([f"line {n} " + "x" * 150 for n in range(20)])
    assert len(goal_facts.render_caller_facts([f"line {n} " + "x" * 150 for n in range(8)])) < goal_facts.MAX_CALLER_BLOCK_CHARS       # what fits is never cut
    assert len(rendered) <= goal_facts.MAX_CALLER_BLOCK_CHARS and "- line 0 " in rendered and "- line 19 " not in rendered
    kept = rendered.count("\n- line ")
    assert f"- (+{20 - kept} more line(s) omitted by this block's size limit: the list above is PARTIAL)" in rendered and 0 < kept < 20
    assert goal_facts.render_caller_facts([]) == ""


def test_overloads_share_one_answer_and_the_facts_block_itself_is_unchanged(tmp_path):
    _root, service = _service(tmp_path)
    try:
        overloaded = "\n".join(goal_facts.caller_facts(service, "Entry.parse(...) returns the wrong thing."))
    finally:
        service.close()
    assert "callers of lib.Entry.parse (declared " in overloaded and "(+12 more); 15 declarations share this name and a call is not attributed to one of them)" in overloaded
    # the facts that existed before callers: byte for byte the same block, with the callers block after it and never inside it
    before = FACTS_HEADER + "- x returns the result of Y.z(...)\n" + FACTS_FOOTER
    assert goal_facts.render_goal_facts(goal_facts.GoalFacts(delegates=["x returns the result of Y.z(...)"])) == before
    callers = goal_facts.render_caller_facts(["callers of a.B.c: none"])
    assert goal_facts.render_goal_facts(goal_facts.GoalFacts(delegates=["x returns the result of Y.z(...)"], callers=["callers of a.B.c: none"])) == before + callers
    assert goal_facts.render_goal_facts(goal_facts.GoalFacts(callers=["callers of a.B.c: none"])) == callers
    assert goal_facts.GoalFacts(callers=["c"]).empty() is False and goal_facts.GoalFacts().empty() is True


def test_a_failing_caller_query_keeps_the_facts_already_found_and_says_the_callers_were_not_enumerated(tmp_path):
    from kriya.code_intel.service import CodeIntelligenceService

    root, service = _service(tmp_path)
    service.close()
    db = str(tmp_path / "memory" / "dependency_graph.db")
    goal = MEMBER_GOAL + "Entry.parse(...) returns the wrong thing.\n"      # a member fact, a delegate fact and one callable whose callers are read
    healthy = goal_facts.goal_facts_block(db, str(root), goal)
    facts_block = healthy.split("\n=== GOAL-NAMED CALLERS", 1)[0]
    assert "lib.nodes.Node.absUrl at" in facts_block and "returns the result of Strings.resolve(...)" in facts_block
    assert "\n=== GOAL-NAMED CALLERS" in healthy and "caller query failed" not in healthy              # the normal output of the guarded step
    with patch.object(CodeIntelligenceService, "callers_of", side_effect=RuntimeError("term index locked")) as query, \
            patch.object(goal_facts.logger, "warning") as warned:
        failed = goal_facts.goal_facts_block(db, str(root), goal)
    assert query.called
    assert failed.split("\n=== GOAL-NAMED CALLERS", 1)[0] == facts_block                               # the member and delegate facts survive, byte for byte
    callers = failed[len(facts_block):]
    assert callers.startswith("\n=== GOAL-NAMED CALLERS (DERIVED_DETERMINISTIC:")
    assert '- callers of the goal-named members: NOT ENUMERATED - the caller query failed (RuntimeError). This is not "no callers".\n' in callers
    assert "no written call found" not in callers and "COMPLETE" not in callers                         # never reported as zero callers
    assert warned.call_count == 1 and "caller facts unavailable" in warned.call_args.args[0] and warned.call_args.kwargs.get("exc_info") is True


def test_the_enforce_planner_request_carries_the_callers_and_planning_authority_is_untouched(tmp_path):
    """FIRST RED at 45f02ea: the real Planner request for this goal named no calling file."""
    requests, validate = _capture_enforce_planner(tmp_path, CALLER_PATHS, CALLER_GOAL)
    request = requests[0]
    assert "=== GOAL-NAMED CALLERS (DERIVED_DETERMINISTIC:" in request
    for path in (LAYOUT_PATH, POST_PATH, CONFIG_TEST_PATH):
        assert f"-   {path}:" in request
    assert "4 written call site(s) in 3 file(s) - 3 production, 1 test" in request and "COMPLETE for the indexed members" in request
    assert validate.call_args.kwargs["delegating_shims"] == {}                                           # validation receives what it always did: callers are not a plan rule
    assert not [key for key in validate.call_args.kwargs if "caller" in key.lower()]


# --- PLAN-NEW-TYPE-FILE-001 (B1 run 6, 2026-11-23): the exact recorded goal and accepted plan (tests/fixtures/b1_run6/, copied from the run's planning diagnostics) -----
RUN6_DIR = Path(__file__).parent / "fixtures" / "b1_run6"
RUN6_GOAL = (RUN6_DIR / "goal.md").read_text()
RUN6_PLAN_AS_MEASURED = json.loads((RUN6_DIR / "accepted_plan.json").read_text())
# PLAN-INVARIANT-SCOPE-CONTRADICTION-001: run 6's gi1 confined "all changes" to maven-resolver-util while s3 planned two
# maven-resolver-impl files (run 9 repeated it) - admission now refuses that plan for the contradiction. The type-obligation
# cases below use the plan with ONLY gi1's statement made consistent, so each asserts its own decision.
RUN6_PLAN = copy.deepcopy(RUN6_PLAN_AS_MEASURED)
RUN6_PLAN["global_invariants"][0]["statement"] = ("All changes must be confined to the planned files of this change and must not modify "
                                                  "any pom.xml files, existing tests, or unrelated files.")
RUN6_UTIL_ROOT = "maven-resolver-util/src/main/java/"
RUN6_NEW_FILE = RUN6_UTIL_ROOT + "org/eclipse/aether/util/ConfigUtilsParser.java"


def _run6_workspace(tmp_path):
    """The repository facts admission read: the two modules' build files and every path the plan modifies."""
    files = {"pom.xml": "<project/>\n", "maven-resolver-util/pom.xml": "<project/>\n", "maven-resolver-impl/pom.xml": "<project/>\n"}
    files.update({pf["path"]: "class X {}\n" for st in RUN6_PLAN["subtasks"] for pf in st["planned_files"]})
    return _write(tmp_path / "ws", files)


def _with_create(path, subtask=0):
    plan = copy.deepcopy(RUN6_PLAN)
    plan["subtasks"][subtask]["planned_files"].insert(0, {"path": path, "action": "create", "reason": "the new type's own file"})
    return plan


def _admission(ws, plan, required):
    """validate_plan with the goal-derived arguments enforce admission passes (enforce_loop.py: require_model_planned_files, require_semantic_contracts,
    stack_contract, known_requirement_ids)."""
    from kriya.workflow.requirement_contract import requirement_set_for
    from kriya.workflow.static_checks import derive_stack_contract

    return asyncio.run(validate_plan(
        EngineeringPlan.model_validate(plan), workspace_path=str(ws), require_model_planned_files=True, require_semantic_contracts=True,
        stack_contract=derive_stack_contract(RUN6_GOAL), known_requirement_ids=requirement_set_for(RUN6_GOAL, None).ids, required_new_types=required))


def test_run6_goal_requires_one_unnamed_new_public_class_in_its_one_existing_module(tmp_path):
    """'In the maven-resolver-util module' binds the source root; 'in the same module' names no directory and adds nothing; the goal names no type."""
    ws = _run6_workspace(tmp_path)
    assert goal_facts.required_new_java_types(RUN6_GOAL, str(ws)) == [goal_facts.RequiredNewType(
        kind="class", name=None, source_root=RUN6_UTIL_ROOT, statement="new public utility class")]


def test_run6_accepted_plan_is_refused_at_admission_and_a_plan_that_creates_the_type_passes(tmp_path):
    """FIRST RED at f2b408a: run 6 logged 'Plan validation: PASSED' for this plan; s1 'Create a new public utility class' planned only `modify ConfigUtils.java`."""
    ws = _run6_workspace(tmp_path)
    required = goal_facts.required_new_java_types(RUN6_GOAL, str(ws))
    assert _admission(ws, RUN6_PLAN, []).valid is True                     # without the obligation: run 6's plan, gi1 made consistent
    as_measured = _admission(ws, RUN6_PLAN_AS_MEASURED, [])
    assert as_measured.reason_codes == ["PLAN_INVARIANT_SCOPE_CONTRADICTION"] and "'gi1'" in as_measured.errors[-1]
    refused = _admission(ws, RUN6_PLAN, required)
    assert refused.valid is False and refused.reason_codes == ["PLAN_NEW_TYPE_FILE_UNPLANNED"]
    assert "action 'create'" in refused.errors[-1] and RUN6_UTIL_ROOT in refused.errors[-1]
    assert _admission(ws, _with_create(RUN6_NEW_FILE), required).valid is True
    # a new file outside the goal's module, or in a test root, is not the type's file
    for elsewhere in ("maven-resolver-impl/src/main/java/org/eclipse/aether/internal/impl/ConfigUtilsParser.java",
                      "maven-resolver-util/src/test/java/org/eclipse/aether/util/ConfigUtilsParser.java"):
        assert _admission(ws, _with_create(elsewhere), required).reason_codes == ["PLAN_NEW_TYPE_FILE_UNPLANNED"], elsewhere
    from kriya.workflow.planner_repair import PLANNER_POLICY_REJECTION_CODES, build_structured_plan_repair_prompt

    assert "PLAN_NEW_TYPE_FILE_UNPLANNED" in PLANNER_POLICY_REJECTION_CODES
    assert "own .java file" in build_structured_plan_repair_prompt("g", "{}", ["e"], ["PLAN_NEW_TYPE_FILE_UNPLANNED"], 1)


def test_a_revision_after_the_unit_created_the_type_still_passes(tmp_path):
    """Recovery revalidations (enforce_loop) run on the sandbox, where the unit already wrote the new file, with the admitted plan's own actions
    (canonicalize_planned_file_actions runs only at admission): the create still satisfies the obligation and validate_plan never refuses a create of a path
    that now exists."""
    ws = _run6_workspace(tmp_path)
    required = goal_facts.required_new_java_types(RUN6_GOAL, str(ws))
    _write(ws, {RUN6_NEW_FILE: "public class ConfigUtilsParser {}\n"})
    from kriya.workflow.requirement_contract import requirement_set_for
    from kriya.workflow.static_checks import derive_stack_contract

    revised = asyncio.run(validate_plan(
        EngineeringPlan.model_validate(_with_create(RUN6_NEW_FILE)), workspace_path=str(ws), resuming_own_established_progress=True,
        require_model_planned_files=True, require_semantic_contracts=True, stack_contract=derive_stack_contract(RUN6_GOAL),
        known_requirement_ids=requirement_set_for(RUN6_GOAL, None).ids, required_new_types=required))
    assert revised.valid is True, revised.errors


def test_a_named_type_is_satisfied_only_by_a_file_of_that_name(tmp_path):
    ws = _run6_workspace(tmp_path)
    goal = "In the maven-resolver-util module, add a new public class named `CommaSplitter` that splits comma-separated names."
    [need] = goal_facts.required_new_java_types(goal, str(ws))
    assert (need.name, need.source_root) == ("CommaSplitter", RUN6_UTIL_ROOT)
    named_file = RUN6_UTIL_ROOT + "org/eclipse/aether/util/CommaSplitter.java"
    assert goal_facts.new_type_plan_errors([("s1", RUN6_NEW_FILE, "create", "implementation")], [need]) == [need]   # an unrelated new file
    assert goal_facts.new_type_plan_errors([("s1", named_file, "create", "implementation")], [need]) == []
    assert goal_facts.new_type_plan_errors([("s1", named_file, "create", "verification")], [need]) == [need]       # never a verification unit's
    assert goal_facts.new_type_plan_errors([("s1", named_file, "modify", "implementation")], [need]) == [need]
    # a rerun on a workspace that already holds the named type's file owes no second create; an unnamed type cannot be identified and keeps its obligation
    _write(ws, {named_file: "public class CommaSplitter {}\n"})
    assert goal_facts.required_new_java_types(goal, str(ws)) == []
    assert len(goal_facts.required_new_java_types(RUN6_GOAL, str(_write(ws, {RUN6_NEW_FILE: "public class ConfigUtilsParser {}\n"})))) == 1


@pytest.mark.parametrize("goal", [
    "In the maven-resolver-util module, add a new public method parseNames to ConfigUtils.",
    "In the maven-resolver-util module, add a new public static nested class Builder to ConfigUtils.",
    "In the maven-resolver-util module, add a new public class Builder nested inside ConfigUtils.",
    "In the maven-resolver-util module, add a new public test class for ConfigUtils.",
    "Refactor ConfigUtils in the maven-resolver-util module without changing its public API.",
])
def test_a_goal_without_a_certain_new_top_level_type_adds_no_obligation(tmp_path, goal):
    assert goal_facts.required_new_java_types(goal, str(_run6_workspace(tmp_path))) == []


def test_a_workspace_without_a_java_main_source_root_adds_no_obligation(tmp_path):
    ws = _write(tmp_path / "py", PY_PATHS)
    assert goal_facts.required_new_java_types("Move the parsing helpers into a new public class.", str(ws)) == []


def test_an_unverified_module_name_leaves_any_main_source_root_acceptable(tmp_path):
    ws = _run6_workspace(tmp_path)
    [need] = goal_facts.required_new_java_types("In the resolver-core module, move the parser into a new public class.", str(ws))
    assert need.source_root is None
    assert goal_facts.new_type_plan_errors([("s1", RUN6_NEW_FILE, "create", "implementation")], [need]) == []
