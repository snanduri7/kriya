"""Approval helpers owned by AUTHORITY (full modularization, slice C3; MODULE-CONTRACTS.md §4).

Moved here unchanged (bodies, names, messages and reason codes):

* from ``kriya/workflow/runtime_command_approval.py`` (now a facade, removed in P1): the runtime-command subject, its fingerprint, the
  reviewability rule, the typed decision, the typed callback and ``ask``, the goal-authorship check (its own docstring follows below);
* from ``kriya/control/launch_approval.py`` (keeps the review record, the wait and the decision action; re-exports these names, removed
  in P1): the review kinds, the refusal codes and ``ApprovalRefused``, the candidate digest, the reviewer-section delimiter and
  ``split_reason``;
* from ``kriya/workflow/attempt.py`` (keeps both names as kernel adapters that raise its own ``Failure``): the two source-review
  decisions ``defer_execution_until_source_review`` and ``stale`` (the post-approval guard), with the stop text.

``RuntimeCommandReviewPort`` is what ``control.launch_approval`` takes as a parameter for the runtime-command review (fingerprint,
reviewability, decision type): it no longer imports the kernel-side module lazily. ``RUNTIME_COMMAND_REVIEW`` (this module's own
functions, looked up at call time) is the default every caller gets.

This module imports nothing from Kriya but the FOUNDATION redaction owner (pure, standard library only; S2d): it is a leaf of
AUTHORITY, so ``control.launch_approval`` and the kernel may import it at module level without a cycle.

S2d (OI-153, owner decision 2026-10-20 (c)): a runtime-command subject whose exact bytes carry a value the one redaction owner
hides (``commands_carry_secret``: a positional ``mysql -p<pw>``, ``sshpass -p <pw>``, a ``--token <pw>`` pair, ...) can be
reviewed faithfully by nobody - shown raw it discloses the secret, shown redacted it is not what runs - so it is never offered:
a plain (legacy) callback is not asked (``ask``), the desktop review is not recorded (``control.launch_approval``), and the
CLI's typed channel refuses with ``RUNTIME_COMMAND_SECRET_REFUSAL``. The operator's own authority is not a review and is
unchanged in what it may run: ``kriya generate --yes`` outside a launch, an autonomy mode without review, and (legacy
channel) a command the person wrote in the goal (``commands_authored_in_goal``, never asked).

--- moved from kriya/workflow/runtime_command_approval.py ---

Runtime-command approval: the typed subject a human is asked to approve before Kriya EXECUTES the generated application (GUI-RUNTIME-COMMAND-APPROVAL-001).

It is NOT a source-change approval (no files) and NOT a configuration approval (no durable authority). Its subject is exactly: the final argv list Kriya will run, in order, the
working directory, the input channel / stdin digest and the unit and criterion that asked for it. ``fingerprint`` is the digest of the part that decides WHAT RUNS (cwd, argv, input
channel, stdin digest); the criterion and unit identify why, and never change what executes.

Two call sites (kriya/workflow/attempt.py: the verification-only unit and the in-attempt gate) build the subject from the RESOLVED commands - after ``_resolve_run_command`` and the
runtime-verification contract - and execute that same resolved set. After the human answers, the call site derives the commands it is about to run again and compares fingerprints
(``approval_matches``): an approval of fingerprint A never executes fingerprint B.

Honest boundary (independent review of 52b89ea): the fingerprint binds the commands handed to the runtime executor. Two things happen AFTER that hand-off and are NOT in it: for a Python
project ``PolymorphicValidator._substitute_python_interpreter`` rewrites ``python``/``python3`` to the project's virtual-environment interpreter (it may also install dependencies, so it
cannot run before the review), and Kriya-owned build preparation (``_prepare_runtime``, ``_prepare_finite_command_runtime_artifacts``: e.g. ``mvn package`` when the command needs a
built artifact) runs first. The review copy says so; these are Kriya's own prerequisites, not commands a model chose. A callback that is a plain function (the terminal, the tests, every other caller) is asked the
legacy way - ``callback([], subject.reason)`` - so nothing outside a desktop launch changes.

Deliberately small: one subject, one optional channel on the existing callback. It is not an approval framework.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import sys
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from kriya.config.environment import PROJECT_PYTHON_INTERPRETER
from kriya.foundation.human_wait import human_wait
from kriya.foundation.redaction import redact_value

logger = logging.getLogger(__name__)

REVIEW_KIND = "runtime_command"
MAX_REVIEW_ROUNDS = 2        # the commands drifted while the person decided: ask again once, then decline (never run a changed command)
MAX_COMMANDS = 20
MAX_ARGV_CHARS = 4000


def _sha(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def stdin_digest(stdin_payload: Optional[str]) -> Optional[str]:
    return None if stdin_payload is None else _sha(stdin_payload)


def fingerprint_of(working_directory: str, commands: Any, input_channel: str, stdin_sha256: Optional[str]) -> str:
    """The digest of what decides WHAT RUNS: cwd, the argv lists in order, the input channel and the stdin digest."""
    return _sha(json.dumps({"cwd": working_directory, "commands": [list(c) for c in commands], "input_channel": input_channel, "stdin_sha256": stdin_sha256},
                           separators=(",", ":"), sort_keys=True))


@dataclass(frozen=True)
class RuntimeCommandSubject:
    """What the person approves. ``commands`` are the FINAL argv lists (resolved, contract applied); ``reason`` is the legacy prompt text, used only by a callback that does
    not understand the typed subject."""

    unit_id: Optional[str]
    criterion: str
    working_directory: str
    commands: Tuple[Tuple[str, ...], ...]
    input_channel: str
    stdin_sha256: Optional[str]
    reason: str
    environment_names: Tuple[str, ...] = ()   # names only, never values; Kriya passes no extra environment to the verification run
    incomplete_reason: Optional[str] = None   # the runtime-verification contract could not be satisfied: nothing will run, so nothing is asked (not part of the fingerprint)

    @property
    def fingerprint(self) -> str:
        return fingerprint_of(self.working_directory, self.commands, self.input_channel, self.stdin_sha256)


_WHITESPACE = re.compile(r"\s+")
# Interpreters that run CODE passed as an argument, and tools that move data over a network: a command naming them is never "the user's own words" however it is written (the person wrote a
# command line, not a program; review shows exactly what it would do).
_CODE_INTERPRETERS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh", "python", "python2", "python3", "node", "nodejs", "deno", "ruby", "perl", "php", "osascript", "powershell", "pwsh"})
_CODE_FLAGS = frozenset({"-c", "-e", "-E", "-p", "--eval", "--command", "-Command", "-EncodedCommand"})
_NETWORK_TOOLS = frozenset({"curl", "wget", "nc", "ncat", "netcat", "ssh", "scp", "sftp", "ftp", "telnet", "socat"})
_NEGATION = re.compile(r"\b(?:not|never|no|don't|dont|doesn't|doesnt|do not|without|avoid|shouldn't|mustn't|cannot|can't|nor)\b", re.IGNORECASE)
_NEGATION_WINDOW_WORDS = 6


def _same_resolved_tool(written: str, argv0: str) -> bool:
    """``argv0`` is only a PATH-resolved form of ``written`` when it is absolute and is exactly what PATH resolves ``written`` to (or Kriya's own interpreter for a python the user named).
    (The canonical project interpreter is decided by ``_authored_spellings``, not here.)"""
    if not os.path.isabs(argv0):
        return False
    resolved = shutil.which(os.path.basename(argv0))
    real = os.path.realpath(argv0)
    if resolved is not None and os.path.realpath(resolved) == real:
        return True
    return os.path.basename(argv0).startswith("python") and real == os.path.realpath(sys.executable)


def _authored_spellings(argv: Any) -> List[str]:
    """The command lines a user could have WRITTEN for ``argv`` (whitespace-normalised, joined). Always the argv as it stands; plus, when the executable is a PATH-resolved absolute form of the name
    the user wrote, that name with the same arguments; plus, for exactly the canonical project interpreter (``PROJECT_PYTHON_INTERPRETER``, the effective argv of a bare ``python``/``python3`` in a Python
    workspace), ``python`` or ``python3`` with the SAME arguments. Nothing else: not ``./python``, not ``.kriya/venv/bin/python3``, not another venv or any other path that merely ends in ``python``,
    not a different script or an added argument (the arguments must be identical)."""
    written = [" ".join(argv)]
    if len(argv) > 0 and argv[0] == PROJECT_PYTHON_INTERPRETER:
        written.extend(" ".join((launcher, *argv[1:])) for launcher in ("python", "python3"))
    elif len(argv) > 0 and argv[0] != os.path.basename(argv[0]) and _same_resolved_tool(os.path.basename(argv[0]), argv[0]):
        written.append(" ".join((os.path.basename(argv[0]), *argv[1:])))
    return written


def _is_code_or_network_command(argv: Any) -> bool:
    name = os.path.basename(str(argv[0]))
    if name in _NETWORK_TOOLS:
        return True
    return name in _CODE_INTERPRETERS and any(str(a) in _CODE_FLAGS for a in argv[1:])


def _negated(text: str, start: int) -> bool:
    """A mention shortly after a negation ("never run rm -rf build", "do not run python main.py") is the user forbidding the command, not writing it."""
    words = text[:start].split()[-_NEGATION_WINDOW_WORDS:]
    return _NEGATION.search(" ".join(words)) is not None


def commands_authored_in_goal(commands: Any, goal: str, stdin_sha256: Optional[str] = None) -> bool:
    """True only when EVERY command that will execute is the user's own, exact words: its argv appears verbatim (whitespace-normalised, on word boundaries) in the user's goal text,
    in the order the goal wrote them, and nothing Kriya or a model added exists (no synthetic stdin). The executable must be the one the user WROTE: a different ``argv[0]`` is accepted
    only when it is the absolute path PATH resolves that name to (or Kriya's own interpreter for ``python``) - never ``./mvn`` or ``/tmp/x/python``. A single bare word (``make``, ``pytest``,
    ``python``) is not a command line: it counts only inside backticks or quotes. A mention that follows a negation ("never run ...") is not authorship. Interpreters given code to run
    (``bash -c ...``, ``python -c ...``) and network tools are never authored-exempt. A goal that merely NAMES a tool, a judge-invented command, an added or reordered argument, a substituted
    executable or an appended input are not authorship. The judge's own ``command_source`` label is never consulted: it is a model's claim, and this is the deterministic check of it."""
    if stdin_sha256 is not None or not commands:
        return False
    text = _WHITESPACE.sub(" ", goal or "")
    position = 0
    for argv in commands:
        if not argv or not all(isinstance(a, str) and a for a in argv) or _is_code_or_network_command(argv):
            return False
        written = _authored_spellings(argv)
        found = None
        for candidate in dict.fromkeys(written):
            for match in re.finditer(r"(?<![\w./-])" + re.escape(candidate) + r"(?![\w-])", text):
                if match.start() < position or _negated(text, match.start()):
                    continue
                if len(argv) == 1 and not (text[max(0, match.start() - 1):match.start()] in "`'\"" and text[match.end():match.end() + 1] in "`'\""):
                    continue
                if found is None or match.start() < found.start():
                    found = match
                break
        if found is None:
            return False
        position = found.end()
    return True


def build_subject(*, unit_id: Optional[str], criterion: str, working_directory: str, commands: List[List[str]], input_channel: str,
                  stdin_payload: Optional[str], reason: str, incomplete_reason: Optional[str] = None) -> RuntimeCommandSubject:
    return RuntimeCommandSubject(unit_id=unit_id, criterion=criterion, working_directory=working_directory, commands=tuple(tuple(str(a) for a in c) for c in commands),
                                 input_channel=input_channel or "none", stdin_sha256=stdin_digest(stdin_payload), reason=reason, incomplete_reason=incomplete_reason)


def reviewable(subject: RuntimeCommandSubject) -> bool:
    """A command set that cannot be shown in full is not offered for approval (an unreviewable command is never approved)."""
    return (0 < len(subject.commands) <= MAX_COMMANDS and all(c and all(isinstance(a, str) for a in c) and sum(len(a) for a in c) <= MAX_ARGV_CHARS for c in subject.commands)
            and bool(subject.working_directory))


def commands_carry_secret(commands: Any) -> bool:
    """S2d (OI-153 (c)): True when any command, read WHOLE as an argv (a ``--token`` pair, a command's own positional grammar),
    carries a value the one redaction owner hides - no human review of those exact bytes can be faithful."""
    return any(redact_value(list(c)) != list(c) for c in commands)


# What the person is told instead of a review (the launch record's ``approval_required`` reason, the terminal line, the log
# line of a legacy channel). At most 400 characters: the launch record keeps that much of a reason.
RUNTIME_COMMAND_SECRET_REFUSAL = (
    "Not offered for review: the command carries a password or token on its command line. Shown as written it would expose "
    "the secret, shown hidden you would approve bytes you cannot read, so nothing ran. Pass the secret on stdin, in a file "
    "or the environment (docker login --password-stdin, sshpass -f), or authorize it yourself: kriya generate --yes in "
    "a terminal, or an autonomy mode without review."
)


@dataclass(frozen=True)
class RuntimeCommandDecision:
    """``approved_fingerprint`` is the fingerprint the human's approval is durably bound to; None when not approved."""

    approved_fingerprint: Optional[str]

    @property
    def approved(self) -> bool:
        return self.approved_fingerprint is not None


class TypedApprovalCallback:
    """The approval callback of a desktop launch: a plain ``callback(files, reason)`` for every legacy approval AND one typed channel for the runtime-command subject."""

    def __init__(self, change_callback: Callable[[List[Any], str], Any], runtime_command_callback: Callable[[RuntimeCommandSubject], Any],
                 verifier_repair_callback: Optional[Callable[["VerifierRepairSubject"], Any]] = None,
                 verifier_semantic_callback: Optional[Callable[["VerifierSemanticSubject"], Any]] = None,
                 plan_review_callback: Optional[Callable[["PlanReviewSubject"], Any]] = None) -> None:
        # The fifth typed subject (PLAN-REVIEW-001). None = never asked: the run continues as it always did (CLI, CI, qualification).
        self.plan_review = plan_review_callback
        self._change_callback = change_callback
        self.runtime_command_review = runtime_command_callback
        # The third typed subject (VERIFIER_DEFECT_REPAIR_AUTHORIZATION). None = this channel cannot put it to a person: it is then never asked.
        self.verifier_repair_review = verifier_repair_callback
        # The fourth typed subject (VERIFIER_SEMANTIC_REVIEW, WS3-B). None = never asked: no semantic authority is obtained.
        self.verifier_semantic_review = verifier_semantic_callback

    def __call__(self, files: List[Any], reason: str) -> Any:
        return self._change_callback(files, reason)


class ApprovalDecision(str, Enum):
    """The closed vocabulary of an approval decision. UNAVAILABLE is "no decision could be obtained" and is NOT a decline: nobody said no."""

    APPROVED = "approved"
    DECLINED = "declined"
    UNAVAILABLE = "unavailable"

    def __bool__(self) -> bool:
        # A str member is truthy by its text, so `if outcome.decision:` would read DECLINED and UNAVAILABLE as approval: same fail-loud rule as ApprovalOutcome.
        raise TypeError("an ApprovalDecision has no truth value; compare it with `is` or read ApprovalOutcome.approved / .declined / .unavailable")


# The closed reason-code table of an approval outcome (key policy on the code, never on prose). The pairing with the decision is enforced by ApprovalOutcome.
APPROVAL_GRANTED = "APPROVAL_GRANTED"                          # APPROVED: an explicit approval
APPROVAL_DECLINED = "APPROVAL_DECLINED"                        # DECLINED: a person (or the terminal prompt) said no
APPROVAL_LAUNCH_CANNOT_ASK = "APPROVAL_LAUNCH_CANNOT_ASK"      # UNAVAILABLE: a desktop launch has no approval action for this decision (an empty change set, a policy action) or could not record the review
APPROVAL_REVIEW_EXPIRED = "APPROVAL_REVIEW_EXPIRED"            # UNAVAILABLE: the review ended with no decision (expired, the host went away, the wait was interrupted)
APPROVAL_DECISION_NOT_RECORDED = "APPROVAL_DECISION_NOT_RECORDED"  # UNAVAILABLE: no decision was captured - one arrived but could not be made durable, or a terminal prompt ended without an explicit y/n (EOF, bare Enter, Ctrl-C) - so it is not honoured either way
APPROVAL_RESULT_UNRECOGNIZED = "APPROVAL_RESULT_UNRECOGNIZED"  # UNAVAILABLE: the callback answered with something that is neither a bool nor an ApprovalOutcome (never read through truthiness)
APPROVAL_CHANNEL_UNAVAILABLE = "APPROVAL_CHANNEL_UNAVAILABLE"  # UNAVAILABLE: a desktop launch's private review channel was not provided or failed closed (D2 M2), so no decision could be obtained - never a file fallback
UNAVAILABLE_REASON_CODES = (APPROVAL_LAUNCH_CANNOT_ASK, APPROVAL_REVIEW_EXPIRED, APPROVAL_DECISION_NOT_RECORDED, APPROVAL_RESULT_UNRECOGNIZED, APPROVAL_CHANNEL_UNAVAILABLE)
APPROVAL_REASON_CODES = (APPROVAL_GRANTED, APPROVAL_DECLINED, *UNAVAILABLE_REASON_CODES)


@dataclass(frozen=True)
class ApprovalOutcome:
    """The canonical answer of the general approval callback (``callback(files, reason)``): a closed decision and the reason code that explains it.

    It deliberately has NO truth value: a site that wrote ``if approved:`` on an outcome would read UNAVAILABLE or DECLINED as approval, so ``bool(outcome)`` raises. Read ``.approved``."""

    decision: ApprovalDecision
    reason_code: str

    def __post_init__(self) -> None:
        expected = {ApprovalDecision.APPROVED: (APPROVAL_GRANTED,), ApprovalDecision.DECLINED: (APPROVAL_DECLINED,), ApprovalDecision.UNAVAILABLE: UNAVAILABLE_REASON_CODES}
        if not isinstance(self.decision, ApprovalDecision) or self.reason_code not in expected[self.decision]:
            raise ValueError(f"approval outcome {self.decision!r} cannot carry reason code {self.reason_code!r}")

    def __bool__(self) -> bool:
        raise TypeError("an ApprovalOutcome has no truth value; read .approved / .declined / .unavailable")

    @property
    def approved(self) -> bool:
        return self.decision is ApprovalDecision.APPROVED

    @property
    def declined(self) -> bool:
        return self.decision is ApprovalDecision.DECLINED

    @property
    def unavailable(self) -> bool:
        return self.decision is ApprovalDecision.UNAVAILABLE

    @classmethod
    def approve(cls) -> "ApprovalOutcome":
        return cls(ApprovalDecision.APPROVED, APPROVAL_GRANTED)

    @classmethod
    def decline(cls) -> "ApprovalOutcome":
        return cls(ApprovalDecision.DECLINED, APPROVAL_DECLINED)

    @classmethod
    def unavailable_because(cls, reason_code: str) -> "ApprovalOutcome":
        return cls(ApprovalDecision.UNAVAILABLE, reason_code)


def classify_approval_answer(answer: Any) -> ApprovalOutcome:
    """The ONE classification of an approval callback's RESOLVED answer: an ApprovalOutcome is itself; a real ``bool`` is the legacy answer (True -> APPROVED, False -> DECLINED);
    anything else - None, a number, a string, a mock, a still-unresolved awaitable - is UNAVAILABLE, never read through Python truthiness (an unresolved Task is truthy)."""
    if isinstance(answer, ApprovalOutcome):
        return answer
    if isinstance(answer, bool):
        return ApprovalOutcome.approve() if answer else ApprovalOutcome.decline()
    if inspect.iscoroutine(answer):
        answer.close()  # never awaited: do not leave a "coroutine was never awaited" warning behind a refusal
    logger.warning("approval callback answered with %s, which is neither a bool nor an ApprovalOutcome: not approved", type(answer).__name__)
    return ApprovalOutcome.unavailable_because(APPROVAL_RESULT_UNRECOGNIZED)


async def await_if_awaitable(answer: Any) -> Any:
    """Resolve ``answer`` when it is ANY awaitable (a coroutine, an asyncio Task or Future, an object with ``__await__``); anything else is returned as is. An exception raised by the
    awaitable propagates unchanged - an approval that failed is never an approval."""
    return await answer if inspect.isawaitable(answer) else answer


async def resolve_approval_result(answer: Any) -> ApprovalOutcome:
    """Resolve what an approval callback returned (sync or any awaitable) into the canonical ApprovalOutcome. Exceptions propagate (each caller keeps its own fail-closed policy for them)."""
    return classify_approval_answer(await await_if_awaitable(answer))


async def resolve_approval(callback: Callable[..., Any], files: List[Any], reason: str) -> ApprovalOutcome:
    """Ask the general approval callback and resolve its answer. The ONE place a caller turns ``callback(files, reason)`` into a decision: no caller resolves a coroutine and then
    tests the object's truthiness itself."""
    with human_wait():
        return await resolve_approval_result(callback(files, reason))


async def ask(callback: Callable[..., Any], subject: RuntimeCommandSubject) -> RuntimeCommandDecision:
    """Ask for the subject. A typed callback answers with the fingerprint its approval is bound to; a legacy callback's answer is resolved first, and only an APPROVED outcome is bound to the subject it was shown."""
    if isinstance(callback, TypedApprovalCallback):
        if not reviewable(subject):
            return RuntimeCommandDecision(None)
        with human_wait():
            answer = await await_if_awaitable(callback.runtime_command_review(subject))
        return answer if isinstance(answer, RuntimeCommandDecision) else RuntimeCommandDecision(None)
    if commands_carry_secret(subject.commands):
        # S2d: a plain callback shows ``subject.reason`` (which quotes the commands) through the redactor and cannot say
        # whether it would prompt or auto-approve; it is not asked. Fail closed: nothing runs.
        logger.warning(RUNTIME_COMMAND_SECRET_REFUSAL)
        return RuntimeCommandDecision(None)
    outcome = await resolve_approval(callback, [], subject.reason)
    return RuntimeCommandDecision(subject.fingerprint if outcome.approved else None)


def approval_matches(decision: RuntimeCommandDecision, about_to_run: RuntimeCommandSubject) -> bool:
    """True only when the approval is bound to exactly what is about to execute."""
    return decision.approved_fingerprint is not None and decision.approved_fingerprint == about_to_run.fingerprint


# ----------------------------------------------------------------------------- verifier-defect repair authorization (owner rulings 2026-11-13, Scenario-A run 9)

VERIFIER_REPAIR_QUESTION = "Does this verifier expectation conflict with the canonical contract, authorizing one verifier repair?"
VERIFIER_REPAIR_NOTICE = (
    "Kriya never repairs a verifier on its own: a failing verifier is evidence against the code it checks. Only your decision here authorizes ONE "
    "repair of exactly this verifier, in this run. The repaired verifier must still be approved as source, must reject the pre-repair owner code "
    "and must pass against the repaired owner code, or it is refused. Declining changes nothing: the failure goes back to the owner as evidence."
)
VERIFIER_REPAIR_MAX_FILES = 8
VERIFIER_REPAIR_MAX_SOURCE_CHARS = 200_000
VERIFIER_REPAIR_MAX_OUTCOME_CHARS = 12_000


@dataclass(frozen=True)
class VerifierRepairSubject:
    """What the person is asked: whether ONE exact verifier candidate, in one recovery episode of one run, holds an expectation that conflicts with the
    canonical contract. It is a SEMANTIC authorization, not a source approval (the repaired verifier is reviewed and approved as source separately) and not
    a durable grant: ``fingerprint`` covers every binding below, the decision is bound to that fingerprint, and the caller recomputes it immediately
    before the repair (``verifier_repair_matches``) - any changed binding makes the authorization stale.

    Bindings: run, plan hash, recovery plan and generation, verifier unit, owner unit, the verifier's paths and byte digests (V0), the goal and
    verification-contract digests, the owner's pre-repair (O0) and repaired (O1) path/digest sets, and the identities of the two deterministic gate
    failures under review. The remaining fields are what is SHOWN (each is the text one of those digests was taken over, or a gate's own output):
    never a model's conclusion."""

    run_id: str
    plan_hash: str
    recovery_plan_id: str
    recovery_generation: int
    verifier_unit_id: str
    owner_unit_id: str
    verifier_files: Tuple[Tuple[str, str], ...]              # (path, sha256 of the exact bytes) - V0
    goal_digest: str
    verification_contract_digest: Optional[str]
    pre_repair_owner_files: Tuple[Tuple[str, str], ...]      # O0
    repaired_owner_files: Tuple[Tuple[str, str], ...]        # O1
    pre_repair_failure_identity: Optional[str]               # V0 against O0: the failure that reopened the owner
    replay_failure_identity: str                             # V0 against O1: the replay failure under review
    # shown, not separately bound
    contract_text: str = ""
    verifier_sources: Tuple[Tuple[str, str], ...] = ()       # (path, exact text)
    pre_repair_outcome: str = ""
    replay_outcome: str = ""
    replay_failure_type: str = ""

    @property
    def fingerprint(self) -> str:
        return _sha(json.dumps({
            "run_id": self.run_id, "plan_hash": self.plan_hash, "recovery_plan_id": self.recovery_plan_id,
            "recovery_generation": self.recovery_generation, "verifier_unit_id": self.verifier_unit_id, "owner_unit_id": self.owner_unit_id,
            "verifier_files": [list(pair) for pair in self.verifier_files], "goal_digest": self.goal_digest,
            "verification_contract_digest": self.verification_contract_digest,
            "pre_repair_owner_files": [list(pair) for pair in self.pre_repair_owner_files],
            "repaired_owner_files": [list(pair) for pair in self.repaired_owner_files],
            "pre_repair_failure_identity": self.pre_repair_failure_identity, "replay_failure_identity": self.replay_failure_identity,
        }, separators=(",", ":"), sort_keys=True))


def verifier_repair_reviewable(subject: VerifierRepairSubject) -> bool:
    """An authorization that cannot be shown exactly is never offered: every verifier file's text must be present, bounded and unchanged by the one
    redaction owner (shown redacted it would not be the bytes the digest binds), and so must the contract text."""
    paths = [path for path, _digest in subject.verifier_files]
    sources = dict(subject.verifier_sources)
    if not paths or len(paths) > VERIFIER_REPAIR_MAX_FILES or sorted(sources) != sorted(paths):
        return False
    if not subject.contract_text or not subject.replay_failure_identity or not subject.pre_repair_owner_files:
        return False
    texts = [*sources.values(), subject.contract_text]
    return all(isinstance(text, str) and 0 < len(text) <= VERIFIER_REPAIR_MAX_SOURCE_CHARS and redact_value(text) == text for text in texts)


@dataclass(frozen=True)
class VerifierRepairDecision:
    """``approved_fingerprint`` is the subject fingerprint the person's authorization is bound to; None when not authorized (declined, cancelled,
    expired, no channel: the caller treats them alike - no repair)."""

    approved_fingerprint: Optional[str]

    @property
    def approved(self) -> bool:
        return self.approved_fingerprint is not None


async def ask_verifier_repair(callback: Any, subject: VerifierRepairSubject) -> VerifierRepairDecision:
    """Ask for the authorization. ONLY a typed callback with a verifier-repair channel is asked: a plain ``callback(files, reason)`` cannot show the
    subject or bind its answer to it, and an auto-approving caller is not a person's semantic judgement - so it is not asked and nothing is authorized."""
    review = getattr(callback, "verifier_repair_review", None) if isinstance(callback, TypedApprovalCallback) else None
    if review is None or not verifier_repair_reviewable(subject):
        return VerifierRepairDecision(None)
    with human_wait():
        answer = await await_if_awaitable(review(subject))
    return answer if isinstance(answer, VerifierRepairDecision) else VerifierRepairDecision(None)


def verifier_repair_matches(decision: VerifierRepairDecision, about_to_repair: VerifierRepairSubject) -> bool:
    """True only when the authorization is bound to exactly the repair about to start."""
    return decision.approved_fingerprint is not None and decision.approved_fingerprint == about_to_repair.fingerprint


# ----------------------------------------------------------------------------- review kinds, refusal codes, candidate digest (moved from kriya/control/launch_approval.py)

REFUSAL_CODES = ("INVALID_REQUEST", "LAUNCH_NOT_FOUND", "LAUNCH_RECORD_UNREADABLE", "WRONG_WORKSPACE", "LAUNCH_ENDED", "LAUNCH_NOT_ACTIVE", "NOT_PENDING",
                 "STALE_REVIEW", "ALREADY_DECIDED", "REVIEW_EXPIRED", "DECISION_NOT_RECORDED", "WRONG_REVIEW_KIND",
                 "CAPABILITY_MISMATCH")  # D2 M2: the waiter's refusal of a decision that does not carry the live capability
# The two subjects a launch can hold for a human. A decision names the kind it is for, and `decide` refuses it for a review of the other kind: the change-approval action can never
# approve a runtime-command review, nor the reverse.
KIND_CHANGE, KIND_RUNTIME = "change_approval", "runtime_command"
KIND_VERIFIER_REPAIR = "verifier_defect_repair_authorization"
KIND_VERIFIER_SEMANTIC = "verifier_semantic_review"
KIND_PLAN_REVIEW = "plan_review"   # PLAN-REVIEW-001: the person's confirmation of the validated plan before any Developer generation
KINDS = (KIND_CHANGE, KIND_RUNTIME, KIND_VERIFIER_REPAIR, KIND_VERIFIER_SEMANTIC, KIND_PLAN_REVIEW)

# VERIFIER-SEMANTIC-REVIEW-001 (WS3-B): a decision is valid per REVIEW KIND, never globally. The three earlier kinds keep exactly the binary vocabulary; the
# semantic review has its own three words and accepts neither "approve" nor "reject" (on the replay card "approve" means the verifier is WRONG - the opposite
# polarity - so the words are never shared). The one closed table; the wire owner (kriya/control/review_channel.py) and the waiter both read it.
DECISION_APPROVE, DECISION_REJECT = "approve", "reject"
BINARY_DECISIONS = (DECISION_APPROVE, DECISION_REJECT)
EXPECTATION_VALID, EXPECTATION_INVALID, CANNOT_DECIDE = "expectation_valid", "expectation_invalid", "cannot_decide"
VERIFIER_SEMANTIC_DECISIONS = (EXPECTATION_VALID, EXPECTATION_INVALID, CANNOT_DECIDE)
DECISIONS_BY_KIND: Dict[str, Tuple[str, ...]] = {
    KIND_CHANGE: BINARY_DECISIONS, KIND_RUNTIME: BINARY_DECISIONS, KIND_VERIFIER_REPAIR: BINARY_DECISIONS,
    KIND_VERIFIER_SEMANTIC: VERIFIER_SEMANTIC_DECISIONS,
    KIND_PLAN_REVIEW: ("approve", "request_changes", "cancel"),
}
ALL_DECISIONS = tuple(dict.fromkeys(word for words in DECISIONS_BY_KIND.values() for word in words))


def decision_valid_for_kind(kind: Any, decision: Any) -> bool:
    """True only when ``decision`` is one of the closed words of exactly ``kind`` (an unknown kind has none)."""
    return isinstance(kind, str) and isinstance(decision, str) and decision in DECISIONS_BY_KIND.get(kind, ())
WORKING_DIRECTORY_KIND = "ISOLATED_WORKTREE"   # Kriya runs verification in its isolated candidate worktree, never in the project folder


def verifier_repair_entry_verified(entry: Any) -> bool:
    """Kriya's read-time proof of a recorded verifier-repair review, for whoever is about to show it: the fingerprint re-computed from the recorded bindings is the
    digest the decision must carry, every shown verifier source is the bytes its bound digest names, and the contract text is the text the goal digest was taken
    over. A record that was altered, or whose displayed text is not what the fingerprint binds, is not verified - and is then never offered for approval."""
    def pairs(items: Any) -> Optional[tuple]:
        if not isinstance(items, list) or not all(isinstance(item, dict) and isinstance(item.get("path"), str) and isinstance(item.get("sha256"), str) for item in items):
            return None
        return tuple((item["path"], item["sha256"]) for item in items)

    try:
        if not isinstance(entry, dict) or entry.get("kind") != KIND_VERIFIER_REPAIR:
            return False
        bindings, files = entry.get("bindings"), entry.get("verifier_files")
        verifier, before, after = pairs(files), pairs(entry.get("pre_repair_owner_files")), pairs(entry.get("repaired_owner_files"))
        contract = entry.get("contract_text")
        if not isinstance(bindings, dict) or not verifier or before is None or after is None or not isinstance(contract, str):
            return False
        if any(not isinstance(item.get("source"), str) or hashlib.sha256(item["source"].encode("utf-8")).hexdigest() != item["sha256"] for item in files):
            return False
        if hashlib.sha256(contract.encode("utf-8", errors="replace")).hexdigest() != bindings.get("goal_digest") or entry.get("contract_digest") != bindings.get("goal_digest"):
            return False
        subject = VerifierRepairSubject(
            run_id=bindings["run_id"], plan_hash=bindings["plan_hash"], recovery_plan_id=bindings["recovery_plan_id"],
            recovery_generation=bindings["recovery_generation"], verifier_unit_id=entry["verifier_unit_id"], owner_unit_id=entry["owner_unit_id"],
            verifier_files=verifier, goal_digest=bindings["goal_digest"], verification_contract_digest=bindings.get("verification_contract_digest"),
            pre_repair_owner_files=before, repaired_owner_files=after, pre_repair_failure_identity=bindings.get("pre_repair_failure_identity"),
            replay_failure_identity=bindings["replay_failure_identity"],
        )
        digest = entry.get("candidate_digest")
        return isinstance(digest, str) and digest == entry.get("authorization_fingerprint") == subject.fingerprint
    except (KeyError, TypeError, ValueError):
        return False


# ----------------------------------------------------------------------------- verifier semantic review (VERIFIER-SEMANTIC-REVIEW-001, WS3-B, owner ruling 2026-11-14)

VERIFIER_SEMANTIC_QUESTION = "Is what this verifier expects correct under the canonical contract?"
VERIFIER_SEMANTIC_NOTICE = (
    "A generated verifier is candidate evidence: neither its pass nor its failure is the truth about the contract. Only your decision here gives its "
    "expectation semantic authority, for exactly these verifier bytes in this run. 'Expectation is valid' accepts the expectation. For a FAILING "
    "verifier that makes its failure evidence against the production code: Kriya may then reopen the one production owner that failure "
    "identifies and change that code, within its bounded recovery, until the accepted expectation holds. It covers the failing expectation(s) "
    "shown in this review; a different failing set of the same verifier is asked again. 'Expectation is invalid' permits ONE regeneration of "
    "this verifier, reviewed and gated as source. 'Cannot decide' changes nothing and sends the run to review."
)
# VERIFIER-SEMANTIC-FAILING-EXPECTATION-001 (Stage C run 20261119T200403-218cbbf6, owner ruling 2026-11-19). MEASURED: a three-test verifier failed
# on ONE out-of-contract test; the review asked about the whole file, did not name the failing test, and said a valid answer "authorizes no change"
# although a valid answer reopened the production owner (VERIFIER-FAILURE-OWNER-CORROBORATION-001). For a failing verifier whose failing test
# identities are known the question is about THOSE expectations, and they are shown first with the gate's own detail.
VERIFIER_SEMANTIC_FAILING_QUESTION = "Is each FAILING expectation shown above correct under the canonical contract?"
VERIFIER_SEMANTIC_FAILING_IDENTITY_UNAVAILABLE = (
    "The gate's structured report did not identify which test(s) of this verifier failed: the failing expectation cannot be shown individually. "
    "Read the gate output below; if you cannot tell which expectation failed, answer cannot_decide."
)
VERIFIER_SEMANTIC_EXPECTATION_DETAIL_MAX_CHARS = 400
VERIFIER_SEMANTIC_MAX_FAILING_EXPECTATIONS = 64


def failing_expectations_identity(identities: Any) -> str:
    """The failure identity of a failing verifier: the digest over its failing test identities, in order (what ``VerifierSemanticSubject.failure_identity``
    binds). One definition, so what is SHOWN (``failing_expectations``) can be held to what is BOUND."""
    return hashlib.sha256("\n".join(identities).encode("utf-8")).hexdigest()


def verifier_semantic_failing_expectations(identities: Any, details: Any) -> Tuple[Tuple[str, str], ...]:
    """(test identity, the gate's own failure detail) for each failing identity, in the given order. A detail is the structured report's own text
    or "" - never guessed: a missing, over-long or multi-line detail, or one the redaction owner would change, is shown as absent."""
    shown = []
    for identity in identities:
        detail = details.get(identity) if isinstance(details, dict) else None
        usable = (isinstance(detail, str) and 0 < len(detail) <= VERIFIER_SEMANTIC_EXPECTATION_DETAIL_MAX_CHARS
                  and not any(ord(char) < 32 or ord(char) == 127 for char in detail) and redact_value(detail) == detail)
        shown.append((identity, detail if usable else ""))
    return tuple(shown)
REVIEW_PHASE_PASSING, REVIEW_PHASE_FAILING = "passing_verifier", "failing_verifier"
VERIFIER_SEMANTIC_PHASES = (REVIEW_PHASE_PASSING, REVIEW_PHASE_FAILING)
VERIFIER_SEMANTIC_MAX_ITEMS = 64          # criteria + invariants shown on one review
VERIFIER_SEMANTIC_NOT_ASKED = "VERIFIER_SEMANTIC_NOT_ASKED"   # no typed channel, or the subject cannot be shown exactly: nobody was asked
# VERIFIER-REGENERATION-BLIND-001 (owner ruling 2026-11-18, Stage B run 6): an ``expectation_invalid`` decision says WHAT is invalid and why. Without
# it the one regeneration it permits has nothing to correct (MEASURED: the model answered "no change needed"). One line, bounded, the person's words.
VERIFIER_SEMANTIC_RATIONALE_QUESTION = "What expectation of this verifier is invalid, and why, under the canonical contract?"
VERIFIER_SEMANTIC_RATIONALE_MAX_CHARS = 600
VERIFIER_SEMANTIC_RATIONALE_MISSING = "VERIFIER_SEMANTIC_RATIONALE_MISSING"   # expectation_invalid was typed and no usable rationale followed: no decision


def verifier_semantic_rationale(text: Any) -> Optional[str]:
    """The bounded rationale of an ``expectation_invalid`` decision, or None when ``text`` is not one: not a string, empty after trimming, longer
    than VERIFIER_SEMANTIC_RATIONALE_MAX_CHARS, holding a line break or another control character, or text the one redaction owner would change.
    Nothing is repaired, shortened or guessed: a rationale is the person's own line or it is absent."""
    if not isinstance(text, str):
        return None
    value = text.strip()
    if not value or len(value) > VERIFIER_SEMANTIC_RATIONALE_MAX_CHARS:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in value) or redact_value(value) != value:
        return None
    return value


@dataclass(frozen=True)
class VerifierSemanticSubject:
    """What the person is asked about an INITIAL generated verifier (distinct from the replay-specific ``VerifierRepairSubject``, which is untouched): whether the
    expectation of ONE exact verifier candidate is correct under the canonical contract. ``fingerprint`` covers every binding; a decision is bound to it and the
    caller recomputes it before acting (``verifier_semantic_matches``).

    Bindings: run, plan hash, verifier unit, the verifier's paths and byte digests, the goal and verification-contract digests, the plan-declared acceptance
    criteria and global invariants of the unit (id and exact text), the review phase (a decision about a PASSING verifier is never authority about a failing
    one) and, for a failing verifier only, the identity of the deterministic gate failure under review. ``outcome`` is the gate's own output, shown only.
    No model conclusion, diagnosis or locator label is a field."""

    run_id: str
    plan_hash: str
    verifier_unit_id: str
    verifier_files: Tuple[Tuple[str, str], ...]              # (path, sha256 of the exact bytes)
    goal_digest: str
    verification_contract_digest: Optional[str]
    acceptance_criteria: Tuple[Tuple[str, str], ...]         # (plan criterion id, its exact text)
    invariants: Tuple[Tuple[str, str], ...]                  # (plan global-invariant id, its exact text)
    review_phase: str
    failure_identity: Optional[str] = None
    # shown, not separately bound (each is the text a bound digest was taken over, or a gate's own output)
    contract_text: str = ""
    verifier_sources: Tuple[Tuple[str, str], ...] = ()       # (path, exact text)
    outcome: str = ""
    # VERIFIER-SEMANTIC-FAILING-EXPECTATION-001: (failing test identity, the gate's own detail or ""), in the order ``failure_identity`` was taken
    # over. Shown, and held to the bound identity by ``verifier_semantic_reviewable``. () = the structured report named no failing identity.
    failing_expectations: Tuple[Tuple[str, str], ...] = ()

    @property
    def fingerprint(self) -> str:
        return _sha(json.dumps({
            "kind": KIND_VERIFIER_SEMANTIC, "run_id": self.run_id, "plan_hash": self.plan_hash, "verifier_unit_id": self.verifier_unit_id,
            "verifier_files": [list(pair) for pair in self.verifier_files], "goal_digest": self.goal_digest,
            "verification_contract_digest": self.verification_contract_digest,
            "acceptance_criteria": [list(pair) for pair in self.acceptance_criteria], "invariants": [list(pair) for pair in self.invariants],
            "review_phase": self.review_phase, "failure_identity": self.failure_identity,
        }, separators=(",", ":"), sort_keys=True))

    @property
    def semantic_authority_fingerprint(self) -> str:
        """WHAT an ``expectation_valid`` decision is authority FOR (WS3-C ruling 1): the exact verifier semantic content under the exact contract - run, plan,
        verifier unit, verifier source identity and bytes, goal and contract digests, criteria and invariants (id and text). The review phase and the failure
        identity are NOT in it: they identify the review EVENT (``fingerprint``, which binds the wire, staleness and audit), and a verifier's outcome changing
        from fail to pass does not change what it expects. Any byte, goal, contract, criterion, invariant, plan, run or source-identity change is another value.

        Amended 2026-11-19 (VERIFIER-SEMANTIC-FAILING-EXPECTATION-001): this value is unchanged, but a decision made while the verifier was FAILING
        no longer covers a different failing set of the same bytes - ``VerifierSemanticLedger`` keeps which failing expectations each such decision
        was shown and asks again for others. A decision made while the verifier was passing covers what it covered before."""
        return _sha(json.dumps({
            "kind": KIND_VERIFIER_SEMANTIC, "purpose": "semantic_authority", "run_id": self.run_id, "plan_hash": self.plan_hash,
            "verifier_unit_id": self.verifier_unit_id, "verifier_files": [list(pair) for pair in self.verifier_files],
            "goal_digest": self.goal_digest, "verification_contract_digest": self.verification_contract_digest,
            "acceptance_criteria": [list(pair) for pair in self.acceptance_criteria], "invariants": [list(pair) for pair in self.invariants],
        }, separators=(",", ":"), sort_keys=True))

    @property
    def subject_key(self) -> str:
        """The identity of the verifier SUBJECT across its candidates: run + verifier unit + the canonical workspace-relative verifier source path(s) - never the
        bytes. It is what the one-regeneration allowance is keyed on, so a regenerated verifier (new bytes, new fingerprints) is the SAME subject and gets no
        second regeneration, while another verifier file of the same unit is another subject with its own allowance (WS3-C ruling 2)."""
        return _sha(json.dumps({"run_id": self.run_id, "verifier_unit_id": self.verifier_unit_id,
                                "verifier_paths": sorted(path for path, _digest in self.verifier_files)}, separators=(",", ":"), sort_keys=True))


def verifier_semantic_reviewable(subject: VerifierSemanticSubject) -> bool:
    """A review that cannot be shown exactly is never offered: every verifier file's text and the contract text must be present, bounded and unchanged by the one
    redaction owner; identities must be present; the phase must be one of the two, with a failure identity exactly when the verifier failed."""
    paths = [path for path, _digest in subject.verifier_files]
    sources = dict(subject.verifier_sources)
    if not paths or len(paths) > VERIFIER_REPAIR_MAX_FILES or sorted(sources) != sorted(paths):
        return False
    if not subject.run_id or not subject.plan_hash or not subject.verifier_unit_id or not subject.goal_digest or not subject.contract_text:
        return False
    if subject.review_phase not in VERIFIER_SEMANTIC_PHASES or (subject.review_phase == REVIEW_PHASE_FAILING) != bool(subject.failure_identity):
        return False
    items = [*subject.acceptance_criteria, *subject.invariants]
    if len(items) > VERIFIER_SEMANTIC_MAX_ITEMS or any(not isinstance(i, str) or not i or not isinstance(t, str) for i, t in items):
        return False
    shown_failing = subject.failing_expectations
    if shown_failing:
        # what is shown as "the failing expectations" must be exactly what the decision is bound to; anything else is never offered
        if (subject.review_phase != REVIEW_PHASE_FAILING or len(shown_failing) > VERIFIER_SEMANTIC_MAX_FAILING_EXPECTATIONS
                or any(not isinstance(i, str) or not i or not isinstance(d, str) for i, d in shown_failing)
                or failing_expectations_identity([identity for identity, _detail in shown_failing]) != subject.failure_identity
                or verifier_semantic_failing_expectations([i for i, _d in shown_failing], dict(shown_failing)) != tuple(shown_failing)):
            return False
    texts = [*sources.values(), subject.contract_text]
    return (all(isinstance(text, str) and 0 < len(text) <= VERIFIER_REPAIR_MAX_SOURCE_CHARS and redact_value(text) == text for text in texts)
            and all(redact_value(text) == text for _id, text in items))


@dataclass(frozen=True)
class VerifierSemanticDecision:
    """A person's semantic decision, bound to the subject fingerprint it was made for - or NO decision. ``decision`` is one of VERIFIER_SEMANTIC_DECISIONS exactly
    when ``fingerprint`` is set. No decision (``decision`` None: not asked, declined to answer, expired, channel unavailable, not durably recorded) is NOT
    ``cannot_decide``: that word is a real, recorded answer. It has no truth value: read ``.valid`` / ``.invalid`` / ``.cannot_decide`` / ``.decided``.

    ``rationale`` (VERIFIER-REGENERATION-BLIND-001): the person's bounded statement of what is invalid and why, carried ONLY by an
    ``expectation_invalid`` decision and bound, like the word, to ``fingerprint``. It is human semantic-review evidence about that exact verifier: never
    goal text, a requirement, Skill content or an authority of its own. An ``expectation_invalid`` decision from an interface that cannot supply one
    carries None, and then permits no regeneration (the policy owner stops for review). The other two words never carry one."""

    decision: Optional[str]
    fingerprint: Optional[str]
    no_decision_reason: Optional[str] = None
    rationale: Optional[str] = None

    def __post_init__(self) -> None:
        if self.decision is None:
            if self.fingerprint is not None or not self.no_decision_reason or self.rationale is not None:
                raise ValueError("a verifier semantic non-decision carries no fingerprint and no rationale, and must say why nobody decided")
        elif self.decision not in VERIFIER_SEMANTIC_DECISIONS or not self.fingerprint or self.no_decision_reason is not None:
            raise ValueError(f"verifier semantic decision {self.decision!r} is not a bound decision of the closed table")
        elif self.rationale is not None and (self.decision != EXPECTATION_INVALID or verifier_semantic_rationale(self.rationale) != self.rationale):
            raise ValueError("only an expectation_invalid decision carries a rationale, and only a bounded one (verifier_semantic_rationale)")

    def __bool__(self) -> bool:
        raise TypeError("a VerifierSemanticDecision has no truth value; read .valid / .invalid / .cannot_decide / .decided")

    @classmethod
    def decided_as(cls, decision: str, fingerprint: str, rationale: Optional[str] = None) -> "VerifierSemanticDecision":
        return cls(decision, fingerprint, None, rationale)

    @classmethod
    def none(cls, reason: str) -> "VerifierSemanticDecision":
        return cls(None, None, reason)

    @property
    def decided(self) -> bool:
        return self.decision is not None

    @property
    def valid(self) -> bool:
        return self.decision == EXPECTATION_VALID

    @property
    def invalid(self) -> bool:
        return self.decision == EXPECTATION_INVALID

    @property
    def cannot_decide(self) -> bool:
        return self.decision == CANNOT_DECIDE


async def ask_verifier_semantic(callback: Any, subject: VerifierSemanticSubject) -> VerifierSemanticDecision:
    """Ask for the semantic decision. ONLY a typed callback with a verifier-semantic channel is asked (a plain ``callback(files, reason)`` cannot show the subject
    or bind an answer, and an auto-approving caller is not a person's judgement). Anything but a ``VerifierSemanticDecision`` answer is no decision."""
    review = getattr(callback, "verifier_semantic_review", None) if isinstance(callback, TypedApprovalCallback) else None
    if review is None or not verifier_semantic_reviewable(subject):
        return VerifierSemanticDecision.none(VERIFIER_SEMANTIC_NOT_ASKED)
    with human_wait():
        answer = await await_if_awaitable(review(subject))
    return answer if isinstance(answer, VerifierSemanticDecision) else VerifierSemanticDecision.none(APPROVAL_RESULT_UNRECOGNIZED)


def verifier_semantic_matches(decision: VerifierSemanticDecision, subject_now: VerifierSemanticSubject) -> bool:
    """True only when a real decision is bound to exactly the subject as it is NOW (any drifted binding makes it stale)."""
    return isinstance(decision, VerifierSemanticDecision) and decision.decided and decision.fingerprint == subject_now.fingerprint


class VerifierSemanticAllowance:
    """The per-SUBJECT regeneration allowance of one run (never run-global, and never the replay path's ``verifier_repair_asked``, which is untouched): an
    ``expectation_invalid`` decision bound to the subject as it is now permits ONE regeneration (V1) of that verifier subject. Keyed on ``subject_key``, so the
    regenerated verifier is the same subject: there is no V2. ``expectation_valid`` and ``cannot_decide`` permit nothing here."""

    def __init__(self) -> None:
        self._regenerated: Dict[str, str] = {}   # subject_key -> the fingerprint whose INVALID decision was spent

    def regeneration_spent(self, subject: VerifierSemanticSubject) -> bool:
        return subject.subject_key in self._regenerated

    def take_regeneration(self, decision: VerifierSemanticDecision, subject_now: VerifierSemanticSubject) -> bool:
        """Spend the subject's one regeneration. True only for an INVALID decision bound to ``subject_now`` whose subject has not regenerated before."""
        if not verifier_semantic_matches(decision, subject_now) or not decision.invalid or self.regeneration_spent(subject_now):
            return False
        self._regenerated[subject_now.subject_key] = subject_now.fingerprint
        return True


def verifier_semantic_entry_verified(entry: Any) -> bool:
    """Kriya's read-time proof of a recorded verifier-semantic review, for whoever is about to show it: the fingerprint re-computed from the recorded bindings is
    the digest a decision must carry, every shown verifier source is the bytes its bound digest names, and the contract text is the text the goal digest was
    taken over. A record that was altered is not verified - and is then never offered for a decision."""
    try:
        if not isinstance(entry, dict) or entry.get("kind") != KIND_VERIFIER_SEMANTIC:
            return False
        bindings, files, contract = entry.get("bindings"), entry.get("verifier_files"), entry.get("contract_text")
        if not isinstance(bindings, dict) or not isinstance(files, list) or not files or not isinstance(contract, str):
            return False
        if any(not isinstance(item, dict) or not isinstance(item.get("path"), str) or not isinstance(item.get("source"), str)
               or hashlib.sha256(item["source"].encode("utf-8")).hexdigest() != item.get("sha256") for item in files):
            return False
        if hashlib.sha256(contract.encode("utf-8", errors="replace")).hexdigest() != bindings.get("goal_digest") or entry.get("contract_digest") != bindings.get("goal_digest"):
            return False

        def items(key: str) -> tuple:
            listed = entry[key]
            if not isinstance(listed, list) or not all(isinstance(i, dict) and isinstance(i.get("id"), str) and isinstance(i.get("text"), str) for i in listed):
                raise ValueError(key)
            return tuple((i["id"], i["text"]) for i in listed)

        subject = VerifierSemanticSubject(
            run_id=bindings["run_id"], plan_hash=bindings["plan_hash"], verifier_unit_id=entry["verifier_unit_id"],
            verifier_files=tuple((item["path"], item["sha256"]) for item in files), goal_digest=bindings["goal_digest"],
            verification_contract_digest=bindings.get("verification_contract_digest"), acceptance_criteria=items("acceptance_criteria"),
            invariants=items("invariants"), review_phase=entry["review_phase"], failure_identity=bindings.get("failure_identity"),
        )
        digest = entry.get("candidate_digest")
        return (isinstance(digest, str) and digest == entry.get("semantic_fingerprint") == subject.fingerprint
                and entry.get("semantic_authority_fingerprint") == subject.semantic_authority_fingerprint)
    except (KeyError, TypeError, ValueError):
        return False


class ApprovalRefused(Exception):
    """A decision that was not accepted. ``code`` is one of REFUSAL_CODES."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# The delimiter between the approval policy note and the automated reviewer's report inside the reason text the change gate composes (kriya/workflow/workflow.py). One owner:
# the gate writes it with this constant and `split_reason` reads it with the same one, so a display never has to guess where the reviewer's words start.
REVIEW_SECTION_HEADER = "=== Automated Code Review ==="


def split_reason(reason: str) -> tuple:
    """(policy_note, review_summary) of a gate reason. review_summary is None when the reason carries no reviewer section; the text is never altered or summarised."""
    marker = f"\n\n{REVIEW_SECTION_HEADER}\n"
    if marker in reason:
        note, summary = reason.split(marker, 1)
        return note.strip(), summary.strip()
    return reason.strip(), None


def candidate_digest(files: List[Dict[str, str]]) -> str:
    """The identity of the candidate as the gate presented it: the per-file digests of the unified diffs, in order."""
    parts = [[str(f.get("filepath", "")), _sha(str(f.get("content", "")))] for f in files]
    return _sha(json.dumps(parts, separators=(",", ":"), sort_keys=True))


# ----------------------------------------------------------------------------- source review (moved from kriya/workflow/attempt.py)

CANDIDATE_CHANGED_AFTER_SOURCE_REVIEW_MESSAGE = (
    "CANDIDATE_CHANGED_AFTER_SOURCE_REVIEW: the candidate changed after you approved its source, so that approval no longer covers it. Nothing was run and nothing was applied."
)


def unit_source_review_required(autonomy: Any, *, final_change_review: bool) -> bool:
    """APPROVAL-CONSOLIDATION-001 (owner GO 2026-12-11, live run 20261211T125210-f2aa6195: 6 per-file approvals, each before anything was built).
    Whether human-in-the-loop puts EACH unit's source to the person before its build/test gates run (Gap B, 2026-10-15) - or only the complete change.

    False only when the mode is human-in-the-loop AND this run is guaranteed one approval of the exact complete change before anything reaches the
    project (``final_change_review``: an enforce run whose candidate lives in a separate plan worktree and is not a prepared-MR run - the terminal
    seam's own conditions, set on the run's ``MutationApprovalLedger``). Then a unit's code is built and tested before the person has seen it - always
    inside the required isolating containment, which has no opt-out (``kriya.config.authority``: ``contained_execution_required`` refuses anything
    but True; the decision itself is ``kriya.tools.containment``'s, not read here) - and the person approves the whole change once, every gate passed. Sensitive paths, the size threshold and process profiles still ask per unit
    (``change_approval_triggers``); runtime-command, external-action and tool approvals are untouched. Anything else: per-unit review, as before."""
    from kriya.config.authority import is_human_in_the_loop  # OI-135: the fail-closed reader (same AUTHORITY module)

    if not is_human_in_the_loop(getattr(autonomy, "mode", None)):
        return False
    return not final_change_review


def defer_execution_until_source_review(enabled: bool, autonomy_mode: str, wrote_source: Any) -> bool:
    """Demo V2 owner decision (2026-10-15, Gap B): in human-in-the-loop mode no model-authored candidate content is executed - POM validation, build, tests, runtime verification -
    before the person has reviewed and approved its source. ``enabled`` is the caller's "I run the post-approval phase" flag
    (``AttemptContext.defer_execution_until_source_review_enabled``), ``wrote_source`` whether this attempt wrote source (so the pre-apply source review WILL be asked). Held even
    with NO approver: the review can then never succeed, so the run ends at the approval gate (approval_required) having executed nothing. Never deferred: other autonomy modes
    (their approval policy - sensitive paths, size, process profile - is unchanged and out of this decision's scope) and an attempt that wrote no source (a verification-only unit
    has no source review)."""
    from kriya.config.authority import is_human_in_the_loop  # OI-135: the fail-closed reader (same AUTHORITY module)

    return bool(enabled and is_human_in_the_loop(autonomy_mode) and wrote_source)


def stale(guard: Optional[Callable[[], bool]]) -> bool:
    """True when the candidate is no longer the one the person approved: right before the reviewed commands execute, the post-approval guard (set only after a source
    approval; ``None`` outside that phase) is consulted exactly once and a False answer makes the approval stale - nothing may execute and nothing may be applied."""
    return not (guard is None or guard())


# ----------------------------------------------------------------------------- mutation approval: the subject-bound change approval (S7, C-03 / R-03)
#
# APPROVAL MUST BIND TO THE EXACT FINAL MUTATION SUBJECT. The change gate's question is "may this exact change be applied?" (the terminal prompt
# reads "Do you approve applying these changes to the codebase?"), so a granted answer is apply-capable - but only for the batch it was shown.
# ``MutationApproval`` is the one record of that decision: the subject (``verification_binding.bind_candidate(writes).digest`` of the batch the
# policy was evaluated on and the person was shown), whether policy REQUIRED an approval (``triggers`` say why), the decision, its scope, the run and
# the root the subject is relative to. The commit seam (``workflow/terminal_commit.py::commit_terminal_candidate``) recomputes the subject from the
# batch it is about to write and calls ``mutation_approval_refusal``: nothing is applied under a missing, stale, foreign, ungranted or
# review-only approval. Triggers decide "is an approval required?"; they never decide "what was approved?".

APPROVAL_SUBJECT_MISSING = "APPROVAL_SUBJECT_MISSING"                # no approval record (or one with no subject) reached the commit
APPROVAL_SUBJECT_STALE = "APPROVAL_SUBJECT_STALE"                    # the batch about to be applied is not the batch the approval is bound to
APPROVAL_REQUIRED_NOT_GRANTED = "APPROVAL_REQUIRED_NOT_GRANTED"      # policy required an approval and none was granted
APPROVAL_NOT_APPLY_CAPABLE = "APPROVAL_NOT_APPLY_CAPABLE"            # the decision's scope does not include applying the change
APPROVAL_WRONG_RUN_OR_ROOT = "APPROVAL_WRONG_RUN_OR_ROOT"            # the approval belongs to another run or another workspace root
MUTATION_APPROVAL_REFUSAL_CODES = (APPROVAL_SUBJECT_MISSING, APPROVAL_SUBJECT_STALE, APPROVAL_REQUIRED_NOT_GRANTED, APPROVAL_NOT_APPLY_CAPABLE,
                                   APPROVAL_WRONG_RUN_OR_ROOT)

SCOPE_APPLY = "apply"                # the person authorized this exact mutation to be applied (the change gate)
SCOPE_REVIEW_ONLY = "review_only"    # a review that authorizes no application; never produced by the change gate, never honoured by the commit
TRIGGER_HUMAN_IN_THE_LOOP, TRIGGER_SENSITIVE_PATH, TRIGGER_DIFF_SIZE, TRIGGER_PROCESS_PROFILE = "human_in_the_loop", "sensitive_path", "diff_size", "process_profile"
# TERMINAL-REQUIREMENT-ACCEPTANCE-001: the final change carries requirements no machine evidence could close; only a person's decision
# may accept them, so this trigger always asks (never satisfied by an earlier unit's covering approval or by policy needing none).
TRIGGER_REQUIREMENT_ACCEPTANCE = "requirement_acceptance"
# The delimiter of the requirement list inside the final approval's reason (one owner: commit_service writes it, the review view reads it).
REQUIREMENT_ACCEPTANCE_HEADER = "=== Requirements Kriya could not verify by machine ==="


def requirement_acceptance_section(requirements: Any) -> str:
    """The reason section listing the requirements the person accepts by approving (``{"id", "text"}`` each, in order)."""
    lines = [f"- {item['id']}: {item['text']}" for item in requirements]
    return (f"\n\n{REQUIREMENT_ACCEPTANCE_HEADER}\n"
            "Every build, test and application check passed, but nothing a machine can check proves these requirements. "
            "Approving accepts each of them as met by this exact change, on your judgment: they are reported as accepted by you, "
            "never as verified.\n" + "\n".join(lines))


def split_requirement_acceptance(reason: str) -> tuple:
    """(reason without the section, [requirement lines]) - the lines are the "- ID: text" entries of ``requirement_acceptance_section``."""
    marker = f"\n\n{REQUIREMENT_ACCEPTANCE_HEADER}\n"
    if marker not in reason:
        return reason, []
    head, section = reason.split(marker, 1)
    return head, [line[2:] for line in section.splitlines() if line.startswith("- ")]


def sensitive_path_reason(paths: Any, patterns: Any) -> str:
    """The first changed path that matches a configured sensitive pattern, as the gate's reason text; "" when none does.

    INT-09: a pattern that cannot be evaluated counts as MATCHED (fail closed). ``AutonomyConfig`` refuses such a pattern at load, so
    this is reached only by a configuration object built without validation; it never silently protects nothing."""
    for filepath in paths:
        for pattern in patterns:
            try:
                matched = re.match(pattern, filepath, re.IGNORECASE) is not None
            except (re.error, TypeError) as error:
                logger.error(f"Invalid sensitive_paths pattern {pattern!r} ({error}) - it cannot be evaluated, so the change is treated as sensitive.")
                return f"Sensitive path pattern cannot be evaluated: {pattern!r} (treated as matched)"
            if matched:
                return f"Sensitive path matched: {filepath} ({pattern})"
    return ""


def change_approval_triggers(*, human_in_the_loop: bool, sensitive_match: bool, diff_lines: int, risk_threshold_lines: int,
                             process_profile_requires_review: bool) -> List[str]:
    """Why a change needs a person, evaluated on ONE subject (the batch a commit will apply). An empty list: policy requires no approval."""
    return [name for name, fired in (
        (TRIGGER_HUMAN_IN_THE_LOOP, human_in_the_loop),
        (TRIGGER_SENSITIVE_PATH, bool(sensitive_match)),
        (TRIGGER_DIFF_SIZE, diff_lines > risk_threshold_lines),
        (TRIGGER_PROCESS_PROFILE, process_profile_requires_review),
    ) if fired]


@dataclass(frozen=True)
class MutationApproval:
    """The policy decision about applying ONE exact batch. ``required`` False: policy asked nobody (``outcome`` None). The subject digest is
    canonical (one semantic operation per path, whichever commit path built the batch), so a decision covers another batch iff the digests are equal."""

    subject_digest: Optional[str]
    root: str
    run_id: Optional[str]
    required: bool
    triggers: Tuple[str, ...] = ()
    outcome: Optional[ApprovalOutcome] = None
    scope: str = SCOPE_APPLY
    approval_id: Optional[str] = None

    @property
    def granted(self) -> bool:
        return self.outcome is not None and self.outcome.approved

    def record(self) -> Dict[str, Any]:
        """The durable form (the RunRecord commit cycle keeps it with the candidate hash it authorized)."""
        return {"approval_id": self.approval_id, "subject_digest": self.subject_digest, "required": self.required,
                "decision": self.outcome.decision.value if self.outcome is not None else None, "scope": self.scope,
                "triggers": list(self.triggers)}


def mutation_approval_id(subject_digest: str) -> str:
    """The identity of a granted decision: a digest of the subject it was granted for. It consumes no random id, and it is the same value
    wherever that decision is recorded (the run that owns the record names the run; ``MutationApproval.run_id`` and ``root`` carry the rest)."""
    return hashlib.sha256(json.dumps(["mutation-approval", subject_digest]).encode("utf-8")).hexdigest()


def mutation_approval_refusal(approval: Optional[MutationApproval], *, subject_digest: str, root: str,
                              run_id: Optional[str]) -> Optional[Tuple[str, str]]:
    """(reason code, detail) when the batch whose subject is ``subject_digest`` may NOT be applied to ``root`` by run ``run_id`` under
    ``approval``; None when it may. The subject is checked whether or not an approval was required: "not required" is itself a decision about
    one exact batch."""
    if approval is None or not approval.subject_digest:
        return APPROVAL_SUBJECT_MISSING, "no approval decision is bound to this change; nothing was applied"
    if approval.root != root or approval.run_id != run_id:
        return APPROVAL_WRONG_RUN_OR_ROOT, "the approval decision belongs to another run or another workspace; nothing was applied"
    if approval.subject_digest != subject_digest:
        return APPROVAL_SUBJECT_STALE, "the change is not the one the approval decision was made for; nothing was applied"
    if not approval.required:
        return None
    if not approval.granted:
        return APPROVAL_REQUIRED_NOT_GRANTED, f"approval was required ({', '.join(approval.triggers) or 'policy'}) and was not granted; nothing was applied"
    if approval.scope != SCOPE_APPLY:
        return APPROVAL_NOT_APPLY_CAPABLE, "the approval decision does not authorize applying the change; nothing was applied"
    return None


class MutationApprovalLedger:
    """The granted, apply-capable change approvals of ONE enforce run (process memory: an approval never outlives the process that obtained it, so
    a resumed run asks again). The terminal asks it whether a person already approved exactly the cumulative mutation."""

    def __init__(self, *, final_change_review: bool = False) -> None:
        self._granted: List[MutationApproval] = []
        # APPROVAL-CONSOLIDATION-001: True when the run that owns this ledger asks the person once for the exact complete change before it is
        # applied (``unit_source_review_required``). Set by the enforce loop only; False (per-unit review) for every other construction.
        self.final_change_review = final_change_review

    def record(self, approval: MutationApproval) -> None:
        if approval.required and approval.granted and approval.subject_digest:
            self._granted.append(approval)

    def covering(self, subject_digest: str, *, root: str) -> Optional[MutationApproval]:
        """The latest granted approval, rooted at ``root``, whose subject is EXACTLY ``subject_digest`` and whose scope includes applying it."""
        for approval in reversed(self._granted):
            if approval.root == root and approval.subject_digest == subject_digest and approval.scope == SCOPE_APPLY:
                return approval
        return None


# ----------------------------------------------------------------------------- the review port control.launch_approval takes as a parameter

class RuntimeCommandReviewPort(Protocol):
    """What the runtime-command review record and wait need from the subject: its fingerprint, whether it can be shown, and the typed decision."""

    def fingerprint_of(self, working_directory: str, commands: Any, input_channel: str, stdin_sha256: Optional[str]) -> str: ...

    def reviewable(self, subject: RuntimeCommandSubject) -> bool: ...

    def decision(self, approved_fingerprint: Optional[str]) -> RuntimeCommandDecision: ...


class _PolicyRuntimeCommandReview:
    """The default port: this module's own functions, looked up at call time (a patch of the module name is what runs)."""

    def fingerprint_of(self, working_directory: str, commands: Any, input_channel: str, stdin_sha256: Optional[str]) -> str:
        return fingerprint_of(working_directory, commands, input_channel, stdin_sha256)

    def reviewable(self, subject: RuntimeCommandSubject) -> bool:
        return reviewable(subject)

    def decision(self, approved_fingerprint: Optional[str]) -> RuntimeCommandDecision:
        return RuntimeCommandDecision(approved_fingerprint)


RUNTIME_COMMAND_REVIEW: RuntimeCommandReviewPort = _PolicyRuntimeCommandReview()



# ----------------------------------------------------------------------------- plan review (PLAN-REVIEW-001, owner GO 2026-12-11)
# The person confirms Kriya's understanding - the VALIDATED plan, shown as it is - before any Developer generation. It is not a security approval, a source
# approval or verification evidence: Approve lets the same run continue to implementation; Request Changes ends the run with the person's corrections recorded
# as goal decisions (REQ-C requirements of a linked replan); Cancel ends it with nothing generated. No decision (expired, host gone) is none of these.
PLAN_REVIEW_APPROVE, PLAN_REVIEW_REQUEST_CHANGES, PLAN_REVIEW_CANCEL = "approve", "request_changes", "cancel"
PLAN_REVIEW_DECISIONS = (PLAN_REVIEW_APPROVE, PLAN_REVIEW_REQUEST_CHANGES, PLAN_REVIEW_CANCEL)
PLAN_REVIEW_CORRECTIONS_MAX_CHARS = 2000
PLAN_REVIEW_NOT_ASKED = "PLAN_REVIEW_NOT_ASKED"
PLAN_REVIEW_CORRECTIONS_MISSING = "PLAN_REVIEW_CORRECTIONS_MISSING"


def plan_review_corrections(text: Any) -> Optional[str]:
    """The canonical corrections text of a ``request_changes`` decision, or None: a non-empty string of at most PLAN_REVIEW_CORRECTIONS_MAX_CHARS, no control
    character other than a line break or tab, unchanged by the one redaction owner, and already trimmed (nothing is repaired here)."""
    if not isinstance(text, str) or not text or text != text.strip() or len(text) > PLAN_REVIEW_CORRECTIONS_MAX_CHARS:
        return None
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f]", text) or redact_value(text) != text:
        return None
    return text


@dataclass(frozen=True)
class PlanReviewSubject:
    """What the person is asked to confirm: the exact validated plan of this run. ``fingerprint`` binds the run, the admitted plan's content hash, the effective
    goal identity (goal plus every bound decision), the effective configuration fingerprint and whether corrections may be requested; ``summary`` is shown."""

    run_id: str
    plan_hash: str
    effective_goal_sha256: str
    config_fingerprint: str
    changes_allowed: bool
    summary: Dict[str, Any]
    # PLAN-CORRECTION-AUTHORITY-001: the digest of the person's plan corrections AS SHOWN (text and reconciled status) - they are not part of the goal
    # identity, so they are bound here. None (no plan correction) leaves the fingerprint exactly as before.
    corrections_digest: Optional[str] = None
    # KNOWLEDGE-GUARD-NOVELTY-001: the digest of the knowledge limitations AS SHOWN - an Approve acknowledges exactly those. None leaves the fingerprint
    # exactly as before.
    knowledge_limitations_digest: Optional[str] = None

    @property
    def fingerprint(self) -> str:
        bound = {"kind": KIND_PLAN_REVIEW, "run_id": self.run_id, "plan_hash": self.plan_hash, "effective_goal_sha256": self.effective_goal_sha256,
                 "config_fingerprint": self.config_fingerprint, "changes_allowed": self.changes_allowed}
        if self.corrections_digest is not None:
            bound["plan_corrections_sha256"] = self.corrections_digest
        if self.knowledge_limitations_digest is not None:
            bound["knowledge_limitations_sha256"] = self.knowledge_limitations_digest
        return _sha(json.dumps(bound, separators=(",", ":"), sort_keys=True))


@dataclass(frozen=True)
class PlanReviewDecision:
    """A person's plan-review decision bound to the subject fingerprint, or NO decision (``decision`` None, with the reason nobody decided)."""

    decision: Optional[str]
    fingerprint: Optional[str]
    no_decision_reason: Optional[str] = None
    corrections: Optional[str] = None        # "Change what the software must do" - a requirement (REQ-C) of the replan
    plan_corrections: Optional[str] = None   # "Change the plan" (PLAN-CORRECTION-AUTHORITY-001) - an instruction to the Planner, never a requirement

    def __post_init__(self) -> None:
        texts = [t for t in (self.corrections, self.plan_corrections) if t is not None]
        if self.decision is None:
            if self.fingerprint is not None or not self.no_decision_reason or texts:
                raise ValueError("a plan-review non-decision carries no fingerprint and no corrections, and says why nobody decided")
        elif self.decision not in PLAN_REVIEW_DECISIONS or not self.fingerprint or self.no_decision_reason is not None:
            raise ValueError(f"plan-review decision {self.decision!r} is not a bound decision of the closed table")
        elif (self.decision == PLAN_REVIEW_REQUEST_CHANGES) != bool(texts) or any(plan_review_corrections(t) != t for t in texts):
            raise ValueError("request_changes carries at least one canonical corrections text, and only it does")

    def __bool__(self) -> bool:
        raise TypeError("a PlanReviewDecision has no truth value; compare .decision")

    @classmethod
    def none(cls, reason: str) -> "PlanReviewDecision":
        return cls(None, None, reason)


async def ask_plan_review(callback: Any, subject: PlanReviewSubject) -> Optional[PlanReviewDecision]:
    """None when this run has no plan-review channel (it is never asked and continues as before); otherwise the person's decision or a no-decision.
    The wait is a human wait: no run budget runs while the person reads the plan."""
    review = getattr(callback, "plan_review", None) if isinstance(callback, TypedApprovalCallback) else None
    if review is None:
        return None
    with human_wait():
        answer = await await_if_awaitable(review(subject))
    if answer is None:
        return None
    return answer if isinstance(answer, PlanReviewDecision) else PlanReviewDecision.none(APPROVAL_RESULT_UNRECOGNIZED)
