"""VAL-001 brownfield validation baselining (2026-09-18).

Investigation (docs/assurance/VAL_001_GRAPHIFY_G1.md section 16) found Kriya
had no way to distinguish a genuine candidate-caused test regression from a
pre-existing failure already present in a real brownfield repository before
Kriya ever touched it - the full-regression gate (kriya/workflow/workflow.py)
treated ANY failure as disqualifying, implicitly assuming the repository was
fully green before generation started. For a real repo Kriya didn't author
(exactly VAL-001's whole premise), that assumption is unverified and, in
general, false.

This module is the PRE/POST comparison primitive: capture a `ValidationBaseline`
from the pristine, authoritative workspace BEFORE the first Developer call,
then classify an equivalent POST-candidate validation result against it. It
is a pure, deterministic comparison library - it runs no subprocess, calls no
model, and makes no authority/gating decision of its own; kriya/workflow/
workflow.py (the one caller) decides what to DO with a classification.

Architecture, reused rather than duplicated:
  - `kriya/workflow/checkpoint.py::compute_workspace_content_hash()` (STATE-001)
    is reused AS-IS for `workspace_revision` - already the correct "pristine
    working-tree content, immune to mtime, correct for renames" identity, and
    already the established checkpoint-compatibility primitive.
  - `kriya/tools/validate.py::PolymorphicValidator.run_compile_check()`/
    `run_tests()` are reused AS-IS for execution - this module only wraps
    their EXISTING `{"success": bool, "output": str}` return shape into a
    structured, comparable `ValidationOutcome`. No new subprocess/validator
    execution path is introduced.
  - `kriya/workflow/edit_safety.py::content_revision()` is reused for the
    final fingerprint hash - the same sha256 primitive already used
    throughout this codebase for content identity.

Two-level comparison (see LEVEL1_IMPLEMENTED/LEVEL2_IMPLEMENTED in the
investigation's own RETURN contract):
  LEVEL 1 (mandatory, works for every validator/ecosystem PolymorphicValidator
    already supports): compares whole-invocation execution_status + a
    normalized failure_fingerprint of the raw output. Needs nothing beyond
    what run_compile_check()/run_tests() already return today.
  LEVEL 2 (optional, additive, "incrementally reliable" per the design
    review): when a structured per-test adapter can confidently parse the
    raw output (currently: pytest's default "short test summary info"
    section), per-test-id classification becomes available too. Absence of
    a Level 2 adapter for a given ecosystem is not a defect - Level 1 alone
    is sufficient for correct NEW_FAILURE/PRE_EXISTING_FAILURE/
    CHANGED_FAILURE blocking at the whole-invocation granularity.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from kriya.workflow.edit_safety import content_revision

# --- Data model --------------------------------------------------------------

@dataclass(frozen=True)
class ValidationInvocation:
    """What was run, frozen once and reused byte-for-byte PRE and POST -
    the "PRE and POST validation command/selection identities are frozen
    and equivalent" invariant, made an explicit, comparable value rather
    than an implicit assumption.

    `target_test` (VAL-001 G1-R3) is the STRUCTURAL selection value itself -
    an ordered tuple of individual targets (a single-target selection is
    still a 1-tuple), never a joined/parsed string - so a POST replay can
    reuse the EXACT frozen PRE selection directly (`invocation.target_test`)
    without re-deriving it from config/workspace state, which could have
    drifted since PRE capture (see `capture_brownfield_baselines()`'s own
    resume/reuse docstring for the same "never let a candidate/drifted
    value silently stand in for the frozen PRE one" principle applied
    elsewhere in this module). `selection_identity` remains the STABLE,
    human-readable COMPARISON key (`matches()`/drift detection, trace
    logging) - `target_test` is the separate, structural REPLAY value;
    the two are kept in sync by construction wherever an invocation is
    built (see `_selection_identity_for_targets()` below, used by every
    real construction site in this module), never independently derived."""

    command_identity: str
    selection_identity: str
    environment_fingerprint: Optional[str] = None
    target_test: Optional[Tuple[str, ...]] = None

    def matches(self, other: "ValidationInvocation") -> bool:
        """Command/selection identity equality - the caller-visible check
        behind PRE/POST command-identity-mismatch rejection. Environment
        fingerprint is compared only when BOTH sides have one (a validator
        that never sets it is not thereby "incompatible with itself").

        `target_test` is compared explicitly too (VAL-001 G1-R3), not left
        to `selection_identity` alone to imply equality: every invocation
        THIS module itself builds keeps the two in sync by construction, but
        `ValidationInvocation` is a public constructor and `from_dict` reads
        both fields independently from a checkpoint dict - a malformed or
        hand-edited checkpoint could in principle carry a `selection_
        identity` string that doesn't actually match its own `target_test`
        value. Comparing both closes that gap structurally rather than
        trusting the string alone - a POST replay must never run a
        DIFFERENT target_test than the one the matched PRE baseline was
        actually captured against."""
        if self.command_identity != other.command_identity:
            return False
        if self.selection_identity != other.selection_identity:
            return False
        if self.target_test != other.target_test:
            return False
        if self.environment_fingerprint is not None and other.environment_fingerprint is not None:
            return self.environment_fingerprint == other.environment_fingerprint
        return True


class TestStatus(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    ERROR = "error"
    SKIP = "skip"


# The PRE/POST comparison's own identity: a stored full-suite result is only
# reused under the same comparison rules (part of the environment identity).
# MAVEN-REGRESSION-FAE-001: the command identity of a baseline. A full-regression baseline (no selection) records the regression-comparison
# command (Maven: `test -fae`); one recorded under the earlier identity ran a different command and is refused (COMMAND_IDENTITY_CHANGED) and
# captured again, never reused. A targeted baseline keeps its identity: its command did not change.
TARGETED_COMMAND_IDENTITY = "polymorphic_validator.run_tests"
FULL_REGRESSION_COMMAND_IDENTITY = "polymorphic_validator.run_tests:regression_comparison-v2"
COMMAND_IDENTITY_CHANGED = "COMMAND_IDENTITY_CHANGED"


def baseline_command_identity(target_test: Optional[Sequence[str]]) -> str:
    return FULL_REGRESSION_COMMAND_IDENTITY if target_test is None else TARGETED_COMMAND_IDENTITY


BASELINE_COMPARISON_VERSION = 3  # 2: Maven Surefire summary fingerprint + per-test outcomes; 3: container-id host name is not failure identity


@dataclass(frozen=True)
class TestOutcome:
    test_id: str
    status: TestStatus
    failure_fingerprint: Optional[str] = None


# --- REG-R1: pytest per-test evidence ----------------------------------------
#
# A pytest run's whole combined output is not a stable identity of its
# failures: an already-failing test may print a value that differs on every
# execution of the SAME code (a measured duration, a random identifier, a
# container hostname). REG-R1 (live: run 20261006T231821-fb31caad, where
# two runs of the untouched baseline differed and the whole-output
# fingerprint blocked a candidate that changed no test's outcome) makes the
# per-invocation JUnit report the authority whenever it is complete on both
# sides: test identity, outcome, exception type, then message and failure
# body - the last two only where the UNTOUCHED baseline reproduces them
# (kriya/workflow/pytest_stability.py measures that; this module stays pure).
# REG-R2: execution state is judged against the baseline behavior envelope
# (every untouched-baseline observation of the context, see below).

PYTEST_EVIDENCE_VERSION = 1
PYTEST_FAILING_OUTCOMES = frozenset({"failed", "error"})
# The signature fields whose authority depends on baseline stability; test
# identity, outcome and exception type are always authoritative.
STABILITY_FIELDS = ("message", "body")
_PYTEST_VERSION_RE = re.compile(r"\bpytest-(\d[\w.]*)")
# The session facts pytest prints before collecting that define where and how
# the suite ran (interpreter/runner versions, root, config, test paths,
# plugin set). Only these keyed lines: other header lines can carry values
# that change every run (a random seed) and are never part of a context.
_PYTEST_SESSION_FACT_RE = re.compile(r"^(platform|rootdir|configfile|testpaths|plugins):? (.+)$", re.MULTILINE)
# PYTEST-SESSION-GATE-VIEW-NAME-001 (bisected to 15b543b, 2026-11-13): a gate runs in a view whose directory name no earlier view had
# (kriya/tools/gate_view.py), so wherever the view's host path is visible to pytest (any backend that does not remap it) the `rootdir` fact named a
# different directory on every run of the SAME tree and every same-context replay read as REPLAY_CONTEXT_MISMATCH - stability was never measured and a
# harmless candidate stopped REGRESSION_UNATTRIBUTED. Only the view's own name is neutral; the rest of the path still identifies the context.
_GATE_VIEW_NAME_RE = re.compile(r"(?<=/gate-views/)view-[0-9a-f]+(?:-\d+)?(?=/|$)")


def _session_fact(value: str) -> str:
    return _GATE_VIEW_NAME_RE.sub("<view>", value.strip())


@dataclass(frozen=True)
class PytestCaseSignature:
    """One test of one pytest invocation. ``key`` is the JUnit address
    (``classname::name``); ``node_id`` the console node id when the run's
    short summary names this failing test (needed to replay it). Message and
    body are digests of the text after ``normalize_failure_text`` (the same
    volatile-token rules every other failure comparison here uses)."""

    key: str
    outcome: str
    failure_type: Optional[str] = None
    message_digest: Optional[str] = None
    body_digest: Optional[str] = None
    node_id: Optional[str] = None

    @property
    def failing(self) -> bool:
        return self.outcome in PYTEST_FAILING_OUTCOMES

    def field_digest(self, name: str) -> Optional[str]:
        return {"message": self.message_digest, "body": self.body_digest}[name]

    def identity(self) -> str:
        """The baseline test-result identity a stability measurement is
        bound to."""
        return content_revision(json.dumps(
            [self.key, self.outcome, self.failure_type, self.message_digest, self.body_digest]))


@dataclass(frozen=True)
class PytestSuiteEvidence:
    """What one pytest invocation's own JUnit report says, per test.
    ``complete`` only when the run completed (FS-1A), the report was read
    and its integrity counts hold (``test_execution.
    parse_pytest_case_evidence``); otherwise ``reason`` says why and the
    evidence carries no authority."""

    version: int
    complete: bool
    reason: Optional[str]
    collected: int
    report_digest: Optional[str]
    runner_version: Optional[str]
    cases: Tuple[PytestCaseSignature, ...]
    # The pytest session's own context facts (``_PYTEST_SESSION_FACT_RE``),
    # sorted; part of the verification context a stability measurement binds.
    session: Tuple[Tuple[str, str], ...] = ()

    def by_key(self) -> Dict[str, PytestCaseSignature]:
        return {case.key: case for case in self.cases}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version, "runner": "pytest", "runner_version": self.runner_version,
            "complete": self.complete, "reason": self.reason, "collected": self.collected,
            "report_digest": self.report_digest, "session": [list(fact) for fact in self.session],
            "passed": [c.key for c in self.cases if c.outcome == "passed"],
            "skipped": [c.key for c in self.cases if c.outcome == "skipped"],
            "failing": [{"key": c.key, "outcome": c.outcome, "failure_type": c.failure_type,
                         "message_digest": c.message_digest, "body_digest": c.body_digest, "node_id": c.node_id}
                        for c in self.cases if c.failing],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PytestSuiteEvidence":
        """Another evidence version is never reinterpreted: it loads as
        incomplete (no authority)."""
        cases = [PytestCaseSignature(key=key, outcome="passed") for key in data.get("passed") or ()]
        cases += [PytestCaseSignature(key=key, outcome="skipped") for key in data.get("skipped") or ()]
        cases += [PytestCaseSignature(key=c["key"], outcome=c["outcome"], failure_type=c.get("failure_type"),
                                      message_digest=c.get("message_digest"), body_digest=c.get("body_digest"),
                                      node_id=c.get("node_id"))
                  for c in data.get("failing") or ()]
        supported = data.get("version") == PYTEST_EVIDENCE_VERSION
        return cls(
            version=PYTEST_EVIDENCE_VERSION if supported else int(data.get("version") or 0),
            complete=bool(data.get("complete")) and supported,
            reason=data.get("reason") if supported else "PYTEST_EVIDENCE_VERSION_UNSUPPORTED",
            collected=int(data.get("collected") or 0), report_digest=data.get("report_digest"),
            runner_version=data.get("runner_version"), cases=tuple(sorted(cases, key=lambda c: c.key)),
            session=tuple((str(k), str(v)) for k, v in data.get("session") or ()),
        )


# REG-R2: the baseline behavior envelope. A test's execution state is its
# (outcome, exception type); the envelope is the set of states the UNTOUCHED
# baseline actually showed in one verification context (the original
# observation and its same-context replays, none privileged), and, per state,
# whether the failure message/body reproduce among the observations of that
# same state. Candidate observations are never an input.
FIELD_NOT_ESTABLISHED = "STABILITY_NOT_ESTABLISHED"   # a state seen once: no stability evidence either way
ENVELOPE_STATE = "state"   # stability_required token: the candidate's execution state needs the envelope


@dataclass(frozen=True)
class BaselineStateEvidence:
    """One execution state of one test on the untouched baseline:
    ``observations`` how often it was seen; ``fields`` message/body ->
    FIELD_STABLE (seen at least twice, always the same), FIELD_VOLATILE
    (differs between same-state observations) or FIELD_NOT_ESTABLISHED (seen
    once); ``digests`` the distinct digests observed per field. Non-failing
    states carry no fields."""

    outcome: str
    failure_type: Optional[str]
    observations: int
    fields: Tuple[Tuple[str, str], ...] = ()
    digests: Tuple[Tuple[str, Tuple[Optional[str], ...]], ...] = ()

    def field_status(self, name: str) -> Optional[str]:
        return dict(self.fields).get(name)

    def observed_digests(self, name: str) -> Tuple[Optional[str], ...]:
        return dict(self.digests).get(name, ())


@dataclass(frozen=True)
class BaselineBehaviorEnvelope:
    """``states`` every execution state the untouched baseline showed;
    ``unresolved`` says why no envelope could be established (then it carries
    no authority and the comparison fails closed)."""

    states: Tuple[BaselineStateEvidence, ...] = ()
    unresolved: Optional[str] = None

    def state(self, case: "PytestCaseSignature") -> Optional[BaselineStateEvidence]:
        return next((s for s in self.states if (s.outcome, s.failure_type) == (case.outcome, case.failure_type)),
                    None)

    @property
    def flaky(self) -> bool:
        return len(self.states) > 1

    def to_dict(self) -> Dict[str, Any]:
        return {"unresolved": self.unresolved,
                "states": [{"outcome": s.outcome, "failure_type": s.failure_type, "observations": s.observations,
                            "fields": dict(s.fields), "digests": {k: list(v) for k, v in s.digests}}
                           for s in self.states]}

    @classmethod
    def unresolved_because(cls, reason: str) -> "BaselineBehaviorEnvelope":
        return cls(states=(), unresolved=reason)


def baseline_behavior_envelope(observations: Sequence[Optional["PytestCaseSignature"]]) -> BaselineBehaviorEnvelope:
    """The envelope of one test from ALL its untouched-baseline observations
    in one verification context. A test absent from any of them has no
    envelope (fail closed)."""
    if not observations or any(o is None for o in observations):
        return BaselineBehaviorEnvelope.unresolved_because("TEST_ABSENT_FROM_REPLAY")
    grouped: Dict[Tuple[str, str], List[PytestCaseSignature]] = {}
    for case in observations:
        grouped.setdefault((case.outcome, case.failure_type or ""), []).append(case)
    states = []
    for (_outcome, _type), same in sorted(grouped.items()):
        fields, digests = [], []
        if same[0].failing:
            for name in STABILITY_FIELDS:
                seen = tuple(sorted({c.field_digest(name) for c in same}, key=lambda d: d or ""))
                status = (FIELD_NOT_ESTABLISHED if len(same) == 1
                          else FIELD_STABLE if len(seen) == 1 else FIELD_VOLATILE)
                fields.append((name, status))
                digests.append((name, seen))
        states.append(BaselineStateEvidence(outcome=same[0].outcome, failure_type=same[0].failure_type,
                                            observations=len(same), fields=tuple(fields), digests=tuple(digests)))
    return BaselineBehaviorEnvelope(states=tuple(states))


def junit_key_for_node_id(node_id: str) -> str:
    """pytest's own JUnit address for a console node id
    (``_pytest.junitxml.mangle_test_address``): the file path becomes a
    dotted module, every ``::`` part but the last is the classname, the
    parameters stay on the name."""
    path, bracket, params = node_id.partition("[")
    names = path.split("::")
    names[0] = re.sub(r"\.py$", "", names[0].replace("/", "."))
    names[-1] += bracket + params
    return f"{'.'.join(names[:-1])}::{names[-1]}"


def _failing_node_ids(output: str) -> Dict[str, str]:
    """JUnit key -> console node id for every FAILED/ERROR line of the
    run's short summary; a key two lines map to is left out (ambiguous)."""
    found: Dict[str, List[str]] = {}
    for _kind, node_id, _reason in _PYTEST_SUMMARY_LINE_RE.findall(output or ""):
        found.setdefault(junit_key_for_node_id(node_id), []).append(node_id)
    return {key: ids[0] for key, ids in found.items() if len(set(ids)) == 1}


def _evidence_digest(text: Optional[str]) -> str:
    return content_revision(normalize_failure_text(text or ""))


def pytest_suite_evidence(raw_result: Dict[str, Any]) -> Optional[PytestSuiteEvidence]:
    """The per-test evidence a test-gate result carries (``run_tests``
    attaches ``pytest_evidence`` for a pytest run), or None for any other
    runner or a result without it."""
    evidence = raw_result.get("pytest_evidence")
    if not isinstance(evidence, dict):
        return None
    parsed = evidence.get("evidence") if isinstance(evidence.get("evidence"), dict) else {}
    integrity = parsed.get("integrity") if isinstance(parsed.get("integrity"), dict) else {}
    raw_cases = parsed.get("cases")
    from kriya.tools.test_execution import PYTEST_CASE_EVIDENCE_VERSION

    if evidence.get("version") != PYTEST_CASE_EVIDENCE_VERSION:
        reason: Optional[str] = "PYTEST_EVIDENCE_VERSION_UNSUPPORTED"
    elif evidence.get("complete") is not True:
        reason = str(evidence.get("reason") or "PYTEST_REPORT_INCOMPLETE")
    elif not isinstance(raw_cases, dict) or integrity.get("ok") is not True:
        reason = str(integrity.get("reason") or "PYTEST_REPORT_UNREADABLE")
    else:
        reason = None
    output = str(raw_result.get("output") or "")
    node_ids = _failing_node_ids(output)
    cases = []
    for key, case in (raw_cases.items() if isinstance(raw_cases, dict) else ()):
        failing = case.get("outcome") in PYTEST_FAILING_OUTCOMES
        cases.append(PytestCaseSignature(
            key=key, outcome=str(case.get("outcome")),
            failure_type=case.get("failure_type") if failing else None,
            message_digest=_evidence_digest(case.get("message")) if failing else None,
            body_digest=_evidence_digest(case.get("body")) if failing else None,
            node_id=node_ids.get(key) if failing else None,
        ))
    report_files = evidence.get("report_files") or []
    version = _PYTEST_VERSION_RE.search(output)
    return PytestSuiteEvidence(
        version=PYTEST_EVIDENCE_VERSION, complete=reason is None, reason=reason, collected=len(cases),
        report_digest=report_files[0].get("sha256") if report_files and isinstance(report_files[0], dict) else None,
        runner_version=version.group(1) if version else None, cases=tuple(sorted(cases, key=lambda c: c.key)),
        session=tuple(sorted({(name, _session_fact(value)) for name, value in _PYTEST_SESSION_FACT_RE.findall(output)})),
    )


@dataclass(frozen=True)
class ValidationOutcome:
    """Wraps PolymorphicValidator's own existing {"success": bool, "output":
    str} return shape - never a competing execution path. `execution_status`
    distinguishes "the validator genuinely ran and produced a real pass/fail
    verdict" (`"completed"`) from "the validator itself could not run at all"
    (`"environment_failure"` - dependency install failure, timeout, etc.) -
    the latter is what feeds BASELINE_INDETERMINATE, never silently folded
    into an ordinary failure."""

    execution_status: str  # "completed" | "environment_failure"
    success: bool
    failure_fingerprint: Optional[str]
    evidence_ref: Optional[str] = None
    test_outcomes: Optional[Tuple[TestOutcome, ...]] = None
    # Level 2 adapters that can only reliably enumerate FAILING/ERRORING test
    # identities (not an exhaustive PASS list - see pytest_adapter's own
    # docstring) still surface aggregate collected/passed/failed/skipped
    # counts as a cross-check signal, honestly distinct from per-test
    # identity coverage.
    aggregate_counts: Optional[Dict[str, int]] = None
    # REG-R1: a pytest run's own per-test evidence (None for other runners).
    pytest_evidence: Optional[PytestSuiteEvidence] = None


@dataclass(frozen=True)
class ValidationBaseline:
    """The authoritative PRE-candidate record. `workspace_revision` MUST be
    computed against the pristine workspace_path, never a worktree/sandbox
    path - see this module's own capture_validation_baseline() docstring for
    where that boundary is enforced. `status="baseline_indeterminate"` means
    this object carries no trustworthy PRE evidence at all - callers must
    never treat an indeterminate baseline as "assume green"."""

    workspace_revision: Optional[str]
    run_id: str
    invocation: ValidationInvocation
    captured_at: float
    outcome: Optional[ValidationOutcome]
    status: str = "captured"  # "captured" | "baseline_indeterminate"
    indeterminate_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Checkpoint/trace-safe serialization - raw validator output is
        NEVER embedded here (only evidence_ref, a pointer), matching this
        package's own established "hash/reference, never raw content in
        state/checkpoint payloads" convention (CTX-001-P1-C3's own
        search_text_hash precedent)."""
        outcome_dict = None
        if self.outcome is not None:
            outcome_dict = {
                "execution_status": self.outcome.execution_status,
                "success": self.outcome.success,
                "failure_fingerprint": self.outcome.failure_fingerprint,
                "evidence_ref": self.outcome.evidence_ref,
                "aggregate_counts": self.outcome.aggregate_counts,
                "test_outcomes": (
                    [
                        {"test_id": t.test_id, "status": t.status.value, "failure_fingerprint": t.failure_fingerprint}
                        for t in self.outcome.test_outcomes
                    ]
                    if self.outcome.test_outcomes is not None else None
                ),
                # REG-R1: always present in this format (None = not a pytest
                # run); an older checkpoint lacks the key altogether.
                "pytest_evidence": (
                    self.outcome.pytest_evidence.to_dict() if self.outcome.pytest_evidence is not None else None),
            }
        return {
            "workspace_revision": self.workspace_revision,
            "run_id": self.run_id,
            "invocation": {
                "command_identity": self.invocation.command_identity,
                "selection_identity": self.invocation.selection_identity,
                "environment_fingerprint": self.invocation.environment_fingerprint,
                "target_test": (
                    list(self.invocation.target_test)
                    if self.invocation.target_test is not None else None
                ),
            },
            "captured_at": self.captured_at,
            "outcome": outcome_dict,
            "status": self.status,
            "indeterminate_reason": self.indeterminate_reason,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ValidationBaseline":
        outcome = None
        raw_outcome = data.get("outcome")
        if raw_outcome is not None:
            raw_tests = raw_outcome.get("test_outcomes")
            test_outcomes = None
            if raw_tests is not None:
                test_outcomes = tuple(
                    TestOutcome(
                        test_id=t["test_id"], status=TestStatus(t["status"]),
                        failure_fingerprint=t.get("failure_fingerprint"),
                    )
                    for t in raw_tests
                )
            outcome = ValidationOutcome(
                execution_status=raw_outcome["execution_status"],
                success=raw_outcome["success"],
                failure_fingerprint=raw_outcome.get("failure_fingerprint"),
                evidence_ref=raw_outcome.get("evidence_ref"),
                test_outcomes=test_outcomes,
                aggregate_counts=raw_outcome.get("aggregate_counts"),
                pytest_evidence=(PytestSuiteEvidence.from_dict(raw_outcome["pytest_evidence"])
                                 if isinstance(raw_outcome.get("pytest_evidence"), dict) else None),
            )
        raw_invocation = data["invocation"]
        return cls(
            workspace_revision=data.get("workspace_revision"),
            run_id=data["run_id"],
            invocation=ValidationInvocation(
                command_identity=raw_invocation["command_identity"],
                selection_identity=raw_invocation["selection_identity"],
                environment_fingerprint=raw_invocation.get("environment_fingerprint"),
                target_test=(
                    tuple(raw_invocation["target_test"])
                    if raw_invocation.get("target_test") is not None else None
                ),
            ),
            captured_at=data["captured_at"],
            outcome=outcome,
            status=data.get("status", "captured"),
            indeterminate_reason=data.get("indeterminate_reason"),
        )


# --- Failure fingerprint normalization ---------------------------------------

# Deliberately narrow: strips only tokens that are volatile ACROSS two
# otherwise-identical runs of the SAME failure (temp paths, timestamps,
# durations, memory addresses, PIDs) - never line numbers or exception
# messages, which are semantically material ("retain meaningful failure
# location/message signature" - do not over-normalize distinct failures
# into equality).
_VOLATILE_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(r"/private/var/folders/\S+"),
    re.compile(r"/var/folders/\S+"),
    re.compile(r"/tmp/\S+"),
    re.compile(r"\b[a-zA-Z]:\\Users\\[^\\]+\\AppData\\Local\\Temp\\\S+"),
    re.compile(r"\btmp[a-zA-Z0-9_]{6,}\b"),
    re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(\.\d+)?"),
    re.compile(r"\bin \d+\.\d+s\b"),
    re.compile(r"\b\d+\.\d+ ?(?:s|sec|seconds)\b"),
    re.compile(r"0x[0-9a-fA-F]{4,}"),
    re.compile(r"\bpid=?\d+\b", re.IGNORECASE),
    re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"),
)
_PLACEHOLDER = "<volatile>"
# BACKEND-READINESS-V2 (S3_A): a JDK 8 host-resolution failure reads "UnknownHostException: <host>: <host>: <reason>" (Surefire's
# Results block abbreviates it to "UnknownHost <host>: <host>: <reason>"). Inside a contained run the machine's own name is a
# fresh 12-hex container id every time (measured: 9018ce6664da, 3af07587f48d, 09f035760c7f for the same 16 failing tests),
# so the identical failure never fingerprinted equal across two runs: 16 pre-existing errors were reported CHANGED_FAILURE
# and blocked every candidate. Only a 12-hex container-id host is stripped; any other host name, or any other message,
# still differs.
_LOCAL_HOST_FAILURE = re.compile(r"(UnknownHost(?:Exception:)? )([0-9a-f]{12}): \2(?=: )")


def normalize_failure_text(raw: str) -> str:
    """Deterministic normalization - strips volatile noise, retains every
    semantically material token (test identity, exception/error category,
    file:line, message text). Two invocations of the exact same real
    failure normalize identically; two genuinely different failures never
    collapse to the same normalized text merely because both happen to
    reference, say, a temp path or a timestamp."""
    text = _LOCAL_HOST_FAILURE.sub(rf"\1{_PLACEHOLDER}", raw or "")
    for pattern in _VOLATILE_PATTERNS:
        text = pattern.sub(_PLACEHOLDER, text)
    return text


def compute_failure_fingerprint(raw: str) -> str:
    """The stable, comparable identity of a failure's own text - normalize
    then hash via this codebase's one shared content-hash primitive
    (edit_safety.content_revision), never a second hashing scheme."""
    return content_revision(normalize_failure_text(raw))


# --- Level 2 structured adapter: pytest --------------------------------------
#
# Deliberately incremental, not universal (invariant 10: "do not require
# universal per-test parsing for initial correctness"). Reliably extracts
# FAILING/ERRORING test identities from pytest's own default "short test
# summary info" section (`FAILED <nodeid> - <reason>` / `ERROR <nodeid> -
# <reason>` lines, present in pytest's default output without requiring any
# extra flag) - this is exactly what NEW_FAILURE/CHANGED_FAILURE detection
# needs (a test that just failed necessarily appears here). It does NOT
# claim to enumerate every individual PASSING test id (pytest's default,
# non-verbose output gives only an aggregate pass COUNT, not per-test
# identity) - that limitation is surfaced honestly via `aggregate_counts`
# rather than fabricated per-test PASS entries.

_PYTEST_SUMMARY_LINE_RE = re.compile(
    # VAL-001 G1-DEVINV2 (2026-09-20): a bare `\S+?` id group cannot cross a
    # LITERAL SPACE - and a parametrize id can genuinely contain one (e.g. a
    # dict repr embedded in the id, `[args0-{"tool_input":{"command":"grep
    # x"}}]`). Live-confirmed: this exact id was silently absent from BOTH
    # PRE and POST parsed test_outcomes for a real qwen3.8:27b G1 run,
    # because `\S+?` cannot extend across the space before "x" and no
    # trailing " - reason" exists on that line for the rest of the pattern
    # to fall back on, so the whole line failed to match at all. `.+?`
    # (still non-greedy, so the common `id - reason` split is unaffected)
    # fixes that case. NOT a complete fix: an id containing an actual
    # " - " substring (e.g. `test_baz[a - b]`) still mis-splits on the
    # first occurrence, identically to before this change - full
    # correctness would need pytest's own structured JSON report, not a
    # text regex; this only strictly narrows the prior gap, never widens it.
    r"^(FAILED|ERROR)\s+(.+?)(?:\s+-\s+(.*))?$", re.MULTILINE,
)
_PYTEST_FINAL_SUMMARY_RE = re.compile(
    r"=+ ("
    r"(?:\d+ \w+(?:, )?)+"
    r") in [\d.]+s"
)
_PYTEST_COUNT_RE = re.compile(r"(\d+) (passed|failed|error|errors|skipped|xfailed|xpassed)")


def looks_like_pytest_output(raw: str) -> bool:
    return bool(raw) and ("pytest" in raw.lower() or "test session starts" in raw or bool(_PYTEST_FINAL_SUMMARY_RE.search(raw or "")))


def parse_pytest_structured_outcomes(raw: str) -> Optional[Tuple[Tuple[TestOutcome, ...], Dict[str, int]]]:
    """Returns (test_outcomes, aggregate_counts) for FAILED/ERROR tests found
    in pytest's default short-summary section, plus whatever aggregate
    pass/fail/skip counts the final summary line reports - or None if `raw`
    doesn't look like pytest output at all (caller falls back to Level 1
    only, never fabricates a guess)."""
    if not looks_like_pytest_output(raw):
        return None

    outcomes: List[TestOutcome] = []
    seen_ids = set()
    for kind, test_id, reason in _PYTEST_SUMMARY_LINE_RE.findall(raw):
        if test_id in seen_ids:
            continue
        seen_ids.add(test_id)
        status = TestStatus.FAIL if kind == "FAILED" else TestStatus.ERROR
        fingerprint = compute_failure_fingerprint(reason or "")
        outcomes.append(TestOutcome(test_id=test_id, status=status, failure_fingerprint=fingerprint))

    counts: Dict[str, int] = {}
    match = _PYTEST_FINAL_SUMMARY_RE.search(raw)
    if match:
        for count, label in _PYTEST_COUNT_RE.findall(match.group(0)):
            key = {"errors": "error", "error": "error"}.get(label, label)
            counts[key] = counts.get(key, 0) + int(count)

    return tuple(outcomes), counts


# --- Level 2 structured adapter: Maven Surefire ------------------------------
#
# Surefire ends every module's test run with a stable "Results:" block: the
# failing tests under "Failures:"/"Errors:" (one "[ERROR]   Class.method:line
# message" line each) and the module totals. The rest of a Maven test log is
# volatile across two identical runs of the same tree - Spring Boot startup
# logs with wall-clock times, the container's random hostname, log
# interleaving (measured on spring-petclinic: two runs of the unchanged tree,
# different whole-output fingerprints) - so the whole-output fingerprint
# could never match and every brownfield change with any pre-existing
# failure was a CHANGED_FAILURE. The Results blocks are what both the level
# 1 fingerprint and the per-test outcomes are taken from.

_SUREFIRE_RESULTS_RE = re.compile(
    r"^\[(?:INFO|ERROR|WARNING)\] Results:[ \t]*\n(?P<body>.*?)"
    r"^\[(?:INFO|ERROR|WARNING)\] Tests run: (?P<run>\d+), Failures: (?P<failures>\d+), "
    r"Errors: (?P<errors>\d+), Skipped: (?P<skipped>\d+)[ \t]*$",
    re.MULTILINE | re.DOTALL,
)
_SUREFIRE_SECTION_RE = re.compile(r"^\[(?:ERROR|WARNING)\] (Failures|Errors|Flakes):[ \t]*$")
_SUREFIRE_ENTRY_RE = re.compile(r"^\[(?:ERROR|WARNING)\]   (?P<id>\S+?)(?::\d+)?(?:\s+(?P<reason>.*))?$")


def surefire_results_summary(raw: str) -> Optional[str]:
    """Every Surefire "Results:" block of ``raw``, or None when there is none
    (not a Maven test run, or the build failed before tests ran)."""
    blocks = [match.group(0) for match in _SUREFIRE_RESULTS_RE.finditer(raw or "")]
    return "\n".join(blocks) if blocks else None


def parse_surefire_structured_outcomes(raw: str) -> Optional[Tuple[Tuple[TestOutcome, ...], Dict[str, int]]]:
    """(failing/erroring test outcomes, aggregate counts) from the Results
    blocks - or None when there are none (level 1 only, never a guess)."""
    matches = list(_SUREFIRE_RESULTS_RE.finditer(raw or ""))
    if not matches:
        return None
    outcomes: Dict[str, TestOutcome] = {}
    counts = {"passed": 0, "failed": 0, "error": 0, "skipped": 0}
    for match in matches:
        section = None
        for line in match.group("body").splitlines():
            header = _SUREFIRE_SECTION_RE.match(line)
            if header:
                section = header.group(1)
                continue
            entry = _SUREFIRE_ENTRY_RE.match(line)
            if entry and section in ("Failures", "Errors") and entry.group("id") not in outcomes:
                outcomes[entry.group("id")] = TestOutcome(
                    test_id=entry.group("id"),
                    status=TestStatus.FAIL if section == "Failures" else TestStatus.ERROR,
                    failure_fingerprint=compute_failure_fingerprint(entry.group("reason") or ""))
        run, failures, errors, skipped = (int(match.group(k)) for k in ("run", "failures", "errors", "skipped"))
        counts["failed"] += failures
        counts["error"] += errors
        counts["skipped"] += skipped
        counts["passed"] += max(0, run - failures - errors - skipped)
    return tuple(outcomes.values()), counts


# --- Building a ValidationOutcome from an existing validator result ---------

_JVM_RUNNERS = frozenset({"gradle", "maven"})


def _structured_report_outcomes(
    raw_result: Dict[str, Any], success: bool,
) -> Optional[Tuple[Tuple[TestOutcome, ...], Dict[str, int]]]:
    """(failing/erroring outcomes, aggregate counts) from a COMPLETE JVM TestExecutionReport, or None: no report, an
    incomplete one (never positive evidence), another runner, or a failed gate whose report names no failing test (the
    build failed for a reason the tests do not explain - the whole-output comparison then stays the authority)."""
    from kriya.tools import test_execution

    report = test_execution.report_from_result(raw_result)
    if report is None or not report.complete or report.runner not in _JVM_RUNNERS:
        return None
    outcomes: Dict[str, TestOutcome] = {}
    counts = {"passed": 0, "failed": 0, "error": 0, "skipped": 0}
    key = {test_execution.PASSED: "passed", test_execution.FAILED: "failed", test_execution.ERROR: "error",
           test_execution.SKIPPED: "skipped"}
    for case in report.cases:
        if case.status not in key:
            return None  # a status this reader does not know is not evidence
        counts[key[case.status]] += 1
        if case.status in (test_execution.FAILED, test_execution.ERROR) and case.identity not in outcomes:
            outcomes[case.identity] = TestOutcome(
                test_id=case.identity,
                status=TestStatus.FAIL if case.status == test_execution.FAILED else TestStatus.ERROR,
                failure_fingerprint=compute_failure_fingerprint(case.detail or ""))
    if not success and not outcomes:
        return None
    return tuple(sorted(outcomes.values(), key=lambda o: o.test_id)), counts


def build_validation_outcome(
    raw_result: Dict[str, Any], *, evidence_ref: Optional[str] = None,
) -> ValidationOutcome:
    """Wraps PolymorphicValidator.run_compile_check()/run_tests()'s own
    EXISTING {"success": bool, "output": str} return shape - the ONLY
    validator-execution contract this module depends on (invariant 9:
    "existing validator callers remain compatible" - this function is
    purely additive, called AFTER an existing call site's own unchanged
    validator invocation, never replacing it).

    A result carrying a typed ``environment_reason_code`` is the validator's
    NO-VERDICT (the tool could not start, or returned nothing trustworthy):
    it is read before ``success`` and is an ``environment_failure`` outcome,
    never a completed failure of the code under test."""
    environment_code = raw_result.get("environment_reason_code")
    if environment_code:
        return replace(
            environment_failure_outcome(f"{environment_code}: {raw_result.get('output') or ''}"),
            evidence_ref=evidence_ref,
        )
    success = bool(raw_result.get("success"))
    output = raw_result.get("output") or ""
    # A Maven test run is identified by its Surefire Results blocks, never by
    # the volatile log around them; any other output by its whole text.
    surefire_summary = surefire_results_summary(output)
    fingerprint = None if success else compute_failure_fingerprint(surefire_summary or output)
    test_outcomes = None
    aggregate_counts = None
    parsed = (parse_surefire_structured_outcomes(output) if surefire_summary is not None
              else parse_pytest_structured_outcomes(output))
    if parsed is None:
        # GRADLE-REGRESSION-DELTA-PER-TEST-001: a JVM run whose console carries no Surefire block (Gradle) is read from
        # the runner's own JUnit XML, when that report is complete and the failed gate actually names failing tests.
        parsed = _structured_report_outcomes(raw_result, success)
        if parsed is not None and not success:
            fingerprint = compute_failure_fingerprint("\n".join(sorted(
                f"{o.test_id}|{o.status.value}|{o.failure_fingerprint}" for o in parsed[0])))
    if parsed is not None:
        # Deliberately NOT collapsed to None when the tuple is empty - an
        # empty-but-successfully-parsed tuple means "pytest output was
        # recognized and reported ZERO failures", a real, meaningful
        # structured result (see classify_level2_delta's own
        # pre_was_fully_passing parameter, which depends on being able to
        # tell "confirmed zero failures" apart from "could not parse at
        # all"). Only a genuine parse failure (parsed is None) leaves
        # test_outcomes as None.
        test_outcomes, aggregate_counts = parsed
    return ValidationOutcome(
        execution_status="completed",
        success=success,
        failure_fingerprint=fingerprint,
        evidence_ref=evidence_ref,
        test_outcomes=test_outcomes,
        aggregate_counts=aggregate_counts or None,
        pytest_evidence=pytest_suite_evidence(raw_result),
    )


def environment_failure_outcome(reason: str) -> ValidationOutcome:
    """The validator itself could not produce a trustworthy verdict at
    all - distinct from an ordinary test failure. Feeds baseline_
    indeterminate / INFRASTRUCTURE_ENVIRONMENT_FAILURE, never silently
    treated as an ordinary pass or fail."""
    return ValidationOutcome(
        execution_status="environment_failure", success=False,
        failure_fingerprint=compute_failure_fingerprint(reason),
    )


# --- Baseline capture --------------------------------------------------------

def capture_validation_baseline(
    *, workspace_revision: Optional[str], run_id: str, invocation: ValidationInvocation,
    raw_result: Optional[Dict[str, Any]], evidence_ref: Optional[str] = None,
    indeterminate_reason: Optional[str] = None, now: Optional[float] = None,
) -> ValidationBaseline:
    """Pure construction - the CALLER (kriya/workflow/workflow.py) is
    responsible for actually invoking PolymorphicValidator against the
    pristine workspace_path (never a worktree/sandbox path - invariant 1/2)
    and passing the resulting raw_result here. `workspace_revision=None` or
    `raw_result=None` (validator itself failed to execute) both produce
    status="baseline_indeterminate" - this function never guesses a
    trustworthy baseline into existence from incomplete inputs."""
    captured_at = now if now is not None else time.time()
    if workspace_revision is None:
        return ValidationBaseline(
            workspace_revision=None, run_id=run_id, invocation=invocation,
            captured_at=captured_at, outcome=None, status="baseline_indeterminate",
            indeterminate_reason=indeterminate_reason or "workspace_revision could not be computed",
        )
    if raw_result is None:
        return ValidationBaseline(
            workspace_revision=workspace_revision, run_id=run_id, invocation=invocation,
            captured_at=captured_at, outcome=None, status="baseline_indeterminate",
            indeterminate_reason=indeterminate_reason or "validator did not produce a result",
        )
    outcome = build_validation_outcome(raw_result, evidence_ref=evidence_ref)
    if outcome.execution_status != "completed":
        # A no-verdict run is not a baseline: nothing about the pristine workspace was observed.
        return ValidationBaseline(
            workspace_revision=workspace_revision, run_id=run_id, invocation=invocation,
            captured_at=captured_at, outcome=None, status="baseline_indeterminate",
            indeterminate_reason=indeterminate_reason
            or f"validator returned no trustworthy verdict ({raw_result.get('environment_reason_code')})",
        )
    return ValidationBaseline(
        workspace_revision=workspace_revision, run_id=run_id, invocation=invocation,
        captured_at=captured_at, outcome=outcome, status="captured",
    )


def is_baseline_reusable(
    baseline: Optional[ValidationBaseline], *, current_workspace_revision: Optional[str],
    invocation: ValidationInvocation,
) -> bool:
    """Retry/resume reuse gate (invariant 8, and the CHECKPOINT/RESUME
    requirement): a baseline is reusable ONLY when the pristine workspace
    revision is byte-identical AND the invocation (command/selection/
    environment) matches exactly. The candidate/sandbox's own revision is
    NEVER an input here - reusability is decided purely from the pristine
    workspace's own identity, matching invariant "Candidate/sandbox
    revision MUST NOT become the cache key for pristine baseline." """
    if baseline is None or baseline.status != "captured":
        return False
    if current_workspace_revision is None or baseline.workspace_revision != current_workspace_revision:
        return False
    return baseline.invocation.matches(invocation)


# --- Delta classification ----------------------------------------------------

class DeltaClassification(str, Enum):
    UNCHANGED_PASS = "UNCHANGED_PASS"
    PRE_EXISTING_FAILURE = "PRE_EXISTING_FAILURE"
    RESOLVED_FAILURE = "RESOLVED_FAILURE"
    NEW_FAILURE = "NEW_FAILURE"
    CHANGED_FAILURE = "CHANGED_FAILURE"
    NEWLY_SKIPPED_OR_NOT_EXECUTED = "NEWLY_SKIPPED_OR_NOT_EXECUTED"
    INFRASTRUCTURE_ENVIRONMENT_FAILURE = "INFRASTRUCTURE_ENVIRONMENT_FAILURE"
    NOT_COMPARABLE = "NOT_COMPARABLE"
    # REG-R1: an already-failing test whose message or body differs while
    # whether the untouched baseline reproduces that field is not (yet)
    # established - blocks, but never blames the candidate.
    STABILITY_UNRESOLVED = "STABILITY_UNRESOLVED"
    # REG-R2: the candidate's state of an existing test is one the untouched
    # baseline itself showed in the same verification context, and that
    # baseline showed more than one state - not attributed, not blocking.
    # Whether the candidate changed the flake RATE is not assessed.
    FLAKY_PREEXISTING = "FLAKY_PREEXISTING"


# Conservative-by-default blocking set - "fail conservatively" for anything
# resembling an unexplained disappearance or environment problem, per the
# FAILURE FINGERPRINT / TWO-LEVEL COMPARISON section's own explicit
# instruction. NOT_COMPARABLE (a genuinely new test) is deliberately
# excluded - a new test's own pass/fail is judged by Kriya's ordinary
# quality gates elsewhere, never blocked by baseline comparison itself.
TERMINAL_BLOCKING_CLASSIFICATIONS = frozenset({
    DeltaClassification.NEW_FAILURE,
    DeltaClassification.CHANGED_FAILURE,
    DeltaClassification.NEWLY_SKIPPED_OR_NOT_EXECUTED,
    DeltaClassification.INFRASTRUCTURE_ENVIRONMENT_FAILURE,
    DeltaClassification.STABILITY_UNRESOLVED,
})


@dataclass(frozen=True)
class Level1Delta:
    classification: DeltaClassification
    pre_fingerprint: Optional[str]
    post_fingerprint: Optional[str]


def classify_level1_delta(pre: ValidationOutcome, post: ValidationOutcome) -> Level1Delta:
    """Whole-invocation comparison - always available (needs only
    execution_status/success/failure_fingerprint, which build_validation_
    outcome() always populates for any ecosystem)."""
    if pre.execution_status != "completed" or post.execution_status != "completed":
        return Level1Delta(DeltaClassification.INFRASTRUCTURE_ENVIRONMENT_FAILURE, pre.failure_fingerprint, post.failure_fingerprint)
    if pre.success and post.success:
        return Level1Delta(DeltaClassification.UNCHANGED_PASS, None, None)
    if pre.success and not post.success:
        return Level1Delta(DeltaClassification.NEW_FAILURE, None, post.failure_fingerprint)
    if not pre.success and post.success:
        return Level1Delta(DeltaClassification.RESOLVED_FAILURE, pre.failure_fingerprint, None)
    # Both failed - the critical rule: same failure text only if the
    # NORMALIZED fingerprint actually matches; otherwise CHANGED_FAILURE,
    # never a raw-textual-equality shortcut over ambiguous evidence.
    if pre.failure_fingerprint == post.failure_fingerprint:
        return Level1Delta(DeltaClassification.PRE_EXISTING_FAILURE, pre.failure_fingerprint, post.failure_fingerprint)
    return Level1Delta(DeltaClassification.CHANGED_FAILURE, pre.failure_fingerprint, post.failure_fingerprint)


def classify_level2_delta(
    pre_outcomes: Sequence[TestOutcome], post_outcomes: Sequence[TestOutcome],
    *, pre_was_fully_passing: bool = False,
) -> Dict[str, DeltaClassification]:
    """Per-test-id comparison, when structured outcomes are available on
    BOTH sides. Only ever covers the test ids either side actually reports
    (FAILED/ERROR for the default pytest adapter - see that adapter's own
    docstring for why an exhaustive PASS enumeration isn't attempted) - a
    test id present in neither dict is simply not covered by this
    function; aggregate_counts-based cross-checking (see classify_
    baseline_delta) is what surfaces a silent disappearance at the
    aggregate level.

    `pre_was_fully_passing` (default False, the conservative/honest
    default): when the CALLER already knows PRE's whole invocation
    succeeded (ValidationOutcome.success is True), an "absent from
    pre_by_id" test_id is NOT actually ambiguous - a fully-passing PRE run
    means every test passed, so a test now failing in POST that isn't in
    the (necessarily empty) PRE failed-list is a real NEW_FAILURE, not an
    indistinguishable "maybe new, maybe was passing" case. Without this
    context (pre_was_fully_passing=False, PRE itself had SOME failures),
    a test absent from pre_by_id genuinely cannot be told apart from a
    brand-new test using only the FAILED/ERROR-only adapter this module
    ships - NOT_COMPARABLE remains the honest answer for that case."""
    pre_by_id = {o.test_id: o for o in pre_outcomes}
    post_by_id = {o.test_id: o for o in post_outcomes}
    all_ids = set(pre_by_id) | set(post_by_id)
    result: Dict[str, DeltaClassification] = {}
    for test_id in sorted(all_ids):
        pre = pre_by_id.get(test_id)
        post = post_by_id.get(test_id)
        if pre is None:
            if pre_was_fully_passing and post is not None and post.status in (TestStatus.FAIL, TestStatus.ERROR):
                result[test_id] = DeltaClassification.NEW_FAILURE
            else:
                result[test_id] = DeltaClassification.NOT_COMPARABLE
            continue
        if post is None:
            # A test that PRE-existed (in the failed/error list we have
            # identities for) and is now simply absent from POST's own
            # failed/error list. If it's not reported as failed anymore,
            # it either passed (RESOLVED) or vanished (can't distinguish
            # from this per-id view alone) - conservatively defer to
            # NEWLY_SKIPPED_OR_NOT_EXECUTED only when aggregate counts
            # (handled by the caller) corroborate a real drop; here, a
            # bare disappearance from the failing set is treated as
            # RESOLVED_FAILURE (the common, benign case), with the
            # aggregate-count cross-check in classify_baseline_delta
            # responsible for catching a genuine silent vanish.
            result[test_id] = DeltaClassification.RESOLVED_FAILURE
            continue
        if pre.status == TestStatus.SKIP or post.status == TestStatus.SKIP:
            if pre.status != TestStatus.SKIP and post.status == TestStatus.SKIP:
                result[test_id] = DeltaClassification.NEWLY_SKIPPED_OR_NOT_EXECUTED
                continue
        if pre.status in (TestStatus.FAIL, TestStatus.ERROR) and post.status in (TestStatus.FAIL, TestStatus.ERROR):
            if pre.failure_fingerprint == post.failure_fingerprint:
                result[test_id] = DeltaClassification.PRE_EXISTING_FAILURE
            else:
                result[test_id] = DeltaClassification.CHANGED_FAILURE
            continue
        if pre.status in (TestStatus.FAIL, TestStatus.ERROR) and post.status == TestStatus.PASS:
            result[test_id] = DeltaClassification.RESOLVED_FAILURE
            continue
        if pre.status == TestStatus.PASS and post.status in (TestStatus.FAIL, TestStatus.ERROR):
            result[test_id] = DeltaClassification.NEW_FAILURE
            continue
        result[test_id] = DeltaClassification.UNCHANGED_PASS
    return result


@dataclass(frozen=True)
class BaselineDeltaResult:
    """The full comparison result the caller (workflow.py) actually acts
    on. `blocking` is the single boolean decision point - True whenever
    ANY classification (level1 or any level2 entry) is in
    TERMINAL_BLOCKING_CLASSIFICATIONS, or the PRE and POST environments are
    not comparable (PRD-024).

    PRD-024: `level2_available` says whether per-test classification was
    possible at all; when it was not, `level2_unavailable_reason` says why
    (no structured parser recognized the output) - an empty `level2` is
    never silently read as "no per-test failures". RESOLVED_FAILURE is the
    FIXED classification.

    REG-R1: `authority` names what decided. Under PYTEST_PER_TEST_AUTHORITY
    `level1` is diagnostic only (it never blocks); `stability_required` maps
    each test key whose message/body differ, and whose baseline stability is
    not yet established, to those fields (the caller measures them on the
    untouched baseline and classifies again); `volatile_fields_ignored` maps
    a test to the fields that lost authority because the baseline itself
    varies in them. `pytest_evidence_status` says why per-test authority was
    unavailable for a pytest comparison (it then fails closed)."""

    level1: Level1Delta
    level2: Dict[str, DeltaClassification]
    aggregate_drop_detected: bool
    blocking: bool
    blocking_reasons: Tuple[str, ...]
    level2_available: bool = False
    level2_unavailable_reason: Optional[str] = None
    authority: str = "whole_output"
    stability_required: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    volatile_fields_ignored: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    pytest_evidence_status: Optional[str] = None
    # REG-R2: fields ignored because their stability among the baseline's
    # observations of that state is not established (seen once).
    unestablished_fields_ignored: Dict[str, Tuple[str, ...]] = field(default_factory=dict)


WHOLE_OUTPUT_AUTHORITY = "whole_output"
PYTEST_PER_TEST_AUTHORITY = "pytest_per_test"

# REGRESSION-UNATTRIBUTED-PROSE-001: why a blocking full-regression delta
# carries no candidate-attributable test, decided from its own blocking
# reasons (never from console text). Keyed on the first fact the delta
# established, in this order.
ATTRIBUTION_EVIDENCE_INCOMPLETE = "evidence_incomplete"
ATTRIBUTION_AGGREGATE_DELTA = "aggregate_delta"
ATTRIBUTION_PER_TEST_UNATTRIBUTABLE = "per_test_unattributable"
_EVIDENCE_INCOMPLETE_REASON = "pytest_evidence_incomplete:"


def regression_unattributed_diagnosis(delta: "BaselineDeltaResult") -> Tuple[str, str]:
    """(attribution state, stop message) for a blocking full-regression
    delta in which no per-test failure could be confirmed as caused by the
    candidate. The message states only what the delta established:

    - evidence_incomplete: per-test authority was unavailable (the pytest
      evidence of PRE and/or POST is incomplete, ``pytest_evidence_status``)
      and the POST suite did not pass. Whether the whole-output fingerprints
      are equal or differ is reported as such; an aggregate change is never
      claimed when the fingerprints are equal.
    - aggregate_delta: the whole-invocation (level 1) comparison itself
      blocks (a changed or new failure fingerprint) with no attributable test.
    - per_test_unattributable: only per-test entries or an aggregate count
      drop block, and every one of them resisted attribution after replay.
    Every message keeps the ``REGRESSION_UNATTRIBUTED:`` prefix the stop
    classification keys on (kriya/workflow/retry_strategy.py)."""
    reasons = tuple(delta.blocking_reasons)
    incomplete = [r[len(_EVIDENCE_INCOMPLETE_REASON):] for r in reasons if r.startswith(_EVIDENCE_INCOMPLETE_REASON)]
    structural = [r for r in reasons if not r.startswith(_EVIDENCE_INCOMPLETE_REASON)]
    level1 = delta.level1.classification.value
    common = ("This is not a code-fixable defect signal; further Developer regeneration cannot resolve a "
              "regression block with no attributable test.")
    if incomplete and not structural:
        fingerprints = ("equal" if delta.level1.pre_fingerprint == delta.level1.post_fingerprint else "different")
        return ATTRIBUTION_EVIDENCE_INCOMPLETE, (
            "REGRESSION_UNATTRIBUTED: the full-regression suite's per-test evidence is incomplete "
            f"({'; '.join(incomplete)}) and the POST suite did not pass; the whole-output fingerprints of the "
            f"PRE-mutation baseline and this candidate are {fingerprints} (level1={level1}), which proves nothing "
            "per test, so no failure can be attributed to this candidate or excused as pre-existing - the gate "
            f"failed closed. {common}")
    if any(r.startswith("level1:") for r in structural) and not delta.level2_available:
        return ATTRIBUTION_AGGREGATE_DELTA, (
            "REGRESSION_UNATTRIBUTED: the full-regression suite's aggregate outcome changed relative to the "
            f"captured PRE-mutation baseline (level1={level1}), and no per-test evidence was available for this run "
            f"({delta.level2_unavailable_reason or 'no structured per-test report'}), so no test could be confirmed as "
            "caused by this candidate or excused as pre-existing - the gate failed closed. "
            f"{common}")
    if any(r.startswith("level1:") for r in structural):
        return ATTRIBUTION_AGGREGATE_DELTA, (
            "REGRESSION_UNATTRIBUTED: the full-regression suite's aggregate outcome changed relative to the "
            f"captured PRE-mutation baseline (level1={level1}), but no specific test could be confirmed as caused "
            "by this candidate - every per-test failure either matches the PRE-mutation baseline exactly, or was "
            "independently replayed (in isolation) against both a pristine and a candidate copy and could not be "
            "confirmed either way (an indeterminate/non-reproducible result is never treated as a known "
            f"pre-existing failure, only as unattributable). {common}")
    return ATTRIBUTION_PER_TEST_UNATTRIBUTABLE, (
        "REGRESSION_UNATTRIBUTED: the full-regression suite blocks on per-test evidence that resisted attribution "
        f"({'; '.join(structural) or 'no reason recorded'}; level1={level1}) - each entry was replayed in isolation "
        "against both a pristine and a candidate copy and could not be confirmed either way, so none is treated as "
        f"a known pre-existing failure, only as unattributable. {common}")
FIELD_STABLE = "STABLE"
FIELD_VOLATILE = "VOLATILE"
FIELD_UNRESOLVED = "UNRESOLVED"


@dataclass(frozen=True)
class PytestPerTestDelta:
    level2: Dict[str, DeltaClassification]
    stability_required: Dict[str, Tuple[str, ...]]
    volatile_fields_ignored: Dict[str, Tuple[str, ...]]
    unestablished_fields_ignored: Dict[str, Tuple[str, ...]] = field(default_factory=dict)


def classify_pytest_per_test_delta(
    pre: PytestSuiteEvidence, post: PytestSuiteEvidence,
    *, stability: Optional[Dict[str, BaselineBehaviorEnvelope]] = None,
) -> PytestPerTestDelta:
    """REG-R1/REG-R2 per-test authority over two COMPLETE pytest reports.

    Authority order: test identity, execution state (outcome, exception
    type), then message and failure body. Never enveloped: a test of PRE
    missing from POST is NEWLY_SKIPPED_OR_NOT_EXECUTED and a failing test
    PRE never had is NEW_FAILURE. Against the original baseline observation:
    PASS/SKIP -> FAIL/ERROR is NEW_FAILURE, FAIL<->ERROR or another exception
    type CHANGED_FAILURE, PASS -> SKIP or FAIL -> SKIP
    NEWLY_SKIPPED_OR_NOT_EXECUTED, FAIL -> PASS RESOLVED_FAILURE; a failure
    in the same state whose message/body differ is STABILITY_UNRESOLVED.
    Each blocking one of those is only provisional: it is listed in
    ``stability_required`` and decided by the test's baseline behavior
    envelope (``stability``: test key -> envelope, measured on the untouched
    baseline alone, the original observation not privileged):

    - no envelope (not measured, or unresolved) -> the provisional verdict
      stands; a same-state message/body dispute is STABILITY_UNRESOLVED
      (blocking, never candidate-attributed);
    - candidate state outside the envelope -> the provisional verdict (blocks);
    - candidate state inside it: a message/body that is STABLE among the
      baseline's observations of THAT state and that the candidate changed
      is CHANGED_FAILURE; VOLATILE and STABILITY_NOT_ESTABLISHED fields lose
      authority; otherwise FLAKY_PREEXISTING when the baseline showed more
      than one state, else PRE_EXISTING_FAILURE.

    A known envelope also relabels a non-blocking FAIL -> PASS whose PASS the
    baseline showed as FLAKY_PREEXISTING (never measured just for that).
    Unchanged passing/skipped tests are not listed. Keys of ``level2`` are
    console node ids where known, else JUnit keys."""
    stability = stability or {}
    pre_cases, post_cases = pre.by_key(), post.by_key()
    level2: Dict[str, DeltaClassification] = {}
    required: Dict[str, Tuple[str, ...]] = {}
    ignored: Dict[str, Tuple[str, ...]] = {}
    unestablished: Dict[str, Tuple[str, ...]] = {}
    for key in sorted(set(pre_cases) | set(post_cases)):
        before, after = pre_cases.get(key), post_cases.get(key)
        shown = (after.node_id if after is not None else None) or (before.node_id if before else None) or key
        if after is None:
            level2[shown] = DeltaClassification.NEWLY_SKIPPED_OR_NOT_EXECUTED
            continue
        if before is None:
            if after.failing:
                level2[shown] = DeltaClassification.NEW_FAILURE
            continue
        same_state = (before.outcome, before.failure_type) == (after.outcome, after.failure_type)
        differing: Tuple[str, ...] = ()
        if same_state:
            if not after.failing:
                continue
            differing = tuple(name for name in STABILITY_FIELDS
                              if before.field_digest(name) != after.field_digest(name))
            if not differing:
                level2[shown] = DeltaClassification.PRE_EXISTING_FAILURE
                continue
            provisional = DeltaClassification.STABILITY_UNRESOLVED
        elif not after.failing:
            if after.outcome == "skipped":
                provisional = DeltaClassification.NEWLY_SKIPPED_OR_NOT_EXECUTED
            elif before.failing:
                provisional = DeltaClassification.RESOLVED_FAILURE
            else:
                continue   # SKIP -> PASS
        elif not before.failing:
            provisional = DeltaClassification.NEW_FAILURE
        else:
            provisional = DeltaClassification.CHANGED_FAILURE
        envelope = stability.get(key)
        if provisional not in TERMINAL_BLOCKING_CLASSIFICATIONS:
            known = envelope.state(after) if envelope is not None and envelope.unresolved is None else None
            level2[shown] = DeltaClassification.FLAKY_PREEXISTING if known is not None else provisional
            continue
        if envelope is None:
            required[key] = differing or (ENVELOPE_STATE,)
            level2[shown] = provisional
            continue
        state = envelope.state(after) if envelope.unresolved is None else None
        if state is None:
            # Outside the demonstrated envelope (or none): a same-state
            # dispute can only land here without an envelope - unresolved.
            level2[shown] = (DeltaClassification.STABILITY_UNRESOLVED if same_state else provisional)
            continue
        changed, volatile, not_established = [], [], []
        for name in STABILITY_FIELDS if after.failing else ():
            if after.field_digest(name) in state.observed_digests(name):
                continue   # the baseline showed exactly this in this state
            status = state.field_status(name)
            if status == FIELD_STABLE:
                changed.append(name)
            elif status == FIELD_VOLATILE:
                volatile.append(name)
            elif status == FIELD_NOT_ESTABLISHED:
                not_established.append(name)
            else:
                changed.append(name)   # a failing state without field evidence is never excused
        if changed:
            level2[shown] = DeltaClassification.CHANGED_FAILURE
            continue
        level2[shown] = (DeltaClassification.FLAKY_PREEXISTING if envelope.flaky
                         else DeltaClassification.PRE_EXISTING_FAILURE)
        if volatile:
            ignored[shown] = tuple(volatile)
        if not_established:
            unestablished[shown] = tuple(not_established)
    return PytestPerTestDelta(level2=level2, stability_required=required, volatile_fields_ignored=ignored,
                              unestablished_fields_ignored=unestablished)


def _aggregate_count_drop(pre: ValidationOutcome, post: ValidationOutcome) -> bool:
    if not (pre.aggregate_counts and post.aggregate_counts):
        return False
    pre_total = sum(pre.aggregate_counts.values())
    post_total = sum(post.aggregate_counts.values())
    pre_failing = pre.aggregate_counts.get("failed", 0) + pre.aggregate_counts.get("error", 0)
    post_failing = post.aggregate_counts.get("failed", 0) + post.aggregate_counts.get("error", 0)
    # A drop in TOTAL collected/reported tests that isn't explained by
    # an equal-or-greater rise in failing tests is a silent
    # disappearance signal - conservative, aggregate-level detection
    # for exactly the case classify_level2_delta's own per-id view
    # can't see (a test that stops being collected/reported at all).
    # total_drop and failure_rise are both "positive means worse" -
    # flag only when more tests vanished than can be accounted for by
    # tests that simply moved from passing into the failing count.
    total_drop = pre_total - post_total
    failure_rise = post_failing - pre_failing
    return total_drop > 0 and total_drop > max(0, failure_rise)


def _whole_output_delta(pre: ValidationOutcome, post: ValidationOutcome, level1: Level1Delta) -> BaselineDeltaResult:
    """The whole-invocation (level 1) authority with the console per-test
    view (level 2) - every runner but a pytest run with complete per-test
    evidence on both sides."""
    level2: Dict[str, DeltaClassification] = {}
    # `is not None` (never bare truthiness) - an empty-but-successfully-
    # parsed tuple (pytest ran, confirmed zero failures) must still enable
    # Level 2 comparison; only a genuine parse failure (None) skips it.
    if pre.test_outcomes is not None and post.test_outcomes is not None:
        level2 = classify_level2_delta(
            pre.test_outcomes, post.test_outcomes, pre_was_fully_passing=pre.success,
        )
    aggregate_drop = _aggregate_count_drop(pre, post)

    reasons: List[str] = []
    blocking = False
    if level1.classification in TERMINAL_BLOCKING_CLASSIFICATIONS:
        blocking = True
        reasons.append(f"level1:{level1.classification.value}")
    for test_id, classification in level2.items():
        if classification in TERMINAL_BLOCKING_CLASSIFICATIONS:
            blocking = True
            reasons.append(f"level2:{test_id}:{classification.value}")
    if aggregate_drop:
        blocking = True
        reasons.append("aggregate_count_drop")

    level2_available = pre.test_outcomes is not None and post.test_outcomes is not None
    return BaselineDeltaResult(
        level1=level1, level2=level2, aggregate_drop_detected=aggregate_drop,
        blocking=blocking, blocking_reasons=tuple(reasons), level2_available=level2_available,
        level2_unavailable_reason=None if level2_available else (
            "no structured per-test parser recognized the "
            + ("PRE and POST" if pre.test_outcomes is None and post.test_outcomes is None
               else "PRE" if pre.test_outcomes is None else "POST")
            + " output; only the whole-invocation (level 1) comparison applies"
        ),
    )


def _pytest_delta(
    pre: ValidationOutcome, post: ValidationOutcome, level1: Level1Delta,
    stability: Optional[Dict[str, BaselineBehaviorEnvelope]],
) -> BaselineDeltaResult:
    """REG-R1: a comparison where either side is a pytest run. Both sides
    complete -> per-test authority (level 1 diagnostic only). Otherwise the
    whole-output comparison, failing closed: a failing POST suite blocks
    whatever level 1 says, since an aggregate match proves nothing about
    individual tests."""
    unavailable = [f"{side}:{evidence.reason if evidence is not None else 'PYTEST_EVIDENCE_MISSING'}"
                   for side, evidence in (("PRE", pre.pytest_evidence), ("POST", post.pytest_evidence))
                   if evidence is None or not evidence.complete]
    if unavailable:
        status = "; ".join(unavailable)
        legacy = _whole_output_delta(pre, post, level1)
        if post.success:
            return replace(legacy, pytest_evidence_status=status)
        return replace(legacy, blocking=True, pytest_evidence_status=status,
                       blocking_reasons=legacy.blocking_reasons + (f"pytest_evidence_incomplete:{status}",))
    per_test = classify_pytest_per_test_delta(pre.pytest_evidence, post.pytest_evidence, stability=stability)
    aggregate_drop = _aggregate_count_drop(pre, post)
    reasons = [f"level2:{test_id}:{classification.value}" for test_id, classification in per_test.level2.items()
               if classification in TERMINAL_BLOCKING_CLASSIFICATIONS]
    if aggregate_drop:
        reasons.append("aggregate_count_drop")
    return BaselineDeltaResult(
        level1=level1, level2=per_test.level2, aggregate_drop_detected=aggregate_drop,
        blocking=bool(reasons), blocking_reasons=tuple(reasons), level2_available=True,
        authority=PYTEST_PER_TEST_AUTHORITY, stability_required=per_test.stability_required,
        volatile_fields_ignored=per_test.volatile_fields_ignored, pytest_evidence_status="complete",
        unestablished_fields_ignored=per_test.unestablished_fields_ignored,
    )


def classify_baseline_delta(
    baseline: ValidationBaseline, post: ValidationOutcome, *, post_environment: Optional[str] = None,
    stability: Optional[Dict[str, BaselineBehaviorEnvelope]] = None,
) -> BaselineDeltaResult:
    """The one entry point kriya/workflow/workflow.py calls. Requires
    baseline.status == "captured" and baseline.outcome is not None - a
    caller must check baseline-indeterminate BEFORE calling this (see
    FAILURE_BEHAVIOR: indeterminate is a distinct terminal outcome, never
    routed through delta comparison at all).

    PRD-024: ``post_environment`` is the POST run's environment identity
    (``baseline_environment_identity``). When the baseline recorded one and
    they differ (e.g. an authorized PRD-011 toolchain migration), the runs
    are NOT_COMPARABLE: a PRE baseline from another toolchain proves nothing
    about which POST failures are pre-existing, so none is excused - every
    POST failure blocks, exactly as with no baseline, and a fully passing
    POST suite does not.

    REG-R1: when either side is a pytest run (it carries pytest evidence),
    ``_pytest_delta`` decides; ``stability`` is the untouched-baseline field
    stability measured for this baseline (kriya/workflow/pytest_stability.py).
    Every other runner is decided exactly as before."""
    if baseline.status != "captured" or baseline.outcome is None:
        raise ValueError("classify_baseline_delta requires a captured baseline with a real outcome")
    pre = baseline.outcome
    pre_environment = baseline.invocation.environment_fingerprint
    if pre_environment is not None and post_environment is not None and pre_environment != post_environment:
        return BaselineDeltaResult(
            level1=Level1Delta(DeltaClassification.NOT_COMPARABLE, pre.failure_fingerprint,
                               post.failure_fingerprint),
            level2={}, aggregate_drop_detected=False, blocking=not post.success,
            blocking_reasons=() if post.success else ("environment_not_comparable",),
            level2_available=False,
            level2_unavailable_reason="PRE and POST ran in different recorded environments",
        )
    level1 = classify_level1_delta(pre, post)
    if pre.pytest_evidence is not None or post.pytest_evidence is not None:
        return _pytest_delta(pre, post, level1, stability)
    return _whole_output_delta(pre, post, level1)


# --- Blocking-only evidence rendering (VAL-001 G1-DEVINV2, 2026-09-20) ------
#
# Closes a real, live-confirmed gap: kriya/workflow/workflow.py's own full-
# regression retry-context construction used to hand the Developer the ENTIRE
# raw pytest output on a blocking regression failure - in a real brownfield
# repo with substantial pre-existing test debt (proven live: 140 pre-existing
# failures alongside 0-1 genuinely candidate-attributable ones), that floods
# the repair prompt with noise the classify_baseline_delta() call above this
# section already had the structured information to exclude. A real live
# run produced a functionally correct Attempt-1 candidate (independently
# confirmed correct via review external to this module and to Kriya's own
# generation pipeline) that was then discarded because the raw-output-
# flooded repair prompt drove both the primary and fallback model into
# repeated malformed responses across 6 further attempts. These
# functions are pure text rendering only - no subprocess, no model call,
# consistent with this module's own "pure, deterministic comparison
# library" scope (see its top-of-file docstring); the caller
# (kriya/workflow/workflow.py) decides WHICH test ids are confirmed
# candidate-attributable (including any isolated-pristine-replay
# resolution of an ambiguous NOT_COMPARABLE entry) and passes only that set
# in here.

_PYTEST_FAILURES_SECTION_RE = re.compile(
    r"=+ FAILURES =+\n(.*?)(?:\n=+ (?:ERRORS|warnings summary|short test summary info) =+|\Z)",
    re.DOTALL,
)
_PYTEST_FAILURE_BLOCK_HEADER_RE = re.compile(r"^_{5,} (.+?) _{5,}\n", re.MULTILINE)


def _short_test_name(test_id: str) -> str:
    """`tests/foo.py::TestClass::test_name[param]` -> `test_name[param]`
    (pytest's own per-failure block header uses only the last `::`
    segment, never the file path or intermediate class name)."""
    return test_id.rsplit("::", 1)[-1]


def extract_test_failure_sections(
    raw_output: str, test_ids: Sequence[str], failure_details: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """Best-effort per-test isolation of pytest's own "FAILURES" section,
    keyed by the FULL test_id. Falls back to the short-summary FAILED/ERROR
    line alone (matching _PYTEST_SUMMARY_LINE_RE) when the detailed
    traceback block can't be located by header name (e.g. pytest truncated
    a very long parametrize id in its own header) - a requested test id is
    never silently dropped, and this never falls back to including the
    WHOLE raw_output, which is exactly the flooding this mechanism exists
    to avoid."""
    match = _PYTEST_FAILURES_SECTION_RE.search(raw_output or "")
    failures_body = match.group(1) if match else ""
    parts = _PYTEST_FAILURE_BLOCK_HEADER_RE.split(failures_body)
    # re.split with one capturing group returns [pre, header1, body1,
    # header2, body2, ..., trailing] - headers are odd indices.
    header_to_body = {
        parts[i].strip(): parts[i + 1] for i in range(1, len(parts) - 1, 2)
    }
    result: Dict[str, str] = {}
    for test_id in test_ids:
        short = _short_test_name(test_id)
        body = None
        for header, block_body in header_to_body.items():
            if header == short or header.startswith(short) or short.startswith(header):
                body = block_body
                break
        if body is not None:
            result[test_id] = f"____ {short} ____\n{body.strip()}"
            continue
        summary_match = re.search(
            rf"^(FAILED|ERROR)\s+{re.escape(test_id)}(?:\s+-\s+(.*))?$",
            raw_output or "", re.MULTILINE,
        )
        detail = _report_detail(test_id, failure_details or {})
        surefire_entry = None if summary_match or detail else re.search(
            rf"^\[(?:ERROR|WARNING)\]   {re.escape(test_id)}(?::\d+)?(?:\s+.*)?$", raw_output or "", re.MULTILINE)
        result[test_id] = (
            summary_match.group(0) if summary_match
            else f"FAILED {test_id}: {detail}" if detail  # the runner's own structured report (JVM)
            else f"FAILED {test_id}: {surefire_entry.group(0).strip()}" if surefire_entry  # Surefire's own Results entry
            else f"FAILED {test_id} (failure detail unavailable in raw output)"
        )
    return result


def _report_detail(test_id: str, failure_details: Mapping[str, str]) -> Optional[str]:
    """The structured report's detail of ``test_id``. Surefire's console names a test by its SIMPLE class (``BTest.two``) while the JUnit XML
    report names it fully qualified (``p.BTest.two``, MEASURED 2026-11-26): an exact identity, else the ONE report identity ending in
    ``.<test_id>``; two candidates (the same simple name in two packages) are ambiguous - no detail, never a guess."""
    if test_id in failure_details:
        return failure_details[test_id]
    matches = [identity for identity in failure_details if identity.endswith("." + test_id)]
    return failure_details[matches[0]] if len(matches) == 1 else None


def render_blocking_regression_evidence(
    *, baseline: "ValidationBaseline", confirmed_test_ids: Sequence[str], raw_output: str,
    failure_details: Optional[Mapping[str, str]] = None,
) -> str:
    """Builds the Developer-facing regression-failure text from ONLY the
    caller-confirmed candidate-attributable test ids - never the raw
    full-suite output. Each test gets its own isolated failure section (see
    extract_test_failure_sections) plus a concise PRE-status line, so a
    repair attempt receives exactly the evidence it needs and nothing a
    pre-existing, non-candidate failure would otherwise drown it in.
    Returns "" for an empty confirmed_test_ids - the caller is responsible
    for treating that as "nothing attributable" (see workflow.py's own
    REGRESSION_UNATTRIBUTED handling), never as "no failure to report"."""
    if not confirmed_test_ids:
        return ""
    pre_by_id = {
        o.test_id: o for o in (baseline.outcome.test_outcomes or ())
    } if baseline.outcome is not None else {}
    sections = extract_test_failure_sections(raw_output, confirmed_test_ids, failure_details)
    lines = [
        f"{len(confirmed_test_ids)} test(s) newly fail relative to the captured "
        "PRE-mutation baseline (every other full-regression failure is classified "
        "PRE_EXISTING_FAILURE and deliberately excluded from this evidence - it is "
        "not caused by this candidate):",
        "",
    ]
    for test_id in confirmed_test_ids:
        pre_status = (
            pre_by_id[test_id].status.value if test_id in pre_by_id
            else "PASS or absent (not in the PRE-mutation failing set)"
        )
        lines.append(f"=== {test_id} (PRE: {pre_status} -> POST: FAIL) ===")
        lines.append(sections.get(test_id, "(detail unavailable)"))
        lines.append("")
    return "\n".join(lines)


# --- Pre-mutation orchestration ---------------------------------------------
#
# `capture_brownfield_baselines()` is the ONE function kriya/workflow/
# workflow.py calls, kept deliberately thin at that call site (this is where
# the real capture/reuse/resume/hard-stop logic actually lives, unit-testable
# without a real git repo or a real PolymorphicValidator subprocess - both
# are injected as plain callables, never imported by this module). Ordering
# is mechanically testable: this function must be called, and must return,
# BEFORE workflow.py creates the sandbox worktree or calls the Developer -
# the caller enforces that by construction (this function has no side effect
# reaching into worktree/candidate state at all - it only reads
# workspace_path via the injected callables).

@dataclass(frozen=True)
class BrownfieldBaselineCaptureResult:
    targeted: Optional[ValidationBaseline]
    full_regression: Optional[ValidationBaseline]
    # Set only when full_regression_policy=="required" and that baseline
    # came back indeterminate - the caller must return this as an explicit
    # terminal result (FAILURE_BEHAVIOR: never silently proceed assuming
    # green) rather than continue toward the Developer.
    hard_stop_reason: Optional[str] = None
    # PRD-024: where the full-regression baseline came from - "captured" (run
    # now), "resume" (this run's own checkpoint) or "prior_full_suite" (an
    # earlier full-suite result describing exactly this starting state).
    full_regression_source: Optional[str] = None
    # REG-R1: why a checkpointed/prior baseline was NOT reused although it
    # matched (OLD_CHECKPOINT_INSUFFICIENT: a pytest baseline recorded
    # before per-test evidence existed); the baseline was captured afresh.
    reuse_rejections: Tuple[str, ...] = ()


def _normalized_targets(target_test: Optional[Union[str, Sequence[str]]]) -> Optional[Tuple[str, ...]]:
    """The one place a target_test value (str, sequence, or None) becomes
    the canonical, ordered tuple this module carries everywhere after -
    never re-derived, never joined into a string, never split back out of
    one. A single string normalizes to a 1-tuple (existing single-target
    behavior, unchanged in effect)."""
    if target_test is None:
        return None
    if isinstance(target_test, str):
        return (target_test,)
    return tuple(target_test)


def _selection_identity_for_targets(targets: Optional[Tuple[str, ...]]) -> str:
    """Deterministic, order-preserving, collision-free encoding of the
    complete ordered selection - json.dumps (never a joined string with an
    ad-hoc separator character that could theoretically collide with a real
    path) so two DIFFERENT orderings or DIFFERENT target sets can never
    produce the same selection_identity, and so `ValidationInvocation.
    matches()` (which compares this string) correctly detects a changed
    target_test value as a drift, never a silent reuse."""
    if targets is None:
        return "full_suite"
    return f"target_test:{json.dumps(list(targets))}"


def _capture_single_baseline(
    *, run_id: str, target_test: Optional[Tuple[str, ...]],
    run_validator: Callable[[Optional[Tuple[str, ...]]], Dict[str, Any]],
    compute_revision: Callable[[], Optional[str]], environment_identity: Optional[str] = None,
) -> ValidationBaseline:
    invocation = ValidationInvocation(
        command_identity=baseline_command_identity(target_test),
        selection_identity=_selection_identity_for_targets(target_test),
        environment_fingerprint=environment_identity,
        target_test=target_test,
    )
    workspace_revision = compute_revision()
    if workspace_revision is None:
        return capture_validation_baseline(
            workspace_revision=None, run_id=run_id, invocation=invocation, raw_result=None,
            indeterminate_reason="pristine workspace_revision could not be computed "
                                  "(not a git repository, or HEAD does not resolve)",
        )
    try:
        raw_result = run_validator(target_test)
    except Exception as validator_ex:
        return capture_validation_baseline(
            workspace_revision=workspace_revision, run_id=run_id, invocation=invocation,
            raw_result=None, indeterminate_reason=f"validator raised: {validator_ex}",
        )
    if raw_result is None:
        return capture_validation_baseline(
            workspace_revision=workspace_revision, run_id=run_id, invocation=invocation,
            raw_result=None, indeterminate_reason="validator returned no result",
        )
    return capture_validation_baseline(
        workspace_revision=workspace_revision, run_id=run_id, invocation=invocation, raw_result=raw_result,
    )


OLD_CHECKPOINT_INSUFFICIENT = "OLD_CHECKPOINT_INSUFFICIENT"


def _predates_pytest_evidence(payload: Dict[str, Any]) -> bool:
    """A serialized baseline written before REG-R1: its outcome has no
    ``pytest_evidence`` key at all (this format always writes it, None for
    a run that carried no per-test evidence - the comparator fails such a
    baseline closed). Never reinterpreted, never migrated."""
    outcome = payload.get("outcome")
    return isinstance(outcome, dict) and "pytest_evidence" not in outcome


def _reuse_or_capture(
    *, run_id: str, target_test: Optional[Tuple[str, ...]],
    resume_baseline: Optional[Dict[str, Any]],
    run_validator: Callable[[Optional[Tuple[str, ...]]], Dict[str, Any]],
    compute_revision: Callable[[], Optional[str]], environment_identity: Optional[str] = None,
    prior_baseline: Optional[Dict[str, Any]] = None, require_pytest_evidence: bool = False,
    rejections: Optional[List[str]] = None,
) -> Tuple[ValidationBaseline, str]:
    """The baseline and where it came from: this run's own checkpoint
    ("resume"), then an earlier full-suite result (``prior_baseline``,
    "prior_full_suite"), each reused only when its workspace revision and
    its invocation (command, selection, environment - which includes the
    validator's execution policy) match exactly; otherwise a fresh capture
    ("captured").

    REG-R1: with ``require_pytest_evidence`` (the workspace's test runner is
    pytest) a payload written before per-test evidence existed is not
    reused - it is re-established by a fresh capture, and
    ``OLD_CHECKPOINT_INSUFFICIENT:<source>`` is appended to ``rejections``."""
    invocation = ValidationInvocation(
        command_identity=baseline_command_identity(target_test),
        selection_identity=_selection_identity_for_targets(target_test),
        environment_fingerprint=environment_identity,
        target_test=target_test,
    )
    current_revision: List[Optional[str]] = []
    for source, payload in (("resume", resume_baseline), ("prior_full_suite", prior_baseline)):
        if payload is None:
            continue
        if require_pytest_evidence and _predates_pytest_evidence(payload):
            if rejections is not None:
                rejections.append(f"{OLD_CHECKPOINT_INSUFFICIENT}:{source}")
            continue
        try:
            candidate = ValidationBaseline.from_dict(payload)
            if candidate.invocation.command_identity != invocation.command_identity:
                # MAVEN-REGRESSION-FAE-001: recorded under another command - refused and captured again, and the refusal is recorded.
                if rejections is not None:
                    rejections.append(f"{COMMAND_IDENTITY_CHANGED}:{source}")
                continue
            if not current_revision:
                current_revision.append(compute_revision())
            # A prior result must be a completed run (never an environment
            # failure or timeout); resume keeps its existing rule.
            completed = candidate.outcome is not None and candidate.outcome.execution_status == "completed"
            if ((source == "resume" or completed)
                    and is_baseline_reusable(
                        candidate, current_workspace_revision=current_revision[0], invocation=invocation)):
                return candidate, source
        except Exception:
            pass  # malformed/legacy payload - fall through to a fresh capture, never raise
    return _capture_single_baseline(
        run_id=run_id, target_test=target_test,
        run_validator=run_validator, compute_revision=compute_revision,
        environment_identity=environment_identity,
    ), "captured"


def capture_brownfield_baselines(
    *, run_id: str,
    target_test: Optional[Union[str, Sequence[str]]],
    full_regression_policy: str,
    run_validator: Callable[[Optional[Tuple[str, ...]]], Dict[str, Any]],
    compute_revision: Callable[[], Optional[str]],
    resume_baseline_targeted: Optional[Dict[str, Any]] = None,
    resume_baseline_full_regression: Optional[Dict[str, Any]] = None,
    environment_identity: Optional[str] = None,
    prior_full_regression: Optional[Dict[str, Any]] = None,
    require_pytest_evidence: bool = False,
) -> BrownfieldBaselineCaptureResult:
    """`run_validator(target_test) -> {"success": bool, "output": str}` and
    `compute_revision() -> Optional[str]` are the caller's own thin wrappers
    around PolymorphicValidator.run_tests()/compute_workspace_content_hash()
    (both reused as-is, never reimplemented here) - injected so this
    function (and everything it calls) stays free of subprocess/git
    execution and fully deterministic to unit-test.

    `target_test` accepts a single string (existing behavior, unchanged in
    effect) or an ordered sequence of strings (VAL-001 G1-R3: an explicit,
    ordered, MULTI-target selection - e.g. the calibrated pair of C# test
    files) - normalized ONCE, here, into the canonical tuple every
    downstream call carries (`_normalized_targets()`), never re-parsed or
    re-joined anywhere else in this module.

    Captures a TARGETED baseline whenever `target_test` is set (regardless
    of `full_regression_policy`) and a FULL-REGRESSION baseline only when
    `full_regression_policy == "required"` - "disabled"/"auto" (today,
    "auto" behaves as "disabled" - see AutonomyConfig's own field
    docstring) capture neither, a complete no-op matching current
    behavior exactly.

    Resume/reuse: a checkpointed baseline dict is reused (never re-run)
    when its own pristine workspace_revision and invocation both still
    match current reality - repository drift transparently invalidates it
    and triggers a fresh capture, never a silent reuse across drift. A
    changed target_test SELECTION (a different file, a different order, an
    added/removed target) changes `selection_identity` and is therefore
    drift exactly like any other invocation change - never silently reused
    across a target_test edit.

    PRD-024: ``prior_full_regression`` is an earlier completed full-suite
    result (e.g. the previous milestone's terminal regression run, recorded
    against the workspace it left behind). It is reused as this run's
    full-regression baseline under exactly the same rule - same workspace
    content, command, selection and environment - instead of running the
    suite again."""
    normalized_target_test = _normalized_targets(target_test)
    rejections: List[str] = []
    targeted = None
    if normalized_target_test is not None:
        targeted, _ = _reuse_or_capture(
            run_id=run_id, target_test=normalized_target_test,
            resume_baseline=resume_baseline_targeted,
            run_validator=run_validator, compute_revision=compute_revision,
            environment_identity=environment_identity,
            require_pytest_evidence=require_pytest_evidence, rejections=rejections,
        )

    full_regression = None
    full_regression_source = None
    hard_stop_reason = None
    if full_regression_policy == "required":
        full_regression, full_regression_source = _reuse_or_capture(
            run_id=run_id, target_test=None,
            resume_baseline=resume_baseline_full_regression,
            run_validator=run_validator, compute_revision=compute_revision,
            environment_identity=environment_identity,
            prior_baseline=prior_full_regression,
            require_pytest_evidence=require_pytest_evidence, rejections=rejections,
        )
        if full_regression.status == "baseline_indeterminate":
            hard_stop_reason = (
                "brownfield_full_regression_baseline_policy is 'required' but a trustworthy "
                f"PRE-mutation baseline could not be established: {full_regression.indeterminate_reason}"
            )

    return BrownfieldBaselineCaptureResult(
        targeted=targeted, full_regression=full_regression, hard_stop_reason=hard_stop_reason,
        full_regression_source=full_regression_source, reuse_rejections=tuple(rejections),
    )
