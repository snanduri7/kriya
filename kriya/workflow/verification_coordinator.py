"""Verification of a candidate that is already on disk (PRD-031).

:class:`VerificationCoordinator` runs a verification-only subtask's declared
verifiers against the existing worktree. It runs the deterministic
compile/test verifiers first (through the same PolymorphicValidator every
attempt uses), then the runtime verifiers. It owns no mutation: no Developer
call and no candidate write. It owns no retry policy either: the first
failing verifier raises QualityGateFailure, the typed failure the recovery
path (kriya/workflow/recovery_coordinator.py) already handles. Each gate
outcome is recorded as it happens, so a verifier that raises leaves the same
outcomes behind as before.

The runtime verifier (judge, then execute, then grade) stays in attempt.py
and is injected, so this module never imports attempt.py.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from kriya.tools.validate import execution_evidence
from kriya.workflow.failure import Failure, QualityGateFailure


def is_verification_only_unit(write_scope_mode: Any, required_verification: List[Dict[str, Any]]) -> bool:
    """A unit whose attempts are verification-only (run_attempt's branch): a
    DENY_ALL write scope - it owns no file, so the Developer is never asked
    to mutate anything - with at least one directly executable verifier. Its
    attempts run only that verification against the existing worktree."""
    from kriya.policy.filesystem import WriteScopeMode

    return write_scope_mode == WriteScopeMode.DENY_ALL and bool(
        _directly_executable_verifiers(required_verification)
        or _directly_executable_runtime_verifiers(required_verification))


def _directly_executable_verifiers(required_verification: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """type=tool verifiers naming a BUILTIN_QUALITY_GATE_VERIFIERS tool_name
    (compile/test/tests/regression/quality_gates) - the ones
    _run_verification_only_attempt can execute directly via
    PolymorphicValidator, the same deterministic gate every ordinary
    implementation-subtask attempt already uses. See
    _directly_executable_runtime_verifiers below for the sibling case
    (a runtime-execution verifier) - kept as a separate function rather
    than folded in here since the two are executed through genuinely
    different machinery (PolymorphicValidator vs RunVerifierAgent)."""
    from kriya.workflow.plan_schema import BUILTIN_QUALITY_GATE_VERIFIERS
    return [
        requirement for requirement in required_verification
        if requirement.get("type") == "tool"
        and requirement.get("tool_name") in BUILTIN_QUALITY_GATE_VERIFIERS
    ]


def _directly_executable_runtime_verifiers(required_verification: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """PRV-06 (2026-08-28, real live-validation finding): a verification-
    only subtask (write_scope_mode=DENY_ALL, planned_files=[]) declaring
    ONLY an application_runtime verifier used to fall through to the
    ordinary Developer/Quality-Gates loop anyway (this exact case is what
    _directly_executable_verifiers' own docstring flagged as "a larger,
    separate lift" not yet built) - the Developer, asked to generate files
    for a subtask that legitimately has none, reliably invented a
    duplicate entrypoint every attempt. DENY_ALL correctly rejected each
    one before it ever reached disk (zero corruption, confirmed live), but
    the subtask still burned its entire retry budget on candidates that
    could never be written, because nothing short-circuited BEFORE the
    Developer call for this specific verifier shape.

    Deliberately narrow, matching _directly_executable_verifiers' own
    discipline: only matches an entry whose `verifier_kind` is EXPLICITLY
    "application_runtime" AND `requires_runtime_execution` is True - not
    just "files == []" alone (a malformed/under-specified plan could
    accidentally have zero planned_files for a genuinely mutating subtask;
    that must still enter ordinary validation/repair, never be silently
    reinterpreted as verification-only). `type` is intentionally NOT
    checked here (a validated plan's application_runtime verifier is
    normally type=judgment/tool_name=None, but the CALLER already only
    reaches this function under write_scope_mode=DENY_ALL, which is itself
    gated on execution_role=verification/planned_files=[] upstream - the
    verifier_kind+requires_runtime_execution pair is what actually
    identifies "this is the runtime-execution check," not the type tag)."""
    return [
        requirement for requirement in required_verification
        if requirement.get("verifier_kind") == "application_runtime"
        and requirement.get("requires_runtime_execution") is True
    ]


@dataclass(frozen=True)
class VerificationRequest:
    required_verification: Sequence[Dict[str, Any]]
    # Files the compile check covers: the subtask's established files.
    known_files: Sequence[str]
    attempt_number: int


@dataclass(frozen=True)
class VerificationResult:
    """Every declared verifier passed. ``gates`` = the deterministic gate
    types that ran, in order."""

    gates: Tuple[str, ...]
    runtime_verified: bool


class VerificationCoordinator:
    """Runs a verification-only subtask's declared verifiers, in order."""

    def __init__(
        self, validator: Any, *, record_gate_outcome: Callable[[Dict[str, Any]], None],
        run_runtime_verification: Callable[[], Awaitable[None]],
        judge_suite: Optional[Callable[[Dict[str, Any]], Tuple[bool, str, Dict[str, Any]]]] = None,
        regression_comparison: bool = False,
        on_suite_result: Optional[Callable[[Dict[str, Any], bool], None]] = None,
    ) -> None:
        self._validator = validator
        # CLI-LIVE2-DUPLICATE-SUITE-001: told the raw whole-suite result and the command flag it ran with, so the unit's
        # terminal regression may reuse it on a provably identical tree (``reusable_suite_result``).
        self._on_suite_result = on_suite_result
        self._record = record_gate_outcome
        self._run_runtime_verification = run_runtime_verification
        # CANDIDATE-GATE-BASELINE-POLICY-001: the caller's suite judgment -
        # (blocking, evidence text, gate evidence) against the frozen PRE
        # baseline (kriya/workflow/suite_attribution.py); None keeps the raw
        # rule. Injected, so this module still never imports attempt.py.
        self._judge_suite = judge_suite
        # MAVEN-REGRESSION-FAE-001: the suite is judged against a captured full-regression baseline, so it runs the baseline's command.
        self._regression_comparison = regression_comparison is True

    def _gate(self, outcome_type: str, result: Dict[str, Any], attempt: int,
              extra: Optional[Dict[str, Any]] = None) -> List[str]:
        self._record({
            "attempt": attempt, "type": outcome_type,
            "success": result["success"], "output": result.get("output", ""),
            **execution_evidence(result), **(extra or {}),
        })
        return [outcome_type]

    def _stop_on_environment(self, result: Dict[str, Any], outcome_type: str, attempt: int) -> None:
        """VERIFICATION-UNIT-ENV-FALLBACK-001: a gate result whose verification tool could not start carries a
        typed ``environment_reason_code`` (the validator sets it from a structured outcome - the project's
        verification environment could not be created, GRADLE-WRAPPER-CONTAINMENT-001's Gradle twin). It is
        raised as the existing ``verification_infrastructure_failure`` (retry_strategy: STOP_ENVIRONMENT - no
        Developer attempt, no no-progress terminal, so no verification-owner recovery), never as a test or
        compile failure of the candidate: nothing about the candidate was observed. The same decision the
        candidate gates make (attempt._stop_on_environment_gate_result); this module never imports attempt.py."""
        code = result.get("environment_reason_code") if isinstance(result, dict) else None
        if not code:
            return
        output = str(result.get("output") or "")
        self._raise(Failure(
            type="verification_infrastructure_failure",
            message=(f"VERIFICATION_INFRASTRUCTURE_FAILURE: the {outcome_type} gate's verification tool could not "
                     f"start ({code}); nothing about the candidate was observed, so this is not a code failure.\n{output}"),
            raw_output=output, source="verification_coordinator", attempt=attempt,
            diagnostics={"reason_code": code, "gate": outcome_type,
                         "python_interpreter": result.get("python_interpreter")},
        ))

    def _raise(self, failure: Failure, extra: Optional[Dict[str, Any]] = None) -> None:
        if extra:
            failure.diagnostics = {**(failure.diagnostics or {}), **extra}
        self._record({**failure.to_gate_outcome(), **(extra or {})})
        raise QualityGateFailure(failure)

    async def verify(self, request: VerificationRequest) -> VerificationResult:
        attempt = request.attempt_number
        known_files = list(request.known_files)
        gates: List[str] = []
        for requirement in _directly_executable_verifiers(list(request.required_verification)):
            tool_name = requirement.get("tool_name")
            if tool_name == "compile":
                result = self._validator.run_compile_check(known_files)
                outcome_type = "compile"
                self._stop_on_environment(result, outcome_type, attempt)
            else:
                # test/tests/regression/quality_gates all ultimately mean "run
                # the test suite" for this direct-execution path - quality_gates
                # additionally implies compile must pass first.
                if tool_name == "quality_gates":
                    compile_result = self._validator.run_compile_check(known_files)
                    self._stop_on_environment(compile_result, "compile", attempt)
                    gates += self._gate("compile", compile_result, attempt)
                    if not compile_result["success"]:
                        self._raise(Failure(
                            type="compile",
                            message=f"COMPILATION FAILURE (verification-only subtask):\n{compile_result.get('output', '')}",
                            raw_output=compile_result.get("output", ""), attempt=attempt,
                        ))
                result = self._validator.run_tests(regression_comparison=True) if self._regression_comparison else self._validator.run_tests()
                outcome_type = "test"
                self._stop_on_environment(result, outcome_type, attempt)
                if self._on_suite_result is not None:
                    self._on_suite_result(result, self._regression_comparison)
            blocking, evidence, extra = (self._judge_suite(result) if outcome_type == "test" and self._judge_suite is not None
                                         else (not result["success"], result.get("output", ""), {}))
            gates += self._gate(outcome_type, {**result, "success": not blocking}, attempt, extra)
            if blocking:
                self._raise(Failure(
                    type=outcome_type,
                    message=(
                        f"{outcome_type.upper()} FAILURE (verification-only subtask):\n"
                        f"{evidence}"
                    ),
                    raw_output=evidence, attempt=attempt,
                ), extra)

        runtime_verified = bool(_directly_executable_runtime_verifiers(list(request.required_verification)))
        if runtime_verified:
            await self._run_runtime_verification()
        return VerificationResult(gates=tuple(gates), runtime_verified=runtime_verified)


@dataclass(frozen=True)
class SuiteRunIdentity:
    """What a whole-suite result is bound to besides the tree: the unit and attempt it ran in, the command flag
    (MAVEN-REGRESSION-FAE-001's baseline command or the plain suite) and every validator input that selects the
    toolchain or its network authority."""
    subtask_id: Optional[str]
    attempt: int
    regression_comparison: bool
    java_home_override: Optional[str]
    toolchain_declaration_mutable: bool
    dependency_lookup_allowed: bool


@dataclass(frozen=True)
class RecordedSuiteRun:
    identity: SuiteRunIdentity
    result: Dict[str, Any]
    tree: Any   # kriya.workflow.file_integrity.VerificationTreeBinding taken right after the suite ran
    # The executed suite's own identity: the gate_id of its TestExecutionReport (kriya/tools/test_execution.py), the id its
    # gate.result evidence record carries. "" when the result carries none - such a result is never reused.
    gate_id: str = ""


def suite_run_gate_id(result: Mapping[str, Any]) -> str:
    """The gate_id of the TestExecutionReport ``run_tests`` attached to ``result`` ("" when it carries none)."""
    report = result.get("test_execution")
    return str(report.get("gate_id") or "") if isinstance(report, Mapping) else ""


def record_suite_run(identity: SuiteRunIdentity, result: Dict[str, Any], worktree_path: str, workspace_path: str,
                     candidate_paths: Sequence[str]) -> RecordedSuiteRun:
    """CLI-LIVE2-DUPLICATE-SUITE-001: bind a verification-only unit's whole-suite result to the exact tree it ran on -
    every tracked repository path, every candidate path, and every untracked non-ignored path (an earlier unit's new
    file is untracked in the workspace and not this unit's candidate), each with stat + content identity."""
    from kriya.workflow.file_integrity import VerificationTreeBinding, untracked_repository_paths
    from kriya.workflow.worktree import repository_content_paths

    content = set(repository_content_paths(workspace_path)) | set(untracked_repository_paths(worktree_path))
    return RecordedSuiteRun(identity, dict(result), VerificationTreeBinding(worktree_path, content, candidate_paths),
                            suite_run_gate_id(result))


def reusable_suite_result(recorded: Optional[RecordedSuiteRun], identity: SuiteRunIdentity) -> Tuple[Optional[Dict[str, Any]], str]:
    """The recorded result when the terminal regression would run the SAME command, with the same validator inputs,
    in the same unit attempt, on a tree whose every bound path still has the recorded content and that gained no
    untracked repository file; otherwise (None, why). Never a general cache: one record, one consumer, one attempt.
    MEASURED (CLI live2 s4): a write-less unit ran the 2300-test suite at 23:16:49 and again at 23:19:54 on identical
    bytes (~182 s), part of why the final-authority repair later had 102 s left against 210 s required."""
    from kriya.workflow.file_integrity import VerificationGateCreatedFiles, VerificationTreeMutated

    if recorded is None:
        return None, "no verification-only suite result in this attempt"
    if recorded.identity != identity:
        differing = [name for name in identity.__dataclass_fields__
                     if getattr(recorded.identity, name) != getattr(identity, name)]
        return None, "identity differs: " + ", ".join(differing)
    if not recorded.gate_id or suite_run_gate_id(recorded.result) != recorded.gate_id:
        # fail closed: a reused result must name the one executed suite run it is (its gate.result evidence)
        return None, "the recorded suite result carries no test-execution identity (gate_id)"
    try:
        recorded.tree.check("verification_only_suite_reuse", phase="before")
    except (VerificationTreeMutated, VerificationGateCreatedFiles) as changed:
        return None, f"tree changed since the suite ran: {changed}"
    return dict(recorded.result), "identical unit attempt, command, validator inputs and tree"
