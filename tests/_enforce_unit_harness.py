"""A scripted enforce run through the REAL WorkflowController and workflow: only the model transport and the toolchain gates are stubbed (the LR-R1-P4 reproducer harness,
generalised). Shared by the approval-gate and Greenfield runtime-verification reproducers. ``units`` maps a unit id to the (path, source) its scripted Developer writes."""
import asyncio
import contextlib
import json
import subprocess
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, patch

from _protocol_responses import sentinel

from kriya.config import AppConfig
from kriya.core import model_runtime
from kriya.core.kernel import Kernel
from kriya.core.llm import LLMClient
from kriya.workflow.plan_schema import EngineeringPlan
from kriya.workflow.state import GenerationState
from kriya.workflow.workflow import WorkflowEngine

PASSING = {"success": True, "output": "tests/test_shop.py .\n1 passed in 0.01s"}


class Unoffered:
    """A scripted Developer answer that DELIBERATELY ignores the response protocol the request offers (a misbehaving model). Without this
    wrapper a protocol-faithful run (``run_enforce(protocol_faithful=True)``) records any answer in an outcome the request did not offer as a
    harness error: a reproducer must not pass because its scripted model answered in a form the real request never allowed
    (Stage B run 7: the request offered only an anchored EDIT; the scripted model of the earlier reproducer answered with a whole file)."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer


class Raw:
    """A scripted Developer answer sent VERBATIM - a recorded live completion (several protocol blocks, analysis prose) replayed byte for
    byte instead of being rebuilt by ``sentinel`` (OWNER-RECOVERY-PERMITTED-SCOPE-001: D live-4's recorded s6 recovery answers)."""

    def __init__(self, text: str) -> None:
        self.text = text


def offered_outcomes(system_prompt: str, path: str) -> Optional[set]:
    """The outcomes a structured Developer request offers for ``path`` ({"file", "edit", "no_change"}); None when it is not a structured
    request (nothing to hold a scripted answer to)."""
    if "RESPONSE PROTOCOL" not in (system_prompt or ""):
        return None
    return {name for name, marker in (("file", f'<<<KRIYA:FILE path="{path}">>>'), ("edit", f'<<<KRIYA:EDIT path="{path}">>>'),
                                      ("no_change", f'<<<KRIYA:NO_CHANGE path="{path}">>>')) if marker in system_prompt}


def git(repo, *args):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=repo, check=True, capture_output=True)


@dataclass
class Run:
    workspace: Any
    events: List[Any]
    result: Any
    approvals: List[Tuple[Optional[str], List[str], str]] = field(default_factory=list)   # EVERY approval-callback call: (unit, file paths, reason)
    judge_calls: List[Optional[str]] = field(default_factory=list)                        # units whose run-verification judge was consulted
    executed: List[Any] = field(default_factory=list)                                     # command sequences handed to the runtime executor
    gate_outcomes: List[Any] = field(default_factory=list)                                # every gate outcome recorded on the generation state (what runs.gate_outcomes persists)
    grader_prompts: List[str] = field(default_factory=list)                               # user prompts sent to the run-verification grader (the captured-output evidence it judged)
    builds: List[Any] = field(default_factory=list)                                       # ("compile"|"tests", on_build() result) for every build/test gate execution, in order
    developer_calls: List[Optional[str]] = field(default_factory=list)                    # the unit of EVERY Developer request, in order (a replayed verifier makes none)
    planner_calls: int = 0                                                                # how many times the Planner was asked for the plan
    planner_texts: List[str] = field(default_factory=list)                                # the Planner text each structured-plan parse was handed
    model_calls: List[str] = field(default_factory=list)                                  # the system prompt's first line of EVERY model transport call
    developer_requests: List[Tuple[Optional[str], str, str]] = field(default_factory=list)  # (unit, the file the request was answered for, the system prompt's first line)
    unfaithful_answers: List[str] = field(default_factory=list)                           # protocol_faithful: scripted answers in an outcome the request did not offer


def run_enforce(tmp_path, *, plan: EngineeringPlan, units: Dict[str, Tuple[str, str]], goal: str = "Change the page size", mode: str = "human-in-the-loop",
                answer: Any = True, run_verification: bool = False, judge_reply: Any = None,
                base_files: Optional[Dict[str, str]] = None, app_output: str = "ok\n", callback: Optional[Callable] = None,
                record_steps: bool = False, on_execute: Optional[Callable[[Any], None]] = None, on_build: Optional[Callable[[], Any]] = None,
                run_id: Optional[str] = None, on_workspace: Optional[Callable[[Any], None]] = None, init_git: bool = True,
                on_tests: Optional[Callable[[Any], Dict[str, Any]]] = None, existing_workspace: Any = None,
                execute_kwargs: Optional[Dict[str, Any]] = None, configure: Optional[Callable[[Any], None]] = None,
                protocol_faithful: bool = False, on_run: Optional[Callable[[Any, Any], Optional[Dict[str, Any]]]] = None,
                parse_result: Any = None, bind_engine: Optional[Callable[[Any, Any], None]] = None,
                planner_text: Optional[str] = None, triage_reply: Optional[Callable[[str], str]] = None,
                on_compile: Optional[Callable[[Any, Any], Optional[Dict[str, Any]]]] = None) -> Run:
    """``units``: a source may be a callable (called once per Developer request of that unit; given the request text when it takes a parameter). ``on_tests(validator)``: the tests gate's answer for that
    validator's tree (default: PASSING). ``existing_workspace``: run again in the workspace an earlier call created (a later run of the same work: nothing is
    created or committed), with ``execute_kwargs`` passed to the controller (``resume=True``). ``configure(cfg)``: adjust the run's configuration.
    ``on_run(validator, commands)``: the runtime executor's result for that validator's tree (a failing or hung application); None = the default success.
    ``triage_reply(user_prompt)``: the scripted answer of the attribution triage model (attribution._TRIAGE_SYSTEM_PROMPT); None = the default
    non-JSON answer every unscripted role gets (an unparsable triage answer names nothing)."""
    from kriya.workflow.workflow_controller import WorkflowController

    model_runtime.clear_model_runtime_cache()
    cfg = AppConfig()
    cfg.llm.model = "dev-model"
    cfg.llm.context_window = 32768
    cfg.llm.extra_body = {}
    cfg.llm_chain = []
    cfg.autonomy.mode = mode
    cfg.autonomy.run_verification_enabled = run_verification
    cfg.autonomy.spec_compliance_enabled = False
    cfg.paths.skills = str(tmp_path / "skills")
    cfg.paths.memory = str(tmp_path / "memory")
    cfg.logging.file_enabled = False
    cfg.logging.run_file_enabled = False
    if configure is not None:
        configure(cfg)
    workspace = existing_workspace if existing_workspace is not None else tmp_path / "ws"
    if existing_workspace is None:
        workspace.mkdir(parents=True)
        for name, text in (base_files or {"README.md": "base\n"}).items():
            (workspace / name).parent.mkdir(parents=True, exist_ok=True)
            (workspace / name).write_text(text)
    if init_git and existing_workspace is None:      # W3-3 U4: False leaves the folder as a plain NO_GIT directory (the production admission cases)
        git(workspace, "init", "-q")
        git(workspace, "add", "-A")
        git(workspace, "commit", "-qm", "base")
    if on_workspace is not None:  # the folder exists and is a committed repository; a caller may open a launch session on it
        on_workspace(workspace)

    active: Dict[str, Optional[str]] = {}
    run = Run(workspace=workspace, events=[], result=None)

    async def transport(llm, client, model, system_prompt, user_prompt, *args, **kwargs):
        del llm, client, model, args, kwargs
        first = (system_prompt or "").splitlines()[0] if system_prompt else ""
        run.model_calls.append(first)
        scripted = units.get(active.get("id") or "", ("", ""))
        if isinstance(scripted, dict):      # a unit that owns several files: {path: source}; the request's own text names the one file it is for
            text = (system_prompt or "") + "\n" + (user_prompt or "")
            named = [p for p in scripted if p in (system_prompt or "")] or [p for p in scripted if p in (user_prompt or "")]
            path = named[0] if len(named) == 1 else min(scripted, key=lambda p: text.find(p) if p in text else len(text))
            source = scripted[path]
        else:
            path, source = scripted
        if "File List Planner" in first:
            content = json.dumps({"files": list(scripted) if isinstance(scripted, dict) else [path]})
        elif "Developer Agent" in first:
            run.developer_calls.append(active.get("id"))
            run.developer_requests.append((active.get("id"), path, first))
            if callable(source):                    # a one-parameter source reads the request it answers (system + user prompt)
                import inspect

                text_or_pair = source((system_prompt or "") + "\n" + (user_prompt or "")) if inspect.signature(source).parameters else source()
            else:
                text_or_pair = source
            raw = isinstance(text_or_pair, Raw)
            deliberate = isinstance(text_or_pair, Unoffered)
            if deliberate:
                text_or_pair = text_or_pair.answer
            offered = offered_outcomes(system_prompt or "", path)
            if protocol_faithful and not deliberate and not raw and offered is not None:
                outcome = ("no_change" if text_or_pair is None else "edit" if isinstance(text_or_pair, list)
                           else "another path" if isinstance(text_or_pair, tuple) else "file")
                if outcome not in offered:
                    run.unfaithful_answers.append(f"{path}: scripted answer is {outcome!r} but the request offers only {sorted(offered)}")
            if isinstance(text_or_pair, tuple):     # (another path, content): the scripted model answers for a file it was not asked for
                path, text_or_pair = text_or_pair
            if raw:                                 # a recorded completion, replayed byte for byte
                content = text_or_pair.text
            elif text_or_pair is None:                # the scripted model answers "no change needed" for the file it was asked for
                content = sentinel(path, analysis="no change.", no_change=True)
            elif isinstance(text_or_pair, list):    # [(search, replace), ...]: the scripted model answers with anchored edits, not a whole file
                content = sentinel(path, analysis="edit.", edits=text_or_pair)
            else:
                content = sentinel(path, analysis="edit.", content=text_or_pair)
        elif "Run Verification Judge" in first:
            run.judge_calls.append(active.get("id"))
            reply = judge_reply(active.get("id")) if callable(judge_reply) else judge_reply   # a callable answers per unit (the recorded judge of each)
            content = reply if isinstance(reply, str) else json.dumps(reply or {"should_run": False, "execution_mode": "finite_command", "run_commands": None, "managed_service": None,
                                                 "command_source": "goal_explicit", "input_channel": "none", "success_criteria": "", "reasoning": "none"})
        elif triage_reply is not None and first.startswith("You are triaging a build/test/runtime failure"):
            content = triage_reply(user_prompt or "")
        elif "Run Verification Grader" in first:
            run.grader_prompts.append(user_prompt or "")
            seen = app_output.strip() in (user_prompt or "")       # PASS only on evidence actually present in the captured output it was shown
            content = json.dumps({"passed": seen, "verdict": "PASS" if seen else "FAIL", "reasoning": "scripted grader", "likely_files": []})
        else:
            content = "Review: Approved"
        tokens = len(((system_prompt or "") + (user_prompt or "")).encode()) * 2 // 7
        return {"content": content, "reasoning_chars": 0, "prompt_tokens": tokens, "completion_tokens": 5, "finish_reason": "stop", "provider_metadata": {}}

    real_workflow = WorkflowEngine.run_generation_workflow

    async def run_unit(self, *args, **kwargs):
        active["id"] = kwargs.get("current_subtask_id")
        return await real_workflow(self, *args, **kwargs)

    def default_callback(files, reason):
        run.approvals.append((active.get("id"), [f["filepath"] for f in files], reason))
        return answer

    def run_app(_self, commands, **_kwargs):
        run.executed.append(commands)
        if on_execute is not None:
            on_execute(commands)
        result = {"success": True, "returncode": 0, "output": app_output, "timed_out": False}
        scripted = on_run(_self, commands) if on_run is not None else None      # the application's own outcome for this candidate tree (None = it ran and printed app_output)
        if scripted is not None:
            return scripted
        if record_steps:  # the executor's own per-command record (what ApplicationOutcome reads): argv, exit code, stdout, stderr
            result["steps"] = [{"command": list(c), "exit_code": 0, "stdout": app_output, "stderr": "", "timed_out": False} for c in commands]
        return result

    def compile_gate(validator, *args, **kwargs):
        run.builds.append(("compile", on_build() if on_build is not None else None))
        # ``on_compile(validator, files)``: a check the compile gate runs after a scripted successful mvn compile (None = it passes)
        decided = on_compile(validator, args[0] if args else kwargs.get("files")) if on_compile is not None else None
        return decided if decided is not None else {"success": True, "output": "ok"}

    def test_gate(validator, *_a, **_k):
        run.builds.append(("tests", on_build() if on_build is not None else None))
        return on_tests(validator) if on_tests is not None else PASSING

    real_record = GenerationState.record_event
    real_gate = GenerationState.record_gate_outcome

    def record_gate(state, outcome, *args, **kwargs):
        run.gate_outcomes.append(dict(outcome))
        return real_gate(state, outcome, *args, **kwargs)

    def record(state, event):
        run.events.append(event)
        return real_record(state, event)

    def parse_planner(text):
        run.planner_texts.append(text)
        return parse_result if parse_result is not None else (object(), None)

    engine = WorkflowEngine(Kernel(config=cfg), LLMClient(cfg))
    # ``planner_text``: the Planner answers with this exact structured-plan TEXT and the REAL parse/build/hash path runs (identity-faithful:
    # plan id, content hash, replay); otherwise the parse/build are patched to return ``plan`` as before.
    engine.planner.run = AsyncMock(return_value=planner_text if planner_text is not None else "structured plan")
    if bind_engine is not None:   # the operator artifacts a real run binds on its engine (kriya/application/run.py), bound to this workspace
        bind_engine(engine, workspace)
    with patch.object(LLMClient, "_request_once", new=transport), \
         patch.object(GenerationState, "record_event", new=record), \
         patch.object(GenerationState, "record_gate_outcome", new=record_gate), \
         patch.object(WorkflowEngine, "run_generation_workflow", new=run_unit), \
         patch("kriya.tools.validate.PolymorphicValidator.run_compile_check", new=compile_gate), \
         patch("kriya.tools.validate.PolymorphicValidator.run_tests", new=test_gate), \
         patch("kriya.tools.validate.PolymorphicValidator.run_pom_validate", new=lambda *a, **k: {"success": True, "output": "ok"}), \
         patch("kriya.tools.validate.PolymorphicValidator.run_app_sequence", new=run_app), \
         (patch("kriya.workflow.workflow_controller.parse_planner_structured_output", side_effect=parse_planner) if planner_text is None
          else contextlib.nullcontext()), \
         (patch("kriya.workflow.workflow_controller.build_engineering_plan_from_planner_output", return_value=plan) if planner_text is None
          else contextlib.nullcontext()):
        run.result = asyncio.run(WorkflowController(engine).execute(goal, str(workspace), migration_mode="enforce", approval_callback=callback or default_callback, **({"run_id": run_id} if run_id else {}), **(execute_kwargs or {})))
    run.planner_calls = engine.planner.run.await_count
    return run


def decisions(events) -> List[Optional[str]]:
    return [e.details.get("outcome") for e in events if e.kind == "approval.decision"]


def gate_types(events) -> List[Any]:
    return [(e.details.get("type") if isinstance(e.details, dict) else None) for e in events if e.kind == "gate.outcome"]
