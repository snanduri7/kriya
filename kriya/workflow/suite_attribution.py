"""CANDIDATE-GATE-BASELINE-POLICY-001 (BACKEND-FINAL-CLOSURE-005 cohort 2, C2-S2_A / C2-S6_A): the one owner of
"does this full-suite result block, relative to the frozen PRE-mutation baseline".

Measured live: one pre-existing failing test was PRE_EXISTING_FAILURE / not blocking for a unit's terminal
full-regression check (kriya/workflow/workflow.py, PRD-024 attribution) and blocked every attempt of the next unit's
candidate gate (kriya/workflow/attempt.py judged ``run_tests()["success"]`` raw) in the same run. Two gates, one
failure, two verdicts. Every full-suite verdict now comes from here - the terminal check, the candidate gate's
full-suite runs, the verification coordinator - with the existing delta / stability-envelope semantics
(kriya/workflow/validation_baseline.py, kriya/workflow/pytest_stability.py) unchanged: a NEW / CHANGED failure, an
unexplained disappearance, a NOT_COMPARABLE environment or unavailable per-test evidence block exactly as before;
only failures the frozen baseline already carried, stable in the baseline's own context, do not. Without a captured
baseline a caller keeps its raw rule (nothing here guesses a baseline).

Pure decision + evidence: no subprocess, no model; the replay callable a caller passes is the baseline's own
verification call (REG-R1), executed only when a disputed test's stability must be measured.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, MutableMapping, Optional, Tuple

from kriya.workflow.checkpoint import compute_workspace_content_hash
from kriya.workflow.final_regression import (
    _EVIDENCE_MAX_CHARS,
    FINAL_REGRESSION_BLOCKING,
    FINAL_REGRESSION_ENVIRONMENT,
    FinalRegression,
)
from kriya.workflow.pytest_stability import (
    StabilityMeasurement,
    classify_with_baseline_stability,
    decision_summary,
    record_regression_decision,
)
from kriya.workflow.validation_baseline import (
    BaselineDeltaResult,
    DeltaClassification,
    ValidationBaseline,
    build_validation_outcome,
    render_blocking_regression_evidence,
)

logger = logging.getLogger(__name__)

SCOPE_FULL_REGRESSION = "full_regression"
SCOPE_CANDIDATE_GATE = "candidate_gate"
SCOPE_VERIFICATION_UNIT = "verification_unit"
SCOPE_TEST_DELTA_COVERING_RUN = "test_delta_covering_run"

_PRE_EXISTING_LOG = ("%s suite failed, but every failure is classified PRE_EXISTING_FAILURE relative to the captured "
                     "PRE-mutation baseline - not attributed to this candidate, not blocking.")


@dataclass
class SuiteAttribution:
    """One full-suite result judged against the frozen baseline."""

    scope: str
    suite_success: bool
    blocking: bool
    delta: BaselineDeltaResult
    stability: Optional[StabilityMeasurement]
    pre_environment: Optional[str]
    post_environment: Optional[str]

    @property
    def pre_existing_only(self) -> bool:
        """The suite failed and nothing is attributed to the candidate."""
        return not self.suite_success and not self.blocking

    def confirmed_regressions(self) -> List[str]:
        """Per-test NEW / CHANGED failures the delta attributes to the candidate."""
        return sorted(test_id for test_id, cls in self.delta.level2.items()
                      if cls in (DeltaClassification.NEW_FAILURE, DeltaClassification.CHANGED_FAILURE))

    def event_details(self) -> Dict[str, Any]:
        """The ``validation_baseline.*_delta`` run-event details (the terminal check's established shape)."""
        return {
            "level1_classification": self.delta.level1.classification.value,
            "level2": {k: v.value for k, v in self.delta.level2.items()},
            "aggregate_drop_detected": self.delta.aggregate_drop_detected,
            "blocking": self.blocking,
            "blocking_reasons": list(self.delta.blocking_reasons),
            # PRD-024: per-test comparison availability, never an empty result read as "no failures".
            "level2_available": self.delta.level2_available,
            "level2_unavailable_reason": self.delta.level2_unavailable_reason,
            "pre_environment": self.pre_environment,
            "post_environment": self.post_environment,
            **decision_summary(self.delta, self.stability),
        }

    def gate_evidence(self) -> Dict[str, Any]:
        """What a gate outcome records about this decision (content-free)."""
        return {"scope": self.scope, "suite_success": self.suite_success,  # the raw verdict stays readable (review F2)
                "blocking": self.blocking, "pre_existing_only": self.pre_existing_only,
                "level1_classification": self.delta.level1.classification.value,
                "confirmed_regressions": self.confirmed_regressions(),
                "blocking_reasons": list(self.delta.blocking_reasons)}

    def evidence_text(self, baseline: ValidationBaseline, raw_output: str,
                      failure_details: Optional[Mapping[str, str]] = None) -> str:
        """The Developer-facing failure text: the confirmed regressions' own sections when per-test evidence
        attributes them (VAL-001 G1-DEVINV2), else the raw output."""
        confirmed = self.confirmed_regressions()
        if not confirmed:
            return raw_output
        return render_blocking_regression_evidence(
            baseline=baseline, confirmed_test_ids=confirmed, raw_output=raw_output, failure_details=failure_details)

    def message(self) -> str:
        return f"PRE/POST delta: level1={self.delta.level1.classification.value} blocking={self.blocking}"


def captured_baseline(baseline: Any) -> Optional[ValidationBaseline]:
    """The baseline when it carries real PRE evidence, else None (an indeterminate or absent baseline never
    excuses anything - the caller keeps its raw rule)."""
    if baseline is not None and getattr(baseline, "status", None) == "captured" and baseline.outcome is not None:
        return baseline
    return None


def post_environment_identity(
    *, baseline: ValidationBaseline, workspace_path: str, worktree_path: str, autonomy_cfg: Any, goal: str,
    written_files: Iterable[str],
) -> Optional[str]:
    """PRD-024: the POST run's environment identity over the candidate's toolchain declarations; None when the
    baseline recorded none (then nothing is compared) or the identity cannot be computed (stated, logged)."""
    if baseline.invocation.environment_fingerprint is None:
        return None
    from kriya.tools.toolchain_identity import ALL_TOOLCHAIN_DECLARATION_FILES
    from kriya.workflow.baseline_policy import baseline_environment_identity

    declarations: Dict[str, str] = {}
    written = set(written_files)
    for path in ALL_TOOLCHAIN_DECLARATION_FILES:
        if path in written:
            try:
                with open(os.path.join(worktree_path, path), "r", encoding="utf-8") as handle:
                    declarations[path] = handle.read()
            except OSError:
                pass
    try:
        return baseline_environment_identity(workspace_path, autonomy_cfg, goal=goal, candidate_files=declarations or None)
    except Exception as exc:
        logger.warning(f"POST environment identity unavailable: {exc}")
        return None


def attribute_suite_result(
    *, scope: str, baseline: ValidationBaseline, result: Mapping[str, Any], post_environment: Optional[str],
    stability_cache: MutableMapping[str, Dict[str, Any]],
    replay: Callable[[Optional[Tuple[str, ...]]], Dict[str, Any]], workspace_path: str,
) -> SuiteAttribution:
    """Judge one full-suite ``result`` against the captured ``baseline`` (REG-R1: a disputed test's stability is
    measured on the untouched baseline through ``replay``); the decision is retained as an LR-R1-M1
    ``regression.decision`` record under ``scope``."""
    post = build_validation_outcome(dict(result))
    delta, stability = classify_with_baseline_stability(
        baseline=baseline, post=post, post_environment=post_environment, cache=stability_cache, replay=replay,
        current_revision=lambda: compute_workspace_content_hash(workspace_path),
        working_directory=os.path.realpath(workspace_path),
    )
    record_regression_decision(scope, baseline, post, delta, stability)
    attribution = SuiteAttribution(
        scope=scope, suite_success=bool(result.get("success")), blocking=delta.blocking, delta=delta,
        stability=stability, pre_environment=baseline.invocation.environment_fingerprint,
        post_environment=post_environment,
    )
    if attribution.pre_existing_only:
        logger.info(_PRE_EXISTING_LOG, scope.replace("_", " ").capitalize())
    return attribution


# SO-A (owner ruling E, 2026-11-26; kriya/workflow/final_regression.py holds the decisions): the final candidate's full suite, judged by THIS module's
# attribution against a PRE baseline of the untouched workspace. Bound by the controller and handed to the enforce loop (EnforceDeps.final_regression_runner).
class FinalRegressionRunner:
    """Runs the final candidate's full suite against a PRE baseline of the untouched workspace, captured ONCE per run (the workspace does not
    change until the commit) and reused by every re-run after a repair."""

    def __init__(self, *, workspace_path: str, candidate_path: str, config: Any, goal: str, run_id: str) -> None:
        self.workspace_path, self.candidate_path, self.config, self.goal, self.run_id = workspace_path, candidate_path, config, goal, run_id
        self._baseline: Any = None
        self._baseline_run: Any = None
        self.stability_cache: Dict[str, Dict[str, Any]] = {}

    def _capture_baseline(self) -> Any:
        from kriya.workflow.baseline_policy import baseline_environment_identity, baseline_validator
        from kriya.workflow.checkpoint import compute_workspace_content_hash
        from kriya.workflow.validation_baseline import capture_brownfield_baselines

        autonomy = self.config.autonomy

        def baseline_run(target_test: Any) -> Dict[str, Any]:
            validator = baseline_validator(self.workspace_path, autonomy, goal=self.goal)
            return validator.run_tests(regression_comparison=True) if target_test is None else validator.run_tests(target_test=target_test)

        try:
            environment = baseline_environment_identity(self.workspace_path, autonomy, goal=self.goal)
        except Exception:  # noqa: BLE001 - an unavailable identity means nothing is compared on it (the unit path does the same)
            environment = None
        capture = capture_brownfield_baselines(
            run_id=self.run_id, target_test=None, full_regression_policy="required", environment_identity=environment,
            run_validator=baseline_run, compute_revision=lambda: compute_workspace_content_hash(self.workspace_path),
        )
        self._baseline_run = baseline_run
        return capture.full_regression

    def _candidate_suite(self) -> Dict[str, Any]:
        from kriya.tools.validate import PolymorphicValidator

        validator = PolymorphicValidator(self.candidate_path, original_workspace_path=self.workspace_path, autonomy_cfg=self.config.autonomy,
                                         toolchain_declaration_mutable=False)
        return validator.run_tests(regression_comparison=True)

    async def run(self) -> FinalRegression:

        started = time.monotonic()
        if getattr(self.config, "autonomy", None) is None:
            # The units deferred their suites to THIS check: it never silently disappears (fail closed).
            return FinalRegression(gap=f"{FINAL_REGRESSION_ENVIRONMENT}: no configuration to run the final candidate's suite with",
                                   reason_code=FINAL_REGRESSION_ENVIRONMENT)
        if self._baseline is None:
            # The PRE baseline and the first POST suite are independent executions (two private heads): run together.
            self._baseline, result = await asyncio.gather(asyncio.to_thread(self._capture_baseline), asyncio.to_thread(self._candidate_suite))
        else:
            result = await asyncio.to_thread(self._candidate_suite)
        output = str(result.get("output") or "")
        details: Dict[str, Any] = {"suite_success": bool(result.get("success")), "seconds": round(time.monotonic() - started, 1),
                                   "baseline_status": getattr(self._baseline, "status", None)}
        if result.get("environment_reason_code") or result.get("target_started") is False:
            return FinalRegression(gap=f"{FINAL_REGRESSION_ENVIRONMENT}: the final candidate's suite produced no verdict "
                                       f"({result.get('environment_reason_code') or 'not started'})",
                                   reason_code=FINAL_REGRESSION_ENVIRONMENT, evidence=output[-_EVIDENCE_MAX_CHARS:], details=details)
        baseline = captured_baseline(self._baseline)
        if baseline is None:
            # No trustworthy PRE evidence excuses nothing: the raw rule (a failing suite blocks), never a guess.
            details["attribution"] = "raw (no captured baseline)"
            if result.get("success"):
                return FinalRegression(details=details)
            return FinalRegression(gap=f"{FINAL_REGRESSION_BLOCKING}: the final candidate's full suite fails and no PRE baseline of the untouched "
                                       "workspace was captured to attribute it", reason_code=FINAL_REGRESSION_BLOCKING,
                                   evidence=output[-_EVIDENCE_MAX_CHARS:], details=details)
        attribution = attribute_suite_result(
            scope=SCOPE_FULL_REGRESSION, baseline=baseline, result=result, post_environment=None, stability_cache=self.stability_cache,
            replay=self._baseline_run, workspace_path=self.workspace_path)
        details.update(attribution.event_details())
        if not attribution.blocking:
            return FinalRegression(details=details)
        # The unit path's own resolution of ambiguous (NOT_COMPARABLE) entries: each is replayed on an isolated pristine copy of the untouched
        # workspace before anything is read as candidate-attributable (development_loop.run_terminal_regression, VAL-001 G1-DEVINV2).
        from kriya.workflow.regression_attribution import confirm_ambiguous_regressions

        level2, replay_evidence = confirm_ambiguous_regressions(
            attribution.delta.level2, pristine_workspace_path=self.workspace_path, candidate_workspace_path=self.candidate_path,
            autonomy_cfg=self.config.autonomy)
        if replay_evidence:
            details["ambiguous_regression_replay"] = replay_evidence
        confirmed = tuple(sorted(test for test, cls in level2.items()
                                 if cls in (DeltaClassification.NEW_FAILURE, DeltaClassification.CHANGED_FAILURE)))
        compile_files: Tuple[str, ...] = ()
        if confirmed:
            evidence = render_blocking_regression_evidence(baseline=baseline, confirmed_test_ids=list(confirmed), raw_output=output)
        else:
            # The unit path's P2 rule: no per-test evidence (a test-compilation failure runs no test) under a green, comparable PRE is attributed
            # by the compiler's own diagnostics - those files are the evidence the owner attribution reads.
            from kriya.workflow.compile_regression import attribute_compile_regression

            compile_regression = attribute_compile_regression(attribution.delta, output, self.candidate_path)
            compile_files = tuple(compile_regression.files) if compile_regression is not None else ()
            evidence = ("COMPILATION FAILURE in: " + ", ".join(compile_files) + "\n" if compile_files else "") + output[-_EVIDENCE_MAX_CHARS:]
        return FinalRegression(
            gap=f"{FINAL_REGRESSION_BLOCKING}: the final candidate's full suite regressed against the untouched workspace"
                + (f" ({len(confirmed)} test(s): {', '.join(confirmed[:5])})" if confirmed
                   else f" (test compilation: {', '.join(compile_files)})" if compile_files else " (no per-test attribution)"),
            reason_code=FINAL_REGRESSION_BLOCKING, confirmed_tests=confirmed or tuple(f"compilation:{path}" for path in compile_files),
            evidence=evidence, actionable=bool(confirmed or compile_files), details=details)
