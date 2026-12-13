"""PRD-020: immutable original requirements and their lineage.

A user's goal passes through Planner, Architect, Developer and Reviewer
prose. Each of those may paraphrase, narrow or drop what the user asked for.
This module fixes the user's own statements once, at the start of a run, as
revision-bound requirement records (REQ-1, REQ-2, ...) whose text is the
user's text, verbatim:

- Derivation is deterministic and conservative (``derive_requirements``): the
  goal is split only on its own explicit structure (list items, then
  sentences). No model is involved, so no model can reword a requirement;
  the same goal always yields the same ids (``REQUIREMENT_DERIVATION_VERSION``
  is part of the set's identity).
- Each requirement is an ``ORIGINAL_REQUIREMENT`` obligation in the run's
  ObligationLedger, seeded PENDING at the lowest authority so that the
  verifier's evidence (not the seed) becomes its authoritative state.
- Only the verifier stage records an outcome (``record_requirement_verdicts``):
  the Goal Spec Compliance gate, which runs after the deterministic gates
  passed and judges the exact candidate files (fingerprinted). Planner,
  Architect, Developer and Reviewer text never writes an outcome; citing a
  requirement id in a plan or design is lineage, not evidence.
- Verifier verdicts: satisfied, missing (a concrete, literally-named
  requirement is absent - the gate fails and the retry names the REQ id and
  its original text), unverifiable (CANNOT_CONFIRM_FROM_CODE), none
  (UNKNOWN, NO_VERDICT). Both satisfied and missing are MODEL_CLAIMED and
  recorded UNVERIFIED with the model's verdict as provenance (FS-1B, GR-R0):
  only deterministic or human-bound evidence decides CLOSED_BY_EVIDENCE /
  HUMAN_ACCEPTED or VIOLATED. ``blocking_requirements`` applies the policy:
  VIOLATED always blocks success; UNKNOWN and UNVERIFIED block when
  ``autonomy.requirement_unknown_policy`` / ``requirement_unverified_policy``
  say ``block`` (production seals both to ``block``); an UNVERIFIED the
  verifier reported missing blocks whatever the policy.
- UNVERIFIED is never SATISFIED. It can be closed only by another
  authoritative verifier's positive evidence for that exact requirement on
  that exact candidate (``record_requirement_closure``): a separate
  DETERMINISTIC record whose ``evidence_id`` must equal the verifier
  verdict's own, so evidence about an earlier candidate never closes a later
  one. The closed outcome is CLOSED_BY_EVIDENCE, distinct from the
  verifier's SATISFIED, whatever the verifier said (a model "missing" is
  outranked by it). VIOLATED and UNKNOWN are never closed this way.
- Mutation-scope requirements ("do not modify any other file", recognized
  only as a whole statement, ``is_mutation_scope_requirement``) are decided
  from Kriya's own mutation record (``close_mutation_scope_requirements``):
  authorized paths = only the files the goal's own words establish as change
  targets (``mutation_path_roles``: a reference, negated or undecidable
  mention never authorizes; an undecidable one leaves it unresolved), actual paths = what the candidate and the
  run's committed history changed. In scope with nothing foreign closes it
  (MUTATION_SCOPE evidence); a path outside the set is deterministic VIOLATED
  evidence whatever the verifier said; no referent leaves it unresolved.

A plan that paraphrases or omits a requirement cannot remove it: the set is
derived from the goal, not from the plan, and the terminal decision reads
the set.

Every recorded verdict carries a normalized reason code
(MODEL-EVIDENCE-HARDENING-001, ``REQUIREMENT_REASON_CODES``), its evidence
text, the verifier's model/runtime identity and the candidate it judged
(``evidence_id`` + revision); ``requirement_verdict_details`` reports them.
UNKNOWN is never unexplained: a verifier that returned no verdict for an id
(MODEL_RETURNED_NO_VERDICT) is distinguishable from one whose answer could
not be read (MALFORMED_VERIFIER_RESULT) or whose call failed
(VERIFIER_CALL_FAILED), and all of them from a genuine "cannot confirm from
code" (INSUFFICIENT_CODE_EVIDENCE, an UNVERIFIED outcome).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

from kriya.workflow.obligations import (
    ObligationAuthority,
    ObligationKind,
    ObligationLedger,
    ObligationRecord,
    ObligationStatus,
)

REQUIREMENT_DERIVATION_VERSION = 1

REQUIREMENTS_UNRESOLVED = "REQUIREMENTS_UNRESOLVED"
REQUIREMENT_OBLIGATION_PREFIX = "requirement."

_REQ_ID = re.compile(r"\bREQ-(?:C)?\d+\b")
_LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d{1,3}[.)]|[a-zA-Z][.)])\s+(?P<text>\S.*)$")
_FENCE = re.compile(r"^\s*(```|~~~)")
# A sentence ends at . ! or ? followed by whitespace and an upper-case letter,
# a digit, a quote or a backtick. Common abbreviations are not ends.
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9`\"'(\[])")
_ABBREVIATIONS = ("e.g.", "i.e.", "etc.", "vs.", "cf.", "approx.", "incl.", "no.", "fig.")
_CONSTRAINT_CUE = re.compile(
    r"\b(do not|don't|must not|mustn't|never|should not|shouldn't|shall not|without|"
    r"no longer|avoid|unchanged|preserve|keep\b[^.]*\bas is)\b",
    re.IGNORECASE,
)


# A concrete, literally-named thing the verifier can find absent from source:
# a code span, a quoted literal, a call, a dotted name (file.py, a.b), a
# camelCase / PascalCase-with-two-humps / snake_case identifier, a number.
# An acronym alone ("API") is not a literal.
_CONCRETE_LITERAL = re.compile(
    r"`[^`]+`|'[^']+'|\"[^\"]+\"|\b\w+\(|\b\w+\.\w+\b|\b[a-z]+[A-Z]\w*|\b[A-Z][a-z0-9]+[A-Z]\w*"
    r"|\b[A-Za-z]\w*_\w+|\b\d+(?:\.\d+)?\b"
)


def names_a_concrete_literal(text: str) -> bool:
    """Whether a requirement names something concrete enough that its
    absence from the code is a fact, not an opinion (the Goal Spec
    Compliance gate's own mandate). A requirement stated only in general
    terms can be confirmed but never reported missing: that claim is
    recorded UNVERIFIED and does not fail the gate."""
    return bool(_CONCRETE_LITERAL.search(text or ""))


# FS-1B: the class of the verifier's verdict - a model's semantic assessment,
# never authorization (recorded on every verdict record).
MODEL_CLAIMED = "MODEL_CLAIMED"


class RequirementOutcome(str, Enum):
    PENDING = "pending"
    SATISFIED = "satisfied"
    VIOLATED = "violated"
    UNVERIFIED = "unverified"  # CANNOT_CONFIRM_FROM_CODE
    UNKNOWN = "unknown"  # NO_VERDICT
    # UNVERIFIED by the verifier, then positively verified for this exact
    # requirement and candidate by deterministic evidence (a test run).
    CLOSED_BY_EVIDENCE = "closed_by_evidence"
    # B3: a GENERAL behaviour claim an operator accepted on the exact approved
    # acceptance suite (kriya/workflow/acceptance_approval.py) - human
    # authority, never a proof. Derived only, like CLOSED_BY_EVIDENCE.
    HUMAN_ACCEPTED = "human_accepted"
    # VERIFICATION-CONTRACT-003 (owner decision D1): the statement states no
    # observable proposition (a heading, a bare reproducer block) - decided
    # structurally by the contract compiler, recorded as a candidate-
    # independent closure, visible everywhere, never a requirement needing
    # closure, never derived from a verdict or from what Kriya can verify.
    NOT_A_CLAIM = "not_a_claim"
    # BACKEND-READINESS-004 (owner decision D3): the operator sealed a disposition
    # for this exact statement (rejected false premise, historical, informational,
    # out of scope) before any model call - reported, never satisfied, never
    # verified; derived only from the disposition record, never from a verdict.
    DISPOSITIONED = "dispositioned"


# MODEL-EVIDENCE-HARDENING-001: why a requirement has its verdict.
VERIFIER_CONFIRMED = "VERIFIER_CONFIRMED"  # SATISFIED: the verifier found it in the code
VERIFIER_REPORTED_MISSING = "VERIFIER_REPORTED_MISSING"  # VIOLATED: a concrete, named requirement is absent
INSUFFICIENT_CODE_EVIDENCE = "INSUFFICIENT_CODE_EVIDENCE"  # UNVERIFIED: cannot be confirmed from source text
MISSING_CLAIM_NOT_CONCRETE = "MISSING_CLAIM_NOT_CONCRETE"  # UNVERIFIED: "missing" for a non-concrete requirement
CLAIM_CONTRADICTS_STRONGER_AUTHORITY = "CLAIM_CONTRADICTS_STRONGER_AUTHORITY"  # UNVERIFIED: suppressed claim
MODEL_RETURNED_NO_VERDICT = "MODEL_RETURNED_NO_VERDICT"  # UNKNOWN: a readable answer without this id
MALFORMED_VERIFIER_RESULT = "MALFORMED_VERIFIER_RESULT"  # UNKNOWN: the answer (or this entry) was unreadable
VERIFIER_CALL_FAILED = "VERIFIER_CALL_FAILED"  # UNKNOWN: no answer at all (backend error, timeout)
VERIFIER_REQUEST_REFUSED = "VERIFIER_REQUEST_REFUSED"  # UNKNOWN: PRD-016 refused the request before inference
NOT_YET_VERIFIED = "NOT_YET_VERIFIED"  # PENDING: no verifier verdict recorded yet
# UNVERIFIED: the model-backed verifier is off for this run (spec compliance disabled - mandatory in MR mode); no model verdict exists and
# only deterministic evidence for this exact final candidate (the sealed authorities, the contract closers) decides (MR-2 run 4).
MODEL_VERIFIER_DISABLED = "MODEL_VERIFIER_DISABLED"
REQUIREMENT_REASON_CODES = frozenset({
    VERIFIER_CONFIRMED, VERIFIER_REPORTED_MISSING, INSUFFICIENT_CODE_EVIDENCE, MISSING_CLAIM_NOT_CONCRETE,
    CLAIM_CONTRADICTS_STRONGER_AUTHORITY, MODEL_RETURNED_NO_VERDICT, MALFORMED_VERIFIER_RESULT,
    VERIFIER_CALL_FAILED, VERIFIER_REQUEST_REFUSED, NOT_YET_VERIFIED, MODEL_VERIFIER_DISABLED,
})
# TERMINAL-UNKNOWN-ORACLE-DISPATCH-001 (owner mandate 2026-11-25; B1 replay11): the typed reasons an ADVISORY judge gave no
# verdict for a requirement. Such an UNKNOWN is an absence of model evidence, not a hold: it never suppresses the operator's
# sealed oracle bound to that requirement (``judge_gave_no_verdict``). Every other UNKNOWN keeps its meaning.
JUDGE_NO_VERDICT_REASONS = frozenset({
    MODEL_RETURNED_NO_VERDICT, MALFORMED_VERIFIER_RESULT, VERIFIER_CALL_FAILED, VERIFIER_REQUEST_REFUSED,
})
# The reason a verdict given without one has.
_DEFAULT_REASON = {
    "satisfied": VERIFIER_CONFIRMED,
    "violated": VERIFIER_REPORTED_MISSING,
    "unverified": INSUFFICIENT_CODE_EVIDENCE,
    "unknown": MODEL_RETURNED_NO_VERDICT,
    "pending": NOT_YET_VERIFIED,
    # The derived outcomes: a verdict that merely names one (closed by evidence, human accepted, not a claim,
    # dispositioned) is a model claim contradicted by the stronger authority that alone derives them
    # (``requirement_outcomes`` reports it UNKNOWN); recorded as provenance, never raised on.
    "closed_by_evidence": CLAIM_CONTRADICTS_STRONGER_AUTHORITY,
    "human_accepted": CLAIM_CONTRADICTS_STRONGER_AUTHORITY,
    "not_a_claim": CLAIM_CONTRADICTS_STRONGER_AUTHORITY,
    "dispositioned": CLAIM_CONTRADICTS_STRONGER_AUTHORITY,
}

_OUTCOME_STATUS = {
    RequirementOutcome.PENDING: ObligationStatus.PENDING,
    RequirementOutcome.SATISFIED: ObligationStatus.SATISFIED,
    RequirementOutcome.VIOLATED: ObligationStatus.VIOLATED,
    RequirementOutcome.UNVERIFIED: ObligationStatus.INDETERMINATE,
    RequirementOutcome.UNKNOWN: ObligationStatus.PENDING,
    RequirementOutcome.CLOSED_BY_EVIDENCE: ObligationStatus.SATISFIED,
    RequirementOutcome.HUMAN_ACCEPTED: ObligationStatus.SATISFIED,
    RequirementOutcome.DISPOSITIONED: ObligationStatus.INDETERMINATE,  # a verdict naming it is a model claim
    RequirementOutcome.NOT_A_CLAIM: ObligationStatus.SATISFIED,
}


@dataclass(frozen=True)
class Requirement:
    id: str
    text: str
    kind: str  # "requirement" | "constraint" (metadata; both are enforced alike)
    source: str  # "goal" | "clarification"
    ordinal: int


@dataclass(frozen=True)
class RequirementSet:
    goal_digest: str
    version: int
    requirements: Tuple[Requirement, ...]
    # GR-R1A: the digest of the operator's explicit requirement contract this
    # closed set came from (kriya/workflow/requirement_contract.py); None for
    # a set derived from the goal, whose digest stays byte-identical.
    contract_digest: Optional[str] = None

    @property
    def digest(self) -> str:
        payload = json.dumps(
            {"version": self.version, "goal_digest": self.goal_digest,
             "requirements": [asdict(r) for r in self.requirements],
             **({"contract_digest": self.contract_digest} if self.contract_digest is not None else {})},
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @property
    def ids(self) -> List[str]:
        return [r.id for r in self.requirements]

    def get(self, requirement_id: str) -> Optional[Requirement]:
        return next((r for r in self.requirements if r.id == requirement_id), None)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version, "goal_digest": self.goal_digest, "digest": self.digest,
            "requirements": [asdict(r) for r in self.requirements],
            **({"contract_digest": self.contract_digest} if self.contract_digest is not None else {}),
        }


def _goal_digest(goal: str) -> str:
    return hashlib.sha256(goal.encode("utf-8")).hexdigest()


def goal_identity(goal: str, clarifications: Sequence[str] = ()) -> str:
    """The goal digest a requirement set derived from ``goal`` and
    ``clarifications`` carries - the EFFECTIVE goal identity. With no
    clarification it is the identity an explicit requirement contract binds
    (GR-R1A); GOAL-CLARIFICATION-001: an accepted answer changes it, so every
    authority sealed to the unanswered goal is refused (identity drift)."""
    return _goal_digest(goal + "\x00" + "\x00".join(clarifications))


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _meaningful(text: str) -> bool:
    return bool(re.search(r"[A-Za-z0-9]", text))


def _split_sentences(paragraph: str) -> List[str]:
    """Sentences of one paragraph; text inside backticks is never split."""
    protected: List[str] = []

    def _protect(match: "re.Match[str]") -> str:
        protected.append(match.group(0))
        return f"\x00{len(protected) - 1}\x00"

    masked = re.sub(r"`[^`]*`", _protect, paragraph)
    for index, abbreviation in enumerate(_ABBREVIATIONS):
        masked = re.sub(re.escape(abbreviation), f"\x01{index}\x01", masked, flags=re.IGNORECASE)
    parts = _SENTENCE_END.split(masked)

    def _restore(text: str) -> str:
        text = re.sub(r"\x01(\d+)\x01", lambda m: _ABBREVIATIONS[int(m.group(1))], text)
        return re.sub(r"\x00(\d+)\x00", lambda m: protected[int(m.group(1))], text)

    return [_restore(part) for part in parts]


# VERIFICATION-CONTRACT-003: where a statement came from in the goal's own
# structure. Decided by the segmenter itself (the one producer of statements),
# never re-derived from the statement text, so the derivation is unchanged
# (same ids, same texts, same digest) and the origin cannot disagree with it.
ORIGIN_SENTENCE = "sentence"  # prose outside lists
ORIGIN_LIST_ITEM = "list_item"  # one list item with its continuation lines
ORIGIN_CODE_BLOCK = "code_block"  # a paragraph made only of indented lines (a reproducer, a snippet)
ORIGIN_MIXED = "mixed"  # prose with a fenced block, or prose and indented lines in one paragraph
ORIGIN_WHOLE_GOAL = "whole_goal"  # a goal with no separable statement
ORIGIN_CLARIFICATION = "clarification"
# GOAL-MARKDOWN-SEGMENTATION-001: one ATX Markdown heading line ("# Title", "## 2. Protocol.java"), kept whole - a title, never
# a claim (requirement_scopes.statement_scope decides it NON_CLAIM from this origin alone).
ORIGIN_HEADING = "heading"
_ATX_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+\S")


def _segments_with_origin(goal: str) -> List[Tuple[str, str]]:
    """The goal's explicit statements with their structural origin, in order:
    every list item is one statement (its continuation lines included); text
    outside lists is split into sentences; a fenced block belongs to the
    statement before it. A paragraph whose every line was indented (and that
    holds no fence) is a code block; a paragraph mixing prose with indented
    or fenced lines is mixed - a fence or one prose line is enough.

    GOAL-MARKDOWN-SEGMENTATION-001: an ATX heading line is one statement of
    its own (``ORIGIN_HEADING``), never split into sentences. A prose
    paragraph whose last sentence ends in ":" and is not a bare label is a
    lead-in: every list item that follows it carries it ("The class must
    contain these members: `int x`"), so each item keeps its meaning and its
    own id; the lead-in is a statement of its own only when no list follows."""
    segments: List[Tuple[str, str]] = []
    paragraph: List[str] = []
    paragraph_kinds: List[str] = []  # "prose" | "indented" | "fence" per raw line
    item: Optional[List[str]] = None
    in_fence = False
    lead_in: Optional[str] = None  # the pending lead-in sentence of the list that may follow
    lead_in_used = False

    def _end_lead_in() -> None:
        nonlocal lead_in, lead_in_used
        if lead_in is not None and not lead_in_used:
            segments.append((lead_in, ORIGIN_SENTENCE))
        lead_in, lead_in_used = None, False

    def _paragraph_origin() -> str:
        kinds = set(paragraph_kinds)
        if kinds == {"indented"}:
            return ORIGIN_CODE_BLOCK
        return ORIGIN_SENTENCE if kinds == {"prose"} else ORIGIN_MIXED

    def _flush_paragraph() -> None:
        nonlocal lead_in
        if paragraph:
            _end_lead_in()
            origin = _paragraph_origin()
            sentences = _split_sentences(" ".join(paragraph))
            last = _clean(sentences[-1]) if sentences else ""
            if origin == ORIGIN_SENTENCE and last.endswith(":") and not _is_bare_label(last):
                sentences, lead_in = sentences[:-1], last
            segments.extend((text, origin) for text in sentences)
            paragraph.clear()
            paragraph_kinds.clear()

    def _flush_item() -> None:
        nonlocal item, lead_in_used
        if item is not None:
            text = " ".join(item)
            if lead_in is not None:
                text, lead_in_used = f"{lead_in} {text}", True
            segments.append((text, ORIGIN_LIST_ITEM))
            item = None

    for line in goal.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
            if item is not None:
                item.append(line.strip())
            else:
                paragraph.append(line.strip())
                paragraph_kinds.append("fence")
            continue
        if in_fence:
            if item is not None:
                item.append(line.rstrip())
            else:
                paragraph.append(line.rstrip())
                paragraph_kinds.append("fence")
            continue
        if _ATX_HEADING.match(line):
            _flush_item()
            _flush_paragraph()
            _end_lead_in()
            segments.append((line.strip(), ORIGIN_HEADING))
            continue
        match = _LIST_ITEM.match(line)
        if match:
            _flush_paragraph()
            _flush_item()
            item = [match.group("text")]
        elif not line.strip():
            _flush_item()
            _flush_paragraph()
        elif item is not None and line[:1].isspace():
            item.append(line.strip())
        else:
            _flush_item()
            if not paragraph:
                _end_lead_in()  # a new paragraph ends the list the lead-in introduced
            paragraph.append(line.strip())
            paragraph_kinds.append("indented" if line[:1].isspace() else "prose")
    _flush_item()
    _flush_paragraph()
    _end_lead_in()
    return [(_clean(text), origin) for text, origin in segments if _meaningful(text)]


def _is_bare_label(text: str) -> bool:
    """A lead-in that is only a label ("Requirements:") introduces nothing an item must carry; it stays a statement of
    its own (NON_CLAIM). The one label recognizer is requirement_scopes' (local import: that module imports this one)."""
    from kriya.workflow.requirement_scopes import label_non_claim_reason

    return label_non_claim_reason(text) is not None


def _segments(goal: str) -> List[str]:
    """The goal's explicit statements, in order (``_segments_with_origin``)."""
    return [text for text, _origin in _segments_with_origin(goal)]


def statement_origins(goal: str, clarifications: Sequence[str] = ()) -> Dict[str, str]:
    """Requirement id -> structural origin, aligned with ``derive_requirements``
    (the same segmenter, the same order): the input a structural NON_CLAIM
    decision needs and the statement text alone cannot give."""
    segments = _segments_with_origin(goal)
    if not segments and _meaningful(goal):
        segments = [(_clean(goal), ORIGIN_WHOLE_GOAL)]
    origins = {f"REQ-{index}": origin for index, (_text, origin) in enumerate(segments, start=1)}
    counter = 0
    for raw in clarifications:
        if _meaningful(_clean(raw)):
            counter += 1
            origins[f"REQ-C{counter}"] = ORIGIN_CLARIFICATION
    return origins


def derive_requirements(goal: str, clarifications: Sequence[str] = ()) -> RequirementSet:
    """The immutable requirement set of ``goal`` (plus accepted human
    clarifications: GOAL-CLARIFICATION-001's answered decisions, REQ-C<n>). Pure: the same inputs
    always give the same ids and text. A goal with no separable statements
    is one requirement, the whole goal."""
    statements = _segments(goal) or ([_clean(goal)] if _meaningful(goal) else [])
    requirements: List[Requirement] = []
    for index, text in enumerate(statements, start=1):
        requirements.append(Requirement(
            id=f"REQ-{index}", text=text,
            kind="constraint" if _CONSTRAINT_CUE.search(text) else "requirement",
            source="goal", ordinal=index,
        ))
    for index, raw in enumerate(clarifications, start=1):
        text = _clean(raw)
        if _meaningful(text):
            requirements.append(Requirement(
                id=f"REQ-C{index}", text=text,
                kind="constraint" if _CONSTRAINT_CUE.search(text) else "requirement",
                source="clarification", ordinal=len(statements) + index,
            ))
    return RequirementSet(
        goal_digest=goal_identity(goal, clarifications),
        version=REQUIREMENT_DERIVATION_VERSION,
        requirements=tuple(requirements),
    )


def judge_gave_no_verdict(ledger: ObligationLedger, requirement_id: str) -> bool:
    """TERMINAL-UNKNOWN-ORACLE-DISPATCH-001: the requirement's CURRENT recorded verdict is the advisory judge's UNKNOWN for one
    of the typed no-verdict reasons (``JUDGE_NO_VERDICT_REASONS``), read from the raw record - never from a derived UNKNOWN
    (a record naming a derived outcome, an unreadable outcome), which stays what it is. The one predicate both the sealed
    oracle's dispatch (``authority_bundle.close_requirements_with_authority_bundle``) and ``requirement_outcomes`` read."""
    record = ledger.current(requirement_obligation_id(requirement_id))
    evidence = (record.evidence or {}) if record is not None else {}
    return (evidence.get("outcome") == RequirementOutcome.UNKNOWN.value
            and evidence.get("reason_code") in JUDGE_NO_VERDICT_REASONS
            and evidence.get("evidence_class") == MODEL_CLAIMED)


def _closed_by_external_acceptance(closure: Mapping[str, Any]) -> bool:
    """The closure includes the sealed oracle's SATISFIED judgment of a claim (``requirement_claim`` returns only those)."""
    return closure.get("method") == "claims" and any(
        (record or {}).get("method") == EXTERNAL_ACCEPTANCE_METHOD for record in (closure.get("claims") or {}).values())


def requirement_obligation_id(requirement_id: str) -> str:
    return f"{REQUIREMENT_OBLIGATION_PREFIX}{requirement_id}"


def requirement_closure_id(requirement_id: str) -> str:
    """The separate obligation id closure evidence is recorded under. Never
    the verdict's own id: a DETERMINISTIC record there would outrank every
    later verdict (ObligationLedger.current), including a VIOLATED one about
    a different candidate."""
    return f"{REQUIREMENT_OBLIGATION_PREFIX}{requirement_id}.closure"


DERIVED_REQUIREMENTS_SOURCE = "requirements.derive_requirements"
CONTRACT_REQUIREMENTS_SOURCE = "requirements.requirement_contract"


def requirement_set_source(requirements: RequirementSet) -> str:
    """Where the authoritative closed set came from, as the ledger records and
    the terminal requirement.verdicts detail name it (OBS-3-CONTRACT-
    PROVENANCE-LABEL): the operator's explicit contract when one is bound
    (``contract_digest``), else goal derivation. Semantics, digests and
    authority are unchanged by the label."""
    return CONTRACT_REQUIREMENTS_SOURCE if requirements.contract_digest else DERIVED_REQUIREMENTS_SOURCE


def seed_requirement_obligations(ledger: ObligationLedger, requirements: RequirementSet) -> None:
    """Record every requirement PENDING, once. Seeded at JUDGMENT (the
    lowest authority) so the verifier's verdict, not the seed, becomes the
    authoritative state (ObligationLedger.current keeps the latest record of
    same-or-higher authority). Idempotent: a restored or shared ledger that
    already tracks a requirement keeps its history."""
    for requirement in requirements.requirements:
        obligation_id = requirement_obligation_id(requirement.id)
        if ledger.current(obligation_id) is not None:
            continue
        ledger.record(ObligationRecord(
            id=obligation_id, kind=ObligationKind.ORIGINAL_REQUIREMENT,
            status=ObligationStatus.PENDING, authority=ObligationAuthority.JUDGMENT,
            description=requirement.text, source=requirement_set_source(requirements),
            revision=0,
            evidence={"requirement_set_digest": requirements.digest, "kind": requirement.kind,
                      "source": requirement.source, "outcome": RequirementOutcome.PENDING.value},
            terminal_required=True,
        ))


def record_requirement_verdicts(
    ledger: ObligationLedger, requirements: RequirementSet,
    verdicts: Mapping[str, Tuple[Any, ...]], *,
    revision: Any, evidence_fingerprint: str, source: str, gate_evidence: Iterable[str] = (),
    only: Optional[Iterable[str]] = None,
    missing_reason: str = MODEL_RETURNED_NO_VERDICT, missing_detail: str = "no verdict",
    verifier: Optional[Mapping[str, Any]] = None,
) -> Dict[str, RequirementOutcome]:
    """Record the verifier's outcome for every requirement (or just the ids
    in ``only``). ``verdicts`` maps id -> (outcome, detail[, reason code]);
    without a reason code the outcome's default applies. A requirement the
    verifier gave no verdict for is UNKNOWN with ``missing_reason`` (why
    there was none) and ``missing_detail``. ``verifier`` is the model/runtime
    that judged. Returns id -> outcome for what was recorded."""
    gate_evidence = list(gate_evidence)
    selected = set(only) if only is not None else None
    outcomes: Dict[str, RequirementOutcome] = {}
    for requirement in requirements.requirements:
        if selected is not None and requirement.id not in selected:
            continue
        entry = verdicts.get(requirement.id)
        if entry is None:
            outcome, detail, reason = RequirementOutcome.UNKNOWN, missing_detail, missing_reason
        else:
            outcome, detail = entry[0], entry[1]
            reason = entry[2] if len(entry) > 2 and entry[2] else _DEFAULT_REASON[outcome.value]
        # FS-1B / GR-R0: LLM output can authorize nothing, in either
        # direction. A verifier's verdict is a MODEL_CLAIMED assessment, never
        # proof: SATISFIED and VIOLATED alike are recorded UNVERIFIED (the
        # model's own verdict, reason and detail kept as provenance). Only
        # deterministic or human-bound evidence for this exact candidate
        # closes it or makes it VIOLATED (requirement_outcomes); a model
        # "missing" alone still blocks success (blocking_requirements).
        model_outcome = outcome
        if outcome in (RequirementOutcome.SATISFIED, RequirementOutcome.VIOLATED):
            outcome = RequirementOutcome.UNVERIFIED
        outcomes[requirement.id] = outcome
        ledger.record(ObligationRecord(
            id=requirement_obligation_id(requirement.id), kind=ObligationKind.ORIGINAL_REQUIREMENT,
            status=_OUTCOME_STATUS[outcome], authority=ObligationAuthority.JUDGMENT,
            description=requirement.text, source=source, revision=revision,
            evidence={
                "requirement_set_digest": requirements.digest, "outcome": outcome.value,
                "reason_code": reason, "detail": detail, "evidence_id": evidence_fingerprint,
                "gate_evidence": gate_evidence, "verifier": dict(verifier or {}),
                "model_outcome": model_outcome.value, "evidence_class": MODEL_CLAIMED,
            },
            terminal_required=True,
        ))
    return outcomes


def requirement_verdict_details(ledger: ObligationLedger, requirements: RequirementSet) -> Dict[str, Dict[str, Any]]:
    """Each requirement's recorded verdict with why: outcome, reason code,
    evidence text, the verifier's identity and the candidate it judged
    (evidence id and revision). A requirement no verdict was recorded for
    is PENDING / NOT_YET_VERIFIED."""
    details: Dict[str, Dict[str, Any]] = {}
    for requirement in requirements.requirements:
        record = ledger.current(requirement_obligation_id(requirement.id))
        evidence = (record.evidence or {}) if record is not None else {}
        recorded = str(evidence.get("outcome") or RequirementOutcome.PENDING.value)
        # FS-1B: the verifier's own verdict is kept as the model's claim; a
        # pre-FS-1 "satisfied" record reports as UNVERIFIED, like requirement_outcomes.
        outcome = (RequirementOutcome.UNVERIFIED.value if recorded == RequirementOutcome.SATISFIED.value
                   else recorded)
        details[requirement.id] = {
            "outcome": outcome,
            "reason_code": evidence.get("reason_code") or _DEFAULT_REASON.get(recorded, NOT_YET_VERIFIED),
            "model_outcome": evidence.get("model_outcome") or (recorded if record is not None else None),
            "evidence_class": evidence.get("evidence_class"),
            "detail": evidence.get("detail") or "",
            "verifier": evidence.get("verifier") or {},
            "evidence_id": evidence.get("evidence_id"),
            "revision": record.revision if record is not None else None,
            "source": record.source if record is not None else None,
        }
    return details


# ------------------------------------------------------------ claims (FS-1C1)
#
# A requirement statement can make more than one claim. "Implement X, keeping
# test T passing" claims new BEHAVIOR (X) and REGRESSION_PRESERVATION (T still
# passes). A named pre-existing test is a known-good oracle: it passed before X
# existed, so it can prove only that it still passes - never X. Each claim is
# closed only by evidence of its own kind; a requirement closes only when every
# claim it makes is closed for the same candidate.

REGRESSION_PRESERVATION = "REGRESSION_PRESERVATION"
BEHAVIOR = "BEHAVIOR"
# VERIFICATION-CONTRACT-003: the claims a compound constraint can make beside
# the two above ("Do not change the public API ... or existing tests; keep
# the behaviour of all other classes unchanged"), each closed only by its own
# deterministic producer (kriya/workflow/requirement_scopes.py decides which
# claims a statement makes; the contract records them as ``required_claims``).
API_PRESERVATION = "API_PRESERVATION"
TEST_IMMUTABILITY_CLAIM = "TEST_IMMUTABILITY"
TEST_ADDITION_CLAIM = "TEST_ADDITION"  # "add a test for it": the candidate's own test inventory versus the base
DOCUMENTATION_CLAIM = "DOCUMENTATION"  # "document it in the README (if there is one)"
# ENFORCE-PARTIAL-NO-CHANGE-001 / owner decision OD-3 (BACKEND-FINAL-CLOSURE-005): "Do not modify README.md." -
# named tracked files the goal freezes while the rest of the run mutates; closed only by the run's mutation record
# (the file is byte-identical to the base and still present), exactly like TEST_IMMUTABILITY for existing tests.
FILE_IMMUTABILITY_CLAIM = "FILE_IMMUTABILITY"
# REQUIREMENT-BEHAVIOR-CLAIM-NO-DETERMINISTIC-CLOSER-001: "Create hello.py." - a whole statement naming one literal
# relative path; closed only by the run's own raw capture (the path did not exist before the candidate wrote it).
FILE_CREATION_CLAIM = "FILE_CREATION"
CLAIM_KINDS = (BEHAVIOR, REGRESSION_PRESERVATION, API_PRESERVATION, TEST_IMMUTABILITY_CLAIM, TEST_ADDITION_CLAIM,
               DOCUMENTATION_CLAIM, FILE_IMMUTABILITY_CLAIM, FILE_CREATION_CLAIM)
# Producers that may close each kind. Named-test closure (PRD-020 / FS-1C0) only
# ever proves regression preservation. BEHAVIOR needs independent acceptance
# evidence: the operator's executable acceptance file (FS-1C2 B2-a,
# kriya/workflow/acceptance_oracle.py, ``acceptance_oracle``) or human-bound acceptance
# authority over an exact approved suite (B3, ``human_bound_acceptance``,
# kriya/workflow/acceptance_approval.py).
# REQUIREMENT-CLOSURE-PLAIN-GOAL-001: the candidate's own complete, green full
# test suite closes a pure suite-preservation statement ("every existing test
# must keep passing"); it proves regression preservation only, like a named test.
FULL_REGRESSION_METHOD = "full_regression_oracle"
NAMED_TEST_CLOSURE_METHODS = frozenset({"named_test_run", "named_test_oracle", FULL_REGRESSION_METHOD})
# VERIFICATION-CONTRACT-003: a sealed operator oracle run under containment
# (kriya/workflow/authority_bundle.py) is operator sufficiency - HUMAN_ACCEPTED
# class, never "verified" - and may close the claims its coverage declares.
EXTERNAL_ACCEPTANCE_METHOD = "external_acceptance_command"
# MR-2 run 4: a requirement the sealed contract binds to an external authority, in a run no authority is bound to (re-exported by
# kriya.workflow.authority_bundle beside the other AUTHORITY_* codes).
AUTHORITY_NOT_BOUND = "AUTHORITY_NOT_BOUND"
# "It prints hello world when executed." (anchored grammar, kriya/workflow/requirement_scopes.py): the whole stdout of the
# application run Kriya executed on this exact candidate equals the stated literal (kriya/workflow/contract_closers.py).
# NOT operator sufficiency and NOT finite-example evidence: it is one observation the statement itself states.
RUNTIME_STDOUT_METHOD = "runtime_stdout_observation"
FILE_CREATION_METHOD = "file_creation_record"
BEHAVIOR_CLOSURE_METHODS = frozenset({"acceptance_oracle", "human_bound_acceptance", EXTERNAL_ACCEPTANCE_METHOD,
                                      RUNTIME_STDOUT_METHOD})
# Producers whose record binds the exact words it judged (the record carries ``requirement_text_sha256``); re-checked at
# read time, so a resumed or altered record can never close other words.
TEXT_BOUND_METHODS = frozenset({RUNTIME_STDOUT_METHOD, FILE_CREATION_METHOD})
# BACKEND-READINESS-004 (AUTHORITY-REGRESSION-CLAIM-COVERAGE-001): the sealed
# operator oracle may also judge regression preservation - it runs the named
# tests in its own fresh environment, which the repository oracle (FS-1C0)
# refuses by design when the candidate changes the test dependency declaration.
REGRESSION_CLOSURE_METHODS = NAMED_TEST_CLOSURE_METHODS | frozenset({EXTERNAL_ACCEPTANCE_METHOD})
# The producers of the other claim kinds (kriya/workflow/api_preservation.py,
# the mutation record, kriya/workflow/contract_closers.py). Closed tables: a
# producer outside them cannot record the claim (record_requirement_claim).
API_PRESERVATION_METHOD = "api_preservation_predicate"
API_PRESERVATION_CLOSURE_METHODS = frozenset({API_PRESERVATION_METHOD, EXTERNAL_ACCEPTANCE_METHOD})
TEST_ADDITION_METHOD = "test_addition_record"
TEST_ADDITION_CLOSURE_METHODS = frozenset({TEST_ADDITION_METHOD})
DOCUMENTATION_METHOD = "documentation_referent_absent"
# BACKEND-READINESS-004 (owner decision 2): the sealed list-entries predicate - every subject the goal adds is an
# entry of the named list section of the referent (kriya/workflow/contract_closers.py).
DOCUMENTATION_ENTRIES_METHOD = "documentation_list_entries"
DOCUMENTATION_CLOSURE_METHODS = frozenset({DOCUMENTATION_METHOD, DOCUMENTATION_ENTRIES_METHOD, EXTERNAL_ACCEPTANCE_METHOD,
                                           "acceptance_oracle", "human_bound_acceptance"})
REQUIREMENT_BEHAVIOR_UNVERIFIED = "REQUIREMENT_BEHAVIOR_UNVERIFIED"

# Words a pure regression-preservation statement is made of besides the test
# references themselves ("tests/test_legacy.py keeps passing", "Behaviour stays
# compatible with the legacy check test_legacy"). Closed on purpose: any other
# word is read as a behaviour claim, so an unknown phrasing fails closed (the
# requirement stays UNVERIFIED), never open.
_PRESERVATION_WORDS = frozenset({
    "a", "all", "an", "and", "are", "be", "behavior", "behaviors", "behaviour", "behaviours", "break", "each", "every",
    "breaking", "breaks", "broken", "check", "checks", "compatibility", "compatible", "continue", "continues",
    "continuing", "ensure", "ensures", "existing", "fail", "failing", "fails", "green", "has", "have", "in",
    "intact", "is", "it", "its", "keep", "keeping", "keeps", "kept", "legacy", "make", "must", "need", "needs",
    "no", "not", "of", "or", "pass", "passed", "passes", "passing", "regress", "regression", "regressions",
    "remain", "remaining", "remains", "shall", "should", "stay", "staying", "stays", "still", "suite", "sure",
    "test", "tests", "that", "the", "their", "they", "to", "unchanged", "will", "with", "without",
})


def requirement_claims(text: str, named_tests: Iterable[str]) -> Tuple[str, ...]:
    """The claims a requirement statement makes, decided deterministically
    from its own words: REGRESSION_PRESERVATION when it names existing tests
    (``named_tests``), or when it is, in its entirety, a suite-preservation
    statement naming no test (REQUIREMENT-CLOSURE-PLAIN-GOAL-001,
    ``is_suite_preservation_requirement``), and BEHAVIOR when anything remains
    once the test references and the closed preservation vocabulary are removed
    (or when it names no test at all)."""
    references = set()
    if not any(named_tests) and is_suite_preservation_requirement(text):
        return (REGRESSION_PRESERVATION,)
    for path in named_tests:
        base = path.rsplit("/", 1)[-1]
        references.update({path.lower(), base.lower(), base.rsplit(".", 1)[0].lower()})
    leftover = [
        token for token in (raw.strip("./").lower() for raw in _TEST_REFERENCE.findall(text or ""))
        if any(ch.isalnum() for ch in token) and token not in references and token not in _PRESERVATION_WORDS
    ]
    named = bool(references)
    return (((BEHAVIOR,) if leftover or not named else ())
            + ((REGRESSION_PRESERVATION,) if named else ()))


# ------------------------------------------------------------ claim strength (B2-COV)
#
# Evidence closes a claim only at the strength it demonstrates. A trusted
# counterexample disproves a general rule; finite passing examples never prove
# one. So a BEHAVIOR statement is EXACT (enumerated: every observable
# expectation is a stated concrete case, e.g. "`f(0)` returns X") or GENERAL (a
# rule over a domain: "of the form", "any other string", "returns 2 * x").
# Deterministic, from the user's words only; anything uncertain is GENERAL.
# Acceptance cases (finite examples) close only an EXACT statement; for a
# GENERAL one they are supporting evidence (BEHAVIOR_EXAMPLES) and the claim
# stays open - only a counterexample (VIOLATED) is decisive. Another authority
# for a general rule (B3: a human approving a suite as sufficient) is separate.

BEHAVIOR_EXACT = "EXACT"
BEHAVIOR_GENERAL = "GENERAL"
# Supporting evidence for a GENERAL statement: the operator's cases passed. Never
# a closure claim (``_effective_closure`` never requires or accepts it).
BEHAVIOR_EXAMPLES = "BEHAVIOR_EXAMPLES"
# Producers whose positive evidence is a finite set of cases.
FINITE_EVIDENCE_METHODS = frozenset({"acceptance_oracle"})
# B3: human authority over an exact approved suite (not finite-evidence gated;
# only ever a BEHAVIOR claim, never a whole-requirement closure record).
HUMAN_ACCEPTANCE_METHOD = "human_bound_acceptance"
# Operator sufficiency, never a proof: B3's approved suite and VERIFICATION-
# CONTRACT-003's sealed external oracle. Both close claims only (never a whole
# requirement), bind to the requirement's exact words at read time, and make
# the outcome HUMAN_ACCEPTED.
OPERATOR_SUFFICIENCY_METHODS = frozenset({HUMAN_ACCEPTANCE_METHOD, "external_acceptance_command"})

_UNIVERSAL_WORDS = frozenset({
    "any", "anything", "every", "everything", "all", "each", "only", "never", "always", "whatever", "whichever",
    "arbitrary", "regardless", "otherwise", "none", "nothing",
})
_UNIVERSAL_PHRASES = ("of the form", "no other", "for any", "for all", "for every", "in any", "in all",
                      "match", "pattern", "range", "between", "at least", "at most", "up to")
_PRESERVATION_MARKER = re.compile(
    r"\b(?:as before|unchanged|keeps? working|keeps? passing|keeping\b.*\bpassing|continues? to (?:work|pass)"
    r"|still (?:works?|passes|pass)|stays? the same|remains? the same)\b")
_CODE_SPAN = re.compile(r"`[^`]*`|\"[^\"]*\"|'[^']*'")
_LITERAL = r"(?:-?\d+(?:\.\d+)?|'[^']*'|\"[^\"]*\"|None|True|False)"
_EXAMPLE_CALL = re.compile(r"[A-Za-z_][\w.]*\(\s*" + _LITERAL + r"(?:\s*,\s*" + _LITERAL + r")*\s*\)")
_EMPTY_CALL_EXAMPLE = re.compile(r"`[A-Za-z_][\w.]*\(\s*\)`")
_SIGNATURE = re.compile(r"\b[A-Za-z_]\w*\(\s*([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*\)")
_PLACEHOLDER = re.compile(r"<[^<>\s]+>")
_CLAUSE_SPLIT = re.compile(r"[,;:()]|\bwhile\b")
# VERIFICATION-CONTRACT-003: a statement that IS a doctest session (it starts
# with the ``>>> `` prompt: a session paragraph is its own statement) states
# concrete cases; its tokens are code, never prose quantifiers. Review VC3-R2:
# a prompt mentioned inside prose, or prose after a session, never triggers
# the rule - such a statement is scanned as prose and stays GENERAL.
_DOCTEST_SESSION = re.compile(r"^\s*>>>\s.*$")
_DOCTEST_PROMPT = re.compile(r">>>\s+([^>]+?)(?=\s+>>>\s|\s*$)")


def behavior_strength(text: str, *, regression_covered: bool) -> Tuple[str, Dict[str, Any]]:
    """EXACT or GENERAL for a requirement's BEHAVIOR claim, with why.

    GENERAL when any behaviour clause carries a universal quantifier or domain
    phrase, a ``<placeholder>``, or a declared parameter used as a formula
    ("double(x) returns 2 * x"); when the statement states no concrete example
    call; or when it has a preservation clause ("keeps working as before") that
    no named regression oracle covers (``regression_covered``). Preservation
    clauses covered by the regression claim are that claim's, not behaviour's.
    Quoted text and code spans are content, never quantifiers."""
    raw = text or ""
    reasons: List[str] = []
    session = _DOCTEST_SESSION.search(raw)
    doctest_prompts = [m.group(1).strip() for m in _DOCTEST_PROMPT.finditer(session.group(0))] if session else []
    outside = raw[:session.start()] if session else raw  # the prose around a doctest session
    parameters = {name.strip() for match in _SIGNATURE.finditer(outside) for name in match.group(1).split(",")}
    parameters -= {"None", "True", "False"}
    # Example calls, signatures, quoted/code text and a doctest session are content, never prose.
    prose = _CODE_SPAN.sub(" CODE ", _SIGNATURE.sub(" CODE ", _EXAMPLE_CALL.sub(" CODE ", outside)))
    for clause in _CLAUSE_SPLIT.split(prose):
        lowered = clause.lower()
        words = set(re.findall(r"[a-z]+", lowered))
        if _PRESERVATION_MARKER.search(lowered):
            if not regression_covered:
                reasons.append(f"preservation without a regression oracle: {clause.strip()!r}")
            continue
        cues = sorted(words & _UNIVERSAL_WORDS) + [p for p in _UNIVERSAL_PHRASES if re.search(rf"\b{p}", lowered)]
        if cues:
            reasons.append(f"general rule ({', '.join(cues)}): {clause.strip()!r}")
        formula = sorted(name for name in parameters if re.search(rf"(?<![\w(]){re.escape(name)}(?![\w(])", clause))
        if formula:
            reasons.append(f"formula over parameter(s) {', '.join(formula)}: {clause.strip()!r}")
    if _PLACEHOLDER.search(outside):
        reasons.append("placeholder pattern: " + ", ".join(sorted(set(_PLACEHOLDER.findall(outside)))))
    examples = sorted(set(_EXAMPLE_CALL.findall(outside)) | set(m.strip("`") for m in _EMPTY_CALL_EXAMPLE.findall(outside))
                      | set(doctest_prompts))
    if not examples:
        reasons.append("no concrete example case is stated")
    strength = BEHAVIOR_GENERAL if reasons else BEHAVIOR_EXACT
    return strength, {"strength": strength, "reasons": reasons, "examples": examples}


def requirement_claim_id(requirement_id: str, claim: str) -> str:
    """The obligation id one claim's evidence is recorded under (never the
    verdict's or the whole requirement's closure id)."""
    return f"{REQUIREMENT_OBLIGATION_PREFIX}{requirement_id}.claim.{claim.lower()}"


# What one claim judgment recorded: SATISFIED closes the claim, VIOLATED is
# deterministic counter-evidence (the requirement becomes VIOLATED), and
# INDETERMINATE says the evidence could not be obtained - it closes nothing and
# revokes any earlier judgment of the same claim on the same candidate.
_CLAIM_STATUSES = frozenset({ObligationStatus.SATISFIED, ObligationStatus.VIOLATED, ObligationStatus.INDETERMINATE})


def record_requirement_claim(
    ledger: ObligationLedger, requirements: RequirementSet, requirement_id: str, claim: str, *,
    evidence_id: str, method: str, detail: Dict[str, Any], source: str, revision: Any,
    status: ObligationStatus = ObligationStatus.SATISFIED,
) -> None:
    """Deterministic evidence about one claim of ``requirement_id`` for the
    candidate ``evidence_id`` (``status``: SATISFIED closes it, VIOLATED is
    counter-evidence, INDETERMINATE closes nothing). Only the producer kinds
    allowed for that claim may record it: a regression oracle can never judge
    BEHAVIOR. The latest record for a candidate is its judgment."""
    allowed = {REGRESSION_PRESERVATION: REGRESSION_CLOSURE_METHODS, BEHAVIOR: BEHAVIOR_CLOSURE_METHODS,
               BEHAVIOR_EXAMPLES: BEHAVIOR_CLOSURE_METHODS, API_PRESERVATION: API_PRESERVATION_CLOSURE_METHODS,
               TEST_IMMUTABILITY_CLAIM: frozenset({TEST_IMMUTABILITY_METHOD}),
               FILE_IMMUTABILITY_CLAIM: frozenset({FILE_IMMUTABILITY_METHOD}),
               TEST_ADDITION_CLAIM: TEST_ADDITION_CLOSURE_METHODS, DOCUMENTATION_CLAIM: DOCUMENTATION_CLOSURE_METHODS,
               FILE_CREATION_CLAIM: frozenset({FILE_CREATION_METHOD})}
    if method not in allowed.get(claim, frozenset()):
        raise ValueError(f"method {method!r} cannot close a {claim} claim")
    if status not in _CLAIM_STATUSES:
        raise ValueError(f"a claim judgment is SATISFIED, VIOLATED or INDETERMINATE, not {status}")
    requirement = requirements.get(requirement_id)
    if requirement is None:
        raise ValueError(f"unknown requirement id {requirement_id!r}")
    ledger.record(ObligationRecord(
        id=requirement_claim_id(requirement_id, claim), kind=ObligationKind.ORIGINAL_REQUIREMENT,
        status=status, authority=ObligationAuthority.DETERMINISTIC,
        description=requirement.text, source=source, revision=revision,
        evidence={"requirement_set_digest": requirements.digest, "evidence_id": evidence_id,
                  "claim": claim, "method": method, **detail},
        terminal_required=False,
    ))


# BACKEND-READINESS-004: a producer's INDETERMINATE judgment may withdraw the
# judgments of the producers it names (the acceptance family: one artifact,
# two methods) - never, implicitly, another producer's independent evidence.
CLAIM_REVOKES = "revokes_methods"


def requirement_claim_records(
    ledger: ObligationLedger, requirement_id: str, claim: str, evidence_id: Optional[str],
) -> List[ObligationRecord]:
    """Every producer's latest judgment of ``claim`` of ``requirement_id`` on
    the candidate ``evidence_id``, in ledger order. A producer's later
    judgment of the same candidate replaces its own earlier one (a failed or
    unobtainable re-run never leaves that producer's older closure standing);
    an INDETERMINATE judgment that declares ``revokes_methods`` withdraws
    those producers' judgments too. BACKEND-READINESS-004 (AUTHORITY-REGRESSION-
    CLAIM-COVERAGE-001): one claim may be judged by several producers - the
    repository oracle and the sealed operator oracle - and one producer's
    inability to judge is not evidence against another's judgment."""
    if not evidence_id:
        return []
    latest: Dict[str, Tuple[int, ObligationRecord]] = {}
    for index, record in enumerate(ledger.history(requirement_claim_id(requirement_id, claim))):
        evidence = record.evidence or {}
        if evidence.get("evidence_id") != evidence_id:
            continue
        method = str(evidence.get("method") or "")
        latest[method] = (index, record)
        if record.status is ObligationStatus.INDETERMINATE:
            for revoked in evidence.get(CLAIM_REVOKES) or ():
                if str(revoked) != method:
                    latest.pop(str(revoked), None)
    return [record for _index, record in sorted(latest.values(), key=lambda pair: pair[0])]


def requirement_claim_record(
    ledger: ObligationLedger, requirement_id: str, claim: str, evidence_id: Optional[str],
) -> Optional[ObligationRecord]:
    """The effective judgment of ``claim`` of ``requirement_id`` on the
    candidate ``evidence_id`` (any status), if any: deterministic
    counter-evidence (VIOLATED) from any producer stands whatever another
    producer recorded later; otherwise any producer's SATISFIED closes the
    claim; otherwise the latest judgment (``requirement_claim_records``)."""
    records = requirement_claim_records(ledger, requirement_id, claim, evidence_id)
    if not records:
        return None
    for wanted in (ObligationStatus.VIOLATED, ObligationStatus.SATISFIED):
        matching = [record for record in records if record.status is wanted]
        if matching:
            return matching[-1]
    return records[-1]


def requirement_claim(
    ledger: ObligationLedger, requirement_id: str, claim: str, evidence_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """The evidence closing ``claim`` of ``requirement_id`` on the candidate
    ``evidence_id``, if its latest judgment closed it."""
    record = requirement_claim_record(ledger, requirement_id, claim, evidence_id)
    if record is not None and record.status is ObligationStatus.SATISFIED:
        return record.evidence or {}
    return None


def _claim_counter_evidence(
    ledger: ObligationLedger, requirement_id: str, evidence_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Claim counter-evidence: the latest judgment of one of this
    candidate's claims observed it contradicted (B2-a for BEHAVIOR; the API
    predicate, the mutation record for the other kinds)."""
    for claim in CLAIM_KINDS:
        record = requirement_claim_record(ledger, requirement_id, claim, evidence_id)
        if record is not None and record.status is ObligationStatus.VIOLATED:
            return {**(record.evidence or {}), "claim": claim}
    return None


def _effective_closure(
    ledger: ObligationLedger, requirement: Requirement, evidence_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """The evidence that closes ``requirement`` for ``evidence_id``: its own
    closure record - except a named-test closure of a statement that also
    claims BEHAVIOR (a pre-FS-1C1 record read back on resume, or any other
    writer), which proves only regression preservation - or else every claim
    the statement makes closed by its own kind of evidence. Which claims the
    statement makes is what the BEHAVIOR producer decided from the statement
    and the repository's test files (``required_claims``); without it, both."""
    closure = requirement_closure(ledger, requirement.id, evidence_id)
    if (closure is not None and closure.get("method") in NAMED_TEST_CLOSURE_METHODS
            and BEHAVIOR in requirement_claims(requirement.text, closure.get("tests") or ())):
        closure = None
    if (closure is not None and closure.get("method") in FINITE_EVIDENCE_METHODS
            and not _finite_evidence_may_close(requirement, tuple(closure.get("required_claims") or ()))):
        closure = None
    if closure is not None and closure.get("method") in OPERATOR_SUFFICIENCY_METHODS:
        closure = None  # operator sufficiency closes claims only, never a whole requirement
    if closure is not None:
        return closure
    claims = {claim: requirement_claim(ledger, requirement.id, claim, evidence_id) for claim in CLAIM_KINDS}
    behavior = claims[BEHAVIOR]
    # Which claims the statement makes: the BEHAVIOR producer's decision when
    # it recorded one, else the first producer that recorded the contract's
    # ``required_claims`` (VERIFICATION-CONTRACT-003, a compound constraint
    # without a behaviour clause); without any, both FS-1C1 claims.
    required = tuple((behavior or {}).get("required_claims") or ())
    if not required:
        required = next((tuple(record["required_claims"]) for record in claims.values()
                         if record is not None and record.get("required_claims")), (BEHAVIOR, REGRESSION_PRESERVATION))
    if (behavior is not None and behavior.get("method") in FINITE_EVIDENCE_METHODS
            and not _finite_evidence_may_close(requirement, required)):
        return None  # B2-COV: finite cases never close a general rule, whatever a record says
    for record in claims.values():
        if (record is not None and record.get("method") in OPERATOR_SUFFICIENCY_METHODS
                and not _human_acceptance_binds(requirement, record)):
            return None  # the operator's sufficiency was for other words (a resumed or altered record)
        if (record is not None and record.get("method") in TEXT_BOUND_METHODS
                and record.get("requirement_text_sha256")
                != hashlib.sha256((requirement.text or "").encode("utf-8")).hexdigest()):
            return None  # the observation / creation was judged for other words (a resumed or altered record)
    if required and all(claims.get(claim) for claim in required):
        return {"method": "claims", "claims": {claim: claims[claim] for claim in required}}
    return None


def _human_acceptance_binds(requirement: Requirement, evidence: Mapping[str, Any]) -> bool:
    """B3, re-checked at read time: the approval was granted for exactly this
    requirement's words (the closure site checks every other binding)."""
    entry = evidence.get("approval") or {}
    return (bool(evidence.get("approval_digest")) and entry.get("requirement_id") == requirement.id
            and entry.get("requirement_text_sha256")
            == hashlib.sha256((requirement.text or "").encode("utf-8")).hexdigest())


def _finite_evidence_may_close(requirement: Requirement, required: Sequence[str]) -> bool:
    """B2-COV, decided again at read time from the user's words (a resumed or
    pre-B2-COV record cannot carry a broader closure than they allow): finite
    cases close only an EXACT statement. A preservation clause counts as
    covered only when the closure also requires the regression claim."""
    covered = REGRESSION_PRESERVATION in required
    return behavior_strength(requirement.text, regression_covered=covered)[0] == BEHAVIOR_EXACT


def record_requirement_closure(
    ledger: ObligationLedger, requirements: RequirementSet, requirement_id: str, *,
    evidence_id: str, method: str, detail: Dict[str, Any], source: str, revision: Any,
    violated: bool = False,
) -> None:
    """Record deterministic evidence about ``requirement_id`` for the
    candidate identified by ``evidence_id`` (the verifier verdict's own
    evidence id). Positive evidence closes the requirement only while the
    verifier's current verdict is UNVERIFIED for that same evidence id
    (``requirement_outcomes``); ``violated`` evidence (a deterministic
    counter-proof, e.g. a mutation outside the authorized scope) makes it
    VIOLATED whatever the verifier said. It never touches the verdict record."""
    requirement = requirements.get(requirement_id)
    if requirement is None:
        raise ValueError(f"unknown requirement id {requirement_id!r}")
    ledger.record(ObligationRecord(
        id=requirement_closure_id(requirement_id), kind=ObligationKind.ORIGINAL_REQUIREMENT,
        status=ObligationStatus.VIOLATED if violated else ObligationStatus.SATISFIED,
        authority=ObligationAuthority.DETERMINISTIC,
        description=requirement.text, source=source, revision=revision,
        evidence={"requirement_set_digest": requirements.digest, "evidence_id": evidence_id,
                  "method": method, **detail},
        terminal_required=False,
    ))


# VERIFICATION-CONTRACT-003 (D1): a structural non-claim is closed once, for
# every candidate, under this evidence id; only ``record_non_claim`` writes it.
NON_CLAIM_EVIDENCE_ID = "contract:non_claim"
NON_CLAIM_METHOD = "structural_non_claim"
STRUCTURAL_NON_CLAIM = "STRUCTURAL_NON_CLAIM"


def record_non_claim(
    ledger: ObligationLedger, requirements: RequirementSet, requirement_id: str, *,
    origin: str, reason: str, source: str,
) -> None:
    """Record that ``requirement_id`` states no observable proposition (a
    heading, a bare reproducer block), as the contract compiler decided
    structurally. Candidate-independent; the statement stays in the set, in
    lineage and in every report with its text, origin and reason."""
    record_requirement_closure(
        ledger, requirements, requirement_id, evidence_id=NON_CLAIM_EVIDENCE_ID, method=NON_CLAIM_METHOD,
        detail={"reason_code": STRUCTURAL_NON_CLAIM, "origin": origin, "reason": reason,
                "outcome": RequirementOutcome.NOT_A_CLAIM.value},
        source=source, revision="contract",
    )


# BACKEND-READINESS-004 (D3): an operator disposition is recorded once, for every
# candidate, under this evidence id; only ``record_requirement_disposition`` writes it.
DISPOSITION_EVIDENCE_ID = "contract:disposition"
OPERATOR_DISPOSITION_METHOD = "operator_disposition"
OPERATOR_DISPOSITIONED = "OPERATOR_DISPOSITIONED"


def record_requirement_disposition(
    ledger: ObligationLedger, requirements: RequirementSet, requirement_id: str, *,
    disposition: str, reason: str, claim: Optional[str], disposition_digest: str, operator: Mapping[str, str],
    evidence: Sequence[str], source: str,
) -> None:
    """Record the operator's sealed disposition of ``requirement_id`` (the
    whole statement when ``claim`` is None, else exactly that claim) as the
    contract compiler bound it. Candidate-independent, never SATISFIED-as-
    verified: the statement stays in the set, in lineage and in every report
    with its text, the disposition kind, the reason and the operator."""
    requirement = requirements.get(requirement_id)
    if requirement is None:
        raise ValueError(f"unknown requirement id {requirement_id!r}")
    detail = {"reason_code": OPERATOR_DISPOSITIONED, "disposition": disposition, "reason": reason, "claim": claim,
              "disposition_digest": disposition_digest, "operator": dict(operator), "evidence": list(evidence),
              "requirement_text_sha256": hashlib.sha256((requirement.text or "").encode("utf-8")).hexdigest(),
              "outcome": RequirementOutcome.DISPOSITIONED.value}
    if claim is None:
        record_requirement_closure(ledger, requirements, requirement_id, evidence_id=DISPOSITION_EVIDENCE_ID,
                                   method=OPERATOR_DISPOSITION_METHOD, detail=detail, source=source, revision="contract")
        return
    ledger.record(ObligationRecord(
        id=requirement_claim_id(requirement_id, claim), kind=ObligationKind.ORIGINAL_REQUIREMENT,
        status=ObligationStatus.SATISFIED, authority=ObligationAuthority.DETERMINISTIC,
        description=requirement.text, source=source, revision="contract",
        evidence={"requirement_set_digest": requirements.digest, "evidence_id": DISPOSITION_EVIDENCE_ID,
                  "claim": claim, "method": OPERATOR_DISPOSITION_METHOD, **detail},
        terminal_required=False,
    ))


def disposition_record(ledger: ObligationLedger, requirement_id: str) -> Optional[Dict[str, Any]]:
    """The whole-statement disposition record of ``requirement_id``, if the
    contract compiler recorded one (``record_requirement_disposition``)."""
    for record in reversed(ledger.history(requirement_closure_id(requirement_id))):
        evidence = record.evidence or {}
        if (record.status is ObligationStatus.SATISFIED and evidence.get("evidence_id") == DISPOSITION_EVIDENCE_ID
                and evidence.get("method") == OPERATOR_DISPOSITION_METHOD):
            return evidence
    return None


def non_claim_record(ledger: ObligationLedger, requirement_id: str) -> Optional[Dict[str, Any]]:
    """The structural non-claim record of ``requirement_id``, if the contract
    compiler recorded one (``record_non_claim``); None otherwise."""
    for record in reversed(ledger.history(requirement_closure_id(requirement_id))):
        evidence = record.evidence or {}
        if (record.status is ObligationStatus.SATISFIED and evidence.get("evidence_id") == NON_CLAIM_EVIDENCE_ID
                and evidence.get("method") == NON_CLAIM_METHOD):
            return evidence
    return None


def requirement_closure(
    ledger: ObligationLedger, requirement_id: str, evidence_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """The closure evidence recorded for ``requirement_id`` on the candidate
    ``evidence_id``, if any (the most recent matching record). A structural
    non-claim record is never a candidate's closure (``non_claim_record``)."""
    if not evidence_id or evidence_id in (NON_CLAIM_EVIDENCE_ID, DISPOSITION_EVIDENCE_ID):
        return None
    for record in reversed(ledger.history(requirement_closure_id(requirement_id))):
        evidence = record.evidence or {}
        if record.status is ObligationStatus.SATISFIED and evidence.get("evidence_id") == evidence_id:
            return evidence
    return None


def requirement_counter_evidence(
    ledger: ObligationLedger, requirement_id: str, evidence_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Deterministic VIOLATED evidence recorded for ``requirement_id`` on the
    candidate ``evidence_id``, if any."""
    if not evidence_id:
        return None
    for record in reversed(ledger.history(requirement_closure_id(requirement_id))):
        evidence = record.evidence or {}
        if record.status is ObligationStatus.VIOLATED and evidence.get("evidence_id") == evidence_id:
            return evidence
    return None


# TERMINAL-REQUIREMENT-ACCEPTANCE-001 (owner GO 2026-12-13, live run 20261213T070109-a692488f: the app built and ran, every unit
# passed, and the production policy refused it because no machine evidence can close a plain goal's requirements). A requirement
# that is only UNVERIFIED / UNKNOWN / PENDING on the final candidate - no counter-evidence, no model "missing" - may be put to the
# person at the run's one final approval (commit_service.approve_terminal_mutation). Their approval is recorded here, bound to
# the requirement's exact words and the verdict's evidence id (the final candidate's fingerprint); it derives HUMAN_ACCEPTED.
TERMINAL_ACCEPTANCE_METHOD = "human_terminal_acceptance"
TERMINAL_ACCEPTANCE_SOURCE = "enforce.terminal_requirement_acceptance"
TERMINAL_ACCEPTABLE_OUTCOMES = frozenset({RequirementOutcome.UNVERIFIED, RequirementOutcome.UNKNOWN, RequirementOutcome.PENDING})


def requirement_terminal_acceptance_id(requirement_id: str) -> str:
    """The obligation id the person's terminal acceptance is recorded under (never the verdict's or the closure's own id)."""
    return f"{REQUIREMENT_OBLIGATION_PREFIX}{requirement_id}.terminal_acceptance"


def _text_sha256(text: Optional[str]) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _verdict_evidence_id(ledger: ObligationLedger, requirement_id: str) -> Optional[str]:
    record = ledger.current(requirement_obligation_id(requirement_id))
    return (record.evidence or {}).get("evidence_id") if record is not None else None


def terminal_acceptance_offer(ledger: ObligationLedger, blocking: Sequence[Tuple[Requirement, RequirementOutcome]]) -> Tuple[Requirement, ...]:
    """The requirements the person may accept at the final approval: ALL of ``blocking`` (``blocking_requirements``), or none.
    Empty when anything blocking is VIOLATED, the model verifier reported it missing, or it has no verdict anchored to a candidate."""
    offered: List[Requirement] = []
    for requirement, outcome in blocking:
        if (outcome not in TERMINAL_ACCEPTABLE_OUTCOMES or _model_reported_missing(ledger, requirement.id)
                or not _verdict_evidence_id(ledger, requirement.id)):
            return ()
        offered.append(requirement)
    return tuple(offered)


def record_terminal_acceptance(ledger: ObligationLedger, requirements: RequirementSet, requirement_ids: Sequence[str], *,
                               approval_id: str, subject_digest: str, revision: Any) -> None:
    """Record the person's acceptance of each requirement, bound to its words, the current verdict's evidence id (the final candidate)
    and the approved mutation subject. Only the enforce controller calls this, after the final approval was granted by a person."""
    for requirement_id in requirement_ids:
        requirement = requirements.get(requirement_id)
        evidence_id = _verdict_evidence_id(ledger, requirement_id)
        if requirement is None or not evidence_id:
            raise ValueError(f"requirement {requirement_id!r} has no verdict on the final candidate to accept")
        ledger.record(ObligationRecord(
            id=requirement_terminal_acceptance_id(requirement_id), kind=ObligationKind.ORIGINAL_REQUIREMENT,
            status=ObligationStatus.SATISFIED, authority=ObligationAuthority.DETERMINISTIC,
            description=requirement.text, source=TERMINAL_ACCEPTANCE_SOURCE, revision=revision,
            evidence={"requirement_set_digest": requirements.digest, "evidence_id": evidence_id, "method": TERMINAL_ACCEPTANCE_METHOD,
                      "requirement_id": requirement_id, "requirement_text_sha256": _text_sha256(requirement.text),
                      "approval_id": approval_id, "subject_digest": subject_digest},
            terminal_required=False,
        ))


def terminal_acceptance_record(ledger: ObligationLedger, requirement: Requirement, evidence_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """The person's terminal acceptance of ``requirement`` for exactly the candidate ``evidence_id`` and exactly its words, if recorded."""
    if not evidence_id:
        return None
    for record in reversed(ledger.history(requirement_terminal_acceptance_id(requirement.id))):
        evidence = record.evidence or {}
        if (record.status is ObligationStatus.SATISFIED and evidence.get("method") == TERMINAL_ACCEPTANCE_METHOD
                and evidence.get("evidence_id") == evidence_id and evidence.get("requirement_id") == requirement.id
                and evidence.get("requirement_text_sha256") == _text_sha256(requirement.text)):
            return evidence
    return None


def requirement_outcomes(ledger: ObligationLedger, requirements: RequirementSet, *,
                         contract: Any = None) -> Dict[str, RequirementOutcome]:
    """Each requirement's authoritative outcome (PENDING until a verdict).
    S5 (C-01): with the run's sealed verification ``contract``, a requirement
    the contract holds (``semantic_holds``: AMBIGUOUS, or a required claim
    with no bound authority) is never CLOSED_BY_EVIDENCE or HUMAN_ACCEPTED,
    whatever a ledger record says: the contract is the requirement truth, a
    record is evidence under it. Counter-evidence still makes it VIOLATED.
    Deterministic counter-evidence for the candidate the verdict judged makes
    it VIOLATED, whatever the verdict. UNVERIFIED becomes CLOSED_BY_EVIDENCE
    only with closure evidence for that exact candidate; a SATISFIED verdict
    does too when the evidence is a deterministic proof of the requirement
    itself (MUTATION_SCOPE), so the outcome names what actually proved it.
    VIOLATED, UNKNOWN and PENDING verdicts are never closed - except an UNKNOWN that is
    a typed advisory-judge no-verdict (``judge_gave_no_verdict``), closed only by a
    closure that includes the sealed oracle's PASS (TERMINAL-UNKNOWN-ORACLE-DISPATCH-001)."""
    outcomes: Dict[str, RequirementOutcome] = {}
    held = contract.semantic_holds() if contract is not None else {}
    for requirement in requirements.requirements:
        if non_claim_record(ledger, requirement.id) is not None:
            # VERIFICATION-CONTRACT-003 (D1): nothing to verify, whatever any
            # verifier said about it - decided structurally, before any model.
            outcomes[requirement.id] = RequirementOutcome.NOT_A_CLAIM
            continue
        disposition = disposition_record(ledger, requirement.id)
        if disposition is not None and disposition.get("requirement_text_sha256") == hashlib.sha256(
                (requirement.text or "").encode("utf-8")).hexdigest():
            # BACKEND-READINESS-004 (D3): the operator removed this exact statement
            # from the obligation set before any model call; a record for other
            # words (a resumed or altered ledger) binds nothing.
            outcomes[requirement.id] = RequirementOutcome.DISPOSITIONED
            continue
        record = ledger.current(requirement_obligation_id(requirement.id))
        evidence = (record.evidence or {}) if record is not None else {}
        raw = evidence.get("outcome")
        try:
            outcome = RequirementOutcome(raw) if raw else RequirementOutcome.PENDING
        except ValueError:
            outcome = RequirementOutcome.UNKNOWN
        if outcome in (RequirementOutcome.CLOSED_BY_EVIDENCE, RequirementOutcome.HUMAN_ACCEPTED,
                       RequirementOutcome.NOT_A_CLAIM, RequirementOutcome.DISPOSITIONED):
            outcome = RequirementOutcome.UNKNOWN  # only derived here, never a recorded verdict
        if outcome is RequirementOutcome.VIOLATED:
            # GR-R0: a verdict record is the verifier's MODEL_CLAIMED judgment
            # (a pre-GR-R0 record, e.g. read back on resume): never VIOLATED by
            # itself; deterministic counter-evidence below decides that.
            outcome = RequirementOutcome.UNVERIFIED
        evidence_id = evidence.get("evidence_id")
        closure = _effective_closure(ledger, requirement, evidence_id)
        if (requirement_counter_evidence(ledger, requirement.id, evidence_id) is not None
                or _claim_counter_evidence(ledger, requirement.id, evidence_id) is not None):
            outcome = RequirementOutcome.VIOLATED
        elif closure is not None and (
                outcome in (RequirementOutcome.UNVERIFIED, RequirementOutcome.SATISFIED)
                # TERMINAL-UNKNOWN-ORACLE-DISPATCH-001: a typed judge no-verdict is closed only by a closure that includes the
                # sealed oracle's own PASS on this candidate; no other closer closes an UNKNOWN.
                or (outcome is RequirementOutcome.UNKNOWN and judge_gave_no_verdict(ledger, requirement.id)
                    and _closed_by_external_acceptance(closure))):
            # Operator sufficiency on any claim makes the whole outcome HUMAN_ACCEPTED (never "verified").
            human = any((record or {}).get("method") in OPERATOR_SUFFICIENCY_METHODS
                        for record in (closure.get("claims") or {}).values())
            outcome = RequirementOutcome.HUMAN_ACCEPTED if human else RequirementOutcome.CLOSED_BY_EVIDENCE
        elif outcome is RequirementOutcome.SATISFIED:
            # FS-1B: a SATISFIED verdict record without deterministic closure
            # (a pre-FS-1 record, e.g. read back on resume) authorizes nothing.
            outcome = RequirementOutcome.UNVERIFIED
        if requirement.id in held and outcome in _TRUTH_RESOLVED:
            # S5: nothing sealed says what would prove this requirement (or which reading of it is meant), so no
            # record written during the run closes it - a generated test is evidence, never the requirement.
            outcome = RequirementOutcome.UNVERIFIED
        if (outcome in TERMINAL_ACCEPTABLE_OUTCOMES and not _model_reported_missing(ledger, requirement.id)
                and terminal_acceptance_record(ledger, requirement, evidence_id) is not None):
            # TERMINAL-REQUIREMENT-ACCEPTANCE-001: the person accepted this exact statement on this exact final candidate at the
            # final approval. Operator sufficiency (HUMAN_ACCEPTED), never "verified"; it is not a record the run produced, so the
            # S5 hold above (which stops run-produced evidence) does not apply to it.
            outcome = RequirementOutcome.HUMAN_ACCEPTED
        outcomes[requirement.id] = outcome
    return outcomes


REQUIREMENT_TRUTH_ALL_VERIFIED = "ALL_VERIFIED"
REQUIREMENT_TRUTH_OPEN = "OPEN_REQUIREMENTS"
REQUIREMENT_TRUTH_CONTRADICTED = "CONTRADICTED"
# Every mandatory requirement is resolved and at least one of them only by an operator's acceptance (human authority, never a proof). It is NOT ALL_VERIFIED: ALL_VERIFIED
# means every mandatory requirement is CLOSED_BY_EVIDENCE (owner ruling 2026-11-08; the first cut counted acceptance as verification and the heading said "verified").
REQUIREMENT_TRUTH_RESOLVED_WITH_ACCEPTANCE = "RESOLVED_WITH_OPERATOR_ACCEPTANCE"
# Outcomes that are RESOLVED by deterministic evidence or by an operator's acceptance (HUMAN_ACCEPTED is operator sufficiency:
# resolved for the ALL_VERIFIED status, but COUNTED SEPARATELY as ``accepted`` - never as "verified", never described as proven). NOT_A_CLAIM / DISPOSITIONED are not mandatory
# requirements at all and are left out of the total.
_TRUTH_RESOLVED = frozenset({RequirementOutcome.CLOSED_BY_EVIDENCE, RequirementOutcome.HUMAN_ACCEPTED})
_TRUTH_EXCLUDED = frozenset({RequirementOutcome.NOT_A_CLAIM, RequirementOutcome.DISPOSITIONED})
REQUIREMENT_TRUTH_MAX_UNRESOLVED = 8


def requirement_truth(outcomes: Mapping[str, RequirementOutcome], requirements: RequirementSet) -> Dict[str, Any]:
    """The typed FINAL requirement truth of a run, derived only from ``requirement_outcomes`` (never a second authority):
    CONTRADICTED when any mandatory requirement is VIOLATED; ALL_VERIFIED when there is at least one mandatory requirement
    and every one is CLOSED_BY_EVIDENCE; RESOLVED_WITH_OPERATOR_ACCEPTANCE when every one is resolved but at least one only by
    an operator's acceptance (acceptance is never verification); OPEN_REQUIREMENTS otherwise (including a PENDING /
    UNKNOWN / UNVERIFIED requirement). ``unresolved`` lists, in requirement order, those that are not resolved (bounded)."""
    mandatory = [(r, outcomes.get(r.id, RequirementOutcome.PENDING)) for r in requirements.requirements
                 if outcomes.get(r.id, RequirementOutcome.PENDING) not in _TRUTH_EXCLUDED]
    verified = sum(1 for _r, outcome in mandatory if outcome is RequirementOutcome.CLOSED_BY_EVIDENCE)
    accepted = sum(1 for _r, outcome in mandatory if outcome is RequirementOutcome.HUMAN_ACCEPTED)  # operator sufficiency: never "verified"
    if any(outcome is RequirementOutcome.VIOLATED for _r, outcome in mandatory):
        status = REQUIREMENT_TRUTH_CONTRADICTED
    elif mandatory and verified + accepted == len(mandatory):
        status = REQUIREMENT_TRUTH_RESOLVED_WITH_ACCEPTANCE if accepted > 0 else REQUIREMENT_TRUTH_ALL_VERIFIED
    else:
        status = REQUIREMENT_TRUTH_OPEN
    unresolved = [{"id": r.id, "text": r.text, "outcome": outcome.value}
                  for r, outcome in mandatory if outcome not in _TRUTH_RESOLVED][:REQUIREMENT_TRUTH_MAX_UNRESOLVED]
    return {"status": status, "verified": verified, "accepted": accepted, "total": len(mandatory), "unresolved": unresolved}


# INT-05 (S6, C-02; owner ruling 2026-11-16): a REPAIR run (`kriya fix`) is not requirements-free. Its goal text is Kriya's own
# placeholder and its error log is operator-pasted text, so neither is compiled into a contract; its ONE requirement is fixed here and is
# closed only by the gate that reproduced the failure - Kriya's own pre-candidate baseline of the untouched workspace (failed) and the
# same regression gate on the applied candidate (passed). Nothing a model wrote, and no text of the error log, is an input.
REPAIR_REQUIREMENT_ID = "REPAIR-1"
REPAIR_REQUIREMENT_TEXT = "The reported failure no longer reproduces under the gate that reproduced it."
REPAIR_NOT_REPRODUCED = "not_reproduced"       # Kriya's own gate did not fail on the untouched workspace (or no baseline exists)
REPAIR_STILL_FAILING = "still_failing"         # the gate that reproduced the failure did not pass on the candidate


def repair_requirement_truth(baseline: Any, *, terminal_regression_passed: Any, gates_passed: Any) -> Dict[str, Any]:
    """The requirement section and typed truth of a repair run, in the vocabulary of ``requirement_truth``: ALL_VERIFIED (1 of 1) when
    the pre-candidate baseline is a CAPTURED, COMPLETED run that FAILED and the candidate's terminal regression and gates passed;
    OPEN_REQUIREMENTS otherwise, with why (``not_reproduced``: an absent, indeterminate or passing baseline reproduces nothing, so
    nothing shows the reported failure is gone; ``still_failing``). Returns ``{"requirements": ..., "requirement_truth": ...}``."""
    outcome = getattr(baseline, "outcome", None)
    reproduced = (baseline is not None and getattr(baseline, "status", None) == "captured" and outcome is not None
                  and getattr(outcome, "execution_status", None) == "completed" and getattr(outcome, "success", None) is False)
    passed = terminal_regression_passed is True and gates_passed is True
    verdict = (RequirementOutcome.CLOSED_BY_EVIDENCE.value if reproduced and passed
               else REPAIR_NOT_REPRODUCED if not reproduced else REPAIR_STILL_FAILING)
    closed = verdict == RequirementOutcome.CLOSED_BY_EVIDENCE.value
    return {
        "requirements": {
            "requirements": [{"id": REPAIR_REQUIREMENT_ID, "text": REPAIR_REQUIREMENT_TEXT, "source": "repair"}],
            "outcomes": {REPAIR_REQUIREMENT_ID: verdict},
            "evidence": {REPAIR_REQUIREMENT_ID: {
                "closer": "reproducing_gate", "baseline_reproduced_failure": reproduced,
                "baseline_failure_fingerprint": getattr(outcome, "failure_fingerprint", None) if reproduced else None,
                "candidate_regression_passed": terminal_regression_passed is True}},
        },
        "requirement_truth": {
            "status": REQUIREMENT_TRUTH_ALL_VERIFIED if closed else REQUIREMENT_TRUTH_OPEN,
            "verified": 1 if closed else 0, "accepted": 0, "total": 1,
            "unresolved": [] if closed else [{"id": REPAIR_REQUIREMENT_ID, "text": REPAIR_REQUIREMENT_TEXT, "outcome": verdict}]},
        **({} if closed else {"open_requirement_authorities": {REPAIR_REQUIREMENT_ID: [
            "the gate that reproduces the reported failure: it must fail on the untouched workspace (a captured brownfield "
            "baseline) and pass on the candidate"]}}),
    }


def open_requirement_authorities(truth: Mapping[str, Any], contract: Any) -> Dict[str, List[str]]:
    """S6 diagnostics: what the sealed contract accepts to close each requirement ``truth`` lists as unresolved
    (``VerificationContract.closing_authorities``); empty when nothing is open or no contract was compiled."""
    open_ids = [str(item.get("id")) for item in truth.get("unresolved") or [] if isinstance(item, dict)]
    if not open_ids or contract is None:
        return {}
    return contract.closing_authorities(open_ids)


def requirement_evidence(ledger: ObligationLedger, requirements: RequirementSet) -> Dict[str, Dict[str, Any]]:
    """The deterministic evidence behind each requirement's current outcome
    (counter-evidence first, then closure evidence), bound to the candidate
    its verdict judged; requirements without any are left out."""
    found: Dict[str, Dict[str, Any]] = {}
    for requirement in requirements.requirements:
        non_claim = non_claim_record(ledger, requirement.id)
        if non_claim is not None:
            found[requirement.id] = dict(non_claim)
            continue
        disposition = disposition_record(ledger, requirement.id)
        if disposition is not None:
            found[requirement.id] = dict(disposition)
            continue
        record = ledger.current(requirement_obligation_id(requirement.id))
        evidence_id = (record.evidence or {}).get("evidence_id") if record is not None else None
        evidence = (requirement_counter_evidence(ledger, requirement.id, evidence_id)
                    or _claim_counter_evidence(ledger, requirement.id, evidence_id)
                    or _effective_closure(ledger, requirement, evidence_id))
        if evidence is None:
            # FS-1C1: an open requirement whose claims are partly proven shows
            # which (e.g. regression preserved, behaviour unverified).
            claims = {claim: requirement_claim(ledger, requirement.id, claim, evidence_id)
                      for claim in (BEHAVIOR, BEHAVIOR_EXAMPLES) + CLAIM_KINDS[1:]}
            if any(claims.values()):
                evidence = {"method": "claims", "closed": False, "claims": claims}
        if evidence is not None:
            found[requirement.id] = dict(evidence)
    return found


# ------------------------------------------------------------ mutation scope

MUTATION_SCOPE = "MUTATION_SCOPE"

# A requirement that forbids modifying any file other than the ones the goal
# itself names. Matched against the whole requirement, never a fragment: a
# requirement about other *methods*, or "keep the change small", is not a
# file-boundary statement and is never treated as one.
_MUTATION_SCOPE_REQUIREMENT = re.compile(
    r"(?:do not|don't|must not|mustn't|should not|shouldn't|shall not|never)\s+"
    r"(?:modify|change|edit|touch|alter)\s+any\s+other\s+files?"
    r"(?:\s+in\s+(?:the|this)\s+(?:repository|repo|project|codebase|workspace))?\s*[.!]?",
    re.IGNORECASE,
)
def is_mutation_scope_requirement(text: str) -> bool:
    """Whether a requirement is, in its entirety, the file-boundary statement
    "do not modify any other file (in the repository)"."""
    return bool(_MUTATION_SCOPE_REQUIREMENT.fullmatch(_clean(text or "")))


# One token of a requirement, in order: a code span, a word/path, or a
# clause boundary (";"). A path's role comes only from the words of its own
# clause.
_ROLE_TOKEN = re.compile(r"`(?P<code>[^`]+)`|(?P<word>[\w./-]+)|(?P<boundary>;)")


def _forms(*bases: str) -> frozenset:
    forms = set()
    for base in bases:
        stem = base[:-1] if base.endswith("e") else base
        forms.update({base, base + "s", stem + "ed", stem + "ing", base + "d"})
    return frozenset(forms)


# Closed vocabularies (no model): a path is a mutation TARGET only when the
# nearest cue before it, in its clause, is one of these verbs, un-negated.
_MUTATION_CUES = _forms("modify", "change", "edit", "fix", "update", "patch", "rewrite", "refactor",
                        "implement", "correct", "adjust", "alter", "amend", "add", "remove", "delete",
                        "rename", "replace", "create", "write") | frozenset({"modifies", "modified", "fixes",
                                                                             "patches", "written", "wrote"})
# ... and a REFERENCE (never writable) when that cue is one of these.
_REFERENCE_CUES = _forms("compare", "see", "refer", "reference", "read", "consult", "mirror", "follow",
                         "inspect", "use", "reuse", "look") | frozenset({
                             "like", "according", "based", "similar", "against", "per", "cf", "example",
                             "template", "seen", "compared"})
# Relational words whose object's role cannot be read deterministically
# ("next to X", "replace it with X", "beside X"): the path's role is unknown,
# so the scope requirement stays unresolved rather than guessed.
_UNDECIDABLE_CUES = frozenset({"with", "next", "beside", "besides", "alongside", "near", "into", "onto"})
# A new file is a target only under a creation verb (it is not tracked yet).
_CREATION_CUES = _forms("create", "add", "write") | frozenset({"written", "wrote"})
_NEGATIONS = frozenset({"not", "never", "don't", "dont", "doesn't", "without", "avoid", "no", "nor"})
_NEW_FILE_SHAPE = re.compile(r"^[\w.-]+(?:/[\w.-]+)*\.[A-Za-z][\w]{0,9}$")


def _path_token(raw: str) -> str:
    return raw.strip().strip("'\"").rstrip(".,:!?)").lstrip("(").removeprefix("./")


def mutation_path_roles(requirements: RequirementSet, tracked_paths: Iterable[str]) -> Dict[str, Any]:
    """The role of every repository path the goal names, from the goal's own
    words only - never the Planner's, Architect's or Developer's choices.

    A named path is a path tracked at the run's base (exact match, no
    basename/stem), or an untracked file-shaped path under a creation verb.
    Its role at each mention is decided by the nearest cue word before it in
    the same clause (code spans are skipped): a mutation verb makes it a
    ``target`` (``Modify src/A.java and src/B.java`` - both), a reference
    word a ``reference`` (``Compare it with src/B.java``), a negated
    mutation verb ``forbidden``. No cue, or different roles at different
    mentions, is ``ambiguous``. Returns sorted ``authorized`` (targets),
    ``references``, ``forbidden`` and ``ambiguous`` path lists."""
    tracked = set(tracked_paths)
    roles: Dict[str, set] = {}
    for requirement in requirements.requirements:
        # REQUIREMENT-CLOSURE-PLAIN-GOAL-001: a path a pure preservation
        # statement names ("tests/test_a.py must keep passing") is read, never
        # written - a reference, whatever precedes it.
        named = named_existing_tests(requirement.text, tracked)
        if named and requirement_claims(requirement.text, named) == (REGRESSION_PRESERVATION,):
            for path in named:
                roles.setdefault(path, set()).add("reference")
            continue
        tokens = [(m.group("code"), m.group("word"), m.group("boundary"))
                  for m in _ROLE_TOKEN.finditer(requirement.text)]
        for index, (code, word, _) in enumerate(tokens):
            raw = code if code is not None else word
            if raw is None:
                continue
            path = _path_token(raw)
            role, cue, relational = None, None, False
            for back in range(index - 1, -1, -1):
                b_code, b_word, b_boundary = tokens[back]
                if b_boundary:
                    break
                if b_word is None:
                    continue  # a code span is never a cue
                lowered = b_word.lower().strip(".,:!?")
                if lowered in _UNDECIDABLE_CUES:
                    relational = True
                    continue
                if lowered in _MUTATION_CUES or lowered in _REFERENCE_CUES:
                    cue = lowered
                    preceding = [w.lower() for _, w, _ in tokens[max(0, back - 3):back] if w]
                    if lowered in _REFERENCE_CUES and lowered not in _MUTATION_CUES:
                        role = "reference"  # "compare it with X": still a reference
                    elif relational:
                        role = None  # "replace it with X", "create N next to X": undecidable
                    elif any(w in _NEGATIONS for w in preceding):
                        role = "forbidden"
                    else:
                        role = "target"
                    break
            if path in tracked:
                pass
            elif role == "target" and cue in _CREATION_CUES and _NEW_FILE_SHAPE.match(path) and "(" not in raw:
                pass  # a file the goal asks to create
            else:
                continue
            roles.setdefault(path, set()).add(role or "unknown")
    result: Dict[str, List[str]] = {"authorized": [], "references": [], "forbidden": [], "ambiguous": []}
    key = {"target": "authorized", "reference": "references", "forbidden": "forbidden"}
    for path, seen in sorted(roles.items()):
        result[key[next(iter(seen))] if len(seen) == 1 and "unknown" not in seen else "ambiguous"].append(path)
    return result


@dataclass(frozen=True)
class ScopeEvidenceView:
    """The one reading of ``mutation_scope_evidence`` (requirement_closers): which paths the run is KNOWN to have changed, and whether
    that record is COMPLETE. Counter-evidence is monotonic: a known offending path convicts whether or not the record is complete;
    a record that is not complete can never acquit (no consumer may conclude SATISFIED from it)."""

    changed: FrozenSet[str]
    complete: bool
    reason: Optional[str]


def scope_evidence_view(scope_evidence: Optional[Mapping[str, Any]]) -> ScopeEvidenceView:
    if not scope_evidence:
        return ScopeEvidenceView(frozenset(), False, "mutation evidence unavailable: not collected")
    unavailable = scope_evidence.get("unavailable")
    if unavailable:
        return ScopeEvidenceView(frozenset(scope_evidence.get("known_changed_paths") or ()), False,
                                 "mutation evidence unavailable: " + str(unavailable))
    return ScopeEvidenceView(frozenset(scope_evidence.get("actual_paths") or ()) | frozenset(scope_evidence.get("foreign_paths") or ()),
                             True, None)


def close_mutation_scope_requirements(
    ledger: ObligationLedger, requirements: RequirementSet, *,
    tracked_paths: Iterable[str], scope_evidence: Optional[Mapping[str, Any]], source: str, revision: Any,
) -> List[Dict[str, Any]]:
    """Decide every mutation-scope requirement from Kriya's own record of
    what the run changed (``scope_evidence``: ``actual_paths`` - every path
    the candidate changed plus the run's committed history - ``foreign_paths``
    - changes present that the run cannot attribute to itself - and the
    candidate/run identity). ``actual_paths ⊆ authorized`` with nothing
    foreign closes the requirement for the candidate its verdict judged; any
    actual path outside the authorized set is deterministic VIOLATED
    evidence. No referent, no verdict to bind to, unavailable evidence or a
    foreign change leaves it as the verifier left it (fail closed)."""
    roles = mutation_path_roles(requirements, tracked_paths)
    authorized = roles["authorized"]
    attempts: List[Dict[str, Any]] = []
    for requirement in requirements.requirements:
        if not is_mutation_scope_requirement(requirement.text):
            continue
        record = ledger.current(requirement_obligation_id(requirement.id))
        verdict = (record.evidence or {}) if record is not None else {}
        evidence_id = verdict.get("evidence_id")
        closable = verdict.get("outcome") in (RequirementOutcome.SATISFIED.value,
                                              RequirementOutcome.UNVERIFIED.value)
        entry: Dict[str, Any] = {"requirement": requirement.id, "kind": MUTATION_SCOPE, "closed": False,
                                 "authorized_paths": authorized}
        entry.update({"reference_paths": roles["references"], "forbidden_paths": roles["forbidden"],
                      "ambiguous_paths": roles["ambiguous"]})
        if roles["ambiguous"]:
            entry["reason"] = ("the goal names paths whose role (change target or reference) cannot be "
                               "determined: " + ", ".join(roles["ambiguous"]))
        elif not authorized:
            entry["reason"] = "the goal names no file to change, so 'other' has no authoritative referent"
        elif not evidence_id:
            entry["reason"] = "no verifier verdict on this candidate to bind the evidence to"
        else:
            view = scope_evidence_view(scope_evidence)
            if view.complete:
                actual = sorted(set(scope_evidence.get("actual_paths") or ()))
                foreign = sorted(set(scope_evidence.get("foreign_paths") or ()))
            else:
                actual, foreign = sorted(view.changed), []        # a lower bound: enough to convict, never to acquit
            outside = [path for path in actual if path not in set(authorized)]
            detail = {
                "kind": MUTATION_SCOPE, "requirement": requirement.id, "authorized_paths": authorized,
                "reference_paths": roles["references"],
                "actual_paths": actual, "out_of_scope_paths": outside, "foreign_paths": foreign,
                "evidence_complete": view.complete, **({} if view.complete else {"evidence_unavailable": view.reason}),
                **{key: (scope_evidence or {}).get(key) for key in ("run_id", "base_revision", "candidate_revision", "committed_history")},
            }
            entry.update(detail)
            if outside:
                record_requirement_closure(ledger, requirements, requirement.id, evidence_id=evidence_id,
                                           method="mutation_scope", detail=detail, source=source,
                                           revision=revision, violated=True)
                entry["reason"] = f"changed outside the authorized paths: {', '.join(outside)}"
                entry["violated"] = True
            elif not view.complete:
                entry["reason"] = view.reason
            elif foreign:
                entry["reason"] = f"changes present that the run did not make: {', '.join(foreign)}"
            elif not closable:
                entry["reason"] = f"the verifier's verdict is {verdict.get('outcome')}, which evidence never closes"
            else:
                record_requirement_closure(ledger, requirements, requirement.id, evidence_id=evidence_id,
                                           method="mutation_scope", detail=detail, source=source,
                                           revision=revision)
                entry["closed"] = True
        attempts.append(entry)
    return attempts


_TEST_REFERENCE = re.compile(r"[\w./-]+")


def named_existing_tests(text: str, test_files: Iterable[str]) -> List[str]:
    """Test files a requirement's own text names: by path, file name or
    stem (``tests/test_pricing.py``, ``test_pricing``, ``PricingTest``).
    The binding comes from the user's words, never a model's citation."""
    files = sorted(set(test_files))
    names = {token.strip("./") for token in _TEST_REFERENCE.findall(text or "")}
    named: List[str] = []
    for path in files:
        base = path.rsplit("/", 1)[-1]
        stem = base.rsplit(".", 1)[0]
        if path in names or base in names or (len(stem) > 3 and stem in names):
            named.append(path)
    return named


# ------------------------------------------------------------ REQUIREMENT-CLOSURE-PLAIN-GOAL-001
#
# A plain-language goal is valid requirement authority, but every mandatory
# requirement needs a deterministic closer; MODEL_CLAIMED closes nothing. The
# closers the repository and the run can give a plain goal, besides the
# operator's acceptance file (BEHAVIOR) and the named-test oracle:
# - SUITE_PRESERVATION: "every existing test must keep passing (unchanged)",
#   closed by the candidate's own complete, green full suite;
# - TEST_IMMUTABILITY: "do not change any existing test", closed by the run's
#   own mutation record (no existing test file changed or deleted);
# - MUTATION_SCOPE: "do not modify any other file" (close_mutation_scope_requirements).
# A requirement with no closer is RESIDUAL: the goal is refused before any
# model call (GOAL_INSUFFICIENT_FOR_VERIFICATION), naming it and the accepted
# forms. Recognizers are closed vocabularies with full matches - an unknown
# phrasing is residual, never guessed.
GOAL_INSUFFICIENT_FOR_VERIFICATION = "GOAL_INSUFFICIENT_FOR_VERIFICATION"
# VERIFICATION-CONTRACT-003 (D3): the goal is clear and every statement is
# determinate, but a mandatory claim has no bound deterministic authority
# (kriya/workflow/contract_compilation.py VerificationAuthorityRequired).
VERIFICATION_AUTHORITY_REQUIRED = "VERIFICATION_AUTHORITY_REQUIRED"
SUITE_PRESERVATION = "suite_preservation"
TEST_IMMUTABILITY = "test_immutability"
TEST_IMMUTABILITY_METHOD = "test_immutability"
# OD-3: the named-file analogue (closer id, method and evidence kind share the one name, like test immutability).
FILE_IMMUTABILITY = "file_immutability"
FILE_IMMUTABILITY_METHOD = "file_immutability"
CLOSER_NAMED_TESTS = "named_tests"
CLOSER_ACCEPTANCE = "acceptance"
CLOSER_MUTATION_SCOPE = "mutation_scope"
CLOSER_MIGRATION_GATE = "migration_gate"

ACCEPTED_GOAL_FORMS = (
    "a statement naming existing test files by path or name (closed by running exactly those tests)",
    "a whole-suite preservation statement, e.g. 'Every existing test must keep passing unchanged.' (closed by the "
    "candidate's own complete, green full test suite)",
    "a test-immutability constraint, e.g. 'Do not change any existing test.' (closed by the run's mutation record)",
    "a named-file immutability constraint, e.g. 'Do not modify README.md.' or 'docs/index.md must remain unchanged.' "
    "naming tracked files by their exact path (closed by the run's mutation record)",
    "the file-boundary constraint 'Do not modify any other file.' when the goal names the file(s) to change",
    "a behaviour statement covered by an operator acceptance file (--acceptance) or approval (--acceptance-approval)",
    "an exact behaviour statement whose own example lines Kriya compiles deterministically (doctest '>>>', "
    "'expression -> literal', 'expression -> raises Error')",
    "a statement covered by a sealed operator verification authority (--verification-authority: an external "
    "acceptance command run under Kriya's containment)",
    "a public-API preservation constraint on a Python project (closed by the public-signature predicate)",
    "a conditional documentation request whose referent the repository does not have ('... if there is one')",
)

_SUITE_NOUNS = frozenset({"test", "tests", "suite", "testsuite"})
# Review (2026-10-08): goal-directed words ask for a state change ("Make the failing test pass") - never part of a
# pure preservation statement, whatever the inherited named-test vocabulary allows next to a named test.
_GOAL_DIRECTED_WORDS = frozenset({"make", "fix", "fixed", "fail", "failing", "fails", "failed"})
# A preservation statement that also asks that the tests themselves stay as they are: closed only together with
# the run's mutation record (no existing test changed or deleted) - a green suite alone never proves "unchanged".
_IMMUTABILITY_CUES = frozenset({"unchanged", "intact", "untouched", "unmodified"})
_SUITE_PRESERVATION_CUES = frozenset({"pass", "passes", "passing", "green", "unchanged", "intact", "working", "works",
                                      "succeed", "succeeds", "successful"})
# Everything a pure whole-suite statement may be made of (besides a command or
# path in parentheses or code spans, which are stripped first).
_SUITE_PRESERVATION_WORDS = (_PRESERVATION_WORDS - _GOAL_DIRECTED_WORDS) | frozenset({
    "every", "each", "any", "current", "whole", "entire", "full", "complete", "unit", "integration", "automated",
    "as", "before", "after", "same", "run", "runs", "running", "command", "via", "using", "through", "also", "this",
    "these", "those", "project", "projects", "repository", "repo", "codebase", "module", "modules", "package",
    "packages", "work", "working", "works", "succeed", "succeeds", "successful", "successfully", "exactly", "fully",
    "always", "at", "on", "for", "by", "under", "including", "included", "when", "once", "done", "afterwards",
    "cases", "case", "scenario", "scenarios", "coverage", "please", "already", "present", "previously", "prior",
})
_STRIP_CODE_AND_PARENS = re.compile(r"`[^`]*`|\([^()]*\)|\"[^\"]*\"|'[^']*'")
_IMMUTABILITY_VERB = (r"(?:modify|modifying|modified|change|changing|changed|edit|editing|edited|touch|touching|touched|"
                      r"alter|altering|altered|remove|removing|removed|delete|deleting|deleted|rewrite|rewriting|"
                      r"rewritten|rename|renaming|renamed)")
_IMMUTABILITY_VERBS = rf"{_IMMUTABILITY_VERB}(?:\s*(?:,|/|or|and|,\s*or|,\s*and)\s*{_IMMUTABILITY_VERB})*"
_IMMUTABILITY_OBJECT = (r"(?:any\s+of\s+the\s+|any\s+|the\s+|all\s+)?(?:existing\s+|current\s+|pre-existing\s+)?"
                        r"(?:unit\s+|integration\s+)?tests?(?:\s+files?|\s+cases?|\s+suite)?(?:\s+(?:in|under)\s+\S+)?")
_TEST_IMMUTABILITY_REQUIREMENT = re.compile(
    r"(?:please\s+)?(?:"
    rf"(?:do not|don't|must not|mustn't|should not|shouldn't|shall not|never|without)\s+{_IMMUTABILITY_VERBS}\s+{_IMMUTABILITY_OBJECT}"
    rf"|{_IMMUTABILITY_OBJECT}\s+(?:must|should|shall|may)\s+not\s+be\s+{_IMMUTABILITY_VERBS}"
    rf"|(?:leave|keep)\s+{_IMMUTABILITY_OBJECT}\s+(?:untouched|unchanged|intact|unmodified|as\s+(?:they|it)\s+(?:are|is))"
    r")\s*[.!]?",
    re.IGNORECASE,
)


# A span removed before the vocabulary check may name a command or a path
# ("(./gradlew :json-path:test)", "`python -m pytest -q`", "(mvn test)") -
# never a request in prose: a span with three or more purely alphabetic words
# is prose, and a fenced block is never part of a suite statement (final
# review, 2026-10-08: a quoted or fenced request next to a suite sentence).
_PROSE_SPAN_WORDS = 3
# A coordinated clause beside a migration statement ("... and also add retries"): the
# migration gate never verifies it, so the statement is residual (final review).
_CONJUNCTION = re.compile(r"\b(?:and|also|plus|as well as|additionally|while|then)\b")


def _spans_are_commands(text: str) -> bool:
    if "```" in text:
        return False
    for match in _STRIP_CODE_AND_PARENS.finditer(text):
        words = [token for token in match.group(0).strip("`\"'()").split() if token.isalpha()]
        if len(words) >= _PROSE_SPAN_WORDS:
            return False
    return True


def is_suite_preservation_requirement(text: str) -> bool:
    """Whether a requirement is, in its entirety, a whole-suite preservation
    statement: it names the test suite, carries a preservation cue, and
    consists of nothing but the closed suite-preservation vocabulary once
    code spans, quotes and parentheses are removed - and those spans are
    commands or paths, never prose (``_spans_are_commands``). A statement
    naming specific tests is the named-test closer's, not this."""
    cleaned = _clean(text or "")
    if not _spans_are_commands(cleaned):
        return False
    stripped = _STRIP_CODE_AND_PARENS.sub(" ", cleaned)
    tokens = re.findall(r"[a-z]+", stripped.lower())
    if not tokens:
        return False
    words = set(tokens)
    if not (words & _SUITE_NOUNS) or not (words & _SUITE_PRESERVATION_CUES):
        return False
    return all(token in _SUITE_PRESERVATION_WORDS for token in tokens)


def suite_statement_requires_immutability(text: str) -> bool:
    """Whether a suite-preservation statement also asks that the tests stay
    unchanged/intact - then the mutation record must agree before it closes."""
    tokens = set(re.findall(r"[a-z]+", _STRIP_CODE_AND_PARENS.sub(" ", _clean(text or "")).lower()))
    return bool(tokens & _IMMUTABILITY_CUES)


# The test trust surface the FS-1C0 named-test oracle refuses to take from a
# candidate: test configuration, fixtures and build declarations. A full-suite
# closure is refused when the candidate changed any of them (final review:
# a candidate conftest.py forges exit codes and reports).
_TEST_TRUST_SURFACE = re.compile(
    r"(?:^|/)(?:conftest\.py|pytest\.ini|\.pytest\.ini|tox\.ini|setup\.cfg|setup\.py|pyproject\.toml|"
    r"requirements[^/]*\.txt|pom\.xml|build\.gradle(?:\.kts)?|settings\.gradle(?:\.kts)?|gradle\.properties|"
    r"gradlew(?:\.bat)?)$|(?:^|/)(?:\.mvn|gradle/wrapper|tests?/.*/__init__|src/test/resources)(?:/|$)",
)


def changed_test_trust_surface(paths: Iterable[str]) -> List[str]:
    return sorted(path for path in set(paths) if _TEST_TRUST_SURFACE.search(path))


def test_immutability_evidence(
    reference_test_files: Optional[Sequence[str]], present_test_files: Iterable[str],
    scope_evidence: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """What the run's mutation record says about the tests that existed before
    it: ``available`` (the reference set and the record exist), the existing
    test files the candidate changed and those no longer present."""
    if reference_test_files is None:
        return {"available": False, "reason": "the tests that existed before the run cannot be established",
                "changed_test_files": [], "missing_test_files": []}
    view = scope_evidence_view(scope_evidence)
    reference = sorted(set(reference_test_files))
    present = set(present_test_files)
    # `available` means COMPLETE: only a complete record can acquit. An incomplete one still reports what it already proves
    # (a known changed file; a reference file absent from the candidate needs no git read at all).
    return {"available": view.complete, **({} if view.complete else {"reason": view.reason}),
            "reference_test_files": reference,
            "changed_test_files": sorted(path for path in reference if path in view.changed),
            "missing_test_files": sorted(path for path in reference if path not in present),
            "changed_trust_surface": changed_test_trust_surface(view.changed),
            **{key: (scope_evidence or {}).get(key) for key in ("run_id", "base_revision", "candidate_revision")}}


def is_test_immutability_requirement(text: str) -> bool:
    """Whether a requirement is, in its entirety, "do not change (any) existing
    test(s)" - closed by the run's own mutation record."""
    return bool(_TEST_IMMUTABILITY_REQUIREMENT.fullmatch(_clean(text or "")))


class AdmissionRefusal(Exception):
    """A typed refusal of the goal before any model call (VERIFICATION-
    CONTRACT-003, owner decision D3): either the goal itself is not
    determinate enough to say what must be verified (``GoalAdmissionError``,
    GOAL_INSUFFICIENT_FOR_VERIFICATION) or it is clear but a mandatory claim
    has no bound deterministic authority (``VerificationAuthorityRequired``,
    VERIFICATION_AUTHORITY_REQUIRED). Both: zero model calls, nothing
    generated, a sealed trace, a structured result."""

    reason_code: str = ""

    def __init__(self, residual: Sequence[Mapping[str, Any]], closers: Mapping[str, Sequence[str]],
                 report: Optional[Mapping[str, Any]] = None, authority_requests: Sequence[Any] = ()) -> None:
        self.residual = [dict(entry) for entry in residual]
        self.closers = {key: list(value) for key, value in closers.items()}
        self.report = dict(report) if report is not None else None
        # BACKEND-READINESS-004 (D2): one typed request per residual claim (kriya/workflow/authority_request.py)
        self.authority_requests = list(authority_requests)
        super().__init__(self.message)

    @property
    def failure_category(self) -> str:
        return self.reason_code.lower()

    @property
    def message(self) -> str:  # pragma: no cover - subclasses define it
        raise NotImplementedError

    def to_dict(self) -> Dict[str, Any]:
        return {"reason_code": self.reason_code, "residual": list(self.residual), "closers": dict(self.closers),
                "accepted_forms": list(ACCEPTED_GOAL_FORMS),
                "authority_requests": [r.to_dict() if hasattr(r, "to_dict") else dict(r) for r in self.authority_requests],
                "authority_requests_sealing_error": getattr(self, "authority_requests_sealing_error", None),
                **({"verification_contract": self.report} if self.report is not None else {})}


class GoalAdmissionError(AdmissionRefusal):
    """GOAL_INSUFFICIENT_FOR_VERIFICATION: the goal does not establish what
    must be verified - a statement whose semantics are undecidable (a
    mutation-scope statement whose path roles cannot be determined or that
    names no file to change) or a goal with no determinate claim at all;
    raised before any model call."""

    reason_code = GOAL_INSUFFICIENT_FOR_VERIFICATION

    @property
    def message(self) -> str:
        listed = "; ".join(f"{entry['id']}: {entry['text']!r} ({entry['why']})" for entry in self.residual)
        return (f"{GOAL_INSUFFICIENT_FOR_VERIFICATION}: {len(self.residual)} requirement(s) of the goal do not "
                f"establish what must be verified, so success could never be verified - {listed}. Accepted forms: "
                + "; ".join(ACCEPTED_GOAL_FORMS))


class VerificationAuthorityRequired(AdmissionRefusal):
    """VERIFICATION_AUTHORITY_REQUIRED: every statement is determinate, but a
    mandatory claim has no bound deterministic authority; each residual
    entry names the requirement, its text, the claim and its strength, why
    the bound closers cannot close it and the acceptable authority types.
    Raised before any model call."""

    reason_code = VERIFICATION_AUTHORITY_REQUIRED

    @property
    def message(self) -> str:
        listed = "; ".join(
            f"{entry['id']}: {entry['text']!r} [{entry.get('claim')}{' ' + entry['strength'] if entry.get('strength') else ''}: "
            f"{entry['why']}; acceptable authority: {', '.join(entry.get('acceptable_authorities') or ()) or 'none'}]"
            for entry in self.residual)
        return (f"{VERIFICATION_AUTHORITY_REQUIRED}: {len(self.residual)} mandatory requirement(s) of the goal are "
                f"clear but have no bound deterministic authority to close them - {listed}. Accepted forms: "
                + "; ".join(ACCEPTED_GOAL_FORMS))


def _migration_terms(identity: str) -> set:
    return {token for token in re.split(r"[-_]", str(identity).lower()) if len(token) >= 3}


def names_migration(text: str, migration_identities: Iterable[Tuple[str, str]]) -> bool:
    """Whether a statement names both the source and the target of one of the
    run's resolved dependency migrations (the deterministic migration gate's
    own binding rule, kriya/workflow/attempt.py _close_requirements_by_migration_gate)."""
    lowered = (text or "").lower()

    def _names(terms: set) -> bool:
        return any(re.search(rf"\b{re.escape(term)}\b", lowered) for term in terms)

    return any(_names(_migration_terms(source)) and _names(_migration_terms(target))
               for source, target in migration_identities if source and target)


def deterministic_closers(
    requirements: RequirementSet, *, test_files: Iterable[str], acceptance_ids: Iterable[str] = (),
    tracked_paths: Iterable[str] = (), migration_identities: Iterable[Tuple[str, str]] = (),
    origins: Optional[Mapping[str, str]] = None, project_language: Optional[str] = None,
) -> Tuple[Dict[str, List[str]], List[Dict[str, Any]]]:
    """(closers per requirement id, residual requirements): which deterministic
    closer each requirement has, decided from its own words, the repository's
    test files, the operator acceptance file's covered ids and the tracked
    paths - never from a model. A requirement is residual when one of its
    claims has no closer or its semantics are undecidable. VERIFICATION-
    CONTRACT-003: one owner of that decision, the contract compiler
    (kriya/workflow/contract_compilation.py); this is its legacy view."""
    from kriya.workflow.contract_compilation import compile_verification_contract

    contract = compile_verification_contract(
        requirements, origins=origins, test_files=test_files, tracked_paths=tracked_paths,
        migration_identities=migration_identities, acceptance_ids=acceptance_ids, project_language=project_language,
    )
    return contract.closers_by_requirement(), contract.residual_requirements()


def admission_gap(
    requirements: RequirementSet, *, test_files: Iterable[str], acceptance_ids: Iterable[str] = (),
    tracked_paths: Iterable[str] = (), migration_identities: Iterable[Tuple[str, str]] = (),
    origins: Optional[Mapping[str, str]] = None, project_language: Optional[str] = None,
) -> Optional[AdmissionRefusal]:
    """The typed refusal when the goal cannot be admitted, else None: a
    GoalAdmissionError (GOAL_INSUFFICIENT_FOR_VERIFICATION) when a statement
    is undecidable, a VerificationAuthorityRequired when a mandatory claim
    has no bound deterministic authority. Decided from the authoritative set
    before any model call; a run without a requirement set (``kriya fix``)
    is never refused."""
    from kriya.workflow.contract_compilation import compile_verification_contract

    return compile_verification_contract(
        requirements, origins=origins, test_files=test_files, tracked_paths=tracked_paths,
        migration_identities=migration_identities, acceptance_ids=acceptance_ids, project_language=project_language,
    ).refusal()


def close_test_immutability_requirements(
    ledger: ObligationLedger, requirements: RequirementSet, *, reference_test_files: Optional[Sequence[str]],
    present_test_files: Iterable[str], scope_evidence: Optional[Mapping[str, Any]], source: str, revision: Any,
    contract_claims: Optional[Mapping[str, Sequence[str]]] = None,
) -> List[Dict[str, Any]]:
    """Decide every test-immutability requirement from the run's own mutation
    record: an existing test file (``reference_test_files``: the files that
    existed before the run) the candidate changed, or that is no longer
    present (``present_test_files``), is deterministic VIOLATED evidence;
    none changed and nothing foreign closes it. Unavailable evidence or an
    unknown reference set leaves the verdict as it is (fail closed).

    VERIFICATION-CONTRACT-003: with ``contract_claims`` every requirement
    whose claims include TEST_IMMUTABILITY is decided - a pure statement as
    a whole closure (as before), a compound statement ("do not change the
    public API ... or existing tests") as its TEST_IMMUTABILITY claim, so
    the requirement closes only when its other claims are closed too."""
    attempts: List[Dict[str, Any]] = []
    outcomes = requirement_outcomes(ledger, requirements)
    immutability = test_immutability_evidence(reference_test_files, present_test_files, scope_evidence)
    contract_claims = dict(contract_claims or {})
    for requirement in requirements.requirements:
        claims = tuple(contract_claims.get(requirement.id) or ())
        if claims:
            if TEST_IMMUTABILITY_CLAIM not in claims:
                continue
            whole = claims == (TEST_IMMUTABILITY_CLAIM,)
        elif is_test_immutability_requirement(requirement.text):
            whole = True
        else:
            continue
        record = ledger.current(requirement_obligation_id(requirement.id))
        evidence_id = (record.evidence or {}).get("evidence_id") if record is not None else None
        closable = outcomes.get(requirement.id) is RequirementOutcome.UNVERIFIED  # the mapped outcome (GR-R0)
        entry: Dict[str, Any] = {"requirement": requirement.id, "kind": TEST_IMMUTABILITY, "closed": False,
                                 "whole_statement": whole}
        if not evidence_id:
            entry["reason"] = "no verifier verdict on this candidate to bind the evidence to"
        elif not immutability["available"] and not (immutability["changed_test_files"] or immutability["missing_test_files"]):
            entry["reason"] = immutability["reason"]
        else:
            touched, missing = immutability["changed_test_files"], immutability["missing_test_files"]
            detail = {"kind": TEST_IMMUTABILITY, "requirement": requirement.id, **immutability,
                      "required_claims": list(claims)}
            entry.update(detail)
            violated = bool(touched or missing)
            if violated:
                entry["reason"] = ("existing test file(s) changed: " + ", ".join(touched) if touched else
                                   "existing test file(s) missing: " + ", ".join(missing))
                entry["violated"] = True
            if whole:
                if violated:
                    record_requirement_closure(ledger, requirements, requirement.id, evidence_id=evidence_id,
                                               method=TEST_IMMUTABILITY_METHOD, detail=detail, source=source,
                                               revision=revision, violated=True)
                elif not closable:
                    entry["reason"] = f"the requirement's outcome is {outcomes.get(requirement.id)}, which evidence never closes"
                else:
                    record_requirement_closure(ledger, requirements, requirement.id, evidence_id=evidence_id,
                                               method=TEST_IMMUTABILITY_METHOD, detail=detail, source=source,
                                               revision=revision)
                    entry["closed"] = True
            else:
                record_requirement_claim(ledger, requirements, requirement.id, TEST_IMMUTABILITY_CLAIM,
                                         evidence_id=evidence_id, method=TEST_IMMUTABILITY_METHOD, detail=detail,
                                         source=source, revision=revision,
                                         status=ObligationStatus.VIOLATED if violated else ObligationStatus.SATISFIED)
                entry["closed"] = requirement_outcomes(ledger, requirements)[requirement.id] in (
                    RequirementOutcome.CLOSED_BY_EVIDENCE, RequirementOutcome.HUMAN_ACCEPTED)
                entry["claim_recorded"] = TEST_IMMUTABILITY_CLAIM
        attempts.append(entry)
    return attempts


# ------------------------------------------------------------ named-file immutability (OD-3, BACKEND-FINAL-CLOSURE-005)
#
# "Do not modify README.md." / "Keep docs/index.md and CHANGELOG.md unchanged." / "src/config.py must remain
# unchanged.": a statement made ONLY of a freeze (a negated change verb, or a kept/unchanged state) and the exact paths
# of tracked files. A closed vocabulary decides it - one word outside it ("unless", "instead", "except", "during the
# migration") keeps the statement a BEHAVIOR claim (authority required): closing never gets easier by accident.
# The freeze verbs: a change to the file's bytes. "delete", "remove" and "rename" are deliberately NOT freeze verbs
# (independent review F5): "Do not delete README.md" permits an edit, so it is not a byte-identical freeze and stays a
# BEHAVIOR claim (authority required) rather than silently refusing a legitimate modification.
_FROZEN_FILE_VERB = re.compile(
    r"^(?:modify|modifying|modified|change|changing|changed|edit|editing|edited|touch|touching|touched|"
    r"alter|altering|altered|rewrite|rewriting|rewritten)$", re.IGNORECASE)
_FROZEN_FILE_STATES = frozenset({"unchanged", "untouched", "intact", "unmodified", "identical", "byte-identical"})
_FROZEN_FILE_FILLER = frozenset({
    "please", "do", "the", "this", "that", "these", "those", "any", "of", "file", "files", "or", "and", "nor",
    "either", "both", "must", "should", "shall", "may", "remain", "remains", "stay", "stays", "be", "kept", "keep",
    "leave", "left", "as", "is", "are", "they", "it", "exactly", "byte", "completely", "entirely", "in", "run",
})


def frozen_file_statement(text: str, tracked_paths: Iterable[str]) -> Tuple[str, ...]:
    """The tracked files a pure freeze statement names (sorted), else ().
    A path counts only by its exact tracked path (a bare word or a code
    span), never by basename or stem; every other word of the statement
    must be a negation, a change verb, a kept/unchanged state or closed
    connective filler, and the statement must carry a negated verb or a
    state word. Decided from the goal's words and the base tree only."""
    tracked = set(tracked_paths)
    if not tracked:
        return ()
    paths: List[str] = []
    words: List[str] = []
    for match in _ROLE_TOKEN.finditer(text or ""):
        raw = match.group("code") if match.group("code") is not None else match.group("word")
        if raw is None:
            continue
        path = _path_token(raw)
        if path in tracked:
            if path not in paths:
                paths.append(path)
            continue
        if match.group("code") is not None:
            return ()  # a code span that is not a tracked path: a command or an identifier, never pure
        words.append(raw.lower().strip(".,:!?;"))
    words = [w for w in words if w]
    if not paths or not words:
        return ()
    negated = any(w in _NEGATIONS for w in words)
    verb = any(_FROZEN_FILE_VERB.match(w) for w in words)
    state = any(w in _FROZEN_FILE_STATES for w in words)
    if not ((negated and verb) or state):
        return ()
    if not all(w in _FROZEN_FILE_FILLER or w in _NEGATIONS or w in _FROZEN_FILE_STATES or _FROZEN_FILE_VERB.match(w)
               for w in words):
        return ()
    return tuple(sorted(paths))


def file_immutability_evidence(
    frozen_paths: Iterable[str], present_paths: Iterable[str], scope_evidence: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """What the run's mutation record says about the frozen files: ``available``
    (the record exists and the candidate is at the run's base), the frozen
    files the candidate changed and those no longer present at their path
    (deleted or renamed)."""
    view = scope_evidence_view(scope_evidence)
    frozen = sorted(set(frozen_paths))
    present = set(present_paths)
    return {"available": view.complete, **({} if view.complete else {"reason": view.reason}), "frozen_paths": frozen,
            "changed_frozen_paths": [path for path in frozen if path in view.changed],
            "missing_frozen_paths": [path for path in frozen if path not in present],
            **{key: (scope_evidence or {}).get(key) for key in ("run_id", "base_revision", "candidate_revision")}}


def close_file_immutability_requirements(
    ledger: ObligationLedger, requirements: RequirementSet, *, frozen_paths_by_requirement: Mapping[str, Sequence[str]],
    present_paths: Iterable[str], scope_evidence: Optional[Mapping[str, Any]], source: str, revision: Any,
) -> List[Dict[str, Any]]:
    """Decide every named-file immutability requirement (OD-3) from the run's
    own mutation record: a frozen file the candidate changed, deleted or
    renamed is deterministic VIOLATED evidence; every frozen file byte-
    identical and present closes it. No verdict to bind to, or evidence
    unavailable (a candidate not at the run's base, an unreadable record),
    leaves the verdict as it is (fail closed). The frozen paths come from
    the sealed contract's binding, never from the candidate or a model."""
    attempts: List[Dict[str, Any]] = []
    outcomes = requirement_outcomes(ledger, requirements)
    present = set(present_paths)
    for requirement in requirements.requirements:
        frozen = list(frozen_paths_by_requirement.get(requirement.id) or ())
        if not frozen:
            continue
        record = ledger.current(requirement_obligation_id(requirement.id))
        evidence_id = (record.evidence or {}).get("evidence_id") if record is not None else None
        closable = outcomes.get(requirement.id) is RequirementOutcome.UNVERIFIED  # the mapped outcome (GR-R0)
        immutability = file_immutability_evidence(frozen, present, scope_evidence)
        entry: Dict[str, Any] = {"requirement": requirement.id, "kind": FILE_IMMUTABILITY, "closed": False}
        if not evidence_id:
            entry["reason"] = "no verifier verdict on this candidate to bind the evidence to"
        elif not immutability["available"] and not (immutability["changed_frozen_paths"] or immutability["missing_frozen_paths"]):
            entry["reason"] = immutability["reason"]
        else:
            touched, missing = immutability["changed_frozen_paths"], immutability["missing_frozen_paths"]
            detail = {"kind": FILE_IMMUTABILITY, "requirement": requirement.id, **immutability,
                      "required_claims": [FILE_IMMUTABILITY_CLAIM]}
            entry.update(detail)
            if touched or missing:
                # a deleted or renamed file is also "changed" in the diff: name the stronger fact first
                entry["reason"] = ("frozen file(s) missing (deleted or renamed): " + ", ".join(missing) if missing else
                                   "frozen file(s) changed: " + ", ".join(touched))
                entry["violated"] = True
                record_requirement_closure(ledger, requirements, requirement.id, evidence_id=evidence_id,
                                           method=FILE_IMMUTABILITY_METHOD, detail=detail, source=source,
                                           revision=revision, violated=True)
            elif not closable:
                entry["reason"] = f"the requirement's outcome is {outcomes.get(requirement.id)}, which evidence never closes"
            else:
                record_requirement_closure(ledger, requirements, requirement.id, evidence_id=evidence_id,
                                           method=FILE_IMMUTABILITY_METHOD, detail=detail, source=source,
                                           revision=revision)
                entry["closed"] = True
        attempts.append(entry)
    return attempts


def close_suite_preservation_requirements(
    ledger: ObligationLedger, requirements: RequirementSet, *, test_files: Iterable[str],
    run_suite: Any, source: str, revision: Any, test_immutability: Optional[Mapping[str, Any]] = None,
    contract_claims: Optional[Mapping[str, Sequence[str]]] = None, suite_requirement_ids: Optional[Iterable[str]] = None,
    attribute_suite: Optional[Callable[[Dict[str, Any]], Tuple[Optional[Any], Optional[str]]]] = None,
) -> List[Dict[str, Any]]:
    """Close every UNVERIFIED whole-suite preservation requirement from the
    candidate's own full test run (``run_suite()``: the production test gate
    result, run once, lazily). Closes only when the structured evidence of
    that run is COMPLETE, at least one test executed and the suite is green -
    or, SUITE-PRESERVATION-CLOSURE-BASELINE-ATTRIBUTION-001 (BACKEND-FINAL-
    CLOSURE-005 third repair cycle, C2-S2_A-final), the suite failed and the
    one attribution owner (kriya/workflow/suite_attribution.py, through
    ``attribute_suite(result)`` -> (SuiteAttribution, None) or (None, why))
    attributes every failure to the frozen PRE-mutation baseline: a stable
    pre-existing failure never violates preservation. A failure the owner
    attributes to the candidate (NEW / CHANGED, or a blocking delta no test
    explains) leaves the requirement open with the owner's own reason; an
    unavailable or indeterminate attribution fails closed as
    REGRESSION_UNATTRIBUTED. Nothing here re-reads fingerprints, stability
    or failure identity: the owner decided, this records. The raw suite
    result and the attribution decision are both kept in the entry and the
    closure detail. A green suite never asks for attribution. Anything else
    leaves the requirement as it is, with why. A
    closure needs the run's mutation record (``test_immutability``,
    test_immutability_evidence): a candidate that changed the test trust
    surface (conftest, pytest/tox configuration, build declarations - the
    FS-1C0 oracle's rule) gets no closure from its own suite; a statement
    that also says "unchanged"/"intact" is VIOLATED when an existing test
    changed or vanished; an unavailable record closes nothing.

    VERIFICATION-CONTRACT-003: ``suite_requirement_ids`` (the requirements
    the sealed contract bound to this closer, pure or compound) replaces the
    whole-statement recognizer when given; a compound statement records its
    REGRESSION_PRESERVATION claim (with the contract's ``required_claims``)
    instead of a whole closure."""
    from kriya.tools import test_execution

    files = list(test_files)
    outcomes = requirement_outcomes(ledger, requirements)
    contract_claims = dict(contract_claims or {})
    if suite_requirement_ids is not None:
        bound = set(suite_requirement_ids)
        pending = [r for r in requirements.requirements
                   if r.id in bound and outcomes.get(r.id) is RequirementOutcome.UNVERIFIED]
    else:
        pending = [r for r in requirements.requirements
                   if outcomes.get(r.id) is RequirementOutcome.UNVERIFIED and is_suite_preservation_requirement(r.text)
                   and not named_existing_tests(r.text, files)]
    if not pending:
        return []
    result = run_suite()
    report = test_execution.report_from_result(result)
    summary = report.summary() if report is not None else None
    failing = sorted(case.identity for case in report.cases if case.status not in (test_execution.PASSED, test_execution.SKIPPED))         if report is not None else []
    suite_success = bool(result.get("success")) if isinstance(result, dict) else False
    suite_failed = not suite_success or bool(failing)
    # One attribution per closure attempt (one candidate run, one baseline), shared by every pending requirement;
    # a green suite never asks for it (no baseline suite runs for a green candidate).
    attribution, attribution_unavailable = None, None
    if suite_failed and report is not None and report.complete and report.cases:
        if attribute_suite is None:
            attribution_unavailable = "no PRE-mutation baseline attribution is available to this closure"
        else:
            from kriya.repository.git import RepositoryContentFilterRefused
            try:
                attribution, attribution_unavailable = attribute_suite(dict(result))
            except RepositoryContentFilterRefused:
                raise  # a typed S19 refusal (the baseline revision's inspection) reaches the caller as itself, never prose
            except Exception as exc:  # the owner's own refusal path: never a closure, never a crash of the gate
                attribution, attribution_unavailable = None, f"baseline attribution raised {type(exc).__name__}: {exc}"
            if attribution is None and attribution_unavailable is None:
                attribution_unavailable = "the PRE-mutation baseline is unavailable"
    attempts: List[Dict[str, Any]] = []
    for requirement in pending:
        record = ledger.current(requirement_obligation_id(requirement.id))
        evidence_id = (record.evidence or {}).get("evidence_id") if record is not None else None
        entry: Dict[str, Any] = {"requirement": requirement.id, "kind": SUITE_PRESERVATION, "closed": False,
                                 "success": bool(result.get("success")) if isinstance(result, dict) else None,
                                 "test_execution": summary}
        immutability = test_immutability if test_immutability is not None else {
            "available": False, "reason": "no mutation record was supplied"}
        claims = tuple(contract_claims.get(requirement.id) or ())
        whole = not claims or set(claims) <= {REGRESSION_PRESERVATION, TEST_IMMUTABILITY_CLAIM}
        touched = list(immutability.get("changed_test_files") or ()) + list(immutability.get("missing_test_files") or ())
        if not evidence_id:
            entry["reason"] = "the verdict has no evidence id to bind to"
        elif touched and whole and suite_statement_requires_immutability(requirement.text):
            # Counter-evidence is monotonic and independent of the suite: an existing test file the mutation record proves changed or
            # vanished convicts a statement that demands them unchanged - whether the record is complete or not, and whatever the
            # suite did (zero tests, an incomplete report, a failed or unavailable attribution). Nothing here can close anything.
            detail = {"kind": SUITE_PRESERVATION, "claim": TEST_IMMUTABILITY_CLAIM, "test_immutability": dict(immutability),
                      "required_claims": list(claims), "suite_success": suite_success}
            entry["test_immutability"] = dict(immutability)
            record_requirement_closure(ledger, requirements, requirement.id, evidence_id=evidence_id,
                                       method=FULL_REGRESSION_METHOD, detail=detail, source=source,
                                       revision=revision, violated=True)
            entry["reason"] = "existing test file(s) changed or vanished under an 'unchanged' statement: " + ", ".join(touched)
            entry["violated"] = True
        elif report is None or not report.complete:
            entry["reason"] = "the suite's structured evidence is not COMPLETE: " + str(
                report.reason if report is not None else "no test execution report")
        elif not report.cases:
            entry["reason"] = "the full suite executed zero tests"
        elif suite_failed and attribution is None:
            # Fail closed: nothing is excused as pre-existing without the owner's decision.
            entry["regression_attribution"] = {"available": False, "reason": attribution_unavailable}
            entry["reason"] = ("REGRESSION_UNATTRIBUTED: the full suite did not pass on this candidate and "
                               f"{attribution_unavailable}; no failure can be attributed to this candidate or excused "
                               "as pre-existing, so the requirement stays open (fail closed)")
        elif suite_failed and attribution.blocking:
            entry["regression_attribution"] = attribution.gate_evidence()
            confirmed = attribution.confirmed_regressions()
            if confirmed:
                entry["reason"] = ("the full suite did not pass on this candidate: failure(s) the PRE/POST attribution "
                                   "confirms as the candidate's: " + ", ".join(confirmed[:5]))
            else:
                from kriya.workflow.validation_baseline import regression_unattributed_diagnosis
                entry["reason"] = regression_unattributed_diagnosis(attribution.delta)[1]
        else:
            detail = {"kind": SUITE_PRESERVATION, "claim": REGRESSION_PRESERVATION, "cases": len(report.cases),
                      "status_counts": summary["status_counts"], "report_files": list(report.report_files),
                      "gate_id": report.gate_id, "runner": report.runner, "suite_success": suite_success}
            if attribution is not None:
                # The suite failed and every failure is the baseline's (pre-existing only): the closure records the
                # raw result above and the owner's decision here, so it stays reconstructable.
                entry["regression_attribution"] = attribution.gate_evidence()
                detail["regression_attribution"] = attribution.gate_evidence()
                detail["regression_decision"] = attribution.event_details()
            detail["test_immutability"] = dict(immutability)
            entry["test_immutability"] = dict(immutability)
            if not immutability.get("available"):
                entry["reason"] = "a full-suite closure needs the run's mutation record: " + str(immutability.get("reason"))
                attempts.append(entry)
                continue
            surface = list(immutability.get("changed_trust_surface") or ())
            if surface:
                entry["reason"] = ("the candidate changed the test trust surface, so its own suite is not an "
                                   "independent oracle: " + ", ".join(surface))
                attempts.append(entry)
                continue
            detail["required_claims"] = list(claims)
            if whole:
                record_requirement_closure(ledger, requirements, requirement.id, evidence_id=evidence_id,
                                           method=FULL_REGRESSION_METHOD, detail=detail, source=source, revision=revision)
                entry["closed"] = True
            else:
                # A compound statement: the green suite proves its regression
                # claim only; the immutability / API / behaviour claims have
                # their own producers (the requirement closes when all are).
                record_requirement_claim(ledger, requirements, requirement.id, REGRESSION_PRESERVATION,
                                         evidence_id=evidence_id, method=FULL_REGRESSION_METHOD, detail=detail,
                                         source=source, revision=revision, status=ObligationStatus.SATISFIED)
                entry["claim_recorded"] = REGRESSION_PRESERVATION
                entry["closed"] = requirement_outcomes(ledger, requirements)[requirement.id] in (
                    RequirementOutcome.CLOSED_BY_EVIDENCE, RequirementOutcome.HUMAN_ACCEPTED)
        attempts.append(entry)
    return attempts


# DEV-ENTRY-RUN-UNVERIFIED-001: the requirement policies under which a requirement without accepted evidence forbids success.
# run_unverified differs from block only at entry (workflow._requirement_policy_blocks: block alone refuses there).
SUCCESS_BLOCKING_POLICIES = frozenset({"block", "run_unverified"})


def blocking_requirements(
    ledger: ObligationLedger, requirements: RequirementSet, *,
    unknown_policy: str = "record", unverified_policy: str = "record", contract: Any = None,
) -> List[Tuple[Requirement, RequirementOutcome]]:
    """The requirements that forbid a successful terminal state. VIOLATED
    always blocks; PENDING and UNKNOWN (no verdict) block under
    ``unknown_policy == "block"``; UNVERIFIED under ``unverified_policy``, and
    always when the verifier reported it missing (GR-R0: an unrefuted model
    negative is not evidence either way, so it cannot become success)."""
    blocking: List[Tuple[Requirement, RequirementOutcome]] = []
    outcomes = requirement_outcomes(ledger, requirements, contract=contract)
    for requirement in requirements.requirements:
        outcome = outcomes[requirement.id]
        if (outcome is RequirementOutcome.VIOLATED
                or (outcome in (RequirementOutcome.PENDING, RequirementOutcome.UNKNOWN)
                    and unknown_policy in SUCCESS_BLOCKING_POLICIES)
                or (outcome is RequirementOutcome.UNVERIFIED
                    and (unverified_policy in SUCCESS_BLOCKING_POLICIES
                         or _model_reported_missing(ledger, requirement.id)))):
            blocking.append((requirement, outcome))
    return blocking


def _model_reported_missing(ledger: ObligationLedger, requirement_id: str) -> bool:
    """The verifier's current verdict for ``requirement_id`` is "missing"."""
    record = ledger.current(requirement_obligation_id(requirement_id))
    evidence = (record.evidence or {}) if record is not None else {}
    return RequirementOutcome.VIOLATED.value in (evidence.get("model_outcome"), evidence.get("outcome"))


def cited_requirement_ids(text: str, requirements: RequirementSet) -> List[str]:
    """Requirement ids a plan or design cites (lineage, never evidence);
    ids the set does not contain are ignored."""
    known = set(requirements.ids)
    return [rid for rid in dict.fromkeys(_REQ_ID.findall(text or "")) if rid in known]


def requirement_lineage(requirements: RequirementSet, stage: str, cited: Sequence[str]) -> Dict[str, Any]:
    """A stage's mapping onto the original requirements: which ids it cites
    and which it leaves out. An omitted requirement stays active."""
    cited_set = set(cited)
    return {
        "stage": stage, "requirement_set_digest": requirements.digest,
        "cited": [rid for rid in requirements.ids if rid in cited_set],
        "omitted": [rid for rid in requirements.ids if rid not in cited_set],
    }


OUT_OF_SCOPE_DISPOSITION = "OUT_OF_SCOPE"   # kriya/workflow/requirement_disposition.py's kind (named here: that module imports this one)


def requirements_prompt_block(requirements: RequirementSet, *, instruction: str = "", dispositions: Any = None) -> str:
    """The original requirements as a prompt section: ids and the user's own
    text. ``instruction`` says what the reader should do with them.

    ``dispositions`` (the run's bound operator RequirementDispositions, kriya/workflow/requirement_disposition.py; None = none bound): a
    statement the operator dispositioned AS A WHOLE is not this run's work, so it is never listed among the requirements to implement (where
    ``instruction`` applies). It is rendered after them with its original id, text, kind and the operator's reason: OUT_OF_SCOPE as another
    repository's work of the coordinated change (MR-2, measured run 2: listed as an ordinary requirement under "never drop ... stays open", the
    Lang Planner planned Text's files in Lang), every other kind (INFORMATIONAL_CONTEXT, HISTORICAL_CONTEXT, REJECTED_FALSE_PREMISE) as a
    statement that is not an obligation. A claim-level disposition leaves its statement here unchanged. Nothing bound: exactly the block as before."""
    if not requirements.requirements:
        return ""
    whole = {}
    if dispositions is not None:
        whole = {r.id: entry for r in requirements.requirements if (entry := dispositions.whole(r.id)) is not None}
    own = [r for r in requirements.requirements if r.id not in whole]
    lines = "\n".join(f"{r.id}: {r.text}" for r in own)
    tail = f"\n{instruction}" if instruction else ""
    block = (
        "=== Original Requirements (the user's own words; immutable) ===\n"
        f"{lines}{tail}\n"
    ) if own else ""
    if not whole:
        return block

    def listed(statements: List[Any], kind_label: bool) -> str:
        return "".join(f"{r.id}{f' [{whole[r.id].disposition}]' if kind_label else ''}: {r.text}\n  (operator reason: {whole[r.id].reason})\n"
                       for r in statements)

    out_of_scope = [r for r in requirements.requirements if r.id in whole and whole[r.id].disposition == OUT_OF_SCOPE_DISPOSITION]
    other = [r for r in requirements.requirements if r.id in whole and whole[r.id].disposition != OUT_OF_SCOPE_DISPOSITION]
    if out_of_scope:
        block += ("\n=== Requirements of the coordinated change that are NOT this repository's work (operator disposition OUT_OF_SCOPE; "
                  "context only) ===\n" + listed(out_of_scope, False)
                  + "Another repository implements and verifies these. Do not plan, create, modify or delete anything for them here, and never "
                  "list their ids in requirement_ids.\n")
    if other:
        block += ("\n=== Statements the operator dispositioned as not obligations of this run (context only) ===\n" + listed(other, True)
                  + "They are not requirements to implement or verify here; never list their ids in requirement_ids.\n")
    return block


def parse_requirement_verdicts(
    raw: Any, requirements: RequirementSet,
) -> Tuple[Dict[str, Tuple[RequirementOutcome, str, str]], List[str]]:
    """The verifier's per-requirement verdicts as id -> (outcome, evidence,
    reason code). Accepts a list of {"id", "verdict", "evidence"}; verdict
    satisfied|missing|unverifiable. An unreadable verdict for a known id is
    UNKNOWN / MALFORMED_VERIFIER_RESULT; unknown ids and entries without an
    id are findings and ignored; a requirement the answer does not mention
    stays absent (the caller records it UNKNOWN with the missing reason)."""
    mapping = {"satisfied": RequirementOutcome.SATISFIED, "missing": RequirementOutcome.VIOLATED,
               "unverifiable": RequirementOutcome.UNVERIFIED}
    verdicts: Dict[str, Tuple[RequirementOutcome, str, str]] = {}
    findings: List[str] = []
    if not isinstance(raw, list):
        return verdicts, (["requirement_verdicts missing or not a list"] if raw is not None else [])
    known = set(requirements.ids)
    for entry in raw:
        if not isinstance(entry, dict):
            findings.append(f"unreadable verdict entry {entry!r}")
            continue
        rid, verdict = entry.get("id"), str(entry.get("verdict", "")).strip().lower()
        if rid not in known:
            findings.append(f"verdict for unknown requirement id {rid!r}")
            continue
        if verdict not in mapping:
            findings.append(f"{rid}: unreadable verdict {verdict!r}")
            verdicts[rid] = (RequirementOutcome.UNKNOWN, f"unreadable verdict {verdict!r}", MALFORMED_VERIFIER_RESULT)
            continue
        outcome = mapping[verdict]
        reason = _DEFAULT_REASON[outcome.value]
        if outcome is RequirementOutcome.VIOLATED and not names_a_concrete_literal(requirements.get(rid).text):
            findings.append(f"{rid}: missing claim for a requirement naming nothing concrete; unverified")
            outcome, reason = RequirementOutcome.UNVERIFIED, MISSING_CLAIM_NOT_CONCRETE
        verdicts[rid] = (outcome, str(entry.get("evidence") or ""), reason)
    return verdicts, findings


def verifier_result_verdicts(
    result: Optional[Mapping[str, Any]], requirements: RequirementSet,
) -> Tuple[Dict[str, Tuple[RequirementOutcome, str, str]], List[str], str, str]:
    """(verdicts, findings, missing_reason, missing_detail) of one
    SpecComplianceAgent.check() result: the per-id verdicts, and why any id
    without one has none - the call failed or was refused
    (``failure_reason_code``), the answer was unreadable or its
    requirement_verdicts not a list (MALFORMED_VERIFIER_RESULT), or it simply
    did not mention the id (MODEL_RETURNED_NO_VERDICT)."""
    result = result or {}
    if result.get("status") == "unknown":
        reasoning = str(result.get("reasoning") or "no reason given")
        reason = str(result.get("failure_reason_code") or MALFORMED_VERIFIER_RESULT)
        return {}, [f"verifier status unknown ({reason})", reasoning], reason, reasoning
    raw = result.get("requirement_verdicts")
    verdicts, findings = parse_requirement_verdicts(raw, requirements)
    if raw is None:
        return verdicts, findings, MODEL_RETURNED_NO_VERDICT, "the verifier returned no requirement_verdicts"
    if not isinstance(raw, list):
        return verdicts, findings, MALFORMED_VERIFIER_RESULT, f"requirement_verdicts is {type(raw).__name__}, not a list"
    return verdicts, findings, MODEL_RETURNED_NO_VERDICT, "the verifier's answer gave no verdict for this id"


def close_unverified_requirements_with_named_tests(
    ledger: ObligationLedger, requirements: RequirementSet, *,
    test_files: Iterable[str], modified: Iterable[str], judge: Any, source: str, revision: Any,
    contract_claims: Optional[Mapping[str, Sequence[str]]] = None,
) -> List[Dict[str, Any]]:
    """Close each UNVERIFIED requirement whose own text names existing tests,
    by running exactly those tests on the candidate the verifier judged.

    The binding is the user's words (``named_existing_tests``). A named test
    file the candidate wrote or edited (``modified``) is the model's evidence,
    not an independent verifier, and is refused without running anything.
    Otherwise ``judge(named)`` - the FS-1C0 named-test oracle
    (kriya/workflow/named_test_oracle.py), run against the same candidate the
    verdict's ``evidence_id`` identifies - decides: it closes only when the
    oracle is independent of the candidate (its trust surface equals the
    authorized base), every case the base revision executes ran and passed,
    and the evidence is complete; the closure record carries its bindings.
    Returns one record per attempted closure (closed or not, with why)."""
    changed = set(modified)
    files = list(test_files)
    attempts: List[Dict[str, Any]] = []
    outcomes = requirement_outcomes(ledger, requirements)
    contract_claims = dict(contract_claims or {})
    for requirement in requirements.requirements:
        if outcomes.get(requirement.id) is not RequirementOutcome.UNVERIFIED:
            continue
        named = named_existing_tests(requirement.text, files)
        if not named:
            continue
        record = ledger.current(requirement_obligation_id(requirement.id))
        evidence_id = (record.evidence or {}).get("evidence_id") if record is not None else None
        entry: Dict[str, Any] = {"requirement": requirement.id, "tests": named, "closed": False}
        touched = sorted(set(named) & changed)
        if touched:
            entry["reason"] = f"named test(s) written or changed by this candidate: {', '.join(touched)}"
        elif not evidence_id:
            entry["reason"] = "the verdict has no evidence id to bind to"
        else:
            judgment = judge(named)
            entry["reason_code"] = judgment.reason_code
            claims = tuple(contract_claims.get(requirement.id) or requirement_claims(requirement.text, named))
            entry["claims"] = list(claims)
            if not judgment.closed:
                entry["reason"] = judgment.reason
            elif set(claims) <= {REGRESSION_PRESERVATION}:
                record_requirement_closure(
                    ledger, requirements, requirement.id, evidence_id=evidence_id, method=judgment.evidence["method"],
                    detail={**judgment.evidence, "tests": named, "claim": REGRESSION_PRESERVATION}, source=source,
                    revision=revision,
                )
                entry["closed"] = True
            else:
                # FS-1C1: the oracle proves only that the named tests still
                # pass; the new behaviour (or any other claim) the same
                # statement makes needs its own independent evidence.
                record_requirement_claim(
                    ledger, requirements, requirement.id, REGRESSION_PRESERVATION, evidence_id=evidence_id,
                    method=judgment.evidence["method"],
                    detail={**judgment.evidence, "tests": named, "required_claims": list(claims)}, source=source,
                    revision=revision,
                )
                entry["regression_preserved"] = True
                entry["closed"] = requirement_outcomes(ledger, requirements)[requirement.id] in (
                    RequirementOutcome.CLOSED_BY_EVIDENCE, RequirementOutcome.HUMAN_ACCEPTED)
                if not entry["closed"]:
                    entry["reason_code"] = REQUIREMENT_BEHAVIOR_UNVERIFIED
                    entry["reason"] = ("the named pre-existing test(s) still pass (regression preserved), but they "
                                       "passed before the requested behaviour existed and cannot prove it; the "
                                       "behaviour has no independent evidence")
        attempts.append(entry)
    return attempts
