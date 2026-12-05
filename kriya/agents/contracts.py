"""Structured-output contracts for agent stages whose result is consumed
programmatically downstream, not just read as prose by a human/the Reviewer.
Deliberately narrow: only fields something else actually parses belong here -
free-text rationale/design reasoning stays plain text in the agent's own
response and is never forced through a schema.

First contract, shared by two call sites: a validated list of file paths.
ArchitectAgent.run_with_file_list() uses it for the design's authoritative
file list - the one part of a design IncompleteGenerationError's completeness
check and the Developer's upfront "required files" prompt block both depend
on being accurate, previously recovered by extract_expected_files() (a
blanket regex over the ENTIRE design's prose matching any "word.ext"-shaped
token, with no way to distinguish a real requirement from an incidental
mention like "similar to Foo.java elsewhere in the codebase"). Generalized
2026-08-07 to DeveloperAgent.run_generation()'s own Step 1 (the "which files
do I need to write" query, structurally the identical problem - previously
_extract_json_value()+_normalize_file_entries()'s hand-rolled parsing, no
schema at all) - see kriya/workflow/workflow.py and kriya/agents/agent.py for
both call sites' own older, heuristic fallbacks, kept as this module's
fallback of last resort in each, not removed, since local models don't get
schema-constrained decoding from LLMClient today (kriya/core/llm.py's
json_mode only guarantees SOME valid JSON, not any particular shape) and a
malformed response must degrade, never crash the run.
"""
import json
import logging
import os
import re
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field, ValidationError, field_validator

from kriya.policy.risk import ChangeKind
from kriya.workflow.plan_schema import BUILTIN_QUALITY_GATE_VERIFIERS, PlannerStructuredOutput

logger = logging.getLogger(__name__)


# Authority-isolation fix (PRV-11, 2026-08-30): a live incident proved a
# Planner subtask description ("add a displayName field") can get flattened,
# by kriya/workflow/workflow_controller.py::build_subtask_goal_text(), into
# the SAME single string SpecComplianceAgent (kriya/agents/agent.py) judges
# literal-requirement compliance against - so a Planner's own IMPLEMENTATION
# word choice ("field" vs "method") got enforced as if the ORIGINAL user
# goal had mandated it, and that specific over-commitment then collided with
# a real Java language constraint (a record cannot declare extra instance
# fields). The conflict was manufactured inside Kriya, between two of its
# own components - not a genuine requirement/architecture conflict.
#
# These two literal header strings are the ONLY contract between the
# PRODUCER (build_subtask_goal_text, which emits them when it has a real
# top-level grounding_goal to separate out) and the CONSUMER
# (SpecComplianceAgent.system_prompt, which looks for them to decide what
# counts as authoritative vs. Planner-chosen strategy) - defined once, here,
# specifically so the two can never drift apart the way two independently
# hand-typed literals would. Absence of both headers (the ordinary,
# non-bounded single-shot pipeline, where there is no separate Planner-
# authored subtask text to isolate from) means the ENTIRE goal text stays
# authoritative, exactly as it always has - this is additive, not a
# behavior change for that path.
# The ONE statement of how a plan represents a dependency that is not produced by another planned subtask. Defined once; every independently generated Planner contract
# (the structured Planner system prompt, its user-message protocol and the Planner agent's own system prompt) includes this exact sentence. Deliberately generic: no technology,
# language or package manager is named.
ENVIRONMENT_DEPENDENCY_RULE = (
    "A library, package, runtime or tool that the project or execution environment supplies, rather than another planned subtask, is an environment dependency: "
    "declare it in planned_files[].environment_requirements, not in requires_capabilities or in subtask requires/provides."
)

# The ONE statement of the global-invariant projection the plan validator enforces (plan_validation.py: SUBTASK_GLOBAL_INVARIANTS_MISSING). Defined once; every independently generated
# Planner contract (the structured Planner system prompt, its user-message protocol and the Planner agent's own system prompt) includes this exact sentence. Before it existed the
# validator rejected a plan the contract had never told the Planner how to write. Deliberately generic: no technology, language, scenario or goal text is named.
GLOBAL_INVARIANT_PROJECTION_RULE = (
    "In a plan with more than one subtask, every subtask must list at least one declared global invariant id in relevant_global_invariant_ids; an empty list is rejected. "
    "Give each subtask the declared id(s) whose statement actually constrains what it builds; if none of the declared invariants constrains a stage, declare the constraint "
    "the original request states that does (a language or runtime level, a required format, packaging, resource handling or exit behavior, for example) and reference it - "
    "never invent a constraint the request does not state."
)

# The ONE statement of which tools a planned TOOL step may name (S18 governance: only the plannable catalogue, never a
# merely registered tool; S18b OI-138). Defined once; the Planner agent's own system prompt and the enforce planning
# request (S18d, OI-149) both include it; it names no tool, so it can never teach one a planned step cannot run.
PLANNED_TOOL_CATALOGUE_RULE = "only the tools listed there can run as a planned step"

AUTHORITATIVE_GOAL_SECTION_HEADER = "=== Authoritative Goal ==="
PLANNED_IMPLEMENTATION_SECTION_HEADER = "=== Planned Implementation Strategy ==="


# Repository-precedent reuse guidance (VAL-001 G1 follow-up, 2026-09-19):
# strategy guidance only, model-independent, deliberately never naming any
# specific repository, language construct, or helper - three independent
# generations across two models (this session's own G1 diagnostic
# experiment) each reinvented a bespoke fix for the same structural problem
# a nearby, already-correct repository helper already solved, and each
# reinvention introduced its own distinct defect the existing helper did
# not have. Shared by DeveloperAgent.system_prompt (kriya/agents/agent.py)
# and DEV-INV-001's own investigation-loop system prompts (kriya/workflow/
# investigation.py) - defined once here so the two can never drift apart,
# the same reason AUTHORITATIVE_GOAL_SECTION_HEADER above is shared rather
# than duplicated. Deliberately does NOT force a search for every response
# (a trivial or genuinely novel change has no precedent to find) and grants
# no new read/write authority or investigation verb of its own - it only
# shapes how existing, already-governed capabilities (reading the current
# file/module, or an existing DEV-INV-001 investigation verb) are used.
REPOSITORY_PRECEDENT_REUSE_GUIDANCE = (
    "Before writing new parsing, normalization, conversion, lookup, validation, protocol, or "
    "resolution logic, check whether this file or module already contains an existing "
    "implementation of the same structural operation. Prefer reusing a proven, existing "
    "repository mechanism when one is semantically appropriate, rather than reimplementing it "
    "from scratch. Only write new logic when no suitable existing pattern applies."
)


class FileList(BaseModel):
    """A validated list of workspace-relative file paths - the authoritative
    set of files a design calls for (ArchitectAgent), or the set a Developer
    completion says it needs to create/modify (DeveloperAgent's Step 1)."""

    files: List[str]

    @field_validator("files")
    @classmethod
    def _non_empty(cls, v: List[str]) -> List[str]:
        if not v:
            raise ValueError("files list must not be empty - a generation run always touches at least one file")
        return v

    @field_validator("files")
    @classmethod
    def _sane_workspace_relative_paths(cls, v: List[str]) -> List[str]:
        cleaned = []
        for raw in v:
            path = (raw or "").strip()
            if not path:
                raise ValueError("file path must not be blank")
            if _absolute_path(path):
                raise ValueError(f"file path must be workspace-relative, not absolute: {path!r}")
            if _traverses_upward(path):
                raise ValueError(f"file path must not contain '..' path-traversal segments: {path!r}")
            cleaned.append(path)
        return cleaned


def _absolute_path(path: str) -> bool:
    return bool(path.startswith("/") or path.startswith("\\") or re.match(r"^[A-Za-z]:[\\/]", path))


def _traverses_upward(path: str) -> bool:
    return ".." in path.replace("\\", "/").split("/")


def escapes_workspace(path: str) -> bool:
    """The one containment rule a file-list entry is held to: an absolute path
    or a '..' segment would leave the workspace (FileList refuses it; the
    Architect path drops and records it - ARCHITECT-FILE-LIST-ESCAPE-FALLBACK-001)."""
    stripped = (path or "").strip()
    return bool(stripped) and (_absolute_path(stripped) or _traverses_upward(stripped))


class FileListPartition:
    """A {"files": [...]} block split by workspace containment.

    ``files``: the validated, normalized in-workspace entries (None when the
    block is absent or malformed, or when nothing in-workspace remains);
    ``escaping``: the entries ``escapes_workspace`` rejects, in order;
    ``error``: why ``files`` is None."""

    __slots__ = ("files", "escaping", "error")

    def __init__(self, files: Optional[List[str]], escaping: Tuple[str, ...], error: Optional[str]) -> None:
        self.files = files
        self.escaping = escaping
        self.error = error


def partition_file_list_escapes(text: str) -> FileListPartition:
    """ARCHITECT-FILE-LIST-ESCAPE-FALLBACK-001: the Architect's file list with
    its escaping entries separated out instead of failing the whole block, so
    the caller can keep the in-workspace entries (and record the rejected
    ones) rather than fall back to prose extraction, which re-derives an
    escaping entry's in-workspace basename. The remaining entries are held to
    the same FileList validation and normalization as parse_file_list."""
    parsed, error = _file_list_block(text)
    if parsed is None:
        return FileListPartition(None, (), error)
    raw = parsed.get("files") if isinstance(parsed, dict) else None
    if not isinstance(raw, list):
        return FileListPartition(None, (), "file-list JSON block failed schema validation: files must be a list")
    escaping = tuple(entry for entry in raw if isinstance(entry, str) and escapes_workspace(entry))
    kept = [entry for entry in raw if not (isinstance(entry, str) and escapes_workspace(entry))]
    if not kept:
        return FileListPartition(None, escaping, "every file-list entry escapes the workspace" if escaping
                                 else "files list must not be empty")
    try:
        files = FileList.model_validate({**parsed, "files": kept}).files
    except ValidationError as e:
        return FileListPartition(None, escaping, f"file-list JSON block failed schema validation: {e}")
    return FileListPartition(_normalize_file_list_paths(files), escaping, None)


def _file_list_block(text: str) -> Tuple[Optional[Any], Optional[str]]:
    """The last {"files": [...]} JSON block of ``text``, parsed (not validated)."""
    if not text or not text.strip():
        return None, "text is empty"
    candidates = _FENCED_JSON_BLOCK.findall(text) or _BARE_FILES_OBJECT.findall(text)
    if not candidates:
        return None, "no JSON file-list block found in the text"
    # Last block wins - see the illustrative-snippet-before-the-real-list case above.
    try:
        return json.loads(candidates[-1]), None
    except json.JSONDecodeError as e:
        return None, f"file-list JSON block did not parse: {e}"


# Takes the LAST fenced ```json ... ``` (or bare ```...```) block in the text
# specifically - a design occasionally includes a smaller illustrative JSON
# snippet earlier (e.g. a sample config payload) before the real file-list
# block, which is always meant to be the final thing in the response per
# ArchitectAgent's own system prompt.
_FENCED_JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
# Last-resort match for a response that emits the JSON object without ever
# wrapping it in a fence at all (DeveloperAgent's Step 1 is asked to return
# exactly this shape, no fence) - anchored on the "files" key specifically so
# it doesn't accidentally grab an unrelated brace-delimited snippet.
_BARE_FILES_OBJECT = re.compile(r'\{[^{}]*"files"\s*:\s*\[[^\]]*\][^{}]*\}', re.DOTALL)


# Deliberately scoped to .java ONLY, not every compiled/interpreted source
# extension - Maven/Gradle's src/main/java/ is a rigid, essentially
# universal single-source-root convention that real Java projects don't
# deviate from for main-scope source, which is the whole premise
# _normalize_file_list_paths below relies on. Python/Ruby do NOT have an
# equivalent rigid convention - a root-level entrypoint script alongside a
# lib/package subdirectory (e.g. "cli.py" + "tasks/store.py") is completely
# idiomatic, not a bug, so inferring a shared directory for those languages
# would be a real, harmful false positive. Confirmed as a real, caught-
# before-shipping false positive while testing this fix: an early ".py"-
# inclusive version wrongly rewrote exactly that shape in an EXISTING test
# fixture (test_ignores_trailing_chatty_prose_after_the_json_block) from
# "cli.py" to "tasks/cli.py" - a legitimate root-level script, not a
# mistake. A second false positive, also caught before shipping: grouping by
# raw extension alone (not source-vs-config) "corrected" a real incident's
# own "pom.xml" (correctly bare - pom.xml is always project-root) into
# "src/main/resources/pom.xml", purely because it shares the ".xml"
# extension with an unrelated "ignite-config.xml" resource file in the same
# list - config/resource extensions are excluded for the same reason.
_SOURCE_EXTENSIONS = {".java"}


def _normalize_file_list_paths(files: List[str]) -> List[str]:
    """Corrects a single bare-basename SOURCE-code entry (no directory
    component) sitting among otherwise-consistently-pathed source siblings
    of the same extension in the same file list - found live, 2026-08-16
    (ignite_qpid_person, run b-8): the Architect's own JSON file list was
    '{"files": ["pom.xml", "src/main/java/Person.java", ...,
    "PersonApp.java"]}' - every OTHER file correctly pathed, but the
    entrypoint (the one file that actually matters most, since it's what
    pom.xml's exec plugin targets) came back bare. Nothing downstream ever
    re-checks a file list's own internal path consistency - FileList's
    validators only check per-path syntactic sanity (not blank, not
    absolute, no '..'), so this passed validation cleanly and was written
    literally as given: straight to the WORKSPACE ROOT, not
    src/main/java/PersonApp.java. Maven only ever compiles src/main/java/**,
    so the file was silently outside the build from attempt 1 onward -
    "Could not find or load main class PersonApp" recurred identically
    across 7 attempts and 2 models, including two DIAGNOSIS MISMATCH catches,
    because every attempt was retrying CONTENT at a path Maven structurally
    never looks at; no content-level fix could ever have resolved it.

    Deliberately narrow and conservative - only corrects when the inference
    is unambiguous: scoped to _SOURCE_EXTENSIONS only (see that constant's
    own comment for why - config/resource extensions are excluded entirely,
    not just handled cautiously). For each source extension appearing more
    than once in the list, if exactly one file of that extension has an
    empty directory component AND every OTHER file of that same extension
    shares the IDENTICAL non-empty directory, the bare file is rewritten
    into that shared directory. Any other shape (multiple bare files,
    siblings disagreeing on directory, only one source file total of that
    extension) is left untouched - there's no safe, ungrounded prefix to
    invent, and guessing wrong would be worse than leaving the original bare
    path for the existing IncompleteGenerationError/missing-file-recovery
    machinery to eventually surface as a distinct, correctly-attributed
    problem."""
    by_ext: dict = {}
    for f in files:
        ext = os.path.splitext(f)[1]
        if ext in _SOURCE_EXTENSIONS:
            by_ext.setdefault(ext, []).append(f)

    corrections = {}
    for group in by_ext.values():
        if len(group) < 2:
            continue
        bare = [f for f in group if not os.path.dirname(f)]
        if len(bare) != 1:
            continue
        dirs = {os.path.dirname(f) for f in group if f != bare[0]}
        if len(dirs) != 1:
            continue
        shared_dir = next(iter(dirs))
        if not shared_dir:
            continue
        corrections[bare[0]] = f"{shared_dir}/{bare[0]}"

    if not corrections:
        return files

    for original, corrected in corrections.items():
        logger.info(
            f"Architect/Developer file list: '{original}' had no directory component while its "
            f"'{os.path.splitext(original)[1]}' source siblings all agree on one - normalizing to "
            f"'{corrected}' (an unambiguous, evidence-backed correction, not a guess: see "
            "_normalize_file_list_paths's own docstring for the live incident this closes)."
        )
    return [corrections.get(f, f) for f in files]


class Milestone(BaseModel):
    """One vertical-slice step of a larger goal, produced by
    MilestonePlannerAgent (kriya/agents/agent.py) - see kriya/workflow/milestones.py
    for the orchestrator that consumes this. `goal` must describe a small,
    independently EXECUTABLE and VERIFIABLE slice of real behavior (never
    "write these classes"), and `success_criterion` is the plain-language
    checkable outcome that gets folded into that milestone's own goal text so
    the EXISTING, already-unconditional verification-contract mechanism
    (kriya/workflow/retry_prompts.py's VERIFICATION_CONTRACT_HEADER) fires for
    it with zero further code changes."""

    goal: str
    success_criterion: str
    depends_on_previous: bool = True

    @field_validator("goal", "success_criterion")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        if not (v or "").strip():
            raise ValueError("must not be blank")
        return v


class MilestoneList(BaseModel):
    """A validated, ordered decomposition of one goal into small milestones."""

    milestones: List[Milestone]

    @field_validator("milestones")
    @classmethod
    def _non_empty_and_bounded(cls, v: List[Milestone]) -> List[Milestone]:
        if not v:
            raise ValueError("milestones list must not be empty")
        # Conservative sanity cap, not evidence-based yet - a goal genuinely
        # needing more than 8 vertical slices is rare enough that hitting
        # this should surface as something for a human to look at, not
        # silently proceed. Revisit once a live run produces real data.
        if len(v) > 8:
            raise ValueError(
                f"{len(v)} milestones suggests over-slicing (by code structure, not "
                "behavior) rather than genuine complexity - re-slice into fewer, "
                "larger vertical-slice milestones"
            )
        return v


class MilestoneMode(str, Enum):
    """How a milestone relates to what earlier milestones already built - see
    kriya/workflow/milestone_validation.py (MA3.3+) for the semantics this
    drives: EXTENSION means "evolves the same application" (the existing,
    only mode Kriya has ever supported - `extends` names the milestone whose
    entrypoint/build file this one grows), COMPOSITION means "consumes a
    capability an earlier, not-necessarily-immediate-predecessor milestone
    provides" (`consumes` names capabilities, `depends_on` names the
    milestones that must run first). Neither mode implies a new physical
    build artifact by itself - see Milestone.provides/consumes below and the
    MA3 physical-topology-preservation rule this domain model exists to
    support, not yet enforced by this module."""

    EXTENSION = "extension"
    COMPOSITION = "composition"


class AcceptanceCriterion(BaseModel):
    """One structured, checkable outcome for a milestone - the MA3 successor
    to Milestone.success_criterion's single free-text string (kept below,
    unchanged, since MilestoneV2 is additive in MA3.1: nothing yet consumes
    this type). Deliberately minimal per the MA3 spec - no verification
    command/test file/tool/status/evidence fields; those belong to a future
    control-plane acceptance implementation (MA5+), not this domain model."""

    id: str
    description: str

    @field_validator("id", "description")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        if not (v or "").strip():
            raise ValueError("must not be blank")
        return v


class ProvidedCapability(BaseModel):
    """A named thing a milestone makes available to LATER milestones -
    `ProvidedCapability` rather than `ProvidedContract` because the formal
    ContractRegistry/contract lifecycle doesn't exist until MA5; this is
    planning/validation metadata a deterministic validator (MA3.3+) can check
    reachability for, not an enforced runtime contract."""

    name: str
    description: Optional[str] = None

    @field_validator("name")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        if not (v or "").strip():
            raise ValueError("must not be blank")
        return v


class MilestoneV2(BaseModel):
    """MA3 milestone schema: an explicit dependency DAG (`depends_on`) and
    extension/composition semantics (`mode`/`extends`/`provides`/`consumes`)
    in place of the v1 `Milestone` class's single `depends_on_previous: bool`
    linear-chain assumption above. Deliberately introduced ADDITIVELY in
    MA3.1: nothing constructs, parses, or consumes this type yet (that's
    MA3.2's legacy-normalization loader and MA3.6's planner-output wiring) -
    v1 `Milestone` remains the type every existing code path
    (MilestonePlannerAgent, milestones.py's orchestrator, `kriya
    plan-milestones`/`generate --from-milestones`) actually uses until then,
    unchanged, so this class alone carries zero runtime risk.

    `kind` defaults to ChangeKind.MILESTONE and is deliberately NOT wired to
    drive process depth here or anywhere else - see kriya/workflow/triage.py
    and kriya/workflow/process_profile.py's own guardrail (ProcessProfile is
    resolved from ExecutionWeight only, never from `kind`); an individual
    milestone's own work can still be an enhancement/refactor/task in shape
    without that changing how deep MA3 or MA2 must process it.

    `id` is planner-suggested but NOT trusted as authoritative identity by
    itself - MA3.2's normalization/canonicalization step is what guarantees
    uniqueness for anything downstream that indexes by id (list position is
    never identity, per the MA3 invariant)."""

    id: str
    name: Optional[str] = None
    kind: ChangeKind = ChangeKind.MILESTONE

    goal: str
    depends_on: List[str] = Field(default_factory=list)

    mode: Optional[MilestoneMode] = None
    provides: List[ProvidedCapability] = Field(default_factory=list)
    consumes: List[str] = Field(default_factory=list)

    extends: Optional[str] = None
    entrypoint: Optional[str] = None
    adds_dependencies: List[str] = Field(default_factory=list)

    acceptance: List[AcceptanceCriterion] = Field(default_factory=list)

    @field_validator("id", "goal")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        if not (v or "").strip():
            raise ValueError("must not be blank")
        return v


_FENCED_MILESTONES_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\"milestones\".*?\})\s*```", re.DOTALL)
# Deliberately greedy (`.*`, not `.*?`) unlike parse_file_list()'s analogous
# bare-object fallback (_BARE_FILES_OBJECT, which safely uses [^\]]* since a
# file PATH can never itself contain ']') - a milestone's goal/success_criterion
# is free text that legitimately can (a bracketed marker like the goal's own
# "[VERIFICATION] PASS" convention, an array-index reference, etc.). A
# non-greedy match stops at the FIRST ']'/'}' it finds anywhere in that free
# text, well before the real end of the JSON object - confirmed live via
# direct repro (a milestone goal mentioning "items[0]" truncated the match
# and broke json.loads). Greedy captures from the first '{' to the LAST '}'
# in the text instead, which is safe here because this pattern is only ever
# tried as a fallback when NO fenced block exists at all, so there is no
# other JSON-shaped content later in the response competing for the match.
_BARE_MILESTONES_OBJECT = re.compile(r'(\{.*"milestones"\s*:\s*\[.*\]\s*\})', re.DOTALL)


def parse_milestone_list(text: str) -> Tuple[Optional[List[Milestone]], Optional[str]]:
    """Extracts and validates a {"milestones": [...]} JSON block from a
    MilestonePlannerAgent completion - same last-fenced-JSON-block convention,
    same never-raises/(value, None)-or-(None, error) contract as
    parse_file_list() above, deliberately not shared code since the two
    regexes key off different JSON shapes ("files" vs "milestones") and a
    generic version would risk one accidentally matching the other's block in
    a response that (unexpectedly) contains both."""
    if not text or not text.strip():
        return None, "text is empty"

    candidates = _FENCED_MILESTONES_BLOCK.findall(text) or _BARE_MILESTONES_OBJECT.findall(text)
    if not candidates:
        return None, "no JSON milestones block found in the text"

    try:
        parsed = json.loads(candidates[-1])
    except json.JSONDecodeError as e:
        return None, f"milestones JSON block did not parse: {e}"

    try:
        milestones = MilestoneList.model_validate(parsed).milestones
    except ValidationError as e:
        return None, f"milestones JSON block failed schema validation: {e}"
    return milestones, None


class MilestoneListV2(BaseModel):
    """MA3.7's Schema v2 counterpart to MilestoneList above - same bounds,
    validated against MilestoneV2 instead of v1 Milestone. Kept as a SEPARATE
    model (not a Union/discriminated field on MilestoneList) so
    parse_milestone_list's own v1 contract - still needed to load OLD saved
    plan files (kriya/workflow/milestones.py's MilestoneRunState.from_dict) -
    stays byte-for-byte unchanged."""

    milestones: List[MilestoneV2]

    @field_validator("milestones")
    @classmethod
    def _non_empty_and_bounded(cls, v: List[MilestoneV2]) -> List[MilestoneV2]:
        if not v:
            raise ValueError("milestones list must not be empty")
        if len(v) > 8:
            raise ValueError(
                f"{len(v)} milestones suggests over-slicing (by code structure, not "
                "behavior) rather than genuine complexity - re-slice into fewer, "
                "larger vertical-slice milestones"
            )
        return v


def parse_milestone_list_v2(text: str) -> Tuple[Optional[List[MilestoneV2]], Optional[str]]:
    """v2 counterpart to parse_milestone_list() above - this is what
    MilestonePlannerAgent.run_with_milestone_list() actually calls now
    (MA3.7): the planner's live output is asked for and parsed as Schema v2
    directly, not v1-then-normalized. Reuses the SAME extraction regexes
    (_FENCED_MILESTONES_BLOCK/_BARE_MILESTONES_OBJECT) - they only key off
    the outer {"milestones": [...]} shape, identical in both schema
    versions - and only the inner pydantic validation model differs."""
    if not text or not text.strip():
        return None, "text is empty"

    candidates = _FENCED_MILESTONES_BLOCK.findall(text) or _BARE_MILESTONES_OBJECT.findall(text)
    if not candidates:
        return None, "no JSON milestones block found in the text"

    try:
        parsed = json.loads(candidates[-1])
    except json.JSONDecodeError as e:
        return None, f"milestones JSON block did not parse: {e}"

    try:
        milestones = MilestoneListV2.model_validate(parsed).milestones
    except ValidationError as e:
        return None, f"milestones JSON block failed schema validation: {e}"
    return milestones, None


def parse_file_list(text: str) -> Tuple[Optional[List[str]], Optional[str]]:
    """Extracts and validates a {"files": [...]} JSON block from a completion
    - a full Architect design (the file list is a trailing block inside a
    much larger prose response) or a Developer Step-1 response (asked to be
    exactly this shape, nothing else).

    Returns (files, None) on success or (None, error_message) on any failure
    - never raises, so callers can decide how to degrade (retry, fall back to
    a heuristic) without wrapping every call in a try/except for a
    json.JSONDecodeError or a pydantic ValidationError."""
    parsed, error = _file_list_block(text)
    if parsed is None:
        return None, error

    try:
        files = FileList.model_validate(parsed).files
    except ValidationError as e:
        return None, f"file-list JSON block failed schema validation: {e}"
    return _normalize_file_list_paths(files), None


def _heal_global_invariants_shape(parsed: Dict[str, Any]) -> None:
    """PRV-06 (2026-08-28) shape-only backward compat: a model that reverts
    to the pre-existing List[str] global_invariants shape (or a subtask
    that still emits the old relevant_global_invariants key) gets
    mechanically reshaped into GlobalInvariant's id/statement objects and
    Subtask.relevant_global_invariant_ids, the same "downgrade-safe
    reshaping, never a content fix" contract as this module's other
    self-heals. Sequential ids (gi1, gi2, ...) are assigned deterministically
    from list position - not a guess at meaning, just a stable label. A
    subtask string with no exact matching statement is left unresolved (not
    dropped) so it still fails the real UNKNOWN_GLOBAL_INVARIANT id lookup
    and enters ordinary repair, exactly like any other genuinely invalid
    reference - this only closes the shape gap, never the content gap.
    Mutates `parsed` in place."""
    raw_invariants = parsed.get("global_invariants")
    statement_to_id: Dict[str, str] = {}
    if isinstance(raw_invariants, list) and raw_invariants and all(
        isinstance(item, str) for item in raw_invariants
    ):
        healed_invariants = []
        for i, statement in enumerate(raw_invariants):
            gid = f"gi{i + 1}"
            statement_to_id[statement] = gid
            healed_invariants.append({"id": gid, "statement": statement})
        parsed["global_invariants"] = healed_invariants
    elif isinstance(raw_invariants, list):
        for item in raw_invariants:
            if (
                isinstance(item, dict)
                and isinstance(item.get("id"), str)
                and isinstance(item.get("statement"), str)
            ):
                statement_to_id[item["statement"]] = item["id"]

    for subtask in parsed.get("subtasks") or []:
        if not isinstance(subtask, dict) or "relevant_global_invariant_ids" in subtask:
            continue
        old_refs = subtask.pop("relevant_global_invariants", None)
        if isinstance(old_refs, list):
            subtask["relevant_global_invariant_ids"] = [
                statement_to_id.get(ref, ref) for ref in old_refs if isinstance(ref, str)
            ]


def _self_heal_structured_plan_dict(parsed: Any) -> Any:
    """MA7.8 fix (2026-08-24, real live-validation finding,
    protocol_encoder_java): self-heals a small, fixed set of MECHANICALLY
    UNAMBIGUOUS malformed shapes in the model's raw Stage A JSON output
    BEFORE pydantic validation, rather than letting one small tagging
    mistake invalidate the ENTIRE structured plan. Real live incident this
    specifically fixes: a subtask tagged execution_method="tool" with no
    tool_name (Subtask's own _execution_method_invariants correctly
    rejects this shape) - previously meant the whole Stage A output was
    discarded and enforce mode fell back to the legacy path for a plan
    that was otherwise entirely fine.

    Every correction here is a real, unambiguous DOWNGRADE or removal -
    never invents new information (never guesses a missing tool_name, a
    real dependency, or which files a subtask should touch). Downgrading
    an under-specified "tool" tag to "model" is always a SAFE
    reinterpretation (a MODEL subtask can always attempt real work; the
    alternative - guessing a tool_name - is exactly the kind of
    fabrication kriya/workflow/file_resolution.py's own entrypoint-
    grounding functions already refuse to do elsewhere in this codebase).
    Applied uniformly everywhere this same type/method + tool_name
    invariant appears in the schema (Subtask.execution_method,
    AcceptanceCriterion.method, VerificationMethod.type) - fixing only the
    one shape that happened to occur live would leave the identical bug
    pattern unfixed in its siblings.

    Extended 2026-09-06 (P2 production-validation runs 5 and 6, Planner-
    convergence audit) with two more MECHANICALLY UNAMBIGUOUS cases that
    consumed real repair budget for pure formatting noise:
    _heal_missing_execution_method (an omitted, not just mistagged,
    required field - two independently unambiguous shapes, see its own
    docstring) and _heal_test_method_alias (method="test", a stray THIRD
    value with no sane reading other than "tool"/tool_name="test"). Same
    non-negotiable bar as everything else here: canonicalize only when
    the object's own existing content already makes the intended value
    unambiguous - never fuzzy-match an unrelated typo, and never resolve
    a genuine contradiction (e.g. a conflicting tool_name already
    present) silently.

    Mutates and returns `parsed` in place; a non-dict/malformed shape is
    returned unchanged (model_validate below still catches whatever this
    can't fix, exactly as before - this is a best-effort pre-pass, not a
    replacement for real schema validation)."""
    if not isinstance(parsed, dict):
        return parsed

    _heal_global_invariants_shape(parsed)

    def _heal_tool_pair(obj: Dict[str, Any], kind_field: str, tool_value: str, other_value: str) -> None:
        if not isinstance(obj, dict):
            return
        if obj.get(kind_field) == tool_value and not obj.get("tool_name"):
            # A TOOL subtask can only be safely downgraded to MODEL when it
            # already carries an explicit non-empty write scope. A late
            # verification-only TOOL with no files must remain invalid and
            # enter authoritative plan repair; turning it into an unbounded
            # MODEL task recreates the exact live hardened-path failure this
            # guard exists to prevent. Verification/acceptance method pairs
            # have no planned_files concept and retain their safe downgrade
            # to judgment.
            if kind_field != "execution_method" or obj.get("planned_files"):
                obj[kind_field] = other_value
                obj.pop("tool_arguments", None)
        elif obj.get(kind_field) == other_value:
            obj.pop("tool_name", None)
            obj.pop("tool_arguments", None)

    def _heal_missing_execution_method(subtask: Dict[str, Any]) -> None:
        """Subtask.execution_method is a REQUIRED field with no schema
        default (plan_schema.py) - _heal_tool_pair above only fires when the
        field IS PRESENT and equals its tool_value; an OMITTED field matches
        neither of its branches and reaches pydantic as "Field required."
        Found live, P2 production-validation run 5 (2026-09-06,
        spring-ignite-demo): two repair attempts burned solely on this
        omission before any real semantic repair had a chance to run.

        Defaults to MODEL in two, and only two, genuinely unambiguous
        shapes - both require no subtask-level tool_name (TOOL always
        needs one; its presence with no execution_method is a real
        contradiction, never silently resolved either way, left for
        normal validation/repair which already has a targeted correction
        for exactly that shape):

        1. Non-empty planned_files - this already establishes an
           implementation subtask, the identical "planned_files already
           present" signal _heal_tool_pair itself already trusts for the
           analogous tool-with-no-name downgrade just above.
        2. execution_role=="verification" - Subtask's own model_validator
           (plan_schema.py) already REQUIRES a verification-role subtask
           to have zero planned_files and at least one concrete verifier,
           so empty planned_files here is the CORRECT, expected shape for
           this role, not evidence of an unbounded write the way it would
           be for an implementation-role subtask (deliberately NOT
           broadened to execution_role=="implementation" with empty
           planned_files - that shape is the real unbounded-write hazard
           MODEL_SUBTASK_MISSING_PLANNED_FILES exists to catch, and stays
           unresolved for real repair). An unknown/missing execution_role
           with empty planned_files is likewise left unresolved - only an
           EXPLICIT "verification" tag is trusted, never inferred from
           absence.

        Found live, P2 production-validation run 5 (2026-09-06,
        spring-ignite-demo, shape 1) and run 6 (2026-09-06, same repo,
        shape 2 - a verification-only subtask with planned_files=[] and a
        real tool_name="test" verifier one level down, but no subtask-
        level tool_name): repair attempts burned solely on this omission
        before any real semantic repair had a chance to run. Never
        invents planned_files, ownership, or a tool_name - only supplies
        the one missing enum value real content elsewhere in the same
        object already implies."""
        if not isinstance(subtask, dict):
            return
        if subtask.get("execution_method"):
            return
        if subtask.get("tool_name"):
            return
        if subtask.get("planned_files") or subtask.get("execution_role") == "verification":
            subtask["execution_method"] = "model"

    def _heal_test_method_alias(criterion: Dict[str, Any]) -> None:
        """AcceptanceCriterion.method="test" is not a valid
        VerificationMethodType member (only "tool"/"judgment" are), but has
        no other sane reading as a METHOD value - "test" can only ever mean
        "checked by running tests," a TOOL-kind check, never JUDGMENT.
        Found live, P2 production-validation run 5 (2026-09-06,
        spring-ignite-demo): three acceptance criteria used method="test"
        with no tool_name at all, failing schema validation and consuming a
        repair round before any real semantic repair had a chance to run.

        Canonicalizes to method="tool", tool_name="test" ONLY when
        tool_name is absent or already "test" - a genuinely DIFFERENT
        tool_name already present is a real, ambiguous contradiction (the
        model may have meant something else by "test") and must NOT be
        silently overwritten; it proceeds to normal schema-repair handling
        instead, exactly like any other unrecognized value (e.g. a typo
        such as "tets", which this deliberately does NOT touch - fuzzy
        correction is explicitly out of scope)."""
        if not isinstance(criterion, dict):
            return
        if criterion.get("method") != "test":
            return
        existing_tool_name = criterion.get("tool_name")
        if existing_tool_name and existing_tool_name != "test":
            return
        criterion["method"] = "tool"
        criterion["tool_name"] = "test"

    def _heal_stale_tool_name_on_runtime_verification(verification: Dict[str, Any]) -> None:
        """A verification entry occasionally carries a build-tool tool_name
        (compile/test/tests/regression/quality_gates) copy-pasted from a
        sibling entry, while its OWN verifier_kind/requires_runtime_execution
        already unambiguously and consistently describe a RUNTIME check
        instead - found live, PRV-06 rerun (2026-08-28): the last subtask's
        verification kept tool_name="compile" ("tool_name=compile requires
        verifier_kind=compile") while its own verifier_kind=
        "application_runtime" and requires_runtime_execution=true both
        already agreed with its own description ("Execute the application...
        check console output") - only tool_name was the stale, inconsistent
        field, byte-identical and non-convergent across all 3 bounded repair
        attempts. type=tool REQUIRES a tool_name (VerificationMethod's own
        _tool_name_matches_type), so the only safe reshape when the
        explicitly-stated verifier_kind disagrees with what tool_name
        implies is judgment/no-tool - never invents new information
        (verifier_kind and requires_runtime_execution are kept exactly as
        the model already stated them; only the inconsistent type/tool_name
        pairing is corrected to match what the OTHER two fields already
        agree on). Deliberately narrow: only fires when the EXPLICIT
        verifier_kind is itself runtime-shaped (application_runtime/
        command) - a compile-vs-test tool_name/verifier_kind mismatch (both
        build-time, genuinely ambiguous which one is the mistake) is left
        for real validation/repair, not silently reinterpreted here."""
        if not isinstance(verification, dict) or verification.get("type") != "tool":
            return
        if verification.get("tool_name") not in BUILTIN_QUALITY_GATE_VERIFIERS:
            return
        if verification.get("verifier_kind") in ("application_runtime", "command"):
            verification["type"] = "judgment"
            verification.pop("tool_name", None)
            verification.pop("tool_arguments", None)

    for subtask in parsed.get("subtasks") or []:
        if not isinstance(subtask, dict):
            continue
        _heal_missing_execution_method(subtask)
        _heal_tool_pair(subtask, "execution_method", "tool", "model")

        subtask_id = subtask.get("id")
        depends_on = subtask.get("depends_on")
        if isinstance(depends_on, list):
            deduped = list(dict.fromkeys(d for d in depends_on if d != subtask_id))
            if deduped != depends_on:
                subtask["depends_on"] = deduped

        for verification in subtask.get("verification") or []:
            _heal_stale_tool_name_on_runtime_verification(verification)
            _heal_tool_pair(verification, "type", "tool", "judgment")

    for criterion in parsed.get("acceptance_criteria") or []:
        _heal_test_method_alias(criterion)
        _heal_tool_pair(criterion, "method", "tool", "judgment")

    return parsed


def parse_planner_structured_output(text: str) -> Tuple[Optional[PlannerStructuredOutput], Optional[str]]:
    """MA6.3 Stage A extraction for PlannerAgent structured-plan JSON.
    Accepts the legacy trailing fenced block and authoritative mode's raw JSON
    object (kriya/workflow/plan_schema.py::PlannerStructuredOutput). Mirrors
    parse_file_list's own contract exactly - never raises, returns
    (None, reason) on any failure so a caller degrades cleanly to "keep
    using the prose plan as-is," identical to every other extraction step
    in this module. Stage A callers are expected to only LOG/telemetry
    this result, never branch execution on it - see this module's own
    docstring on PlannerStructuredOutput for why.

    MA7.8 fix: _self_heal_structured_plan_dict runs BEFORE validation -
    see that function's own docstring for exactly what it corrects and
    why every correction is safe (never guesses new information)."""
    if not text or not text.strip():
        return None, "text is empty"

    candidates = _FENCED_JSON_BLOCK.findall(text)
    candidate = candidates[-1] if candidates else text.strip()
    if not candidates and not (candidate.startswith("{") and candidate.endswith("}")):
        return None, "no complete structured plan JSON object found in the text"

    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as e:
        return None, f"structured plan JSON object did not parse: {e}"

    parsed = _self_heal_structured_plan_dict(parsed)

    try:
        output = PlannerStructuredOutput.model_validate(parsed)
    except ValidationError as e:
        return None, f"structured plan JSON block failed schema validation: {e}"
    return output, None


# OWNER-RECOVERY-PERMITTED-SCOPE-001 (owner ruling 3): the typed outcome of a per-file Developer request that is not dispatched because it
# is byte-identical to one an earlier attempt already sent. Lives here (not in kriya.agents.agent) so the workflow catches it without
# importing the agent module (ARCH-IMPORT-REGRESSION-1ECBE4A-001).
REPAIR_REQUEST_UNCHANGED = "REPAIR_REQUEST_UNCHANGED"


class UnchangedRepairRequestError(Exception):
    """OWNER-RECOVERY-PERMITTED-SCOPE-001 (owner ruling 3; D live-4 MEASURED: attempts 2-4 of the s6 recovery sent byte-identical
    requests): this file's request would be byte-identical - system prompt, user prompt, model and temperature - to the one an earlier
    attempt of this invocation already sent for it. It is not dispatched; the caller records the typed REPAIR_REQUEST_UNCHANGED outcome."""

    def __init__(self, filepath: str, digest: str) -> None:
        super().__init__(f"{REPAIR_REQUEST_UNCHANGED}: the request for '{filepath}' is identical to the one an earlier attempt already sent "
                         f"(sha256:{digest[:16]}); nothing new can be learned from sending it again - not sent")
        self.filepath, self.digest = filepath, digest
