"""ENTRYPOINT-BASELINE-RUN-START-001 (owner GO 2026-12-04): the UNREQUESTED_ARCHITECTURAL_SURFACE guard protects the USER's entrypoints - the
run-start baseline the run coordinator captures under the run lock before the run's first write and carries across its resumes - never an entrypoint
an earlier unit or milestone of the SAME run created; and it refuses an unrequested test-source main() in every mode.

Found live: Scenario D live-3 (run 20261204T142312-bde80b56, a non-Git greenfield folder): unit s3 created BrokerServer.main in the plan worktree, and
the guard - whose baseline was that working copy - refused s5's PLANNED MainApp.main four times (UNREQUESTED_ARCHITECTURAL_SURFACE, baseline
BrokerServer.java) until the run stopped. ``test_the_live3_shape_*`` replays that sequence through the REAL controller, workflow, run coordinator,
greenfield bootstrap and attempt.py call site (tests/_enforce_unit_harness.py: only the model transport and the toolchain gates are scripted). At
15e9fda (before the fix) it fails with exactly the live refusal; the evidence of that run is kept with the change's proof.
"""
import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List

import _enforce_unit_harness as harness
import pytest

from kriya.workflow.plan_schema import EngineeringPlan

GOAL = ("Build a small Java 17 Maven application: an embedded message broker and a protocol parser, wired with Spring XML. "
        "Include a JUnit test that proves the parser round trip, and make the application runnable.")
POM = "pom.xml"
BROKER = "src/main/java/com/example/BrokerServer.java"
MAIN_APP = "src/main/java/com/example/MainApp.java"
BROKER_TEST = "src/test/java/com/example/BrokerServerTest.java"


def _main_class(path: str) -> str:
    name = Path(path).stem
    return f"package com.example;\n\npublic class {name} {{\n    public static void main(String[] args) {{\n        System.out.println(\"{name}\");\n    }}\n}}\n"


def _unit(sid: str, path: str, depends: tuple = ()) -> Dict[str, Any]:
    return {"id": sid, "description": f"Create {path}", "execution_method": "model", "planned_files": [{"path": path, "action": "create"}],
            "depends_on": list(depends), "provides": [f"p_{sid}"], "requires": [f"p_{d}" for d in depends], "relevant_global_invariant_ids": ["gi1"],
            "verification": [{"type": "tool", "tool_name": "compile", "description": "compile"}]}


def _plan(*units: Dict[str, Any]) -> EngineeringPlan:
    return EngineeringPlan.model_validate({"plan_id": "p", "kind": "task", "global_invariants": [{"id": "gi1", "statement": "Java 17"}],
                                           "acceptance_criteria": [], "subtasks": list(units)})


LIVE3_PLAN = (_unit("s1", POM), _unit("s3", BROKER, ("s1",)), _unit("s5", MAIN_APP, ("s3",)))
LIVE3_UNITS = {"s1": (POM, "<project/>\n"), "s3": (BROKER, _main_class(BROKER)), "s5": (MAIN_APP, _main_class(MAIN_APP))}


class GuardSpy:
    """Wraps the real guard at its attempt.py call site and records what each call saw: the path it was handed, whether a run was active there, the
    run-start baseline that path resolves to (None = UNKNOWN), and the violations it returned."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def install(self, monkeypatch) -> None:
        import kriya.workflow.attempt as attempt
        from kriya.workflow import file_resolution

        real = file_resolution.find_unrequested_architectural_surfaces

        def spy(workspace_path, original_contents, final_contents, goal):
            from kriya.control import run_coordinator
            from kriya.control.run_coordinator import current_run_context

            # (getattr: the same replay runs unchanged on the pre-fix tree, which has no run-start baseline to report)
            run_entrypoint_baseline = getattr(run_coordinator, "run_entrypoint_baseline", lambda _path: "NOT-IN-THIS-TREE")
            violations = real(workspace_path, original_contents, final_contents, goal)
            on_disk = sorted(str(p.relative_to(workspace_path)) for p in Path(workspace_path).rglob("*.java") if ".kriya" not in p.relative_to(workspace_path).parts)
            self.calls.append({"path": workspace_path, "files": sorted(final_contents), "run_active": current_run_context() is not None,
                               "baseline": run_entrypoint_baseline(workspace_path), "violations": violations, "java_on_disk": on_disk})
            return violations

        monkeypatch.setattr(attempt, "find_unrequested_architectural_surfaces", spy)

    def for_file(self, path: str) -> List[Dict[str, Any]]:
        return [call for call in self.calls if path in call["files"]]


def _empty_non_git(workspace: Path) -> None:
    (workspace / "README.md").unlink()     # the harness seeds a README; live-3's folder held nothing


def _records(workspace: Path) -> List[Dict[str, Any]]:
    from kriya.control.persistence import scan_run_records

    return [record.to_dict() for record in scan_run_records(str(workspace)).records]


def _surface_refusals(run: harness.Run, path: str) -> List[Dict[str, Any]]:
    return [o for o in run.gate_outcomes if o.get("type") == "unrequested_architectural_surface" and path in (o.get("likely_files") or [])]


def _status(run: harness.Run) -> str:
    legacy = run.result.legacy_result
    return f"status={legacy.get('status')!r} failure_category={legacy.get('failure_category')!r} error={str(legacy.get('error'))[:300]!r}"


# --- the live-3 replay ---------------------------------------------------------------------------------------------------------------------------------

@pytest.mark.usefixtures("requirements_closed", "complete_change_approved")
def test_the_live3_shape_a_greenfield_plan_unit_main_never_becomes_the_baseline_that_refuses_the_planned_main_app(tmp_path, monkeypatch):
    spy = GuardSpy()
    spy.install(monkeypatch)
    run = harness.run_enforce(tmp_path, plan=_plan(*LIVE3_PLAN), units=LIVE3_UNITS, goal=GOAL, init_git=False, on_workspace=_empty_non_git)

    # live-3's refusal, if the defect were back: s5's MainApp.main refused with BrokerServer.java (s3's own output) as the "user" baseline
    assert _surface_refusals(run, MAIN_APP) == [], [o.get("output") for o in _surface_refusals(run, MAIN_APP)]
    assert run.result.legacy_result["status"] == "success", _status(run)
    assert (run.workspace / BROKER).read_text() == _main_class(BROKER) and (run.workspace / MAIN_APP).read_text() == _main_class(MAIN_APP)
    # what the guard actually saw at s5: a candidate workspace of the active run whose run-start baseline is EMPTY - with s3's main present in it
    s5 = spy.for_file(MAIN_APP)
    assert s5 and all(call["run_active"] and call["baseline"] == () and call["violations"] == [] for call in s5), s5
    assert all(BROKER in call["java_on_disk"] for call in s5), s5     # s3's BrokerServer.main IS in the tree the guard judged s5 in
    # the one run record: a CAPTURED empty baseline of a non-Git folder, bound to that run and workspace; the bootstrap ran after it
    (record,) = _records(run.workspace)
    baseline = record["architectural_baseline"]
    assert record["schema_version"] == 4 and baseline["status"] == "CAPTURED" and baseline["origin"] == "non_git_empty_run_start"
    assert baseline["entrypoints"] == [] and baseline["captured_by_run"] == record["run_id"] and baseline["workspace_identity"] == record["workspace_identity"]
    assert record["base_source_revision"] is None and (run.workspace / ".git").is_dir()


# --- negative controls through the same real path -------------------------------------------------------------------------------------------------------

def _refused_second_main(tmp_path, monkeypatch, **kwargs) -> harness.Run:
    spy = GuardSpy()
    spy.install(monkeypatch)
    run = harness.run_enforce(tmp_path, plan=_plan(_unit("s5", MAIN_APP)), units={"s5": (MAIN_APP, _main_class(MAIN_APP))}, goal=GOAL, **kwargs)
    refusals = _surface_refusals(run, MAIN_APP)
    assert refusals, _status(run)
    assert not (run.workspace / MAIN_APP).exists() and not any(MAIN_APP in files for _unit_id, files, _reason in run.approvals)
    assert all(call["violations"] and call["violations"][0]["rule"] == "SECOND_ENTRYPOINT" for call in spy.for_file(MAIN_APP))
    return run


def test_a_committed_user_entrypoint_still_refuses_an_unrequested_second_main(tmp_path, monkeypatch):
    app = "src/main/java/com/acme/App.java"
    run = _refused_second_main(tmp_path, monkeypatch, base_files={app: _main_class(app).replace("com.example", "com.acme")})
    (record,) = _records(run.workspace)
    assert record["architectural_baseline"]["origin"] == "git_run_start"
    assert [entry["path"] for entry in record["architectural_baseline"]["entrypoints"]] == [app]


def test_an_uncommitted_user_entrypoint_present_at_run_start_is_protected(tmp_path, monkeypatch):
    app = "src/main/java/com/acme/App.java"

    def untracked_app(workspace: Path) -> None:
        (workspace / app).parent.mkdir(parents=True)
        (workspace / app).write_text(_main_class(app).replace("com.example", "com.acme"))     # never committed, never staged

    run = _refused_second_main(tmp_path, monkeypatch, on_workspace=untracked_app)
    (record,) = _records(run.workspace)
    assert [entry["path"] for entry in record["architectural_baseline"]["entrypoints"]] == [app]
    assert subprocess.run(["git", "ls-files", app], cwd=run.workspace, capture_output=True, text=True).stdout == ""


def test_an_unrequested_test_source_main_is_refused_even_in_a_greenfield(tmp_path, monkeypatch):
    spy = GuardSpy()
    spy.install(monkeypatch)
    requests: List[str] = []

    def test_main(request: str) -> str:      # the scripted Developer reads the request it answers: a retry carries the refusal it must fix
        requests.append(request)
        return _main_class(BROKER_TEST)

    run = harness.run_enforce(tmp_path, plan=_plan(_unit("s1", POM), _unit("s3", BROKER_TEST, ("s1",))),
                              units={"s1": (POM, "<project/>\n"), "s3": (BROKER_TEST, test_main)}, goal=GOAL, init_git=False,
                              on_workspace=_empty_non_git)
    assert _surface_refusals(run, BROKER_TEST), _status(run)
    assert all(call["baseline"] == () and [v["rule"] for v in call["violations"]] == ["TEST_SOURCE_ENTRYPOINT"] for call in spy.for_file(BROKER_TEST))
    assert not (run.workspace / BROKER_TEST).exists()
    # what the model is actually shown on the retry (MEASURED): the guard's violation list as authoritative validator evidence, naming the rule
    retries = [text for text in requests if "'rule': 'TEST_SOURCE_ENTRYPOINT'" in text]
    assert retries, f"{len(requests)} Developer request(s), none carried the refusal"
    assert all("SECOND_ENTRYPOINT" not in text and "'baseline_entrypoints': []" in text for text in retries)


def test_an_application_entrypoint_request_does_not_authorize_a_test_main(tmp_path, monkeypatch):
    spy = GuardSpy()
    spy.install(monkeypatch)
    run = harness.run_enforce(tmp_path, plan=_plan(_unit("s3", BROKER_TEST)), units={"s3": (BROKER_TEST, _main_class(BROKER_TEST))},
                              goal="Add a new entrypoint BrokerServer for the broker. " + GOAL, init_git=False, on_workspace=_empty_non_git)
    assert _surface_refusals(run, BROKER_TEST), _status(run)


@pytest.mark.usefixtures("requirements_closed", "complete_change_approved")
def test_an_explicitly_requested_test_entrypoint_goes_through_the_normal_scoped_approval(tmp_path, monkeypatch):
    spy = GuardSpy()
    spy.install(monkeypatch)
    run = harness.run_enforce(tmp_path, plan=_plan(_unit("s1", POM), _unit("s3", BROKER_TEST, ("s1",))),
                              units={"s1": (POM, "<project/>\n"), "s3": (BROKER_TEST, _main_class(BROKER_TEST))},
                              goal="Add a test class with a main method, BrokerServerTest, that starts the broker. " + GOAL, init_git=False, on_workspace=_empty_non_git)
    assert _surface_refusals(run, BROKER_TEST) == [] and run.result.legacy_result["status"] == "success", _status(run)
    assert any(BROKER_TEST in files for _unit_id, files, _reason in run.approvals), run.approvals     # the person still approved the scoped write
    assert (run.workspace / BROKER_TEST).read_text() == _main_class(BROKER_TEST)


def test_an_out_of_scope_write_is_still_refused_by_the_existing_scope_gate(tmp_path, monkeypatch):
    """The baseline change widens nothing: a greenfield unit planned for MainApp.java that also writes an unplanned Launcher.java main is refused, and
    neither file reaches the workspace."""
    launcher = "src/main/java/com/example/Launcher.java"
    run = harness.run_enforce(tmp_path, plan=_plan(_unit("s5", MAIN_APP)), init_git=False, on_workspace=_empty_non_git, goal=GOAL,
                              units={"s5": {MAIN_APP: _main_class(MAIN_APP), launcher: _main_class(launcher)}})
    assert not (run.workspace / launcher).exists(), _status(run)
    assert not any(launcher in files for _unit_id, files, _reason in run.approvals)


# --- the same-run milestone, the resume and the fail-closed answers, through the real run coordinator -----------------------------------------------------

def test_a_committed_milestone_main_of_the_same_run_is_not_the_baseline_of_the_next_milestone(tmp_path):
    """run_milestones is ONE coordinated run: M1 really commits BrokerServer.main into the operator workspace (the strongest case - in enforce the
    earlier unit's output stays in the plan sandbox); the guard of M2, called at that moment, still sees the run-start baseline (empty)."""
    import _milestone_proof_harness as mh

    from kriya.workflow.file_resolution import find_unrequested_architectural_surfaces

    seen: Dict[str, Any] = {}

    class Engine(mh.FakeEngine):
        async def run_generation_workflow(self, goal, workspace_path, milestone_index=None, **kwargs):
            if milestone_index == 2:
                from kriya.control.run_coordinator import run_entrypoint_baseline
                seen["broker_on_disk"] = (Path(workspace_path) / BROKER).is_file()
                seen["baseline"] = run_entrypoint_baseline(workspace_path)
                seen["main_app"] = find_unrequested_architectural_surfaces(workspace_path, {}, {MAIN_APP: _main_class(MAIN_APP)}, GOAL)
                seen["test_main"] = find_unrequested_architectural_surfaces(workspace_path, {}, {BROKER_TEST: _main_class(BROKER_TEST)}, GOAL)
            return await super().run_generation_workflow(goal, workspace_path, milestone_index, **kwargs)

    outputs = {"M1": {BROKER: _main_class(BROKER).encode()}, "M2": {MAIN_APP: _main_class(MAIN_APP).encode()}}
    workspace = mh._workspace(tmp_path)
    for args in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "T"], ["commit", "-q", "--allow-empty", "-m", "seed"]):
        subprocess.run(["git", *args], cwd=workspace, check=True)
    result, _state = mh._run(workspace, mh.CHAIN, Engine(mh.CHAIN, outputs))
    assert result["status"] == "success"
    assert seen["broker_on_disk"] is True and seen["baseline"] == ()
    assert seen["main_app"] == []
    assert [v["rule"] for v in seen["test_main"]] == ["TEST_SOURCE_ENTRYPOINT"]
    records = _records(workspace)
    assert len(records) == 1 and records[0]["architectural_baseline"]["entrypoints"] == []


def _git_repo(path: Path, files: Dict[str, str]) -> Path:
    path.mkdir(parents=True)
    for args in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "T"]):
        subprocess.run(["git", *args], cwd=path, check=True)
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "base", "--allow-empty"], cwd=path, check=True)
    return Path(os.path.realpath(path))


APP = "src/main/java/com/acme/App.java"
LATER = "src/main/java/com/acme/Later.java"


def _first_run(workspace: Path) -> str:
    """A run that starts the logical run (its baseline: App.java) and leaves the work ledger a resume continues."""
    from kriya.control.run_coordinator import begin_mutating_run, open_work_ledger, run_entrypoint_baseline

    with begin_mutating_run(str(workspace)) as context:
        assert open_work_ledger() is None
        assert run_entrypoint_baseline(str(workspace)) == (APP,)
        return context.run_id


def _commit_later_main(workspace: Path) -> None:
    """What the logical run itself left in the workspace before the resume (a committed milestone): a second main the resumed run must NOT see as the user's."""
    (workspace / LATER).write_text(_main_class(LATER).replace("com.example", "com.acme"))
    subprocess.run(["git", "add", LATER], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-qm", "earlier unit"], cwd=workspace, check=True)


def test_a_resume_adopts_the_original_run_start_baseline_and_never_recomputes_it(tmp_path):
    from kriya.control.persistence import load_run_record
    from kriya.control.run_coordinator import begin_mutating_run, resume_work_ledger, run_entrypoint_baseline
    from kriya.workflow.file_resolution import find_unrequested_architectural_surfaces

    workspace = _git_repo(tmp_path / "ws", {APP: _main_class(APP).replace("com.example", "com.acme")})
    first = _first_run(workspace)
    _commit_later_main(workspace)
    with begin_mutating_run(str(workspace)) as context:
        assert run_entrypoint_baseline(str(workspace)) == (APP, LATER)          # the fresh capture of the resumed workspace: never kept for a resume
        assert resume_work_ledger(None, parent_found=False) is None
        assert run_entrypoint_baseline(str(workspace)) == (APP,)                 # the logical run's own
        violations = find_unrequested_architectural_surfaces(str(workspace), {}, {MAIN_APP: _main_class(MAIN_APP)}, GOAL)
        assert [v["baseline_entrypoints"] for v in violations] == [[APP]]
        assert resume_work_ledger(None, parent_found=False) is None             # asked again (the direct path asks twice): unchanged
        assert run_entrypoint_baseline(str(workspace)) == (APP,)
        second = context.run_id
    resumed = load_run_record(str(workspace), second).architectural_baseline
    original = load_run_record(str(workspace), first).architectural_baseline
    assert resumed["status"] == "ADOPTED" and resumed["adopted_from_run"] == first == resumed["captured_by_run"] and resumed["adopted_by_run"] == second
    assert {k: v for k, v in resumed.items() if k not in ("seal", "status", "adopted_from_run", "adopted_by_run", "replaced")} == {
        k: v for k, v in original.items() if k not in ("seal", "status")}


@pytest.mark.parametrize("damage", ["schema3", "unknown", "tampered", "other_workspace"])
def test_a_resume_whose_original_baseline_cannot_be_verified_is_unknown_and_the_guard_stays_strict(tmp_path, damage):
    from kriya.control import persistence
    from kriya.control.run_coordinator import begin_mutating_run, resume_work_ledger, run_entrypoint_baseline
    from kriya.control.run_record import RunRecord
    from kriya.workflow.file_resolution import find_unrequested_architectural_surfaces

    workspace = _git_repo(tmp_path / "ws", {APP: _main_class(APP).replace("com.example", "com.acme")})
    first = _first_run(workspace)
    path = persistence.run_record_path(str(workspace), first)
    payload = json.loads(Path(path).read_text())
    if damage == "schema3":
        payload.pop("architectural_baseline")
        payload["schema_version"] = 3
    elif damage == "unknown":
        payload["architectural_baseline"] = {**payload["architectural_baseline"], "status": "UNKNOWN"}
    elif damage == "tampered":
        payload["architectural_baseline"]["entrypoints"] = []
    else:
        payload["architectural_baseline"]["workspace_identity"] = "another-project"
    Path(path).write_text(json.dumps(payload))
    if damage == "schema3":
        assert RunRecord.from_dict(payload).architectural_baseline is None     # an old record loads: UNKNOWN, never empty
    _commit_later_main(workspace)
    with begin_mutating_run(str(workspace)) as context:
        assert resume_work_ledger(None, parent_found=False) is None
        assert run_entrypoint_baseline(str(workspace)) is None                   # UNKNOWN - never the original's, never empty, never the fresh capture
        violations = find_unrequested_architectural_surfaces(str(workspace), {}, {MAIN_APP: _main_class(MAIN_APP)}, GOAL)
        assert [v["baseline_entrypoints"] for v in violations] == [[APP, LATER]]   # the strict working-copy answer
        assert context._lease.record.architectural_baseline["status"] == "UNKNOWN"


def test_an_unreadable_earlier_run_record_refuses_the_next_run_before_any_baseline_is_consulted(tmp_path):
    """Stronger than UNKNOWN: the existing commit-state gate refuses every new run while an earlier run record cannot be read (it may hide a partial commit)."""
    from kriya.control import persistence
    from kriya.control.commit_state import UncertainWorkspaceStateError
    from kriya.control.run_coordinator import begin_mutating_run

    workspace = _git_repo(tmp_path / "ws", {APP: _main_class(APP).replace("com.example", "com.acme")})
    Path(persistence.run_record_path(str(workspace), _first_run(workspace))).write_text("{ not json")
    with pytest.raises(UncertainWorkspaceStateError):
        with begin_mutating_run(str(workspace)):
            pass


def test_a_refused_resume_records_an_unknown_baseline(tmp_path):
    from kriya.control.run_coordinator import begin_mutating_run, resume_work_ledger, run_entrypoint_baseline

    workspace = _git_repo(tmp_path / "ws", {APP: _main_class(APP).replace("com.example", "com.acme")})
    with begin_mutating_run(str(workspace)) as context:                          # no earlier run: no ledger to continue
        assert resume_work_ledger(None, parent_found=False) is not None
        assert run_entrypoint_baseline(str(workspace)) is None
        assert context._lease.record.architectural_baseline["reason"] == "ARCHITECTURAL_BASELINE_RESUME_REFUSED"


def test_the_baseline_answers_only_for_the_run_s_own_places_and_only_while_it_is_active(tmp_path):
    from kriya.control.run_coordinator import begin_mutating_run, run_entrypoint_baseline

    workspace = _git_repo(tmp_path / "ws", {APP: _main_class(APP).replace("com.example", "com.acme")})
    other = _git_repo(tmp_path / "other", {"README.md": "x\n"})
    managed = workspace / ".kriya" / "worktrees" / "candidate-x"
    managed.mkdir(parents=True)
    assert run_entrypoint_baseline(str(workspace)) is None                       # no run
    with begin_mutating_run(str(workspace)) as context:
        assert run_entrypoint_baseline(str(workspace)) == (APP,)
        assert run_entrypoint_baseline(str(managed)) == (APP,)                   # a Kriya-managed worktree of this run's workspace
        assert run_entrypoint_baseline(str(other)) is None                       # another project: never this run's baseline
        record = context._lease.record
        context._lease.record = replace(record, architectural_baseline={**record.architectural_baseline, "workspace_identity": "x"})
        assert run_entrypoint_baseline(str(workspace)) is None                   # a baseline of another workspace is refused
        context._lease.record = record
        context._lease.baseline_withdrawn = True
        assert run_entrypoint_baseline(str(workspace)) is None                   # a replacement that could not be persisted: UNKNOWN for the rest of the run
    assert run_entrypoint_baseline(str(workspace)) is None


def test_a_capture_that_cannot_read_the_workspace_is_unknown_never_empty(tmp_path, monkeypatch):
    from kriya.control.run_coordinator import begin_mutating_run, run_entrypoint_baseline
    from kriya.repository import bound_tree

    workspace = _git_repo(tmp_path / "ws", {APP: _main_class(APP).replace("com.example", "com.acme")})

    def unreadable(root):
        raise bound_tree.BoundTreeError(bound_tree.BOUND_TREE_UNAVAILABLE, "listing failed")

    monkeypatch.setattr(bound_tree, "bound_tree_paths", unreadable)
    with begin_mutating_run(str(workspace)) as context:
        baseline = context._lease.record.architectural_baseline
        assert baseline["status"] == "UNKNOWN" and baseline["reason"] == "ARCHITECTURAL_BASELINE_CAPTURE_FAILED:BOUND_TREE_UNAVAILABLE"
        assert run_entrypoint_baseline(str(workspace)) is None


def test_a_populated_non_git_folder_is_unknown_and_still_refused_by_the_bootstrap_exactly_as_before(tmp_path):
    from kriya.control.run_coordinator import begin_mutating_run, run_entrypoint_baseline

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "README.md").write_text("x\n")
    with begin_mutating_run(str(workspace)) as context:
        assert context._lease.record.architectural_baseline["reason"] == "ARCHITECTURAL_BASELINE_CAPTURE_FAILED:BOUND_TREE_NON_GIT_WORKSPACE_NOT_EMPTY"
        assert run_entrypoint_baseline(str(workspace)) is None
    assert not (workspace / ".git").exists()                                    # the capture refuses nothing and writes nothing


def test_the_capture_reads_each_java_member_once_and_binds_entrypoints_to_the_same_bytes(tmp_path, monkeypatch):
    import builtins

    from kriya.repository.bound_tree import capture_entrypoint_baseline
    from kriya.repository.snapshot import raw_digest

    workspace = _git_repo(tmp_path / "ws", {APP: _main_class(APP), "src/main/java/com/acme/Util.java": "class Util {}\n", "README.md": "r\n"})
    (workspace / "src/main/java/com/acme/Staged.java").write_text(_main_class("src/main/java/com/acme/Staged.java"))
    subprocess.run(["git", "add", "src/main/java/com/acme/Staged.java"], cwd=workspace, check=True)
    (workspace / ".gitignore").write_text("ignored/\n")
    (workspace / "ignored").mkdir()
    (workspace / "ignored/Gen.java").write_text(_main_class("ignored/Gen.java"))
    opened: List[str] = []
    real_open = builtins.open

    def counting_open(file, *args, **kwargs):
        if str(file).endswith(".java"):
            opened.append(os.path.relpath(str(file), workspace))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    captured = capture_entrypoint_baseline(str(workspace), base_tree_hash="t")
    monkeypatch.setattr(builtins, "open", real_open)
    assert sorted(opened) == sorted([APP, "src/main/java/com/acme/Staged.java", "src/main/java/com/acme/Util.java"])   # once each; the ignored file never
    assert captured.entrypoints == ((APP, raw_digest((workspace / APP).read_bytes())),
                                    ("src/main/java/com/acme/Staged.java", raw_digest((workspace / "src/main/java/com/acme/Staged.java").read_bytes())))
    assert captured.java_files == 3
    again = capture_entrypoint_baseline(str(workspace), base_tree_hash="t")
    assert again == captured
    (workspace / "src/main/java/com/acme/Util.java").write_text("class Util { int x; }\n")
    assert capture_entrypoint_baseline(str(workspace), base_tree_hash="t").content_identity != captured.content_identity


def test_the_request_detectors_are_narrow():
    from kriya.workflow.file_resolution import (
        _goal_explicitly_requests_new_entrypoint,
        _goal_explicitly_requests_test_entrypoint,
        _is_java_test_source,
    )

    for goal in ("Add a main() method to the AppTest test class", "Create a test entrypoint", "Add a test class with a main method",
                 "add a main method in src/test for the harness", "Write BrokerServerTest with its own main(String[] args)"):
        assert _goal_explicitly_requests_test_entrypoint(goal), goal
    for goal in (GOAL, "Add a new main class and tests", "Add an entrypoint to test the broker", "Add a test class for the entrypoint",
                 "Add an application entrypoint for testing", "Add a new entrypoint BrokerServer for the broker"):
        assert not _goal_explicitly_requests_test_entrypoint(goal), goal
    assert not _goal_explicitly_requests_new_entrypoint(GOAL)
    assert _is_java_test_source("src/AppTest.java") and _is_java_test_source("src/test/java/x/Harness.java") and _is_java_test_source("mod/src/test/java/H.java")
    assert not _is_java_test_source(MAIN_APP) and not _is_java_test_source("src/main/java/test/Foo.java")


def test_the_run_record_baseline_is_replaced_at_most_once_and_never_annotated(tmp_path):
    from kriya.control.run_record import (
        IllegalRunTransitionError,
        RunRecord,
        sealed_architectural_baseline,
        unknown_architectural_baseline,
    )

    captured = sealed_architectural_baseline({"schema": 1, "status": "CAPTURED", "origin": "git_run_start", "captured_by_run": "r1", "workspace_identity": "w",
                                              "entrypoints": [], "java_files": 0, "content_identity": "sha256:x"})
    record = RunRecord.new("r2", "w", None, None, architectural_baseline=captured)
    with pytest.raises(IllegalRunTransitionError):
        record.annotate(architectural_baseline=None)
    with pytest.raises(IllegalRunTransitionError):
        record.replace_architectural_baseline(captured)                            # a capture is never a replacement
    with pytest.raises(IllegalRunTransitionError):
        record.replace_architectural_baseline({**captured, "status": "ADOPTED", "adopted_from_run": "r1"})   # unsealed
    unknown = record.replace_architectural_baseline(unknown_architectural_baseline("r2", "w", "X"))
    with pytest.raises(IllegalRunTransitionError):
        unknown.replace_architectural_baseline(unknown_architectural_baseline("r2", "w", "Y"))
    assert RunRecord.from_dict(unknown.to_dict()) == unknown
    with pytest.raises(Exception):
        RunRecord.from_dict({**record.to_dict(), "schema_version": 3})           # a schema-3 record never carries one

