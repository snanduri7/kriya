"""AGENTIC-CORE D3: a self-correction write is part of the candidate.

The bounded self-correction loop (kriya/workflow/self_correction.py) writes the sandbox through its own
AuthorizedFileWriter and authorizes the path on the verification tree binding, but it never told candidate authority:
``state.candidate_digests`` (the bytes the staged writer recorded), ``state.all_files_written`` (the terminal batch) and
the commit base (``state.all_original_raw``) stayed as the transaction left them. The run is the REAL direct workflow
(the Developer scripted at LLMClient._request_once, the loop's model at LLMClient.complete_with_tools, the toolchain gates
stubbed), so every write is made by Kriya's own code paths.
"""
import asyncio
import contextlib
import json
import re
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from _protocol_responses import as_requested

from kriya.cli import _dispatch_generation
from kriya.config import AppConfig
from kriya.core import model_runtime
from kriya.core.kernel import Kernel
from kriya.core.llm import LLMClient
from kriya.workflow.plan_schema import EngineeringPlan, ExecutionMethod, FileAction, PlannedFile, Subtask
from kriya.workflow.plan_validation import PlanValidationResult
from kriya.workflow.state import GenerationState
from kriya.workflow.triage import ChangeKind
from kriya.workflow.workflow import WorkflowEngine

A, B = "pkg/a.py", "pkg/b.py"
BASE = {"pkg/__init__.py": "", A: "def a():\n    return 1\n", B: "def b():\n    return 2\n"}
GOAL = "Make a() return 10 and b() return 20 in pkg/a.py and pkg/b.py."
B_BROKEN_OUTPUT = f'  File "{B}", line 2\n    return 20 +\n               ^\nSyntaxError: invalid syntax\n'
RED = {"success": False, "output": B_BROKEN_OUTPUT}
GREEN = {"success": True, "output": "ok"}


def _git(workspace, *args):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=workspace, check=True,
                   capture_output=True)


def _config(tmp_path, enforce=False):
    cfg = AppConfig()
    cfg.workflow_controller.enabled, cfg.workflow_controller.mode = (True, "enforce") if enforce else (False, "shadow")
    cfg.llm.model = "dev-model"
    cfg.llm.context_window = 32768
    cfg.llm.extra_body = {}
    cfg.llm_chain = []
    cfg.autonomy.mode = "guardrails"
    cfg.autonomy.run_verification_enabled = False
    cfg.autonomy.spec_compliance_enabled = False
    cfg.autonomy.self_correction_loop_enabled = True
    cfg.autonomy.self_correction_loop_max_turns = 2
    cfg.autonomy.developer_edit_repair_turns = 2                       # the Run 9 configuration (SO-4 + D3 on, direct mode)
    cfg.paths.skills = str(tmp_path / "skills")
    cfg.paths.memory = str(tmp_path / "memory")
    cfg.logging.file_enabled = False
    cfg.logging.run_file_enabled = False
    return cfg


def _call(name, **arguments):
    return {"id": f"call-{name}", "name": name, "arguments": arguments}


def _run(tmp_path, developer, loop_turns, compiles, on_turn=None, gate_bytes=None, enforce=False, base=None, goal=GOAL,
         absent=(), plan=None):
    """``developer``: per path, the answers in order (the last repeats). ``loop_turns``: the self-correction model's
    tool-call lists in order (an empty list ends the loop). ``compiles``: the compile gate's results in order, the
    loop's own recompile included (the last repeats). ``on_turn(messages)`` runs before each loop turn is answered.
    ``gate_bytes`` (a list) receives, per compile check, the sandbox bytes of every BASE file the gate judged. ``base``
    (default BASE) is the repository; its non-empty files are the planned files, in order. ``absent``: planned files
    that are not in the repository (planned creations)."""
    base = BASE if base is None else base
    files = [rel for rel, text in base.items() if text]
    model_runtime.clear_model_runtime_cache()
    cfg = _config(tmp_path, enforce)
    workspace = tmp_path / "ws"
    for rel, text in base.items():
        if rel in absent:
            continue
        (workspace / rel).parent.mkdir(parents=True, exist_ok=True)
        (workspace / rel).write_text(text)
    _git(workspace, "init", "-q")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-qm", "base")
    answers = {path: list(items) for path, items in developer.items()}
    turns = list(loop_turns)
    results = list(compiles)
    events, requests = [], []
    real_record = GenerationState.record_event

    async def transport(llm, client, model, system_prompt, user_prompt, *args, **kwargs):
        del llm, client, model, args, kwargs
        first = (system_prompt or "").splitlines()[0] if system_prompt else ""
        if "File List Planner" in first:
            content = json.dumps({"files": files})
        elif "Developer Agent" in first:
            path = re.search(r'path="([^"]+)"', system_prompt).group(1)
            requests.append(path)
            script = answers[path]
            content = as_requested(script.pop(0) if len(script) > 1 else script[0], system_prompt, path)
        else:
            content = "Review: Approved"
        tokens = len(((system_prompt or "") + (user_prompt or "")).encode("utf-8")) * 2 // 7
        return {"content": content, "reasoning_chars": 0, "prompt_tokens": tokens, "completion_tokens": 5,
                "finish_reason": "stop", "provider_metadata": {}}

    async def complete_with_tools(self, messages, tools, **kwargs):
        del self, tools, kwargs
        if on_turn is not None:
            on_turn(messages)
        return {"content": "", "tool_calls": turns.pop(0) if turns else []}

    def record_spy(state, event):
        events.append(event)
        return real_record(state, event)

    def compile_check(validator, *_args, **_kwargs):
        if gate_bytes is not None:
            gate_bytes.append({rel: (Path(validator.workspace_path) / rel).read_bytes() for rel in base if rel not in absent})
        return dict(results.pop(0) if len(results) > 1 else results[0])

    engine = WorkflowEngine(Kernel(config=cfg), LLMClient(cfg))
    with contextlib.ExitStack() as stack:
        if enforce:                                                    # ONE planned unit over both files (the B1 shape)
            for patcher in _one_unit_plan(files, absent, plan):
                stack.enter_context(patcher)
        return _execute(engine, cfg, enforce, transport, complete_with_tools, record_spy, compile_check,
                        workspace, events, requests, files, goal)


def _one_unit_plan(files=(A, B), absent=(), plan=None):
    """The enforce route's Planner + validation stubbed to ``plan`` (default: ONE unit over ``files``)."""
    plan = plan or EngineeringPlan(plan_id="one-unit", kind=ChangeKind.TASK, subtasks=[Subtask(
        id="s1", description="Edit a and b", execution_method=ExecutionMethod.MODEL,
        planned_files=[PlannedFile(path=path, action=FileAction.CREATE if path in absent else FileAction.MODIFY)
                       for path in files])])
    return (patch("kriya.workflow.workflow_controller.parse_planner_structured_output", return_value=(MagicMock(), None)),
            patch("kriya.workflow.workflow_controller.build_engineering_plan_from_planner_output", return_value=plan),
            patch("kriya.workflow.workflow_controller.validate_plan",
                  new=AsyncMock(return_value=PlanValidationResult(valid=True))))


def _execute(engine, cfg, enforce, transport, complete_with_tools, record_spy, compile_check, workspace, events, requests,
             files=(A, B), goal=GOAL):
    with patch.object(LLMClient, "_request_once", new=transport), \
         patch.object(LLMClient, "complete_with_tools", new=complete_with_tools), \
         patch.object(GenerationState, "record_event", new=record_spy), \
         patch("kriya.tools.validate.PolymorphicValidator.run_compile_check", new=compile_check), \
         patch("kriya.tools.validate.PolymorphicValidator.run_tests", new=lambda *a, **k: dict(GREEN)):
        common = {"goal": goal, "workspace_path": str(workspace), "approval_callback": AsyncMock(return_value=True)}
        if enforce:                                                    # the CLI's own route into the controller
            result = asyncio.run(_dispatch_generation(engine, cfg, **common))
        else:
            result = asyncio.run(engine.run_generation_workflow(
                **common, predetermined_plan="Edit a and b", predetermined_design="", predetermined_architect_files=list(files)))
    return result, events, requests, workspace


def _patch_a(search, replace):
    return _call("apply_patch", filepath=A, edits=[{"search": search, "replace": replace}])


@pytest.mark.usefixtures("requirements_closed", "complete_change_approved")
def test_an_unresolved_loops_write_to_a_file_the_retry_does_not_rewrite_never_stops_the_next_attempt(tmp_path):
    """Attempt 1 writes a.py and a broken b.py; the loop patches a.py (the wrong file) and the compile still fails.
    Attempt 2 regenerates only b.py. Its pre-compile check must judge the sandbox against what candidate authority
    knows a.py holds - the loop's bytes - not stop the run as a foreign write."""
    result, events, requests, workspace = _run(
        tmp_path,
        developer={A: ["def a():\n    return 10\n"], B: ["def b():\n    return 20 +\n", "FIX ANALYSIS: complete the return.\nFILE CONTENT:\ndef b():\n    return 20\n"]},
        loop_turns=[[_patch_a("return 10", "return 10  # checked"), _call("recompile")], []],
        compiles=[RED, RED, GREEN],
    )
    mismatch = [e for e in events if "WORKTREE_CONTENT_MISMATCH" in (e.message or "")]
    assert not mismatch, mismatch[0].message
    assert result.get("quality_gates_passed") is True, result.get("status")
    assert requests == [A, B, B]                                   # the retry regenerated only b.py
    assert (workspace / A).read_text() == "def a():\n    return 10  # checked\n"
    assert (workspace / B).read_text() == "def b():\n    return 20\n"


def test_a_patched_established_file_joins_the_terminal_batch_and_a_later_foreign_write_is_never_adopted(tmp_path):
    """Enforce: the loop may patch a file an earlier unit established (not in all_files_written). The REAL loop writes
    it; the binder makes it part of the terminal batch with the workspace bytes as its commit base. A write after the
    loop (drift) is a typed stop, never adopted."""
    from types import SimpleNamespace

    from kriya.repository.snapshot import raw_digest
    from kriya.workflow.candidate_transaction import SELF_CORRECTION_BOUND_EVENT, bind_self_correction_writes
    from kriya.workflow.failure import QualityGateFailure
    from kriya.workflow.self_correction import run_self_correction_loop
    from kriya.workflow.workflow import _direct_terminal_writes

    workspace, worktree = tmp_path / "ws", tmp_path / "wt"
    for root in (workspace, worktree):
        root.mkdir()
        (root / "lib.py").write_text("LIB = 1\n")
    (worktree / "app.py").write_text("from lib import LIB\n")
    turns = [[_call("apply_patch", filepath="lib.py", edits=[{"search": "LIB = 1", "replace": "LIB = 2"}]),
              _call("recompile")]]
    llm = SimpleNamespace(complete_with_tools=AsyncMock(side_effect=lambda *a, **k: {"content": "", "tool_calls": turns.pop(0)}))
    validator = SimpleNamespace(tree_binding=None, run_compile_check=lambda *a, **k: dict(GREEN))

    def fresh():
        state = GenerationState()
        state.attempt_number = 1
        state.all_files_written = {"app.py"}
        state.candidate_digests = {"app.py": raw_digest((worktree / "app.py").read_bytes())}
        return state

    result = asyncio.run(run_self_correction_loop(
        llm=llm, worktree_path=str(worktree), validator=validator, files_in_scope=["app.py", "lib.py"],
        writable_files=["app.py", "lib.py"], compile_error_output="NameError", active_code_context=""))
    assert result.resolved and result.written_revisions == {"lib.py": raw_digest(b"LIB = 2\n")}
    ctx = SimpleNamespace(worktree_path=str(worktree), workspace_path=str(workspace))

    state = fresh()
    bind_self_correction_writes(state, ctx, result, "compile")
    assert state.all_files_written == {"app.py", "lib.py"}
    assert state.all_original_raw["lib.py"] == b"LIB = 1\n"                       # commit base = workspace bytes
    assert state.candidate_digests["lib.py"] == raw_digest(b"LIB = 2\n")
    batch = {w.target_path: w for w in _direct_terminal_writes(str(worktree), str(workspace), state)}
    assert str(workspace / "lib.py") in batch                                      # the fix is committed
    [event] = [e for e in state.run_events if e.kind == SELF_CORRECTION_BOUND_EVENT]
    assert event.details["joined_terminal_batch"] == ["lib.py"]

    # drift: something else rewrites lib.py after the loop - a typed stop, nothing adopted
    (worktree / "lib.py").write_text("LIB = 3\n")
    state = fresh()
    with pytest.raises(QualityGateFailure) as stop:
        bind_self_correction_writes(state, ctx, result, "compile")
    assert stop.value.failure.diagnostics["reason_code"] == "WORKTREE_CONTENT_MISMATCH"
    assert state.all_files_written == {"app.py"} and "lib.py" not in state.candidate_digests
