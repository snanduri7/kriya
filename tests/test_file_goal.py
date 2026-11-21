from unittest.mock import AsyncMock, patch

from click.testing import CliRunner

from kriya.cli import main


def test_generate_from_file_goal(tmp_path):
    runner = CliRunner()
    
    # 1. Create a goal file
    goal_file = tmp_path / "goal.txt"
    goal_file.write_text("Build a Spring XML Application with Apache Ignite 2.18")
    
    # 2. Mock workflow engine
    mock_run = AsyncMock(return_value={"files": ["pom.xml"], "quality_gates_passed": True})
    
    with patch("os.getcwd", return_value=str(tmp_path)), \
         patch("kriya.workflow.workflow.WorkflowEngine.run_generation_workflow", new=mock_run):
         
        res = runner.invoke(main, ["generate", "-f", str(goal_file), "-y"])
        
        assert res.exit_code == 0
        assert "Generation Workflow Completed" in res.output
        mock_run.assert_called_once()
        # Verify the goal read from the file was passed to run_generation_workflow
        assert "Apache Ignite 2.18" in mock_run.call_args_list[0][1]["goal"]

def test_generate_from_stdin_goal(tmp_path):
    runner = CliRunner()
    
    mock_run = AsyncMock(return_value={"files": ["pom.xml"], "quality_gates_passed": True})
    
    with patch("os.getcwd", return_value=str(tmp_path)), \
         patch("kriya.workflow.workflow.WorkflowEngine.run_generation_workflow", new=mock_run):
         
        # Simulate stdin input
        res = runner.invoke(main, ["generate", "-y"], input="Build Ignite 2.18 App from Stdin")
        
        assert res.exit_code == 0
        assert "Generation Workflow Completed" in res.output
        mock_run.assert_called_once()
        assert "Stdin" in mock_run.call_args_list[0][1]["goal"]

def test_generate_wires_web_lookup_query_callback(tmp_path):
    """The CLI's pre-send live-lookup confirmation callback must actually be
    wired into run_generation_workflow, not just exist as dead code."""
    runner = CliRunner()
    mock_run = AsyncMock(return_value={"files": ["pom.xml"], "quality_gates_passed": True})

    with patch("os.getcwd", return_value=str(tmp_path)), \
         patch("kriya.workflow.workflow.WorkflowEngine.run_generation_workflow", new=mock_run):
        res = runner.invoke(main, ["generate", "-f", str(_write_goal(tmp_path)), "-y"])

    assert res.exit_code == 0
    callback = mock_run.call_args_list[0][1]["web_lookup_query_callback"]
    assert callable(callback)

def test_on_web_lookup_query_auto_declines_under_yes(tmp_path):
    """Under -y, a live-lookup query must never fire without explicit
    web_lookup_auto_approve - confirmed by extracting the real callback the
    CLI wires in and calling it directly, not just asserting on wiring."""
    runner = CliRunner()
    mock_run = AsyncMock(return_value={"files": ["pom.xml"], "quality_gates_passed": True})

    with patch("os.getcwd", return_value=str(tmp_path)), \
         patch("kriya.workflow.workflow.WorkflowEngine.run_generation_workflow", new=mock_run):
        runner.invoke(main, ["generate", "-f", str(_write_goal(tmp_path)), "-y"])

    callback = mock_run.call_args_list[0][1]["web_lookup_query_callback"]
    assert callback(["org.apache.ignite:ignite-core"], "http://fake-search:8080") is False

def test_on_web_lookup_query_interactive_shows_terms_and_confirms(tmp_path):
    """Interactively (no -y), the exact terms and target URL must be shown
    before the user is asked to approve - not just a generic yes/no."""
    runner = CliRunner()
    mock_run = AsyncMock(return_value={"files": ["pom.xml"], "quality_gates_passed": True})

    with patch("os.getcwd", return_value=str(tmp_path)), \
         patch("kriya.workflow.workflow.WorkflowEngine.run_generation_workflow", new=mock_run):
        runner.invoke(main, ["generate", "-f", str(_write_goal(tmp_path))])

    callback = mock_run.call_args_list[0][1]["web_lookup_query_callback"]
    with patch("click.confirm", return_value=True) as mock_confirm:
        result = callback(["org.apache.ignite:ignite-core"], "http://fake-search:8080")
    assert result is True
    mock_confirm.assert_called_once()

def test_generate_prints_failure_category(tmp_path):
    runner = CliRunner()
    mock_run = AsyncMock(return_value={
        "files": ["app.py"], "quality_gates_passed": False,
        "failure_category": "quality_gates_exhausted",
    })

    with patch("os.getcwd", return_value=str(tmp_path)), \
         patch("kriya.workflow.workflow.WorkflowEngine.run_generation_workflow", new=mock_run):
        res = runner.invoke(main, ["generate", "-f", str(_write_goal(tmp_path)), "-y"])

    assert "Failure category: quality_gates_exhausted" in res.output

def test_fix_prints_failure_category(tmp_path):
    runner = CliRunner()
    mock_run = AsyncMock(return_value={
        "files": ["app.py"], "quality_gates_passed": False,
        "failure_category": "quality_gates_exhausted",
    })

    with patch("os.getcwd", return_value=str(tmp_path)), \
         patch("kriya.workflow.workflow.WorkflowEngine.run_generation_workflow", new=mock_run):
        res = runner.invoke(main, ["fix", "-e", "some compile error", "-y"])

    assert "Failure category: quality_gates_exhausted" in res.output

def _write_goal(tmp_path):
    goal_file = tmp_path / "goal.txt"
    goal_file.write_text("Build a Spring XML Application with Apache Ignite 2.18")
    return goal_file


def test_generate_shows_the_enforce_runs_regression_unattributed_stop_without_a_key_error(tmp_path):
    """B1-RUN4-CLI-STOP-REASON-001 (MEASURED, B1 run 4): an enforce result carries its stop reason in ``terminal_cause`` (kriya/workflow/
    enforce_loop.py), not ``environment_failure``; reading the latter raised KeyError and the CLI replaced the authoritative result with
    ``Workflow error: KeyError: 'environment_failure'``. The run 4 shape must show its category and its reason."""
    reason = ("REGRESSION_UNATTRIBUTED: the full-regression suite's aggregate outcome changed relative to the captured PRE-mutation "
              "baseline (level1=CHANGED_FAILURE)")
    mock_run = AsyncMock(return_value={
        "files": ["maven-resolver-util/src/main/java/org/eclipse/aether/util/ConfigUtilsParser.java"], "quality_gates_passed": False,
        "failure_category": "regression_unattributed", "failure_type": "regression_unattributed",
        "terminal_cause": {"subtask_id": "s2", "failure_category": "regression_unattributed", "reason": reason},
    })
    with patch("os.getcwd", return_value=str(tmp_path)), \
         patch("kriya.workflow.workflow.WorkflowEngine.run_generation_workflow", new=mock_run):
        res = CliRunner().invoke(main, ["generate", "-f", str(_write_goal(tmp_path)), "-y"])

    assert "Failure category: regression_unattributed" in res.output
    assert f"[REGRESSION UNATTRIBUTED] {reason}" in res.output
    assert "KeyError" not in res.output and "Workflow error" not in res.output


def test_generate_names_a_malformed_stop_without_a_reason_instead_of_crashing(tmp_path):
    """A category with neither reason field is a malformed result: said so, never an empty reason and never a KeyError."""
    mock_run = AsyncMock(return_value={"files": ["a.py"], "quality_gates_passed": False, "failure_category": "regression_unattributed"})
    with patch("os.getcwd", return_value=str(tmp_path)), \
         patch("kriya.workflow.workflow.WorkflowEngine.run_generation_workflow", new=mock_run):
        res = CliRunner().invoke(main, ["generate", "-f", str(_write_goal(tmp_path)), "-y"])

    assert "[REGRESSION UNATTRIBUTED] STOP_REASON_MISSING:" in res.output
    assert "KeyError" not in res.output and "Workflow error" not in res.output
