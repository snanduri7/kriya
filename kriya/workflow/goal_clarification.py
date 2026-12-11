"""GOAL-CLARIFICATION-001 (owner GO 2026-12-08, Kriya 0.0.14): goal understanding and clarification before any code is generated.

The ONE owner of: what the Planner proposed about the goal's open decisions (``goal_understanding`` in its existing response - no extra model call),
which of those proposals the workflow accepts (a closed, deterministic validation; the model proposes, this module decides), the typed
``GOAL_CLARIFICATION_REQUIRED`` stop, the persisted question set and the person's answers, and the binding of those answers to a continuation run.

Authority, stated once:

* A model-proposed question is an untrusted PROPOSAL. It is asked only when it is anchored in the goal (``goal_quote`` is the goal's own words), is
  a REQUIRED decision, was not answered before and fits the per-round bound. Every proposal that is not asked and not a disclosed default is
  recorded as REJECTED with a closed reason code - never silently treated as resolved.
* An ANSWER is the person's decision: the option they selected (its label, shown to them verbatim) or their own text. It becomes a goal
  requirement (``REQ-C<n>``, ``derive_requirements(goal, clarifications)``), exactly as if the person had written it into the goal: it is
  verified like every goal statement, it is never a security approval, never a disposition, never evidence that anything is satisfied.
* An OPTIONAL decision with a default is a DISCLOSED ASSUMPTION of this run (reported, never a requirement: no human authority stands behind it).
  A REQUIRED decision is never defaulted.
* Answers change the EFFECTIVE goal identity (``requirements.goal_identity(goal, clarifications)``): every authority sealed to the unanswered
  goal is refused by its own binder (identity drift), never transferred.

Lifecycle (no in-memory pause; restart-safe by construction): run R1 stops with ``GOAL_CLARIFICATION_REQUIRED`` after its one Planner call and
before any file is generated; the question set is written once to the human-decision store (``<authority home>/launches/<workspace identity>/``,
ownership-stamped, 0600, outside the repository). The person submits answers once (exclusive write: a second, different submission is refused,
an identical one is idempotent). A NEW run (new immutable id, ``continues_from`` = R1) re-derives the requirements from the original goal plus the
answers BEFORE admission and planning. A continuation may stop again only for genuinely new questions, and at most ``MAX_CLARIFICATION_ROUNDS``
rounds are ever asked (then ``GOAL_CLARIFICATION_ROUND_LIMIT``, a typed stop - never an unbounded loop, never a silent default).
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from kriya.workflow.requirements import goal_identity

QUESTIONS_FORMAT = "kriya.goal_clarification.questions/1"
ANSWERS_FORMAT = "kriya.goal_clarification.answers/1"
CONTINUED_FORMAT = "kriya.goal_clarification.continued/1"
MAX_PENDING = 5

CLASS_RESOLVED = "RESOLVED"
CLASS_REQUIRED = "REQUIRED"
CLASS_OPTIONAL = "OPTIONAL"
CLASSIFICATIONS = (CLASS_RESOLVED, CLASS_REQUIRED, CLASS_OPTIONAL)

# Typed stops (the run's failure_type and the launch record's goal_clarification.status).
GOAL_CLARIFICATION_REQUIRED = "GOAL_CLARIFICATION_REQUIRED"
GOAL_CLARIFICATION_ROUND_LIMIT = "GOAL_CLARIFICATION_ROUND_LIMIT"

# Closed table: why a proposal was not asked (and not a disclosed default).
REJECT_QUOTE_NOT_IN_GOAL = "QUOTE_NOT_IN_GOAL"            # not anchored in the goal's own words: not a demonstrated ambiguity of THIS goal
REJECT_QUESTION_MISSING = "QUESTION_MISSING"              # a REQUIRED/OPTIONAL entry without a question
REJECT_ALREADY_ANSWERED = "ALREADY_ANSWERED"              # the person already decided it (same quote or same question)
REJECT_DUPLICATE = "DUPLICATE"                            # the same question twice in one response
REJECT_OVER_LIMIT = "OVER_LIMIT"                          # beyond MAX_REQUIRED_QUESTIONS in one round
REJECT_OPTIONAL_WITHOUT_DEFAULT = "OPTIONAL_WITHOUT_DEFAULT"  # OPTIONAL needs a safe default to be disclosed; none was given
REJECT_MALFORMED = "MALFORMED"                            # not an object / unknown classification
REJECTION_REASONS = (REJECT_QUOTE_NOT_IN_GOAL, REJECT_QUESTION_MISSING, REJECT_ALREADY_ANSWERED, REJECT_DUPLICATE,
                     REJECT_OVER_LIMIT, REJECT_OPTIONAL_WITHOUT_DEFAULT, REJECT_MALFORMED)

# Closed table: why a submission or a continuation is refused.
ANSWERS_INVALID = "CLARIFICATION_ANSWERS_INVALID"
ANSWERS_ALREADY_SUBMITTED = "CLARIFICATION_ANSWERS_ALREADY_SUBMITTED"
QUESTIONS_NOT_FOUND = "CLARIFICATION_QUESTIONS_NOT_FOUND"
ANSWERS_NOT_FOUND = "CLARIFICATION_ANSWERS_NOT_FOUND"
RECORD_UNTRUSTED = "CLARIFICATION_RECORD_UNTRUSTED"

SOURCE_SELECTED_OPTION = "selected_option"
SOURCE_FREE_TEXT = "free_text"
# PLAN-REVIEW-001: corrections the person gave on the plan review. They are goal decisions like any answer (REQ-C), but they do not count as a
# clarification QUESTION round (MAX_CLARIFICATION_ROUNDS); they have their own bound (MAX_PLAN_REVIEW_CORRECTIONS).
SOURCE_PLAN_REVIEW = "plan_review"
# PLAN-CORRECTION-AUTHORITY-001 (owner GO 0.0.26, live 20261211T170709-65161015): a plan review has TWO answer boxes and the person chooses which one a text
# belongs in - Kriya never classifies it. "Change what the software must do" is SOURCE_PLAN_REVIEW (a REQ-C requirement, as every plan-review answer was
# before); "Change the plan" is SOURCE_PLAN_CORRECTION: a binding instruction to the Planner about THIS plan, judged against the revised plan and shown with
# its reconciled status at the next review - never a requirement, never implementation or acceptance evidence. A record without this source (every answer
# written before 0.0.26) keeps its product-requirement treatment.
SOURCE_PLAN_CORRECTION = "plan_correction"
_PLAN_REVIEW_SOURCES = (SOURCE_PLAN_REVIEW, SOURCE_PLAN_CORRECTION)
PLAN_REVIEW_STATUS = "PLAN_REVIEW"
PLAN_REVIEW_CHANGES_REQUESTED = "PLAN_REVIEW_CHANGES_REQUESTED"
PLAN_REVIEW_CANCELLED = "PLAN_REVIEW_CANCELLED"
PLAN_REVIEW_UNANSWERED = "PLAN_REVIEW_UNANSWERED"
PLAN_REVIEW_QUESTION_ID = "plan-review"   # the product box (and the one box of every review record written before 0.0.26)
PLAN_REVIEW_QUESTION = "What must the software do differently (requirements, technologies, behaviour, constraints, acceptance)?"
PLAN_REVIEW_PLAN_QUESTION_ID = "plan-review-plan"
PLAN_REVIEW_PLAN_QUESTION = "What should Kriya change in the plan (steps, dependencies, order, design details, verification descriptions)?"
MAX_PLAN_REVIEW_CORRECTIONS = 3

MAX_REQUIRED_QUESTIONS = 3
MAX_CLARIFICATION_ROUNDS = 2
MAX_OPTIONS = 6
MAX_TEXT = 600
MAX_ANSWER = 2000
_MIN_QUOTE = 3

_FENCED_JSON = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_RUN_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class ClarificationError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any, limit: int = MAX_TEXT) -> str:
    return re.sub(r"\s+", " ", value).strip()[:limit] if isinstance(value, str) else ""


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().lower()


def _digest(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


# -- the validated assessment of one Planner response ------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ClarificationOption:
    id: str
    label: str


@dataclass(frozen=True)
class ClarificationQuestion:
    id: str
    question: str
    why: str
    goal_quote: str
    requirement_ids: Tuple[str, ...] = ()
    options: Tuple[ClarificationOption, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "question": self.question, "why": self.why, "goal_quote": self.goal_quote,
                "requirement_ids": list(self.requirement_ids), "options": [asdict(o) for o in self.options]}


@dataclass(frozen=True)
class DisclosedDefault:
    id: str
    decision: str
    default: str
    why: str
    goal_quote: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RejectedProposal:
    id: str
    classification: str
    reason_code: str
    question: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ClarificationAssessment:
    """What the workflow accepted of one Planner response's ``goal_understanding``."""

    required: Tuple[ClarificationQuestion, ...] = ()
    defaults: Tuple[DisclosedDefault, ...] = ()
    resolved: int = 0
    rejected: Tuple[RejectedProposal, ...] = ()
    proposed: int = 0

    def disclosure(self) -> Dict[str, Any]:
        """The run's report of the goal-understanding step (result / event): never the questions' authority, only what happened."""
        return {"asked": [q.to_dict() for q in self.required], "assumptions": [d.to_dict() for d in self.defaults],
                "resolved": self.resolved, "rejected": [r.to_dict() for r in self.rejected], "proposed": self.proposed}


def proposed_decisions(plan_text: str) -> List[Any]:
    """The raw ``goal_understanding`` entries of one Planner response, read leniently (a plan that fails its own schema still carries its
    questions). Never raises; ``[]`` when there is none."""
    return _response_list(plan_text, "goal_understanding")


def correction_dispositions_of(plan_text: str) -> List[Any]:
    """PLAN-CORRECTION-AUTHORITY-001: the Planner's ``correction_dispositions`` claims of one response, through the SAME rule the Planner schema
    parses them by (a malformed entry is dropped - an unreported correction is unresolved, never refused). Never raises; ``[]`` when there is none."""
    from kriya.workflow.plan_schema import PlannerStructuredOutput

    return list(PlannerStructuredOutput.model_validate({"correction_dispositions": _response_list(plan_text, "correction_dispositions")})
                .correction_dispositions)


def _response_list(plan_text: str, key: str) -> List[Any]:
    if not isinstance(plan_text, str) or not plan_text.strip():
        return []
    fenced = _FENCED_JSON.findall(plan_text)
    candidate = fenced[-1] if fenced else plan_text.strip()
    try:
        parsed = json.loads(candidate)
    except ValueError:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start < 0 or end <= start:
            return []
        try:
            parsed = json.loads(candidate[start:end + 1])
        except ValueError:
            return []
    entries = parsed.get(key) if isinstance(parsed, dict) else None
    return list(entries) if isinstance(entries, list) else []


def _options(raw: Any) -> Tuple[ClarificationOption, ...]:
    options: List[ClarificationOption] = []
    seen: set = set()
    for index, item in enumerate(raw if isinstance(raw, list) else [], start=1):
        label = _text(item.get("label")) if isinstance(item, dict) else _text(item)
        if not label or _norm(label) in seen:
            continue
        seen.add(_norm(label))
        oid = _text(item.get("id"), 40) if isinstance(item, dict) else ""
        options.append(ClarificationOption(id=oid if re.fullmatch(r"[A-Za-z0-9_-]+", oid or "") and oid not in {o.id for o in options}
                                           else f"o{index}", label=label))
    # One option is not a choice: the question is asked as free text only (the person can still write that option).
    return tuple(options[:MAX_OPTIONS]) if len(options) >= 2 else ()


def assess_goal_understanding(plan_text: str, *, goal: str, requirement_ids: Sequence[str],
                              answered: Optional["BoundClarifications"] = None) -> ClarificationAssessment:
    """The deterministic validation of the Planner's proposed decisions (the model proposes, this decides).

    REQUIRED is asked only when anchored in the goal's own words, not answered before, not a duplicate, and within MAX_REQUIRED_QUESTIONS;
    OPTIONAL with a default becomes a disclosed assumption; RESOLVED is counted. Everything else is REJECTED with its closed reason."""
    entries = proposed_decisions(plan_text)
    goal_norm = _norm(goal)
    known_ids = set(requirement_ids)
    answered_quotes = {_norm(a.goal_quote) for a in (answered.answers if answered else ()) if a.goal_quote}
    answered_questions = {_norm(a.question) for a in (answered.answers if answered else ())}
    required: List[ClarificationQuestion] = []
    defaults: List[DisclosedDefault] = []
    rejected: List[RejectedProposal] = []
    resolved = 0
    seen_questions: set = set()
    used_ids: set = set()
    for index, raw in enumerate(entries, start=1):
        if not isinstance(raw, dict) or raw.get("classification") not in CLASSIFICATIONS:
            rejected.append(RejectedProposal(f"d{index}", str(raw.get("classification") if isinstance(raw, dict) else "")[:20],
                                             REJECT_MALFORMED, _text(raw.get("question")) if isinstance(raw, dict) else ""))
            continue
        classification = raw["classification"]
        if classification == CLASS_RESOLVED:
            resolved += 1
            continue
        raw_id = _text(raw.get("id"), 40)
        qid = raw_id if re.fullmatch(r"[A-Za-z0-9_-]+", raw_id or "") and raw_id not in used_ids else f"q{index}"
        used_ids.add(qid)
        question, quote = _text(raw.get("question")), _text(raw.get("goal_quote"))

        def reject(code: str, qid: str = qid, classification: str = classification, question: str = question) -> None:
            rejected.append(RejectedProposal(qid, classification, code, question))

        if not question:
            reject(REJECT_QUESTION_MISSING)
            continue
        if len(_norm(quote)) < _MIN_QUOTE or _norm(quote) not in goal_norm:
            reject(REJECT_QUOTE_NOT_IN_GOAL)
            continue
        if _norm(question) in answered_questions or (classification == CLASS_REQUIRED and _norm(quote) in answered_quotes):
            reject(REJECT_ALREADY_ANSWERED)
            continue
        if _norm(question) in seen_questions:
            reject(REJECT_DUPLICATE)
            continue
        seen_questions.add(_norm(question))
        why = _text(raw.get("why"))
        if classification == CLASS_OPTIONAL:
            default = _text(raw.get("default"))
            if not default:
                reject(REJECT_OPTIONAL_WITHOUT_DEFAULT)
                continue
            defaults.append(DisclosedDefault(qid, question, default, why, quote))
            continue
        if len(required) >= MAX_REQUIRED_QUESTIONS:
            reject(REJECT_OVER_LIMIT)
            continue
        req_ids = tuple(r for r in (raw.get("requirement_ids") if isinstance(raw.get("requirement_ids"), list) else [])
                        if isinstance(r, str) and r in known_ids)
        required.append(ClarificationQuestion(qid, question, why, quote, req_ids, _options(raw.get("options"))))
    return ClarificationAssessment(tuple(required), tuple(defaults), resolved, tuple(rejected), len(entries))


# -- answers bound to a continuation run ----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ClarificationAnswer:
    question_id: str
    question: str
    answer: str
    source: str
    goal_quote: str = ""
    option_id: Optional[str] = None
    round: int = 1

    def statement(self) -> str:
        """The REQ-C requirement text: the person's decision with the question it answers (the question they saw and answered; the answer is
        theirs). One canonical rendering - the Planner, Developer, Reviewer and recovery requests all see it through the requirements."""
        return f"User decision - {self.question} Answer: {self.answer}"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BoundClarifications:
    """The answered decisions a continuation run is bound to (cumulative over rounds)."""

    origin_run_id: str
    goal: str
    goal_sha256: str
    answers: Tuple[ClarificationAnswer, ...]
    round: int
    answers_digest: str
    defaults: Tuple[Dict[str, Any], ...] = field(default_factory=tuple)
    # PLAN-CORRECTION-AUTHORITY-001: the canonical per-unit digests of the plan the LATEST round's corrections were written on (the origin review record's
    # ``plan_unit_digests``); () when that record has none (written before 0.0.26, or not a plan review).
    reviewed_plan_units: Tuple[Tuple[str, str], ...] = field(default_factory=tuple)

    @property
    def requirement_answers(self) -> Tuple[ClarificationAnswer, ...]:
        """The answers that are goal decisions (REQ-C, in order): every answer except a plan correction."""
        return tuple(a for a in self.answers if a.source != SOURCE_PLAN_CORRECTION)

    @property
    def plan_corrections(self) -> Tuple[ClarificationAnswer, ...]:
        """The person's plan corrections (PC<n>, in order): instructions to the Planner about the plan, never requirements."""
        return tuple(a for a in self.answers if a.source == SOURCE_PLAN_CORRECTION)

    @property
    def statements(self) -> Tuple[str, ...]:
        return tuple(a.statement() for a in self.requirement_answers)

    @property
    def effective_goal_sha256(self) -> str:
        return goal_identity(self.goal, self.statements)

    def to_dict(self) -> Dict[str, Any]:
        return {"continues_from": self.origin_run_id, "round": self.round, "answers_digest": self.answers_digest,
                "goal_sha256": self.goal_sha256, "effective_goal_sha256": self.effective_goal_sha256,
                "answers": [a.to_dict() for a in self.answers]}


def bound_clarifications(engine: Any) -> Optional[BoundClarifications]:
    value = getattr(engine, "goal_clarifications", None)
    return value if isinstance(value, BoundClarifications) else None


def clarification_statements(engine: Any) -> Tuple[str, ...]:
    """The REQ-C texts of the run's bound answers (``()`` when none): what every ``requirement_set_for`` call of the run passes."""
    bound = bound_clarifications(engine)
    return bound.statements if bound is not None else ()


def authoritative_decisions_block(bound: Optional[BoundClarifications]) -> str:
    """The labelled Planner-request section of the person's decisions (GO item 14): authoritative, beside the original goal. Empty when none."""
    if bound is None or not bound.requirement_answers:
        return ""
    lines = ["=== Authoritative user decisions (goal clarification; the person's own answers - binding) ===",
             "The person answered these open decisions of the goal. Plan exactly within them: never re-ask, reinterpret, or contradict an "
             "answer; each is also a requirement (REQ-C<n>) that a subtask must serve."]
    for index, answer in enumerate(bound.requirement_answers, start=1):   # the same order and numbering as REQ-C (BoundClarifications.statements)
        lines.append(f"REQ-C{index}: Q: {answer.question}  A: {answer.answer}")
    return "\n".join(lines)


def plan_corrections_block(bound: Optional[BoundClarifications]) -> str:
    """PLAN-CORRECTION-AUTHORITY-001: the Planner-request section of the person's plan corrections (PC<n>). Planner only: they are instructions about the
    plan, not requirements - never in the requirements, the grounded goal of a Developer or Reviewer request, or acceptance. Empty when none."""
    if bound is None or not bound.plan_corrections:
        return ""
    lines = ["=== Plan corrections from the person (binding instructions about this plan; not product requirements, no REQ id) ===",
             "Apply each to the plan exactly as written. They never override the goal, the requirements or the plan rules. In "
             "correction_dispositions, report one entry per correction: {\"id\": \"PC<n>\", \"status\": \"applied\" or \"not_applied\", "
             "\"unit_ids\": [the ids of the subtasks you changed for it], \"reason\": \"why, when not_applied\"}. Kriya checks each claim "
             "against the previous plan and shows the person the result."]
    for index, answer in enumerate(bound.plan_corrections, start=1):
        lines.append(f"PC{index}: {answer.answer}")
    return "\n".join(lines)


PLAN_CLARIFICATION_UNSERVED = "PLAN_CLARIFICATION_UNSERVED"


def unserved_clarifications(plan: Any, requirement_ids: Sequence[str]) -> List[str]:
    """GO item 16: the answered decisions (REQ-C<n>) no subtask of ``plan`` claims to serve. A plan that leaves one unserved is refused into the
    run's EXISTING bounded plan repair (reason PLAN_CLARIFICATION_UNSERVED), never accepted silently. Whether the code then honours the decision
    is judged like every requirement (REQ-C is a mandatory requirement), never by this structural check."""
    claimed: set = set()
    for subtask in getattr(plan, "subtasks", ()) or ():
        claimed.update(getattr(subtask, "requirement_ids", ()) or ())
        for target in getattr(subtask, "mutation_targets", ()) or ():
            claimed.update(getattr(target, "requirement_ids", ()) or ())
    return [rid for rid in requirement_ids if rid.startswith("REQ-C") and rid not in claimed]


def grounded_goal(goal: str, bound: Optional[BoundClarifications]) -> str:
    """The AUTHORITATIVE goal text every Developer, spec-compliance and recovery request of the run is grounded in (GO item 15): the original
    goal, followed by the person's decisions - the canonical goal context, never a Planner summary. Unchanged when nothing was answered."""
    block = authoritative_decisions_block(bound)
    return f"{goal}\n\n{block}" if block else goal


class GoalClarificationRequired(Exception):
    """The typed stop: validated REQUIRED questions exist (or the round limit was reached) - raised after the Planner call, before any file is
    generated. Carries the assessment; the controller persists the question set and shapes the result."""

    def __init__(self, assessment: ClarificationAssessment, *, round: int, limit_reached: bool = False) -> None:
        self.assessment, self.round, self.limit_reached = assessment, round, limit_reached
        self.reason_code = GOAL_CLARIFICATION_ROUND_LIMIT if limit_reached else GOAL_CLARIFICATION_REQUIRED
        super().__init__(f"{self.reason_code}: {len(assessment.required)} required decision(s) of the goal are open")


# Why a run may not stop for questions (closed): its requirements or verification are bound to the goal's EXACT identity by an artifact
# the person prepared - answers would change that identity, so a continuation could never bind it - or it is one part of a multi-repository
# change (its own run; no continuation). Such a run proceeds on the goal as written (the behaviour before GOAL-CLARIFICATION-001) and
# discloses the decisions it did not ask.
NOT_ASKED_REQUIREMENT_CONTRACT = "REQUIREMENT_CONTRACT_BOUND"
NOT_ASKED_VERIFICATION_AUTHORITY = "VERIFICATION_AUTHORITY_BOUND"
NOT_ASKED_REQUIREMENT_DISPOSITIONS = "REQUIREMENT_DISPOSITIONS_BOUND"
NOT_ASKED_ACCEPTANCE = "ACCEPTANCE_BOUND"
NOT_ASKED_MULTI_REPOSITORY = "MULTI_REPOSITORY_PART"
NOT_ASKED_REASONS = (NOT_ASKED_REQUIREMENT_CONTRACT, NOT_ASKED_VERIFICATION_AUTHORITY, NOT_ASKED_REQUIREMENT_DISPOSITIONS,
                     NOT_ASKED_ACCEPTANCE, NOT_ASKED_MULTI_REPOSITORY)


def _identity_bindings() -> Tuple[Tuple[str, Any], ...]:
    """Each artifact bound to the goal's exact identity, as (reason, the one accessor that reads it off the engine)."""
    from kriya.workflow.acceptance_oracle import bound_acceptance
    from kriya.workflow.authority_bundle import bound_authority_bundle
    from kriya.workflow.requirement_contract import bound_requirement_contract
    from kriya.workflow.requirement_disposition import bound_dispositions

    return ((NOT_ASKED_REQUIREMENT_CONTRACT, bound_requirement_contract), (NOT_ASKED_VERIFICATION_AUTHORITY, bound_authority_bundle),
            (NOT_ASKED_REQUIREMENT_DISPOSITIONS, bound_dispositions), (NOT_ASKED_ACCEPTANCE, bound_acceptance))


def asking_suppressed(engine: Any, mr_mode: Optional[str]) -> Optional[str]:
    """The closed reason this run may not stop for questions, or None when it may."""
    if mr_mode is not None:
        return NOT_ASKED_MULTI_REPOSITORY
    for reason, bound in _identity_bindings():
        if bound(engine) is not None:
            return reason
    return None


def clarification_gate(plan_text: str, *, goal: str, requirement_ids: Sequence[str], bound: Optional[BoundClarifications],
                       not_asked: Optional[str] = None) -> ClarificationAssessment:
    """Assess one initial Planner response; raise ``GoalClarificationRequired`` when REQUIRED questions remain and this run may ask
    (``not_asked`` is None). Returns the assessment otherwise (its defaults, rejections and un-asked decisions are disclosed by the caller)."""
    assessment = assess_goal_understanding(plan_text, goal=goal, requirement_ids=requirement_ids, answered=bound)
    if assessment.required and not_asked is None:
        round_ = (bound.round if bound is not None else 0) + 1
        # PLAN-REVIEW-001: plan-review corrections are not question rounds; only rounds that answered questions count toward the limit.
        question_rounds = len({a.round for a in bound.answers if a.source not in _PLAN_REVIEW_SOURCES}) if bound is not None else 0
        raise GoalClarificationRequired(assessment, round=round_, limit_reached=question_rounds + 1 > MAX_CLARIFICATION_ROUNDS)
    return assessment


# -- persistence (the human-decision store: ownership-stamped, outside the repository) -----------------------------------------------

def _paths(workspace: str, run_id: str) -> Tuple[str, str]:
    from kriya.control.human_decision_store import human_decision_path

    if not isinstance(run_id, str) or not _RUN_ID.match(run_id):
        raise ClarificationError(ANSWERS_INVALID, "run id outside the grammar")
    return (human_decision_path(workspace, f"{run_id}.clarification-questions.json"),
            human_decision_path(workspace, f"{run_id}.clarification-answers.json"))


def _load(workspace: str, path: str) -> Optional[Dict[str, Any]]:
    from kriya.context.workspace_identity import WorkspaceOwnershipError, validate_ownership

    try:
        with open(path, "rb") as handle:
            payload = json.loads(handle.read().decode("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ClarificationError(RECORD_UNTRUSTED, f"{path} cannot be read ({type(error).__name__})") from error
    if not isinstance(payload, dict) or "_workspace" not in payload:
        raise ClarificationError(RECORD_UNTRUSTED, f"{path} is not an ownership-stamped document")
    try:
        validate_ownership(workspace, payload, path)
    except WorkspaceOwnershipError as error:
        raise ClarificationError(RECORD_UNTRUSTED, f"{path} belongs to another workspace") from error
    return payload


def save_question_set(workspace: str, run_id: str, goal: str, error: GoalClarificationRequired,
                      bound: Optional[BoundClarifications]) -> Dict[str, Any]:
    """Writes the run's question set ONCE (exclusive) and returns it. The goal text is kept here (not on the launch record) so a continuation
    after an application restart has the exact original goal."""
    from kriya.control.human_decision_store import write_document

    questions = [q.to_dict() for q in error.assessment.required]
    body = {
        "format": QUESTIONS_FORMAT, "run_id": run_id, "goal": goal, "goal_sha256": goal_identity(goal),
        "round": error.round, "status": error.reason_code,
        "continues_from": bound.origin_run_id if bound is not None else None,
        "prior_answers": [a.to_dict() for a in bound.answers] if bound is not None else [],
        "questions": questions if not error.limit_reached else [],
        "unasked": questions if error.limit_reached else [],
        "assumptions": [d.to_dict() for d in error.assessment.defaults],
        "rejected": [r.to_dict() for r in error.assessment.rejected],
        "created_at": _now(),
    }
    body["questions_digest"] = _digest({k: body[k] for k in ("run_id", "goal_sha256", "round", "questions", "prior_answers")})
    questions_path, _ = _paths(workspace, run_id)
    write_document(workspace, questions_path, body, exclusive=True)
    return body


def load_question_set(workspace: str, run_id: str) -> Optional[Dict[str, Any]]:
    questions_path, _ = _paths(workspace, run_id)
    document = _load(workspace, questions_path)
    if document is not None and document.get("format") != QUESTIONS_FORMAT:
        raise ClarificationError(RECORD_UNTRUSTED, "not a goal clarification question set")
    return document


def load_answers(workspace: str, run_id: str) -> Optional[Dict[str, Any]]:
    _, answers_path = _paths(workspace, run_id)
    document = _load(workspace, answers_path)
    if document is not None and document.get("format") != ANSWERS_FORMAT:
        raise ClarificationError(RECORD_UNTRUSTED, "not a goal clarification answer set")
    return document


def _continued_path(workspace: str, run_id: str) -> str:
    from kriya.control.human_decision_store import human_decision_path

    _paths(workspace, run_id)   # the run-id grammar
    return human_decision_path(workspace, f"{run_id}.clarification-continued.json")


def load_continuation(workspace: str, run_id: str) -> Optional[Dict[str, Any]]:
    document = _load(workspace, _continued_path(workspace, run_id))
    if document is not None and document.get("format") != CONTINUED_FORMAT:
        raise ClarificationError(RECORD_UNTRUSTED, "not a goal clarification continuation record")
    return {k: v for k, v in document.items() if k != "_workspace"} if document is not None else None


def mark_continued(workspace: str, origin_run_id: str, continued_by: str) -> None:
    """Records that a NEW run continued ``origin_run_id`` (informational: the restarted desktop no longer offers it as pending). Never a lock -
    a continuation that was refused before it started can be launched again with the same answers."""
    from kriya.control.human_decision_store import write_document

    if not isinstance(continued_by, str) or not _RUN_ID.match(continued_by):
        raise ClarificationError(ANSWERS_INVALID, "continuation run id outside the grammar")
    existing = load_continuation(workspace, origin_run_id)
    runs = [r for r in (existing or {}).get("continued_by") or [] if isinstance(r, str)]
    if continued_by not in runs:
        runs.append(continued_by)
    write_document(workspace, _continued_path(workspace, origin_run_id),
                   {"format": CONTINUED_FORMAT, "run_id": origin_run_id, "continued_by": runs[-20:], "updated_at": _now()})


def clarification_status(workspace: str, run_id: str) -> Dict[str, Any]:
    """What the desktop shows for a stopped run (``kriya clarify show``): the questions, the submitted answers when they exist, and the runs
    that continued it."""
    questions = load_question_set(workspace, run_id)
    if questions is None:
        raise ClarificationError(QUESTIONS_NOT_FOUND, f"run {run_id} has no goal clarification question set")
    answers = load_answers(workspace, run_id)
    view = {k: v for k, v in questions.items() if k != "_workspace"}
    return {"run_id": run_id, "status": "ANSWERED" if answers is not None else questions["status"], "questions": view,
            "answers": {k: v for k, v in answers.items() if k != "_workspace"} if answers is not None else None,
            "continuation": load_continuation(workspace, run_id)}


def pending_clarifications(workspace: str, limit: int = MAX_PENDING) -> List[Dict[str, Any]]:
    """The stopped runs of this workspace that still wait on the person (open questions, no continuation started), newest first - how a
    restarted desktop finds them again. A record that is not trustworthy is listed with its refusal, never silently dropped."""
    from kriya.control.human_decision_store import human_decision_dir

    suffix = ".clarification-questions.json"
    try:
        names = sorted(n for n in os.listdir(human_decision_dir(workspace)) if n.endswith(suffix))
    except FileNotFoundError:
        return []
    pending: List[Dict[str, Any]] = []
    for name in names:
        run_id = name[: -len(suffix)]
        if not _RUN_ID.match(run_id):
            continue
        try:
            questions = load_question_set(workspace, run_id)
            if questions is None or questions.get("status") not in (GOAL_CLARIFICATION_REQUIRED, PLAN_REVIEW_STATUS) or not questions.get("questions"):
                continue
            if load_continuation(workspace, run_id) is not None:
                continue
            answered = load_answers(workspace, run_id) is not None
        except ClarificationError as error:
            pending.append({"run_id": run_id, "created_at": None, "round": None, "question_count": 0, "answered": False,
                            "goal_excerpt": "", "error": {"code": error.code, "message": error.message}})
            continue
        goal = str(questions.get("goal") or "")
        pending.append({"run_id": run_id, "created_at": questions.get("created_at"), "round": questions.get("round"),
                        "kind": "plan_review" if questions.get("status") == PLAN_REVIEW_STATUS else "clarification",
                        "question_count": len(questions.get("questions") or []), "answered": answered,
                        "goal_excerpt": goal if len(goal) <= 240 else goal[:239] + "\u2026", "error": None})
    pending.sort(key=lambda p: (p["created_at"] or "", p["run_id"]), reverse=True)
    return pending[: max(1, int(limit))]


def _answers_from(questions: Mapping[str, Any], raw: Any) -> List[ClarificationAnswer]:
    if not isinstance(raw, list):
        raise ClarificationError(ANSWERS_INVALID, "answers must be a list of {question_id, option_id | text}")
    asked = {q["id"]: q for q in questions.get("questions") or []}
    given: Dict[str, ClarificationAnswer] = {}
    for item in raw:
        if not isinstance(item, dict) or set(item) - {"question_id", "option_id", "text"}:
            raise ClarificationError(ANSWERS_INVALID, "every answer has only question_id, option_id and text")
        qid = item.get("question_id")
        if qid not in asked:
            raise ClarificationError(ANSWERS_INVALID, f"unknown question {qid!r}")
        if qid in given:
            raise ClarificationError(ANSWERS_INVALID, f"question {qid!r} answered twice")
        question = asked[qid]
        option_id, text = item.get("option_id"), item.get("text")
        if option_id is not None and text not in (None, ""):
            raise ClarificationError(ANSWERS_INVALID, f"question {qid!r}: choose an option OR write an answer, not both")
        if option_id is not None:
            labels = {o["id"]: o["label"] for o in question.get("options") or []}
            if option_id not in labels:
                raise ClarificationError(ANSWERS_INVALID, f"question {qid!r}: unknown option {option_id!r}")
            given[qid] = ClarificationAnswer(qid, question["question"], labels[option_id], SOURCE_SELECTED_OPTION, question.get("goal_quote", ""),
                                             option_id, int(questions["round"]))
            continue
        answer = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text).strip() if isinstance(text, str) else ""
        if not answer:
            raise ClarificationError(ANSWERS_INVALID, f"question {qid!r} has no answer")
        if len(answer) > MAX_ANSWER:
            raise ClarificationError(ANSWERS_INVALID, f"question {qid!r}: the answer is longer than {MAX_ANSWER} characters")
        given[qid] = ClarificationAnswer(qid, question["question"], re.sub(r"\s+", " ", answer), SOURCE_FREE_TEXT,
                                         question.get("goal_quote", ""), None, int(questions["round"]))
    missing = [qid for qid in asked if qid not in given and not asked[qid].get("optional")]
    if missing:
        raise ClarificationError(ANSWERS_INVALID, f"every required question needs an answer; unanswered: {', '.join(missing)}")
    if questions.get("status") == PLAN_REVIEW_STATUS:   # PLAN-REVIEW-001: the person's corrections of the plan, recorded as such - in the box they chose
        given = {qid: dataclasses.replace(answer, source=SOURCE_PLAN_CORRECTION if qid == PLAN_REVIEW_PLAN_QUESTION_ID else SOURCE_PLAN_REVIEW)
                 for qid, answer in given.items()}
    return [given[qid] for qid in asked if qid in given]


def submit_answers(workspace: str, run_id: str, raw_answers: Any) -> Dict[str, Any]:
    """Validates the person's answers against the persisted question set and writes them ONCE (exclusive). An identical re-submission returns
    the stored answers (no duplicate); a different one is refused."""
    from kriya.control.human_decision_store import write_document

    questions = load_question_set(workspace, run_id)
    if questions is None:
        raise ClarificationError(QUESTIONS_NOT_FOUND, f"run {run_id} has no goal clarification question set")
    if questions.get("status") not in (GOAL_CLARIFICATION_REQUIRED, PLAN_REVIEW_STATUS) or not questions.get("questions"):
        raise ClarificationError(ANSWERS_INVALID, f"run {run_id} has no open questions to answer ({questions.get('status')})")
    new = _answers_from(questions, raw_answers)
    if questions.get("status") == PLAN_REVIEW_STATUS and new and questions.get("changes_allowed") is False:
        raise ClarificationError(ANSWERS_INVALID, f"run {run_id}: no further plan corrections can be recorded (limit {MAX_PLAN_REVIEW_CORRECTIONS}); "
                                                  "continue without changes or start a new goal")
    prior = [ClarificationAnswer(**a) for a in questions.get("prior_answers") or []]
    cumulative = [a.to_dict() for a in (*prior, *new)]
    body = {"format": ANSWERS_FORMAT, "run_id": run_id, "questions_digest": questions["questions_digest"],
            "goal_sha256": questions["goal_sha256"], "round": questions["round"], "answers": cumulative,
            "assumptions": questions.get("assumptions") or []}
    body["answers_digest"] = _digest({k: body[k] for k in ("run_id", "questions_digest", "goal_sha256", "round", "answers")})
    _, answers_path = _paths(workspace, run_id)
    existing = load_answers(workspace, run_id)
    if existing is not None and existing.get("answers_digest") == body["answers_digest"]:
        return {k: v for k, v in existing.items() if k != "_workspace"}   # the same submission again (a double click, a restart): no duplicate
    body["submitted_at"] = _now()   # the exclusive write below is the one guard against a second, different submission
    try:
        write_document(workspace, answers_path, body, exclusive=True)
    except FileExistsError:
        existing = load_answers(workspace, run_id)
        if existing is not None and existing.get("answers_digest") == body["answers_digest"]:
            return {k: v for k, v in existing.items() if k != "_workspace"}
        raise ClarificationError(ANSWERS_ALREADY_SUBMITTED, f"answers for run {run_id} were already submitted; they are not replaced") from None
    return body


def bind_continuation(workspace: str, origin_run_id: str, *, continued_by: Optional[str] = None) -> BoundClarifications:
    """The continuation run's binding: the stopped run's question set and the submitted answers, both stamped, consistent and for the same goal.
    The original goal comes from the question set (exact bytes, identity re-checked). ``continued_by`` (the new run's id) is recorded once the
    binding is proved (``mark_continued``)."""
    questions = load_question_set(workspace, origin_run_id)
    if questions is None:
        raise ClarificationError(QUESTIONS_NOT_FOUND, f"run {origin_run_id} has no goal clarification question set")
    answers = load_answers(workspace, origin_run_id)
    if answers is None:
        raise ClarificationError(ANSWERS_NOT_FOUND, f"run {origin_run_id} has no submitted answers yet")
    goal = questions.get("goal")
    if not isinstance(goal, str) or goal_identity(goal) != questions.get("goal_sha256") or answers.get("goal_sha256") != questions["goal_sha256"]:
        raise ClarificationError(RECORD_UNTRUSTED, "the question set and the answers are not for the same goal")
    if answers.get("questions_digest") != questions.get("questions_digest"):
        raise ClarificationError(RECORD_UNTRUSTED, "the answers were submitted for another question set")
    recomputed = _digest({k: answers.get(k) for k in ("run_id", "questions_digest", "goal_sha256", "round", "answers")})
    if recomputed != answers.get("answers_digest"):
        raise ClarificationError(RECORD_UNTRUSTED, "the answer set does not match its digest")
    try:
        parsed = tuple(ClarificationAnswer(**a) for a in answers["answers"])
    except TypeError as error:
        raise ClarificationError(RECORD_UNTRUSTED, f"malformed answer ({error})") from error
    units = questions.get("plan_unit_digests") if questions.get("status") == PLAN_REVIEW_STATUS else None
    reviewed = tuple(sorted((str(k), str(v)) for k, v in units.items())) if isinstance(units, dict) else ()
    bound = BoundClarifications(origin_run_id=origin_run_id, goal=goal, goal_sha256=questions["goal_sha256"], answers=parsed,
                                round=int(answers["round"]), answers_digest=answers["answers_digest"],
                                defaults=tuple(answers.get("assumptions") or ()), reviewed_plan_units=reviewed)
    if continued_by is not None:
        mark_continued(workspace, origin_run_id, continued_by)
    return bound


def stop_result(error: GoalClarificationRequired, *, run_id: str, record: Optional[Dict[str, Any]], record_error: Optional[str],
                bound: Optional[BoundClarifications]) -> Dict[str, Any]:
    """The run's typed result for the stop (no file was generated)."""
    limit = error.limit_reached
    message = (f"Kriya needs {len(error.assessment.required)} decision(s) from you before it can plan this goal."
               if not limit else
               f"The goal still has open decisions after {MAX_CLARIFICATION_ROUNDS} clarification rounds; restate the goal with these decisions "
               "made explicit.")
    return {
        "status": "clarification_required" if not limit else "failure",
        "quality_gates_passed": False, "files": [],
        "failure_type": error.reason_code, "failure_category": error.reason_code, "reason_codes": [error.reason_code],
        "error": message if record_error is None else f"{message} (the questions could not be saved: {record_error})",
        "goal_clarification": {
            "status": error.reason_code if record_error is None else RECORD_UNTRUSTED, "run_id": run_id, "round": error.round,
            "question_count": len(error.assessment.required), "questions_digest": (record or {}).get("questions_digest"),
            "continues_from": bound.origin_run_id if bound is not None else None,
            **error.assessment.disclosure(),
        },
        "run_id": run_id,
    }


def goal_clarification_fields(engine: Any, result: Mapping[str, Any]) -> Dict[str, Any]:
    """Additive terminal-result fields: ``continues_from`` / ``goal_clarification`` for a continuation and the disclosed goal-understanding
    outcome of this run's Planner response. ``{}`` for an unclarified clear-goal run (its result is unchanged). A stop result already carries
    its own ``goal_clarification``; only ``continues_from`` is added to it."""
    bound = bound_clarifications(engine)
    disclosure = getattr(engine, "goal_clarification_disclosure", None)
    fields: Dict[str, Any] = {}
    if bound is not None:
        fields["continues_from"] = bound.origin_run_id
    if isinstance(result.get("goal_clarification"), dict):
        return fields
    if bound is not None or isinstance(disclosure, dict):
        fields["goal_clarification"] = {
            "status": "ANSWERED" if bound is not None else "UNDERSTOOD",
            **({"bound": bound.to_dict()} if bound is not None else {}),
            **(disclosure if isinstance(disclosure, dict) else {}),
        }
    return fields


def disclosure_for(assessment: ClarificationAssessment, not_asked: Optional[str]) -> Dict[str, Any]:
    """The recorded/reported disclosure of one assessment; REQUIRED decisions a run may not ask are named with the closed reason, never
    reported as asked or as defaulted."""
    disclosure = assessment.disclosure()
    if not_asked is not None and assessment.required:
        disclosure["not_asked"] = {"reason": not_asked, "questions": disclosure.pop("asked")}
        disclosure["asked"] = []
    return disclosure



# -- PLAN-REVIEW-001 (owner GO 2026-12-11): the person's confirmation of the validated plan ---------------------------------------------------

def plan_review_corrections_used(bound: Optional[BoundClarifications]) -> int:
    """How many plan reviews were answered with changes: one per review round, whichever of its two boxes the person filled."""
    return len({a.round for a in bound.answers if a.source in _PLAN_REVIEW_SOURCES}) if bound is not None else 0


def _canonical_text(value: Any) -> Any:
    if isinstance(value, str):
        return re.sub(r"\s+", " ", value).strip()
    if isinstance(value, list):
        return [_canonical_text(v) for v in value]
    if isinstance(value, dict):
        return {k: _canonical_text(v) for k, v in value.items() if k != "requirement_ids"}
    return value


def plan_unit_digests(plan: Any) -> Dict[str, str]:
    """PLAN-CORRECTION-AUTHORITY-001: each unit's canonical content digest - every field the unit is executed and verified by, whitespace-normalized; the
    requirement_ids lineage tags (metadata: mapping a requirement never satisfies it) are left out, so a re-tag alone is not a change of the unit."""
    return {st.id: _digest(_canonical_text(st.model_dump(mode="json"))) for st in plan.subtasks}


# The reconciled status of one plan correction (closed). A model's disposition is a claim; only the canonical plans decide which of these it is.
CORRECTION_CHANGE_DETECTED = "change_detected"   # claimed applied, and every unit it names changed - the person still judges whether it is what they asked
CORRECTION_UNRESOLVED = "unresolved"             # not reported, reported not_applied, or the plan it was written on is not on record
CORRECTION_CONTRADICTED = "contradicted"         # claimed applied, but it names no unit, a unit in neither plan, or a unit that did not change
CORRECTION_EARLIER = "earlier"                   # written at an earlier review (reconciled there); still an instruction to the Planner, not re-checked


def reconcile_plan_corrections(bound: Optional[BoundClarifications], plan: Any, dispositions: Sequence[Any]) -> List[Dict[str, Any]]:
    """Each plan correction of ``bound`` with its reconciled status against the canonical plans: the plan it was written on (the origin review record's unit
    digests) and ``plan``. ``dispositions`` are the Planner's claims ({id, status, unit_ids, reason}); a malformed or duplicate one counts as not reported."""
    if bound is None or not bound.plan_corrections:
        return []
    claims: Dict[str, Mapping[str, Any]] = {}
    for item in dispositions or ():
        entry = item.model_dump(mode="json") if hasattr(item, "model_dump") else item
        if isinstance(entry, Mapping) and isinstance(entry.get("id"), str) and entry["id"] not in claims:
            claims[entry["id"]] = entry
    before, after = dict(bound.reviewed_plan_units), plan_unit_digests(plan)
    shown: List[Dict[str, Any]] = []
    for index, answer in enumerate(bound.plan_corrections, start=1):
        pc = f"PC{index}"
        row: Dict[str, Any] = {"id": pc, "text": answer.answer, "round": answer.round, "units": [], "planner_reason": ""}
        claim = claims.get(pc) or {}
        status_claimed = claim.get("status")
        units = [u for u in claim.get("unit_ids") or [] if isinstance(u, str)] if isinstance(claim.get("unit_ids"), list) else []
        reason = claim.get("reason") if isinstance(claim.get("reason"), str) else ""
        row["planner_reason"] = _text(reason, 300)
        if answer.round != bound.round:
            row.update(status=CORRECTION_EARLIER, detail="Given at an earlier review and checked there; the Planner still has it as an instruction.")
        elif not before:
            row.update(status=CORRECTION_UNRESOLVED, detail="The plan this correction was written on is not on record, so no change can be shown.")
        elif status_claimed == "not_applied":
            row.update(status=CORRECTION_UNRESOLVED, detail="The Planner reports it did not apply this correction.")
        elif status_claimed != "applied":
            row.update(status=CORRECTION_UNRESOLVED, detail="The Planner did not report what it did with this correction.")
        else:
            unknown = [u for u in units if u not in before and u not in after]
            unchanged = [u for u in units if u in before and u in after and before[u] == after[u]]
            row["units"] = units
            if not units:
                row.update(status=CORRECTION_CONTRADICTED, detail="The Planner claims it applied this correction but names no step it changed.")
            elif unknown:
                row.update(status=CORRECTION_CONTRADICTED, detail=f"The Planner names {', '.join(unknown)}, which is in neither plan.")
            elif unchanged:
                row.update(status=CORRECTION_CONTRADICTED, detail=f"The Planner claims it applied this correction, but {', '.join(unchanged)} did not change.")
            else:
                row.update(status=CORRECTION_CHANGE_DETECTED,
                           detail=f"{', '.join(units)} changed. Check that the change is what you asked for: Kriya shows only that it changed.")
        shown.append(row)
    return shown


def plan_review_summary(plan: Any, *, goal: str, requirement_set: Any, bound: Optional[BoundClarifications],
                        disclosure: Optional[Mapping[str, Any]], dispositions: Sequence[Any] = ()) -> Dict[str, Any]:
    """What the person is shown: the VALIDATED plan as it is - the goal, the requirements (with the person's earlier decisions), each unit (what it does,
    the files it plans, what it depends on, how it is verified), the cross-unit choices it records, its invariants and acceptance criteria, and the
    defaults the Planner disclosed. Nothing here is a model statement beyond what the validated plan itself says; it is a plan, not verified behaviour."""
    def clip(text: Any, limit: int = 600) -> str:
        value = str(text or "")
        return value if len(value) <= limit else value[: limit - 1] + "\u2026"
    runtime_units = [st.id for st in plan.subtasks if any(_proves_application_runtime(vm) for vm in st.verification)]
    units = []
    for st in list(plan.subtasks)[:40]:
        units.append({
            "id": st.id, "description": clip(st.description), "depends_on": list(st.depends_on),
            "files": [{"path": pf.path, "action": getattr(pf.action, "value", str(pf.action))} for pf in st.planned_files][:40],
            "requirement_ids": list(getattr(st, "requirement_ids", []) or []),
            "verification": [clip(_verification_shown(vm, runtime_units, st.id), 300) for vm in st.verification][:10],
        })
    choices = [{"id": rel.id, "selected": rel.selected_alternative, "alternatives": list(rel.alternatives),
                "units": sorted(set(rel.producer_subtask_ids) | set(rel.consumer_subtask_ids)), "statement": clip(rel.relationship_statement, 300)}
               for rel in plan.integration_relationships if rel.selected_alternative]
    return {
        "goal": clip(goal, 4000),
        "requirements": [{"id": r.id, "text": clip(r.text, 400), "source": r.source} for r in list(requirement_set.requirements)[:60]],
        "units": units,
        "choices": choices,
        "invariants": [{"id": gi.id, "text": clip(gi.statement, 300)} for gi in plan.global_invariants][:30],
        "acceptance": [{"id": ac.id, "text": clip(ac.description, 300)} for ac in plan.acceptance_criteria][:30],
        "assumptions": list((disclosure or {}).get("assumptions") or [])[:10],
        "prior_corrections": [a.answer for a in (bound.answers if bound is not None else ()) if a.source == SOURCE_PLAN_REVIEW],
        # PLAN-CORRECTION-AUTHORITY-001: the person's plan corrections, each with its status reconciled against the canonical plans (never "done").
        "plan_corrections": reconcile_plan_corrections(bound, plan, dispositions),
        "note": "This is Kriya's validated plan. Nothing has been implemented or verified yet. " + (
            f"Runtime behaviour (configuration loading, services, delivery, shutdown) is proven only when {', '.join(runtime_units)} runs the "
            "application; a compile or test check of another step does not prove it." if runtime_units else
            "No step runs the application: this plan proves only what its build and test checks prove."),
    }


# PLAN-REVIEW-VERIFICATION-TRUTH (owner DECISION 0.0.25, 2026-12-11): the review states what each check PROVES (Kriya's own verifier semantics, the same
# kinds the gates execute), never the Planner's claim about it (live 20261211T165724-33b9c0e5: "compile - Verify Spring context configuration loads
# without errors"). The Planner's wording is kept only where it IS the criterion (an application run, a command, a judgment). Display only: the
# verifiers, their execution and acceptance are unchanged.
_VERIFIER_PROVES = {
    "compile": "compile: the code and resources build (does not run them)",
    "test": "tests: the project's tests run and must pass",
}


def _proves_application_runtime(vm: Any) -> bool:
    return bool(getattr(vm, "requires_application_runtime", False) or getattr(vm, "requires_runtime_execution", False)
                or getattr(getattr(vm, "verifier_kind", None), "value", None) == "application_runtime")


def _verification_shown(vm: Any, runtime_units: List[str], unit_id: str) -> str:
    kind = getattr(getattr(vm, "verifier_kind", None), "value", None) or (getattr(vm, "tool_name", None) or "").strip().lower() or None
    if _proves_application_runtime(vm):
        return "application run: proven only by running the application" + (f" - {vm.description}" if vm.description else "")
    shown = _VERIFIER_PROVES.get(kind or "")
    if shown is None:
        return " ".join(part for part in (kind, vm.description) if part)
    if kind == "compile" and runtime_units and unit_id not in runtime_units:
        shown += f"; its runtime behaviour is proven by {', '.join(runtime_units)}"
    return shown


def save_plan_review_record(workspace: str, run_id: str, goal: str, bound: Optional[BoundClarifications], *, summary: Dict[str, Any],
                            fingerprint: str, changes_allowed: bool, unit_digests: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """Written ONCE, BEFORE the person is asked: the durable record of this review (the plan summary, its fingerprint, the corrections question) in the same
    human-decision store as a clarification question set. It is what survives an application restart: the review is found again as pending, and a linked
    replan continues from it with every earlier decision (and any corrections) - never with an approval."""
    from kriya.control.human_decision_store import write_document

    questions = [
        {"id": PLAN_REVIEW_PLAN_QUESTION_ID, "question": PLAN_REVIEW_PLAN_QUESTION, "optional": True, "options": [], "goal_quote": "", "requirement_ids": [],
         "why": "An instruction to the Planner about this plan; the new plan is checked against it and you review it again. Not a requirement."},
        {"id": PLAN_REVIEW_QUESTION_ID, "question": PLAN_REVIEW_QUESTION, "optional": True, "options": [], "goal_quote": "", "requirement_ids": [],
         "why": "A requirement the software must meet (REQ-C): implemented, verified and part of the final acceptance."},
    ]
    body = {
        "format": QUESTIONS_FORMAT, "run_id": run_id, "goal": goal, "goal_sha256": goal_identity(goal),
        "round": (bound.round if bound is not None else 0) + 1, "status": PLAN_REVIEW_STATUS,
        "continues_from": bound.origin_run_id if bound is not None else None,
        "prior_answers": [a.to_dict() for a in bound.answers] if bound is not None else [],
        "questions": questions, "unasked": [], "assumptions": list(bound.defaults) if bound is not None else [],
        "rejected": [], "plan_review": summary, "plan_review_fingerprint": fingerprint, "changes_allowed": changes_allowed, "created_at": _now(),
        "plan_unit_digests": dict(unit_digests or {}),
    }
    body["questions_digest"] = _digest({k: body[k] for k in ("run_id", "goal_sha256", "round", "questions", "prior_answers")})
    questions_path, _ = _paths(workspace, run_id)
    write_document(workspace, questions_path, body, exclusive=True)
    return body


class PlanReviewStopped(Exception):
    """The typed end of a run at the plan review, before any Developer generation: the person requested changes (recorded as answers of this run's review
    record - a linked replan continues from it), cancelled, or nobody decided (the review stays pending for a linked replan)."""

    def __init__(self, reason_code: str, *, record: Optional[Dict[str, Any]], record_error: Optional[str], no_decision_reason: Optional[str] = None) -> None:
        self.reason_code, self.record, self.record_error, self.no_decision_reason = reason_code, record, record_error, no_decision_reason
        super().__init__(f"{reason_code}" + (f" ({no_decision_reason})" if no_decision_reason else ""))


def plan_review_stop_result(stop: PlanReviewStopped, *, run_id: str) -> Dict[str, Any]:
    """The run's typed result at the plan review. Changes requested or unanswered: ``clarification_required`` with this run's review record, so the desktop
    offers the linked replan (Continue) exactly as for a clarification; cancelled: a failure that says nothing was generated."""
    messages = {
        PLAN_REVIEW_CHANGES_REQUESTED: "Your changes were recorded. Continue to replan with them (this asks the Planner again); you will review the new plan.",
        PLAN_REVIEW_UNANSWERED: "The plan was not confirmed, so nothing was implemented. Continue to replan and review again (this asks the Planner again).",
        PLAN_REVIEW_CANCELLED: "You cancelled the run at the plan review. No file was generated.",
    }
    message = messages[stop.reason_code] + (f" (the review record could not be saved: {stop.record_error})" if stop.record_error else "")
    replan = stop.reason_code != PLAN_REVIEW_CANCELLED and stop.record is not None
    return {
        "status": "clarification_required" if replan else "failure", "quality_gates_passed": False, "files": [],
        "failure_type": stop.reason_code, "failure_category": stop.reason_code, "reason_codes": [stop.reason_code], "error": message,
        **({"goal_clarification": {"status": GOAL_CLARIFICATION_REQUIRED, "kind": "plan_review", "run_id": run_id,
                                   "round": (stop.record or {}).get("round"), "question_count": len((stop.record or {}).get("questions") or []),
                                   "questions_digest": (stop.record or {}).get("questions_digest"),
                                   "continues_from": (stop.record or {}).get("continues_from")}} if replan else {}),
        **({"plan_review": {"no_decision_reason": stop.no_decision_reason}} if stop.no_decision_reason else {}),
        "run_id": run_id,
    }
