"""EngineeringPlan / Subtask schema - MA6.1 of the Milestone Agent (MA6)
structured-execution implementation plan (see kriya/control/__init__.py for
MA5's own principle statement; this is the analogous statement for MA6:
Planner output must be a validated, executable DATA STRUCTURE before
anything touches it, never prose parsed ad hoc downstream).

Pydantic models, following kriya/agents/contracts.py's existing precedent
for schemas something ELSE parses programmatically, not just prose a
human/the Reviewer reads. Deliberately narrow: this module defines SHAPE
and local, single-field validation only. Cross-field/whole-plan validation
(acyclic dependency graph, all referenced files exist-or-marked-new,
acceptance coverage, tool_name resolves to a real registered tool,
ImpactVector recomputation, ...) is kriya/workflow/plan_validation.py's job
(MA6.2), not this module's - an EngineeringPlan built here is syntactically
well-formed, NOT yet execution-authorized. SubtaskExecutor (MA6.5) must
never run against a plan that hasn't been through plan_validation first.
"""
from __future__ import annotations

import hashlib
import json
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Tuple

from pydantic import BaseModel, Field, field_validator, model_serializer, model_validator

from kriya.workflow.triage import ChangeKind

_GLOB_WILDCARD_CHARS = frozenset("*?[")


def _non_blank_relative_path(path: str, *, label: str) -> str:
    cleaned = (path or "").strip()
    if not cleaned:
        raise ValueError(f"{label} must not be blank")
    if cleaned.startswith("/") or cleaned.startswith("\\") or (len(cleaned) > 1 and cleaned[1] == ":"):
        raise ValueError(f"{label} must be workspace-relative, not absolute: {cleaned!r}")
    if ".." in cleaned.replace("\\", "/").split("/"):
        raise ValueError(f"{label} must not contain '..' path-traversal segments: {cleaned!r}")
    # PRV-17 (2026-09-03): the Planner returned "customers_project/" (a
    # directory, trailing slash) as a planned_files[].path alongside real
    # files like "customers_project/manage.py" underneath it. Nothing here
    # rejected it, so it flowed straight into allowed_write_relpaths as a
    # literal generation target - the Developer was then asked to "write" a
    # directory, produced no real content for it, and the later authorized-
    # write comparison (kriya/workflow/attempt.py) rejected the Developer's
    # own (correctly file-shaped, no trailing slash) target as outside
    # scope, since the plan's entry and the generated entry were never the
    # same string. A PlannedFile names exactly ONE concrete file (see the
    # wildcard rejection below, same reasoning); parent directories are
    # created deterministically as a side effect of writing the files under
    # them and must never themselves be a generation target.
    if cleaned.replace("\\", "/").endswith("/"):
        raise ValueError(
            f"{label} must name one concrete file, not a directory: {cleaned!r}"
        )
    # Found live, PRV-05 (2026-08-28): the Planner returned
    # "src/main/java/**/*.java" as a planned_files[].path - a glob pattern,
    # not a real file. Nothing here rejected it, so every downstream
    # consumer (Developer generation, the write loop, the compile gate)
    # treated the literal string "**/*.java" as an actual filename for the
    # rest of the run, writing real Java source to a file literally named
    # that on disk - every retry failed identically ("class X is public,
    # should be declared in a file named X.java") since javac can never
    # resolve a wildcard as a class-name-matching path, and the model's own
    # (correct) diagnosis had nowhere to go: it's never asked to name a real
    # file. A PlannedFile names exactly ONE concrete file; a subtask that
    # genuinely needs to touch every file in a directory must enumerate
    # them, not describe them with a pattern - matching this model's own
    # docstring ("this model only enforces the path SHAPE"), a wildcard is
    # a shape defect, not a repo-reality one, so it belongs here rather than
    # in plan_validation.py's cross-field checks.
    if any(char in cleaned for char in _GLOB_WILDCARD_CHARS):
        raise ValueError(
            f"{label} must name one concrete file, not a glob/wildcard pattern: {cleaned!r}"
        )
    return cleaned


class ExecutionMethod(str, Enum):
    """How a Subtask gets carried out. TOOL subtasks never invoke the
    Developer/LLM at all (MA6 invariant 3) - SubtaskExecutor runs the named
    tool directly via the kernel's ComponentRegistry("tool", ...)."""

    MODEL = "model"
    TOOL = "tool"


class ExecutionRole(str, Enum):
    """WHAT a Subtask is for, orthogonal to execution_method (HOW it runs).
    Found live, PRV-05 (2026-08-28): enforce mode forbids execution_method=
    tool entirely (TOOL_SUBTASK_UNSUPPORTED_IN_ENFORCE) while also requiring
    every execution_method=model subtask to declare planned_files
    (MODEL_SUBTASK_MISSING_PLANNED_FILES) - leaving no legal shape for a
    genuinely non-mutating regression/runtime verification step. The
    Planner's own repeated plan (3 attempts, byte-identical) was not a bad
    plan; the schema had no category for what it was correctly trying to
    express (see this field's own validators on Subtask for the concrete
    shape a VERIFICATION-role subtask must take).

    Deliberately an explicit field the Planner sets, not something inferred
    from planned_files being empty - an inferred signal encodes intent
    indirectly and makes future plan validation harder to reason about (the
    same reasoning already applied to VerificationMethod.verifier_kind's own
    "explicit semantic contract; avoids inferring runtime authority from a
    technology, filename, or wording heuristic" design)."""

    IMPLEMENTATION = "implementation"
    VERIFICATION = "verification"


class FileOwnershipRelation(str, Enum):
    """Where a file sits relative to a given subtask in the validated plan's
    dependency DAG - PRV-05 (2026-08-28)'s answer to "who owns this file,
    and are we there yet", shared by EngineeringPlan.classify_file_ownership()
    below. UNOWNED (no subtask in the plan declares the path at all) is
    deliberately distinct from UNRELATED (owned, but by a subtask with no
    dependency-ordering relationship to the one asking) - an UNOWNED file
    can never legitimately become PENDING (nothing in the plan will ever
    "reach" it), while an UNRELATED one is a real plan-scope conflict, not a
    timing question."""

    CURRENT = "current"
    FUTURE_ORDERED = "future_ordered"
    PAST_ORDERED = "past_ordered"
    UNRELATED = "unrelated"
    UNOWNED = "unowned"


class RequirementOwnershipRelation(str, Enum):
    """Where a text-described requirement (an AcceptanceCriterion or
    GlobalInvariant id) sits relative to a given subtask in the validated
    plan's dependency DAG - PRV-17 (2026-09-03)'s answer to "is this
    requirement due for the CURRENTLY executing subtask, or does the plan
    itself still schedule it for a later one." The same reasoning
    FileOwnershipRelation/classify_file_ownership() above already apply to
    planned_files, generalized here because neither AcceptanceCriterion
    nor GlobalInvariant carries a file path to check ownership through -
    only the reverse claim lists already on the plan (Subtask.
    acceptance_criteria_ids/relevant_global_invariant_ids).

    Deliberately NOT "does some other pending subtask also claim this id" -
    a live incident showed that bare duplicate-claim signal is not proof of
    FUTURE ownership at all (an accidental/lazy Planner assignment onto an
    UNRELATED sibling subtask duplicates the SAME false signal a genuine
    future owner would produce). This classification instead asks the
    plan's own dependency DAG directly: CURRENT when the current subtask
    itself claims it (and no other claimant is strictly downstream of it -
    a real, not-yet-run later owner always outranks an earlier claim, the
    same "the plan still schedules this - trust the schedule" reasoning
    FUTURE_ORDERED file ownership already uses); FUTURE_ORDERED when every
    claimant is strictly downstream of the subtask asking (current doesn't
    claim it at all, but the DAG proves it will be reached later);
    PAST_ORDERED when every claimant already ran before the subtask
    asking; UNRELATED when claimants exist with no provable dependency-
    ordering relationship to the subtask asking (a genuinely ambiguous,
    Planner-authored shape this classification deliberately does NOT
    resolve via a new heuristic - the caller falls back to its own
    pre-existing behavior for this case, same as file ownership's own
    UNRELATED meaning "a real plan-scope conflict, not a timing
    question"); UNOWNED when nothing in the plan claims it at all."""

    CURRENT = "current"
    FUTURE_ORDERED = "future_ordered"
    PAST_ORDERED = "past_ordered"
    UNRELATED = "unrelated"
    UNOWNED = "unowned"


class VerificationMethodType(str, Enum):
    """TOOL verification is deterministic (compile/test/lint/a registered
    validator). JUDGMENT is anything that can't be deterministically
    checked - MA6.11 routes an unresolved JUDGMENT criterion to
    NEEDS_REVIEW rather than letting the Implementer self-grade it."""

    TOOL = "tool"
    JUDGMENT = "judgment"


class VerifierKind(str, Enum):
    COMPILE = "compile"
    TEST = "test"
    APPLICATION_RUNTIME = "application_runtime"
    COMMAND = "command"
    JUDGMENT = "judgment"


BUILTIN_QUALITY_GATE_VERIFIERS = frozenset({
    "quality_gates", "compile", "test", "tests", "regression",
})


class FileAction(str, Enum):
    CREATE = "create"
    MODIFY = "modify"
    DELETE = "delete"


class PlannedFile(BaseModel):
    """One file a Subtask declares it will touch. plan_validation.py
    (MA6.2) checks this against real repo state: `action=modify`/`delete`
    files must already exist, `action=create` files must not (or must be
    explicitly re-marked if they do) - this model only enforces the path
    shape itself, not repo reality."""

    path: str
    action: FileAction
    reason: str = ""
    # Ambient runtime/tooling needed to build or execute this artifact.
    # These are environment facts, never subtask ownership edges.
    environment_requirements: List[str] = Field(default_factory=list)
    # Explicit artifact semantics, not a filename/framework heuristic. When
    # producing this artifact requires tooling supplied by another planned
    # owner (a test framework, code generator, compiler plugin, schema, ...),
    # the Planner names that owner's exact capability here. Plan validation
    # then proves the enclosing subtask declares and orders the prerequisite.
    requires_capabilities: List[str] = Field(default_factory=list)
    # PRV-11 preservation extension (2026-09-06, Production Validation P2):
    # real, pre-existing production paths THIS artifact grounds a
    # structural edge to (an import, call, or constructor instantiation -
    # the same relation find_missing_grounded_production_artifacts already
    # detects) but does not require to be modified. The opposite direction
    # of requires_capabilities: that field says "this artifact needs
    # something FROM another planned owner"; this one says "this artifact
    # references something that is intentionally staying as it already is."
    # Declared per-artifact (this PlannedFile's own path is the edge's
    # SOURCE), never plan-wide - a different artifact referencing the same
    # target must declare its own entry, so one file's correct preservation
    # claim can never silently suppress a genuine omitted-owner gap on an
    # unrelated file. See find_missing_grounded_production_artifacts's own
    # docstring for how this is validated against real structural evidence
    # before it is honored, and plan_validation.validate_plan for the
    # PRESERVED_REFERENCE_CONFLICTS_WITH_OWNERSHIP check when a target
    # named here is also planned for modification elsewhere.
    preserved_references: List[str] = Field(default_factory=list)

    @field_validator("path")
    @classmethod
    def _validate_path(cls, v: str) -> str:
        return _non_blank_relative_path(v, label="planned file path")

    @field_validator("requires_capabilities", "environment_requirements", "preserved_references")
    @classmethod
    def _normalize_required_capabilities(cls, values: List[str]) -> List[str]:
        return [(value or "").strip() for value in values]


class VerificationMethod(BaseModel):
    """A concrete check a Subtask (or the plan's global acceptance
    criteria) is verified by. tool_name is required exactly when
    type=tool, and meaningless otherwise - see the model_validator below.
    Whether tool_name actually resolves to a REGISTERED tool is
    plan_validation.py's job (MA6.2), not this class's."""

    type: VerificationMethodType
    description: str
    tool_name: Optional[str] = None
    verifier_kind: Optional[VerifierKind] = None
    # Explicit semantic contract; avoids inferring runtime authority from a
    # technology, filename, or wording heuristic.
    requires_runtime_execution: bool = False

    @model_validator(mode="after")
    def _tool_name_matches_type(self) -> "VerificationMethod":
        if (self.type == VerificationMethodType.JUDGMENT and not self.tool_name and not self.requires_runtime_execution
                and self.verifier_kind in (VerifierKind.COMPILE, VerifierKind.TEST)):
            # PLAN-VERIFIER-CANONICAL-001 (owner GO 0.0.26, live 20261211T170709-65161015): the Planner named Kriya's own compile or test verifier
            # (verifier_kind) but wrote type=judgment without a tool_name - two drafts were refused VERIFICATION_EVIDENCE_PATH_MISSING for it, and
            # the third wrote the same check as type=tool/tool_name=compile. verifier_kind compile/test has exactly one executable representation
            # (the inverse of the tool_name -> verifier_kind table below), so it is normalized to it. The obligation is unchanged: the build or
            # test gate still has to pass, and nothing is recorded as verified here. A runtime check, a judgment with no kind or any other kind
            # is untouched (and an unsupported judgment stays refused by plan validation).
            self.type = VerificationMethodType.TOOL
            self.tool_name = self.verifier_kind.value
        if self.type == VerificationMethodType.TOOL and not self.tool_name:
            raise ValueError("verification method type=tool requires a tool_name")
        if self.type == VerificationMethodType.JUDGMENT and self.tool_name:
            raise ValueError(
                "verification method type=judgment must not set tool_name - nothing deterministic runs it"
            )
        inferred = {
            "compile": VerifierKind.COMPILE,
            "test": VerifierKind.TEST,
            "tests": VerifierKind.TEST,
            "regression": VerifierKind.TEST,
            "quality_gates": VerifierKind.COMPILE,
        }.get(self.tool_name or "")
        if self.verifier_kind is None:
            if self.type == VerificationMethodType.TOOL:
                # A registered tool outside the known compile/test set (a
                # custom health-check, deploy-smoke-test, etc.) still runs
                # something concrete - default it to COMMAND rather than
                # None, or requires_application_runtime would silently
                # drop an explicit requires_runtime_execution=True for
                # every non-builtin tool.
                self.verifier_kind = inferred if inferred is not None else VerifierKind.COMMAND
            else:
                self.verifier_kind = VerifierKind.JUDGMENT
        if inferred is not None and self.verifier_kind is not inferred:
            raise ValueError(
                f"tool_name={self.tool_name} requires verifier_kind={inferred.value}"
            )
        if self.verifier_kind == VerifierKind.APPLICATION_RUNTIME and not self.requires_runtime_execution:
            # Runtime Verification routing fix (PRV-06, 2026-08-29) - live
            # incident: the Planner's initial system prompt (unlike its own
            # repair-prompt sibling, which already pairs the two) told the
            # model WHEN to set verifier_kind=application_runtime but never
            # said to also set requires_runtime_execution=true, and
            # plan_validation.py enforced no pairing either. The result: a
            # verification-only subtask (files=[], write_scope_mode=
            # DENY_ALL) whose sole verifier was application_runtime/
            # requires_runtime_execution=False silently failed
            # attempt.py::_directly_executable_runtime_verifiers()'s own
            # deliberately-strict AND check, fell through to the ordinary
            # Developer-generation retry loop, and burned 5 attempts having
            # the Developer invent files it was never authorized to write
            # (each correctly denied by DENY_ALL, but only after being
            # generated) before genuine runtime verification ever ran.
            # There is no legitimate reason to classify a verifier as
            # APPLICATION_RUNTIME while claiming it does NOT require
            # runtime execution - the two facts are definitionally paired,
            # so this is a deterministic self-heal (matching this
            # codebase's own "the prompt says the right thing, but back it
            # with a deterministic check" precedent - e.g. the no-pom.xml
            # javac-prepend backstop, RunVerifierAgent's own input_channel
            # text-inference fallback), not a new inference heuristic. Only
            # ever flips False -> True; a genuinely non-runtime verifier
            # never has verifier_kind=APPLICATION_RUNTIME to begin with.
            self.requires_runtime_execution = True
        return self

    @property
    def requires_application_runtime(self) -> bool:
        return bool(
            self.requires_runtime_execution
            and self.verifier_kind in (
                VerifierKind.APPLICATION_RUNTIME,
                VerifierKind.COMMAND,
                VerifierKind.JUDGMENT,
            )
        )

    @property
    def has_evidence_producer(self) -> bool:
        """PRV-11 (2026-08-30): a live incident proved the Planner can emit a
        verification requirement (type=judgment, verifier_kind=judgment,
        requires_runtime_execution=false, tool_name=None) that NO execution
        mechanism Kriya actually has can ever produce authoritative pass/fail
        evidence for. The plan reached execution, its verification-only
        subtask "passed" its own candidate gates (nothing failed because
        nothing ran), then the SAME requirement unconditionally failed
        pre-apply with REQUIRED VERIFICATION UNRESOLVED - a real defect, just
        caught far too late (after a Developer/compile/test attempt was
        already spent).

        This property is the single source of truth for "can this
        requirement ever resolve" - kriya/workflow/plan_validation.py's
        VERIFICATION_EVIDENCE_PATH_MISSING check calls it to reject an
        unsatisfiable plan BEFORE execution starts, instead of only
        discovering the same defect live. It intentionally mirrors, rather
        than infers from English wording, the exact two shapes kriya/
        workflow/workflow.py::_build_required_verification_evidence() can
        actually resolve at the pre-apply boundary - keep the two in sync if
        either ever changes; this is deliberately NOT a heuristic ("does the
        description mention output/runtime/execute") - a plan whose
        requirement text obviously describes runtime behavior but whose
        verifier_kind is still wrong is exactly the shape this exists to
        catch, not silently rewrite.

        compile/test (type=tool, tool_name in BUILTIN_QUALITY_GATE_VERIFIERS)
        - PolymorphicValidator runs it directly: a producer exists.
        judgment + requires_runtime_execution=true (covers verifier_kind=
        application_runtime too, via this class's own pairing self-heal
        above) - RunVerifierAgent's judge/execute path is the producer.
        Anything else - a bare judgment with no tool_name and no runtime
        flag, or a registered-but-non-BUILTIN tool_name - has no producer:
        _build_required_verification_evidence() can never mark it passed,
        no matter how long execution retries."""
        return bool(
            (self.type == VerificationMethodType.TOOL and self.tool_name in BUILTIN_QUALITY_GATE_VERIFIERS)
            or (self.type == VerificationMethodType.JUDGMENT and self.requires_runtime_execution is True)
        )


class AcceptanceCriterion(BaseModel):
    """One item of the plan's GLOBAL acceptance surface (as distinct from a
    single Subtask's own `verification` list) - plan_validation.py's
    "acceptance coverage is complete" check (MA6.2) confirms every id here
    is actually addressed by at least one subtask before the plan is
    considered executable."""

    id: str
    description: str
    method: VerificationMethodType = VerificationMethodType.JUDGMENT
    tool_name: Optional[str] = None

    @field_validator("id")
    @classmethod
    def _non_blank_id(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("acceptance criterion id must not be blank")
        return v

    @model_validator(mode="after")
    def _tool_name_matches_method(self) -> "AcceptanceCriterion":
        if self.method == VerificationMethodType.TOOL and not self.tool_name:
            raise ValueError(f"acceptance criterion {self.id!r} has method=tool but no tool_name")
        if self.method == VerificationMethodType.JUDGMENT and self.tool_name:
            raise ValueError(f"acceptance criterion {self.id!r} has method=judgment but sets tool_name")
        return self


class GlobalInvariant(BaseModel):
    """One plan-wide constraint, with a stable id a Subtask references
    instead of restating the free-text statement. PRV-06 (2026-08-28, real
    live-validation finding): before this type existed, global_invariants
    was List[str] and Subtask.relevant_global_invariants was ALSO List[str],
    with plan_validation.py checking literal set membership between the
    two - i.e. natural language was doing double duty as both MEANING and
    IDENTITY. A compound invariant ("...retrieve the value from that
    service and print it.") naturally decomposes into narrower per-subtask
    statements ("...retrieve the value from that service.") that are
    semantically correct but never byte-identical to the original sentence,
    so the exact-match check failed and stayed failed across two full
    bounded repair rounds (the model was never told verbatim reuse was the
    contract, and had no other way to satisfy it) - a total run failure on
    an otherwise well-decomposed plan. Splitting statement (what the LLM
    authors and reasons about) from id (what the validator checks
    referential integrity against) removes that failure mode without
    fuzzy/substring/semantic matching - referencing an id is exactly as
    reliable as the existing provides/requires slug contract already is
    (zero mismatches across the same live run that broke on invariant
    text)."""

    id: str
    statement: str

    @field_validator("id")
    @classmethod
    def _non_blank_id(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("global invariant id must not be blank")
        return v

    @field_validator("statement")
    @classmethod
    def _non_blank_statement(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("global invariant statement must not be blank")
        return v


class IntegrationRelationshipKind(str, Enum):
    """Correctness Continuity Part C (PRV-06, 2026-08-29) - a deliberately
    small, closed vocabulary for the relationship an IntegrationRelationship
    asserts between a producer subtask's artifact(s) and a consumer
    subtask's artifact(s). Kept separate from kriya/workflow/repair_
    contract.py's own ArtifactRelationKind (a different purpose - MA9's
    repair-time GENERATION ORDERING/grouping vocabulary, derived from
    FileRole - not this module's plan-time CORRECTNESS vocabulary, which is
    asserted by the Planner or a test, not inferred from file roles).

    USES: the consumer's code is expected to call/reference the producer's
        artifact directly (PRV-06's own live gap: App.java should USE
        InMemoryService.java, not reimplement it).
    PROVIDES_TO / CONFIGURES / IMPLEMENTS / VERIFIES / DEPENDS_ON: the same
        small set the spec review named - kept even though only USES has
        live PRV evidence behind it yet, since a closed enum with unused
        members is cheap and honest (matches ArtifactRelationKind's own
        precedent of declaring IMPLEMENTS with no producer yet)."""

    USES = "uses"
    PROVIDES_TO = "provides_to"
    CONFIGURES = "configures"
    IMPLEMENTS = "implements"
    VERIFIES = "verifies"
    DEPENDS_ON = "depends_on"


class IntegrationRelationship(BaseModel):
    """Correctness Continuity Part C (PRV-06, 2026-08-29) - makes an
    intended relationship between two (or more) subtasks' outputs an
    explicit, structured plan fact instead of leaving it implicit in free-
    text subtask descriptions. Optional and additive: EngineeringPlan.
    integration_relationships defaults to an empty list, so every existing
    plan/test that never populates it is completely unaffected - this is
    read only by the obligation-derivation step it feeds (workflow_
    controller.py), never required for plan validity.

    Live incident this exists to make representable: PRV-06's plan had `s2:
    App.java` and `s3: InMemoryService.java` as independent sibling
    subtasks (both depend only on s1). Each passed its OWN local goal-spec-
    compliance check; neither declared that App.java was actually supposed
    to use InMemoryService.java, so the plan had no way to say the two
    outputs were meant to compose into one behavior - Kriya validated local
    completion twice and missed the relationship entirely."""

    id: str
    kind: IntegrationRelationshipKind
    producer_subtask_ids: List[str] = Field(default_factory=list)
    consumer_subtask_ids: List[str] = Field(default_factory=list)
    participating_artifacts: List[str] = Field(default_factory=list)
    relationship_statement: str
    acceptance_condition: str = ""
    # SHARED-DECISION-AUTHORITY-001 (owner ruling 2026-11-10): when an applicable skill offers mutually exclusive
    # alternatives and the choice spans these subtasks, the Planner records the menu (``alternatives``) and its single
    # choice (``selected_alternative``) HERE, once; the participating Developers are handed it and implement it, they do
    # not choose again. Both optional (a relationship that records no decision is unchanged). The relationship ``id`` is
    # the identity of the decision: validate_plan requires a declared menu to have exactly one selection from it and
    # refuses two different selections under one id.
    alternatives: List[str] = Field(default_factory=list)
    selected_alternative: str = ""

    @field_validator("id")
    @classmethod
    def _non_blank_id(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("integration relationship id must not be blank")
        return v

    @field_validator("alternatives")
    @classmethod
    def _strip_alternatives(cls, v: List[str]) -> List[str]:
        return [(item or "").strip() for item in v]

    @field_validator("selected_alternative")
    @classmethod
    def _strip_selected(cls, v: str) -> str:
        return (v or "").strip()

    @field_validator("relationship_statement")
    @classmethod
    def _non_blank_statement(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("integration relationship statement must not be blank")
        return v

    @field_validator("producer_subtask_ids", "consumer_subtask_ids")
    @classmethod
    def _non_empty_ids(cls, v: List[str]) -> List[str]:
        if not v:
            raise ValueError(
                "integration relationship must name at least one producer/consumer subtask id"
            )
        return v


class MutationTarget(BaseModel):
    """Planner Reliability R1 (PR-3): a Code Intelligence candidate a
    subtask states it will change - the candidate's symbol/config id as the
    Planner was shown it, the file it lives in, the action and the
    requirement ids it serves. Evidence the plan must stay consistent with
    (plan_targets.validate_mutation_targets), never write authority."""

    target_id: str
    file: str
    action: str = "modify"
    requirement_ids: List[str] = Field(default_factory=list)


class Subtask(BaseModel):
    """One execution unit within an EngineeringPlan - MA6 invariant 2: the
    Developer/tool receives exactly one of these at a time, never the
    whole plan. `depends_on` names other Subtask ids in the SAME plan;
    plan_validation.py (MA6.2) is what actually confirms those ids exist
    and the resulting dependency graph is acyclic - this class only
    enforces that a subtask doesn't trivially depend on itself.

    tool_arguments is passed straight through as `tool.execute(**tool_arguments)`
    (kriya/tools/tool.py::BaseTool.execute already validates kwargs against
    the tool's own arguments_schema and raises ToolExecutionError on a
    mismatch) - only meaningful, and only ever non-empty, when
    execution_method=tool."""

    id: str
    description: str
    execution_method: ExecutionMethod
    # Defaults to IMPLEMENTATION - every plan/test/checkpoint that predates
    # this field (2026-08-28) deserializes as an ordinary implementation
    # subtask, unchanged behavior, no migration needed.
    execution_role: ExecutionRole = ExecutionRole.IMPLEMENTATION
    tool_name: Optional[str] = None
    tool_arguments: Dict[str, Any] = Field(default_factory=dict)
    depends_on: List[str] = Field(default_factory=list)
    planned_files: List[PlannedFile] = Field(default_factory=list)
    acceptance_criteria_ids: List[str] = Field(default_factory=list)
    verification: List[VerificationMethod] = Field(default_factory=list)
    provides: List[str] = Field(default_factory=list)
    requires: List[str] = Field(default_factory=list)
    # References GlobalInvariant.id, never restated invariant text - see
    # GlobalInvariant's own docstring for why (PRV-06).
    relevant_global_invariant_ids: List[str] = Field(default_factory=list)
    # PRD-020: the user's original requirements (REQ-n, derived by Kriya from
    # the goal - kriya/workflow/requirements.py) this subtask serves. Lineage
    # only: mapping a requirement never satisfies it, and leaving one out
    # never removes it.
    requirement_ids: List[str] = Field(default_factory=list)
    # PRD-021: why a planned new file is not the grounded existing owner of
    # its responsibility ({planned path: reason}). It acknowledges a
    # grounded ownership finding; it never satisfies one.
    ownership_justification: Dict[str, str] = Field(default_factory=dict)
    # PR-3: the Code Intelligence candidates this subtask will change.
    # Omitted from the dump when empty, so plans without targets keep their
    # content hash and persisted shape.
    mutation_targets: List[MutationTarget] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _omit_empty_mutation_targets(self, handler):
        data = handler(self)
        if isinstance(data, dict) and not data.get("mutation_targets"):
            data.pop("mutation_targets", None)
        return data

    @field_validator("id")
    @classmethod
    def _non_blank_id(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("subtask id must not be blank")
        return v

    @field_validator("provides", "requires", "relevant_global_invariant_ids")
    @classmethod
    def _normalize_semantic_entries(cls, values: List[str]) -> List[str]:
        return [(value or "").strip() for value in values]

    @model_validator(mode="after")
    def _execution_method_invariants(self) -> "Subtask":
        if self.execution_method == ExecutionMethod.TOOL and not self.tool_name:
            raise ValueError(f"subtask {self.id!r} has execution_method=tool but no tool_name")
        if self.execution_method == ExecutionMethod.MODEL and self.tool_name:
            raise ValueError(
                f"subtask {self.id!r} has execution_method=model but sets tool_name - "
                "tool_name only applies to execution_method=tool"
            )
        if self.execution_method == ExecutionMethod.MODEL and self.tool_arguments:
            raise ValueError(
                f"subtask {self.id!r} has execution_method=model but sets tool_arguments - "
                "tool_arguments only applies to execution_method=tool"
            )
        if self.execution_role == ExecutionRole.VERIFICATION:
            # Mirrors PRV-04's own EXISTING_CONTRACT_PRESERVATION reasoning at
            # the workflow-engine level ("verification must not alter
            # persistent application architecture") - here it's structural,
            # enforced on the plan itself before anything runs: a
            # verification-role subtask requires zero writable files (forbid
            # repository writes) and at least one concrete verifier
            # (bounded verifier commands/evidence, not just a description).
            if self.planned_files:
                raise ValueError(
                    f"subtask {self.id!r} has execution_role=verification but declares "
                    f"planned_files {[pf.path for pf in self.planned_files]!r} - a verification-only "
                    "subtask must never own writable files; give it execution_role=implementation "
                    "instead if it genuinely edits files"
                )
            if not self.verification:
                raise ValueError(
                    f"subtask {self.id!r} has execution_role=verification but declares no "
                    "verification entries - a verification-only subtask must name at least one "
                    "concrete verifier (compile/test/application_runtime/judgment), not just a "
                    "description"
                )
        if self.id in self.depends_on:
            raise ValueError(f"subtask {self.id!r} cannot depend on itself")
        if len(set(self.depends_on)) != len(self.depends_on):
            raise ValueError(f"subtask {self.id!r} lists a duplicate dependency in depends_on")
        for field_name in ("provides", "requires", "relevant_global_invariant_ids"):
            values = getattr(self, field_name)
            if any(not (value or "").strip() for value in values):
                raise ValueError(f"subtask {self.id!r} has a blank {field_name} entry")
            if len(set(values)) != len(values):
                raise ValueError(f"subtask {self.id!r} has duplicate {field_name} entries")
        overlap = sorted(set(self.provides) & set(self.requires))
        if overlap:
            raise ValueError(f"subtask {self.id!r} both provides and requires {overlap}")
        return self


class EngineeringPlan(BaseModel):
    """The Planner's full structured output for one generation/milestone
    request (MA6.3 Stage A: produced ALONGSIDE the existing prose plan,
    not yet the sole execution path). Not itself execution-authorized -
    always pass through plan_validation.validate_plan() (MA6.2) before a
    WorkflowController/SubtaskExecutor touches it (MA6 invariant 1)."""

    plan_id: str
    kind: ChangeKind
    subtasks: List[Subtask]
    acceptance_criteria: List[AcceptanceCriterion] = Field(default_factory=list)
    extension_points: List[str] = Field(default_factory=list)
    refactor_baseline: Optional[str] = None
    global_invariants: List[GlobalInvariant] = Field(default_factory=list)
    # Correctness Continuity Part C (PRV-06, 2026-08-29) - see
    # IntegrationRelationship's own docstring. Optional/additive; defaults
    # to empty so every plan that predates this field (or simply has no
    # cross-subtask relationship to assert) validates exactly as before.
    integration_relationships: List[IntegrationRelationship] = Field(default_factory=list)

    @field_validator("plan_id")
    @classmethod
    def _non_blank_plan_id(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("plan_id must not be blank")
        return v

    @field_validator("subtasks")
    @classmethod
    def _non_empty_subtasks(cls, v: List[Subtask]) -> List[Subtask]:
        if not v:
            raise ValueError("plan must contain at least one subtask")
        return v

    @field_validator("global_invariants")
    @classmethod
    def _valid_global_invariants(cls, values: List[GlobalInvariant]) -> List[GlobalInvariant]:
        ids = [gi.id for gi in values]
        if len(set(ids)) != len(ids):
            raise ValueError("global_invariants must not contain duplicate ids")
        return values

    def subtask_by_id(self, subtask_id: str) -> Optional[Subtask]:
        for subtask in self.subtasks:
            if subtask.id == subtask_id:
                return subtask
        return None

    def file_owner(self, path: str) -> Optional[Subtask]:
        owners = [st for st in self.subtasks if any(pf.path == path for pf in st.planned_files)]
        return owners[0] if len(owners) == 1 else None

    def _transitive_dependency_ids(self, subtask_id: str) -> "set[str]":
        """Every OTHER subtask id `subtask_id` depends on, directly or
        transitively (own id never included). Assumes the graph is already
        known-acyclic (plan_validation.validate_plan() rejects cycles before
        a plan is execution-authorized - see this module's own docstring) -
        a cycle would recurse forever without the visited-guard below."""
        by_id = {st.id: st for st in self.subtasks}
        visited: "set[str]" = set()

        def resolve(sid: str) -> "set[str]":
            if sid in visited:
                return set()
            visited.add(sid)
            result: "set[str]" = set()
            for dep in by_id[sid].depends_on if sid in by_id else []:
                if dep not in by_id:
                    continue
                result.add(dep)
                result |= resolve(dep)
            return result

        return resolve(subtask_id)

    def classify_file_ownership(
        self, current_subtask_id: str, path: str,
    ) -> "FileOwnershipRelation":
        """Where `path` sits relative to `current_subtask_id` in the
        validated plan's dependency DAG - PRV-05 (2026-08-28)'s ownership
        helper, shared by stage-aware migration validation
        (kriya/workflow/migration.py) and retry attribution alike, so both
        answer "who owns this file, and are we there yet" the same way.

        Deliberately re-derives the owner set directly from planned_files
        rather than calling file_owner() above - a file legitimately owned
        by TWO OR MORE subtasks in a validated, dependency-ordered sequential
        chain (plan_validation.py's _forms_sequential_ownership_chain, e.g.
        this exact PRV-05 plan's JsonService.java: both s1 and s2 declare
        it) is not "ambiguous" here the way file_owner()'s single-owner-only
        lookup treats it - CURRENT must fire whenever current_subtask_id is
        ANY one of the (validated-sequential) co-owners, not just when it's
        the sole owner."""
        owners = [st.id for st in self.subtasks if any(pf.path == path for pf in st.planned_files)]
        if not owners:
            return FileOwnershipRelation.UNOWNED
        if current_subtask_id in owners:
            return FileOwnershipRelation.CURRENT
        current_deps = self._transitive_dependency_ids(current_subtask_id)
        if any(owner in current_deps for owner in owners):
            return FileOwnershipRelation.PAST_ORDERED
        if all(current_subtask_id in self._transitive_dependency_ids(owner) for owner in owners):
            return FileOwnershipRelation.FUTURE_ORDERED
        return FileOwnershipRelation.UNRELATED

    def classify_requirement_ownership(
        self, current_subtask_id: str, claimant_subtask_ids: "Iterable[str]",
    ) -> "RequirementOwnershipRelation":
        """classify_file_ownership()'s exact DAG reasoning, generalized to
        any set of claimant subtask ids the CALLER already resolved (from
        Subtask.acceptance_criteria_ids or .relevant_global_invariant_ids -
        an AcceptanceCriterion/GlobalInvariant carries no file path to
        derive `owners` from directly, unlike classify_file_ownership's
        own planned_files scan).

        Differs from classify_file_ownership in exactly one place, for a
        real semantic reason: a file's FUTURE_ORDERED verdict requires
        ALL owners to be downstream (a file with even one upstream/current
        co-owner may already have real content NOW, the "validated
        sequential ownership chain" case that method's own docstring
        describes). A requirement instead defers as soon as ANY claimant
        is provably downstream of current - a real, not-yet-run LATER
        owner is proof the plan itself still schedules re-confirmation, so
        an earlier claim (even current's own) must not treat it as already
        settled. This is checked BEFORE the "current claims it" check for
        exactly that reason: a later real owner always outranks current's
        own claim, never the other way around."""
        owners = list(claimant_subtask_ids)
        if not owners:
            return RequirementOwnershipRelation.UNOWNED
        other_owners = [o for o in owners if o != current_subtask_id]
        if any(current_subtask_id in self._transitive_dependency_ids(o) for o in other_owners):
            return RequirementOwnershipRelation.FUTURE_ORDERED
        if current_subtask_id in owners:
            return RequirementOwnershipRelation.CURRENT
        current_deps = self._transitive_dependency_ids(current_subtask_id)
        if all(o in current_deps for o in owners):
            return RequirementOwnershipRelation.PAST_ORDERED
        if all(current_subtask_id in self._transitive_dependency_ids(o) for o in owners):
            return RequirementOwnershipRelation.FUTURE_ORDERED
        return RequirementOwnershipRelation.UNRELATED

    def content_hash(self) -> str:
        """Stable sha256 over the plan's full validated content - MA6.7's
        per-subtask checkpoint record's plan_hash field, and MA6.13's
        shadow-mode comparison, both key off this. Unlike
        kriya.control.state.ControlState.content_hash there are no
        timestamps to exclude: an EngineeringPlan is immutable and
        hash-addressed once validated (MA6 invariant 9), so ANY field
        change is meant to produce a different hash."""
        blob = json.dumps(self.model_dump(mode="json"), sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class GoalDecisionOption(BaseModel):
    """GOAL-CLARIFICATION-001: one model-suggested answer to an open goal decision (a suggestion, never a fact)."""

    id: str = ""
    label: str = ""


class GoalDecisionClassification(str, Enum):
    RESOLVED = "RESOLVED"
    REQUIRED = "REQUIRED"
    OPTIONAL = "OPTIONAL"


class GoalDecision(BaseModel):
    """GOAL-CLARIFICATION-001: one decision of the goal the Planner identified before decomposing it. A PROPOSAL: the workflow's own validation
    (kriya/workflow/goal_clarification.py) decides what is asked; nothing here is authority."""

    id: str = ""
    classification: GoalDecisionClassification
    goal_quote: str = ""
    question: str = ""
    why: str = ""
    requirement_ids: List[str] = Field(default_factory=list)
    options: List[GoalDecisionOption] = Field(default_factory=list)
    default: Optional[str] = None


class CorrectionDispositionStatus(str, Enum):
    APPLIED = "applied"
    NOT_APPLIED = "not_applied"


class CorrectionDisposition(BaseModel):
    """PLAN-CORRECTION-AUTHORITY-001: what the Planner reports it did with one of the person's plan corrections (PC<n>). A CLAIM, never evidence:
    kriya/workflow/goal_clarification.reconcile_plan_corrections checks it against the canonical previous and revised plans."""

    id: str
    status: CorrectionDispositionStatus
    unit_ids: List[str] = Field(default_factory=list)
    reason: str = ""


class PlannerStructuredOutput(BaseModel):
    """MA6.3 Stage A - the JSON block PlannerAgent (kriya/agents/agent.py)
    is asked to emit ALONGSIDE its existing prose plan, extracted by
    kriya.agents.contracts.parse_planner_structured_output(). Deliberately
    narrower than EngineeringPlan itself: plan_id (generated per run) and
    kind (already deterministically classified by EngineeringTriageService,
    kriya/workflow/triage.py - never re-asked of the model, the same
    "never asked of a model" discipline triage.py's own ImpactVector
    already follows) are supplied by the CALLER, via
    build_engineering_plan_from_planner_output() below, not requested
    here.

    Stage A only PARSES this - Kriya still executes off the existing prose
    plan path (MA6 spec section 40: "do not jump directly to Stage C with
    a local model"). A malformed or missing structured block must never
    break generation; every extraction failure degrades to "no structured
    plan available," identical to today's prose-only behavior - see
    parse_planner_structured_output's own contract."""

    subtasks: List[Subtask] = Field(default_factory=list)
    acceptance_criteria: List[AcceptanceCriterion] = Field(default_factory=list)
    extension_points: List[str] = Field(default_factory=list)
    refactor_baseline: Optional[str] = None
    global_invariants: List[GlobalInvariant] = Field(default_factory=list)
    # Correctness Continuity Part C (PRV-06, 2026-08-29) - see
    # IntegrationRelationship's own docstring. Optional; a Planner response
    # that omits it (every one that predates this field) degrades to "no
    # asserted cross-subtask relationship," identical to today's behavior.
    integration_relationships: List[IntegrationRelationship] = Field(default_factory=list)
    # GOAL-CLARIFICATION-001: the goal's open decisions, identified in the SAME response (no extra model call). Written first on the wire so
    # the model settles the goal before decomposing it; an empty list for a clear goal. Read by goal_clarification.assess_goal_understanding.
    goal_understanding: List[GoalDecision] = Field(default_factory=list)
    # PLAN-CORRECTION-AUTHORITY-001: one claim per plan correction the request lists ([] when it lists none - the normal case). Written last, after
    # the plan it describes. Not part of EngineeringPlan (its content hash is unchanged) and never a reason to refuse a plan: a malformed entry is
    # dropped here, and an unreported correction is shown to the person as unresolved.
    correction_dispositions: List[CorrectionDisposition] = Field(default_factory=list)

    @field_validator("correction_dispositions", mode="before")
    @classmethod
    def _keep_well_formed_dispositions(cls, values: Any) -> List[Any]:
        if not isinstance(values, list):
            return []
        statuses = {s.value for s in CorrectionDispositionStatus}
        return [v for v in values if isinstance(v, dict) and isinstance(v.get("id"), str) and v.get("status") in statuses
                and isinstance(v.get("unit_ids", []), list) and all(isinstance(u, str) for u in v.get("unit_ids", []))
                and isinstance(v.get("reason", ""), str)]


# PLANNER-WIRE-SCHEMA-ORDER-001 (owner ruling 2026-11-18): the ONE canonical ordered shape of the authoritative Planner's answer. Both the wire schema
# (``planner_output_json_schema``) and the prompt's example objects (``render_planner_example``) take their key order from this table; neither states an order of its own.
#
# MEASURED (primary production pin, native runtime; Stage B run 20261118T102702-eb370f85 and ~/kriya-stage-b/planner-fix/order_rule_probe_run1.json): a decoder that
# enforces a schema writes an object's REQUIRED keys first, in declared order, then its optional keys in declared order, and an optional key it has passed can never be
# written afterwards. The schema generated from the model classes declared ``subtasks`` before ``global_invariants`` and required neither, so a model that began with
# ``global_invariants`` (the prompt's own example does) could no longer write ``subtasks``: three schema-valid plans without a single subtask, no candidate.
#
# So, in every object: the required keys come first (the declared order is then the written order under either reading of "declared order"), and the order is the one
# the prompt's example shows. Every key of every object the Planner may write is listed; an unlisted or unknown key fails the schema build (a new model field is
# ordered here or nothing is sent).
PLANNER_CANONICAL_KEY_ORDER: Dict[str, Tuple[str, ...]] = {
    "PlannerStructuredOutput": (
        "goal_understanding", "global_invariants", "subtasks", "acceptance_criteria", "extension_points", "refactor_baseline",
        "integration_relationships", "correction_dispositions",
    ),
    "CorrectionDisposition": ("id", "status", "unit_ids", "reason"),
    "GoalDecision": ("classification", "id", "goal_quote", "question", "why", "requirement_ids", "options", "default"),
    "GoalDecisionOption": ("id", "label"),
    "GlobalInvariant": ("id", "statement"),
    "Subtask": (
        "id", "description", "execution_method", "execution_role", "tool_name", "tool_arguments", "depends_on", "planned_files", "provides", "requires",
        "relevant_global_invariant_ids", "verification", "acceptance_criteria_ids", "requirement_ids", "ownership_justification", "mutation_targets",
    ),
    "PlannedFile": ("path", "action", "reason", "environment_requirements", "requires_capabilities", "preserved_references"),
    "VerificationMethod": ("type", "description", "tool_name", "verifier_kind", "requires_runtime_execution"),
    "AcceptanceCriterion": ("id", "description", "method", "tool_name"),
    "IntegrationRelationship": (
        "id", "kind", "producer_subtask_ids", "consumer_subtask_ids", "relationship_statement", "participating_artifacts", "acceptance_condition", "alternatives",
        "selected_alternative",
    ),
    "MutationTarget": ("target_id", "file", "action", "requirement_ids"),
}

# Keys the WIRE requires although the parsing model gives them a default. Each one is already mandatory in the plan contract, independently of any decoder:
#   subtasks              - a plan without a subtask is no plan (EngineeringPlan._non_empty_subtasks; STRUCTURED_PLAN_EMPTY);
#   global_invariants     - every authoritative validation requires them (validate_plan(require_semantic_contracts=True) -> PLAN_GLOBAL_INVARIANTS_MISSING), and
#                           only the authoritative Planner is sent this schema;
#   producer/consumer ids - IntegrationRelationship._non_empty_ids refuses an empty list of either.
# The parsing model itself is unchanged (the prose Planner's "a missing block degrades" contract stays), and the parser and plan validators still judge every answer.
PLANNER_WIRE_REQUIRED: Dict[str, Tuple[str, ...]] = {
    "PlannerStructuredOutput": ("goal_understanding", "global_invariants", "subtasks"),
    "IntegrationRelationship": ("producer_subtask_ids", "consumer_subtask_ids"),
}


class PlannerWireShapeError(ValueError):
    """The canonical ordered shape and the model classes disagree; nothing is sent or rendered from a shape that is not exactly the model's."""


def _wire_object(name: str, generated: Dict[str, Any]) -> Dict[str, Any]:
    """One object of the generated schema, its keys re-declared in canonical order and its required keys first."""
    order = PLANNER_CANONICAL_KEY_ORDER.get(name)
    properties = generated["properties"]
    if order is None or len(set(order)) != len(order) or set(order) != set(properties):
        raise PlannerWireShapeError(
            f"planner wire shape: {name} declares keys {sorted(properties)} but the canonical order lists {sorted(order or ())}"
        )
    own_required = set(generated.get("required", ()))
    extra_required = set(PLANNER_WIRE_REQUIRED.get(name, ()))
    if not extra_required <= set(order):
        raise PlannerWireShapeError(f"planner wire shape: {name} requires unknown keys {sorted(extra_required - set(order))}")
    required = [key for key in order if key in own_required or key in extra_required]
    if list(order[:len(required)]) != required:
        raise PlannerWireShapeError(f"planner wire shape: {name} required keys {required} are not the first keys of its canonical order {list(order)}")
    wired = {key: value for key, value in generated.items() if key not in ("properties", "required")}
    wired["properties"] = {key: properties[key] for key in order}
    wired["required"] = required
    return wired


def planner_output_json_schema() -> Dict[str, Any]:
    """PLANNER-SCHEMA-CONSTRAINED-OUTPUT-001: the canonical JSON schema of the authoritative Planner's output - ``PlannerStructuredOutput``'s own, generated by the model
    class that validates the answer, never a second hand-written copy. The enforce Planner request sends it as the response schema to every candidate whose runtime
    constrains output at decode time, so a value outside a closed set (MEASURED, Stage B run 20261118T085918-19ebb3f8: ``execution_method: "verification"`` three
    times, twice after the exact validation error was fed back) cannot be produced at all. It is a necessary condition only: ``parse_planner_structured_output`` and
    the plan validators still judge every answer.

    PLANNER-WIRE-SCHEMA-ORDER-001: every type, enum and constraint is the generated one; only each object's key ORDER (``PLANNER_CANONICAL_KEY_ORDER``) and the
    contract-mandatory keys the parsing model defaults (``PLANNER_WIRE_REQUIRED``) are set here. Raises ``PlannerWireShapeError`` when the canonical shape does not
    cover the model exactly."""
    generated = PlannerStructuredOutput.model_json_schema()
    definitions = generated.get("$defs", {})
    unknown = sorted((set(PLANNER_CANONICAL_KEY_ORDER) | set(PLANNER_WIRE_REQUIRED)) - set(definitions) - {generated["title"]})
    if unknown:
        raise PlannerWireShapeError(f"planner wire shape: the canonical order names objects the model does not have: {unknown}")
    schema = _wire_object(generated["title"], {key: value for key, value in generated.items() if key != "$defs"})
    schema["$defs"] = {
        name: _wire_object(name, definition) if "properties" in definition else definition
        for name, definition in definitions.items()
    }
    return schema


def _referenced_object(property_schema: Any, definitions: Dict[str, Any]) -> Optional[str]:
    """The name of the object type a property holds (directly, as list items, or as one arm of a union), or None for a scalar/enum/free-form value."""
    if not isinstance(property_schema, dict):
        return None
    reference = property_schema.get("$ref")
    if isinstance(reference, str):
        name = reference.rsplit("/", 1)[-1]
        return name if "properties" in definitions.get(name, {}) else None
    for nested in [property_schema.get("items"), *(property_schema.get("anyOf") or [])]:
        name = _referenced_object(nested, definitions)
        if name is not None:
            return name
    return None


def order_planner_object(object_name: str, value: Dict[str, Any]) -> Dict[str, Any]:
    """``value`` (one Planner object, possibly partial, keys in any order) with its keys, and those of every object nested in it, in the canonical order. A key the
    object type does not have raises ``PlannerWireShapeError``."""
    schema = planner_output_json_schema()
    definitions = schema["$defs"]

    def ordered(name: str, item: Dict[str, Any]) -> Dict[str, Any]:
        properties = schema["properties"] if name == schema["title"] else definitions[name]["properties"]
        stray = sorted(set(item) - set(properties))
        if stray:
            raise PlannerWireShapeError(f"planner wire shape: {name} has no keys {stray}")
        result: Dict[str, Any] = {}
        for key in properties:
            if key not in item:
                continue
            child = _referenced_object(properties[key], definitions)
            current = item[key]
            if child is not None and isinstance(current, dict):
                current = ordered(child, current)
            elif child is not None and isinstance(current, list):
                current = [ordered(child, entry) if isinstance(entry, dict) else entry for entry in current]
            result[key] = current
        return result

    if object_name != schema["title"] and "properties" not in definitions.get(object_name, {}):
        raise PlannerWireShapeError(f"planner wire shape: no object named {object_name}")
    return ordered(object_name, value)


def render_planner_example(object_name: str, value: Dict[str, Any]) -> str:
    """The example text of one Planner object for a prompt: ``value``'s content, in the canonical key order - the order the wire schema lets it be written in."""
    return json.dumps(order_planner_object(object_name, value))


def build_engineering_plan_from_planner_output(
    output: PlannerStructuredOutput, *, plan_id: str, kind: ChangeKind
) -> Optional[EngineeringPlan]:
    """None (never raises) when output.subtasks is empty - EngineeringPlan
    requires at least one subtask; a Stage A response with zero subtasks
    (a model that only produced prose, or an empty/degenerate JSON block)
    simply has no structured plan to build yet, the same "degrade, don't
    break" contract as every extraction step in this pipeline. The result,
    even when non-None, is NOT execution-authorized - still must pass
    through plan_validation.validate_plan() (MA6.2) before anything acts
    on it, same as any other EngineeringPlan."""
    if not output.subtasks:
        return None
    return EngineeringPlan(
        plan_id=plan_id, kind=kind, subtasks=output.subtasks,
        acceptance_criteria=output.acceptance_criteria, extension_points=output.extension_points,
        refactor_baseline=output.refactor_baseline, global_invariants=output.global_invariants,
        integration_relationships=output.integration_relationships,
    )
