import hashlib
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import yaml
from pydantic import BaseModel, Field

from kriya.analyzer.analyzer import RepositoryModel
from kriya.config.environment import child_environment
from kriya.platform import git_argv, git_environment
from kriya.platform.filesystem_semantics import PathRelation, path_relation
from kriya.repository.atomic_write import atomic_write_file
from kriya.repository.git import RepositoryContentFilterRefused, refuse_repository_content_filters
from kriya.skills.authority import (
    SKILL_WRITE_EXPLICIT_ROOT_OPERATOR_ONLY,
    SKILL_WRITE_PATH_UNCLASSIFIED,
    SKILL_WRITE_RUN_TRANSACTION_UNAVAILABLE,
    SKILL_WRITE_SHIPPED_READ_ONLY,
    SkillPathClass,
    is_shipped_skill,
)
from kriya.skills.run_shadow import RunShadow, inside_bound_repository, is_shadow_path
from kriya.skills.run_shadow import (
    RunShadowRefused as RunShadowRefused,  # re-export: the skills package's public contract for the typed shadow refusal
)

logger = logging.getLogger(__name__)

def get_global_skills_dir() -> str:
    """Kriya's own shared, global skill library directory (the install's own
    skills/ folder) - not any project-local skills override."""
    kriya_install_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    return os.path.join(kriya_install_dir, "skills")

class SkillWriteRefused(RuntimeError):
    """A skill write the Skills owner refuses (C-04): ``reason_code`` is one of `kriya.skills.authority.SKILL_WRITE_REASON_CODES`."""

    def __init__(self, message: str, reason_code: str = SKILL_WRITE_SHIPPED_READ_ONLY) -> None:
        super().__init__(message)
        self.reason_code = reason_code


def is_accidental_shared_skills_write(skills_dir: str, workspace_path: str) -> bool:
    """True when a write to skills_dir is about to land in Kriya's own shared/global
    install directory for a workspace that ISN'T the Kriya install itself - the
    signature of a project's own kriya.yaml not overriding paths.skills, silently
    falling back to the packaged default (which resolves relative paths against the
    Kriya install directory, not the project's own directory - see
    config.py::load_config's default-config resolution). Confirmed live, repeatedly
    (the same incident independently hit at least 4 times across this project's
    history, including once during this very validation pass, by someone who had
    the exact warning in memory) - unrelated scratch/test project content silently
    written into the shared skill library every other real project inherits from.
    Deliberately conservative: only flags the EXACT shared install path, and only
    when workspace_path is clearly a different directory (not Kriya's own repo,
    where writing to its own skills/ is completely normal)."""
    try:
        resolved_skills_dir = os.path.abspath(skills_dir)
        global_skills_dir = get_global_skills_dir()
        kriya_install_dir = os.path.dirname(global_skills_dir)
        resolved_workspace = os.path.abspath(workspace_path)
        return (
            resolved_skills_dir == global_skills_dir
            and path_relation(kriya_install_dir, resolved_workspace) is not PathRelation.WITHIN
        )
    except Exception:
        return False

def is_accidental_shared_skill_write(skill_source_path: str, workspace_path: str) -> bool:
    """MA7.4 - the actual root-cause predicate behind [[kriya_backlog_and_lessons]]'s
    durable lesson #4 (recurred 4 times: 67e34b6, a2eb184, fc1c603, and this
    session's b8a56ab, all independently). is_accidental_shared_skills_write()
    above catches a DIFFERENT, narrower case (a project's OWN new-skill/
    auto-bootstrap writes landing in the shared dir because paths.skills was
    never overridden) - every real incident was something else: a project
    with perfectly correctly configured paths.skills still loaded a GLOBAL
    skill (skills.load_global/load_cwd not set to false) that happened to
    match an unrelated goal, and SkillEngine.mark_verified() wrote real
    verification data back to that skill's OWN source_path - which, for a
    genuinely global skill, correctly IS the shared install directory. The
    bug was never "where does this project write its own skills," it's
    "should THIS run be allowed to overwrite a skill's real, shared,
    cross-project verification record at all." True whenever skill_source_path
    resolves inside Kriya's own shared install skills/ directory (not just
    equal to it - a skill's source_path is a SUBdirectory, e.g. skills/auto-core)
    and workspace_path isn't the Kriya install itself - the one workspace
    where writing to its own skills/ is completely normal."""
    try:
        resolved_source = os.path.abspath(skill_source_path)
        global_skills_dir = get_global_skills_dir()
        kriya_install_dir = os.path.dirname(global_skills_dir)
        resolved_workspace = os.path.abspath(workspace_path)
        inside_global = path_relation(global_skills_dir, resolved_source) is PathRelation.WITHIN
        return inside_global and path_relation(kriya_install_dir, resolved_workspace) is not PathRelation.WITHIN
    except Exception:
        return False


def git_commit_if_tracked(path: str, message: str) -> bool:
    """Best-effort commit of a skill-file change, scoped to `path`, if it lives inside a
    git work tree. Gives skill content a structured undo/audit trail (git log/revert)
    instead of relying on the user to notice and manually fix a bad extraction or
    promotion. Never raises - this is a nice-to-have, not a correctness requirement,
    and most skill directories won't be their own git repo.

    Returns False only when the path IS inside a git work tree and the change was NOT committed (`git add` or `git commit`
    failed for a reason other than "nothing to commit", or a repository content filter refused the commit): the file is then
    written but the repository holds an uncommitted change. True otherwise (committed, nothing to commit, or no work tree).
    A caller that reports a durable result uses it so that failure is not lost; the others may ignore it."""
    directory = path if os.path.isdir(path) else os.path.dirname(path)
    return _commit_in_work_tree(directory, path, None, message)


def git_commit_paths(directory: str, paths: List[str], message: str) -> bool:
    """`git_commit_if_tracked` for an exact set of paths (the run-local skills flush): stages and commits ONLY ``paths`` -
    a deletion included - whatever else the index or the tree holds. Same contract: never raises; False only when inside a
    work tree and not committed."""
    return _commit_in_work_tree(directory, directory, list(paths), message)


def _commit_in_work_tree(directory: str, path: str, only: Optional[List[str]], message: str) -> bool:
    """The one commit funnel: ``only`` None commits `path` (and whatever else is staged), a list stages and commits exactly those paths."""
    if is_shadow_path(path):
        return True         # a run-local copy is not repository content: nothing to commit, whatever work tree holds the state directory
    try:
        check = subprocess.run(
            git_argv(["git", "rev-parse", "--is-inside-work-tree"]),
            cwd=directory, capture_output=True, text=True, env=git_environment(child_environment())
        )
        if check.returncode != 0 or check.stdout.strip() != "true":
            return True
        try:
            refuse_repository_content_filters(directory)    # S19 Q1: add / commit run clean filters
        except RepositoryContentFilterRefused as refusal:
            logger.warning(f"Skill change at '{path}' not committed: {refusal}")
            return False
        added = subprocess.run(
            git_argv(["git", "add", *(["-A", "--", *only] if only is not None else [path])]), cwd=directory, capture_output=True, text=True, env=git_environment(child_environment()))
        if added.returncode != 0:
            logger.warning(f"Skill change at '{path}' not committed: git add failed: {added.stderr.strip()}")
            return False
        # SEC-001-P1 (2026-09-11): suppresses any repository-defined
        # pre-commit/commit-msg/post-commit hook in whatever git work tree
        # the skill directory happens to live in - this commit is
        # Kriya-internal bookkeeping, never meant to trigger arbitrary
        # repository-controlled code as a side effect.
        res = subprocess.run(
            git_argv(["git", "-c", "core.hooksPath=/dev/null", "commit", "-m", message, *(["--", *only] if only is not None else [])]),
            cwd=directory, capture_output=True, text=True, env=git_environment(child_environment()),
        )
        if res.returncode == 0:
            logger.info(f"Committed skill change: {message}")
            return True
        output = f"{res.stdout.strip()} {res.stderr.strip()}"
        if "nothing to commit" in output or "no changes added to commit" in output or "nothing added to commit" in output:
            logger.debug(f"git commit for skill change did not create a commit (nothing to commit): {output}")   # not an error
            return True
        logger.warning(f"Skill change at '{path}' not committed: git commit failed: {output}")
        return False
    except Exception as e:
        logger.warning(f"Failed to git-commit skill change at '{path}' (non-fatal): {e}")
        return False


def skill_write_owner(engine: Optional["SkillEngine"], skills_root: str) -> "SkillEngine":
    """The Skills owner a module-level writer writes through (C-04): the caller's engine, or - for a caller that has none (a path-only
    helper, a test) - an engine for ``skills_root`` that writes as a RUN on behalf of the process directory's project. There is no
    engine-less write: without an engine the same path class and authority rules apply, with the narrowest actor. Every production
    caller hands its own engine in (tests/test_s4_skill_write_authority.py)."""
    if engine is not None:
        return engine
    return SkillEngine(skills_root, load_global=False, load_cwd=False)


def _conflict_registry_path(skills_dir: str) -> str:
    return os.path.join(os.path.abspath(skills_dir), ".skill_conflicts.json")


def _same_conflict_pair(record: Dict[str, str], skill_a: str, rule_a: str, skill_b: str, rule_b: str) -> bool:
    """Order-independent match: a resolution recorded as (A, ruleA, B, ruleB) also
    covers a later lookup for (B, ruleB, A, ruleA)."""
    stored = (record.get("skill_a"), record.get("rule_a"), record.get("skill_b"), record.get("rule_b"))
    return stored == (skill_a, rule_a, skill_b, rule_b) or stored == (skill_b, rule_b, skill_a, rule_a)


def load_conflict_resolutions(skills_dir: str) -> List[Dict[str, str]]:
    """Loads all remembered skill-pair conflict resolutions. Never raises - a missing
    or corrupt registry is treated as "nothing resolved yet", not a hard error."""
    path = _conflict_registry_path(skills_dir)
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception as e:
        logger.warning(f"Failed to read skill conflict registry at '{path}' (treating as empty): {e}")
        return []


def find_conflict_resolution(skills_dir: str, skill_a: str, rule_a: str, skill_b: str, rule_b: str) -> Optional[str]:
    """Returns a previously-recorded resolution ('prefer_a'/'prefer_b'/'both_ok') for
    this exact skill-and-rule pair, oriented to match the caller's (skill_a, skill_b)
    order, or None if this specific pair has never been resolved before."""
    for record in load_conflict_resolutions(skills_dir):
        if _same_conflict_pair(record, skill_a, rule_a, skill_b, rule_b):
            resolution = record.get("resolution")
            if record.get("skill_a") == skill_a and record.get("rule_a") == rule_a:
                return resolution
            return {"prefer_a": "prefer_b", "prefer_b": "prefer_a"}.get(resolution, resolution)
    return None


def record_conflict_resolution(
    skills_dir: str, skill_a: str, rule_a: str, skill_b: str, rule_b: str, resolution: str, note: str = "", *, engine: Optional["SkillEngine"] = None,
) -> None:
    """Persists a human's resolution of a specific skill-pair rule conflict so future
    runs that co-activate the same two skills with the same rule text don't re-ask.
    Best-effort, like every other skill-file write - failing to persist shouldn't fail
    the generation run that triggered it."""
    path = _conflict_registry_path(skills_dir)
    records = [r for r in load_conflict_resolutions(skills_dir) if not _same_conflict_pair(r, skill_a, rule_a, skill_b, rule_b)]
    records.append({
        "skill_a": skill_a,
        "rule_a": rule_a,
        "skill_b": skill_b,
        "rule_b": rule_b,
        "resolution": resolution,
        "note": note,
        "resolved_at": date.today().isoformat(),
    })
    try:
        engine = skill_write_owner(engine, skills_dir)
        engine.write_skill_path(path, json.dumps(records, indent=2))
        engine.commit_skill_change(path, f"Kriya: record skill-conflict resolution ({skill_a} vs {skill_b}): {resolution}")
    except Exception as e:
        logger.warning(f"Failed to persist skill conflict resolution (non-fatal): {e}")


def _rule_provenance_path(skill_source_path: str) -> str:
    return os.path.join(skill_source_path, "rule_provenance.json")


def load_rule_provenance(skill_source_path: str) -> List[Dict[str, Any]]:
    """Loads a skill's per-rule provenance records ({text, verified, source,
    added_at}) - a parallel tracking file, not a rules.txt format change, so every
    existing skill (including ones written long before this tracking existed) keeps
    working completely unmodified. A rule with no record here is pre-existing/
    untracked content and is treated as already-trusted, not retroactively flagged
    unverified - only rules extracted since this tracking was added ever get a
    record."""
    records = read_rule_provenance(skill_source_path)
    return records if records is not None else []


def read_rule_provenance(skill_source_path: str) -> Optional[List[Dict[str, Any]]]:
    """`load_rule_provenance` that keeps the difference the trust decision needs (C-06, INT-07): ``[]`` when the skill has no provenance file,
    None when it has one that cannot be read or is not a list of records. Never raises."""
    path = _rule_provenance_path(skill_source_path)
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        logger.warning(f"Failed to read rule provenance at '{path}' (its rules are not trusted): {e}")
        return None
    if not isinstance(data, list) or not all(isinstance(record, dict) for record in data):
        logger.warning(f"Rule provenance at '{path}' is not a list of records (its rules are not trusted).")
        return None
    return data


def record_rule_provenance(skill_source_path: str, rule_text: str, source: str, *, engine: Optional["SkillEngine"] = None) -> None:
    """Records a freshly-extracted rule as unverified with where it came from, so
    generation prompts can flag it distinctly (kriya/workflow/workflow.py) until a
    passing Runtime Verification run proves it. Best-effort, like every other
    skill-file write in this subsystem - failing to persist shouldn't fail the
    generation run that triggered it."""
    path = _rule_provenance_path(skill_source_path)
    records = [r for r in load_rule_provenance(skill_source_path) if r.get("text") != rule_text]
    records.append({
        "text": rule_text,
        "verified": False,
        "source": source,
        "added_at": date.today().isoformat(),
    })
    try:
        engine = skill_write_owner(engine, os.path.dirname(os.path.abspath(skill_source_path)))
        engine.write_skill_path(path, json.dumps(records, indent=2))
        engine.commit_skill_change(path, f"Kriya: record provenance for new rule in skill '{os.path.basename(skill_source_path)}'")
    except Exception as e:
        logger.warning(f"Failed to persist rule provenance (non-fatal): {e}")


def mark_rules_verified(skill_source_path: str, rule_texts: List[str], project: Optional[str] = None, *, engine: Optional["SkillEngine"] = None) -> Optional[bool]:
    """Flips verified=True for exactly the given rule texts that already have a
    provenance record - never creates a new record, since a rule with no record is
    pre-existing/untracked content that was never flagged unverified in the first
    place. Called after a passing Runtime Verification run, scoped to only the rules
    that were part of the skill when that run's context was actually built (a
    snapshot taken before the retry loop starts), not whatever the skill's rules.txt
    happens to contain by the time verification finishes.

    ``project`` (C-06, SKILLS-EXPLICIT-ROOT-IDENTITY-BINDING-001) is the identity of the project whose committed run earned the verification.
    It is recorded in the rule's ``verified_for`` list, and a record that carries the list is trusted only by the projects in it
    (`SkillEngine._trusted_rules`): what one project's run proved in a skills directory several projects name is not knowledge for the others.
    A record another project already verified gains this project; a record with no list (shipped, or verified by an operator) is left as it is.

    Returns the commit outcome (`git_commit_if_tracked`) when it changed the provenance file, None when there was nothing to
    change or the write failed (logged)."""
    records = load_rule_provenance(skill_source_path)
    if not records:
        return None
    texts = set(rule_texts)
    changed = False
    for r in records:
        if r.get("text") not in texts:
            continue
        if r.get("verified") is not True:
            r["verified"] = True
            r["verified_at"] = date.today().isoformat()
            if project:
                r["verified_for"] = [project]
            changed = True
        elif project and isinstance(r.get("verified_for"), list) and project not in r["verified_for"]:
            r["verified_for"] = [*r["verified_for"], project]
            changed = True
    if not changed:
        return None
    path = _rule_provenance_path(skill_source_path)
    try:
        engine = skill_write_owner(engine, os.path.dirname(os.path.abspath(skill_source_path)))
        engine.write_skill_path(path, json.dumps(records, indent=2))
        return engine.commit_skill_change(path, f"Kriya: mark rule(s) verified in skill '{os.path.basename(skill_source_path)}'")
    except Exception as e:
        logger.warning(f"Failed to persist rule verification (non-fatal): {e}")
        return None


def parse_version_parts(v_str: str) -> Tuple[int, int, int]:
    """Helper to parse a version string into (major, minor, patch) integer tuple.

    Each dot-separated part's own LEADING digit run is used, ignoring
    whatever comes after it - a pre-release/build qualifier attached
    directly to a numeric part (e.g. the "3-SNAPSHOT" in "1.2.3-SNAPSHOT",
    or "0-rc1" in "1.0.0-rc1") must not zero out that whole component.
    Previously a whole-string trailing-non-digit strip only worked when the
    qualifier was on the LAST part with nothing but non-digits after it -
    "1.2.3-SNAPSHOT" ends in a letter, so that strip left "3-SNAPSHOT"
    attached, int() raised, and the entire patch number silently coerced to
    0 (2026-08-12 SME review) - not just a precision loss, a genuinely wrong
    major/minor/patch component."""
    parts = []
    cleaned = re.sub(r'^[^\d]+', '', v_str)
    for part in cleaned.split('.'):
        match = re.match(r'^(\d+)', part)
        parts.append(int(match.group(1)) if match else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])

def is_version_supported(ver_str: str, range_str: str) -> bool:
    """
    Checks if ver_str satisfies the range_str.
    Supports operators: >=, <=, >, <, ==, !=, *
    Example ranges: ">=2.15.0 <3.0.0", ">=2.15.0,<3.0.0", "==2.18.0"
    """
    if not range_str or range_str.strip() == "*":
        return True

    version = parse_version_parts(ver_str)
    # Split on whitespace OR commas - a comma-separated range with no space
    # (">=2.15.0,<3.0.0", a natural way to write it) used to become ONE
    # token; re.match below only ever consumes the FIRST bound from that
    # token and silently ignores everything after the comma via re.match's
    # partial-match semantics, so the upper bound never applied at all
    # (2026-08-12 SME review).
    conditions = [c for c in re.split(r"[\s,]+", range_str.strip()) if c]
    for cond in conditions:
        match = re.match(r"^([>=<!\s]*)([0-9\.]+)", cond.strip())
        if not match:
            continue
        op, cond_ver_str = match.groups()
        op = op.strip() if op else "=="
        cond_ver = parse_version_parts(cond_ver_str)
        
        if op == "==":
            if version != cond_ver:
                return False
        elif op == "!=":
            if version == cond_ver:
                return False
        elif op == ">=":
            if version < cond_ver:
                return False
        elif op == "<=":
            if version > cond_ver:
                return False
        elif op == ">":
            if version <= cond_ver:
                return False
        elif op == "<":
            if version >= cond_ver:
                return False
    return True


_TERM_TOKEN_RE = re.compile(r"[a-z0-9]+")


def term_tokens(text: str) -> Tuple[str, ...]:
    """Lower-case alphanumeric tokens: ``org.springframework:spring-boot`` ->
    (org, springframework, spring, boot)."""
    return tuple(_TERM_TOKEN_RE.findall(text.lower()))


def mentions_term(text: str, term: str) -> bool:
    """E-14: ``term``'s tokens occur as a contiguous token run in ``text``.
    Token equality, never substring: "java" does not match "javascript",
    "spring-boot" matches "spring-boot-starter-web"."""
    needle = term_tokens(term)
    if not needle:
        return False
    haystack = term_tokens(text)
    width = len(needle)
    return any(haystack[i:i + width] == needle for i in range(len(haystack) - width + 1))


def fact_match(skill: "Skill", repo_model: RepositoryModel) -> bool:
    """Does any of this skill's tags name a dependency or framework the repo
    analyzer actually found in the target repo (normalized token equality,
    ``mentions_term``)? Extracted from the inline check that used to live only
    in kriya/workflow/workflow.py's skill-activation loop, so other consumers
    (e.g. the repo-manifest knowledge channel) share one implementation
    instead of a second copy that could silently drift from it."""
    facts = list(repo_model.dependencies) + list(repo_model.frameworks)
    return any(mentions_term(fact, tag) for tag in skill.tags for fact in facts)

class SkillDecisionAlternative(BaseModel):
    """One permitted alternative of a skill-declared integration decision: a stable id and what it means in the skill's own terms."""

    id: str
    summary: str


class SkillIntegrationDecision(BaseModel):
    """SKILL-INTEGRATION-DECISION-AUTHORITY-001 (owner ruling 2026-11-18 after Stage B runs 8 and 9): a skill's machine-readable statement
    that a choice between mutually exclusive alternatives EXISTS and which planned artifacts take part in it. The skill owns this and
    nothing more: which alternative a run uses is the Planner's selection (an ``IntegrationRelationship``), and that every required
    decision is recorded before a Developer runs is plan validation's. ``id`` is local to the skill (the plan-level identity is
    ``<skill name>:<id>``); ``participants`` are path globs matched against a plan's ``planned_files`` only (``fnmatch.fnmatchcase``
    over the plan-relative POSIX path: case-sensitive, ``*`` and ``?`` also match ``/``, no filesystem is read)."""

    id: str
    alternatives: List[SkillDecisionAlternative]
    participants: List[str]


def _decision_selector_problem(selector: Any) -> Optional[str]:
    if not isinstance(selector, str) or not selector.strip() or selector != selector.strip():
        return "is blank or not a plain string"
    if "\\" in selector:
        return "contains a backslash"
    if selector.startswith("/"):
        return "is absolute"
    if ".." in selector.split("/"):
        return "contains '..'"
    return None


def parse_integration_decisions(raw: Any) -> Tuple[List[SkillIntegrationDecision], Optional[str]]:
    """``(decisions, None)`` for the ``integration_decisions`` value of a skill.yaml (absent: none), or ``([], why)`` when it is not
    structurally valid. Never partial: one malformed entry invalidates the whole declaration, so a constraint cannot silently disappear."""
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return [], "integration_decisions must be a list"
    decisions: List[SkillIntegrationDecision] = []
    seen: Set[str] = set()
    for index, entry in enumerate(raw):
        where = f"integration_decisions[{index}]"
        if not isinstance(entry, dict) or set(entry) != {"id", "alternatives", "participants"}:
            return [], f"{where} must have exactly the keys id, alternatives, participants"
        decision_id = entry["id"]
        if not isinstance(decision_id, str) or not decision_id.strip() or decision_id != decision_id.strip() or ":" in decision_id:
            return [], f"{where}.id must be a non-blank string without ':'"
        if decision_id in seen:
            return [], f"{where}.id {decision_id!r} is declared twice"
        seen.add(decision_id)
        alternatives = entry["alternatives"]
        if not isinstance(alternatives, list) or len(alternatives) < 2:
            return [], f"{where}.alternatives must list at least two alternatives"
        parsed: List[SkillDecisionAlternative] = []
        for alternative in alternatives:
            if (not isinstance(alternative, dict) or set(alternative) != {"id", "summary"}
                    or not all(isinstance(alternative[key], str) and alternative[key].strip() for key in ("id", "summary"))
                    or alternative["id"] != alternative["id"].strip()):
                return [], f"{where}.alternatives entries must each have a non-blank id and a non-blank summary"
            parsed.append(SkillDecisionAlternative(id=alternative["id"], summary=alternative["summary"].strip()))
        if len({alternative.id for alternative in parsed}) != len(parsed):
            return [], f"{where}.alternatives ids must be unique"
        participants = entry["participants"]
        if not isinstance(participants, list) or not participants:
            return [], f"{where}.participants must list at least one path glob"
        for selector in participants:
            problem = _decision_selector_problem(selector)
            if problem is not None:
                return [], f"{where}.participants entry {selector!r} {problem}"
        decisions.append(SkillIntegrationDecision(id=decision_id, alternatives=parsed, participants=list(participants)))
    return decisions, None


class Skill(BaseModel):
    name: str = Field(description="Name of the skill.")
    description: str = Field(description="Short summary of the skill's purpose.")
    category: str = Field(default="General", description="Category classification (e.g. Database, Framework).")
    tags: List[str] = Field(default_factory=list, description="Associated keywords/tags.")
    instructions: str = Field(default="", description="Detailed instructions in markdown format.")
    rules: List[str] = Field(default_factory=list, description="Strict coding rules/standards for this skill.")
    trusted_rules: List[str] = Field(default_factory=list, description="C-06: the subset of `rules` Kriya trusts for THIS project, decided by the Skills owner at load (`SkillEngine._trusted_rules`), never by a reader of the folder. Every other rule is unverified.")
    examples: Dict[str, str] = Field(
        default_factory=dict, 
        description="Dictionary mapping example file basenames to their contents."
    )
    supported_versions: str = Field(default="*", description="Supported version range (e.g. >=2.15.0 <3.0.0).")
    verified: bool = Field(default=False, description="True once a Runtime Verification Gate run using this skill has passed, or a human has explicitly promoted a rule into it.")
    verification_gap_acknowledged: bool = Field(default=False, description="True once the user has been asked to strengthen this unverified skill and declined - suppresses re-asking until it actually becomes verified. W3-1: honoured from skill.yaml only for a skill Kriya or the operator owns (outside the workspace); for a workspace skill it holds only for the run that recorded it.")
    verified_claim: bool = Field(default=False, description="B3: what the skill's own skill.yaml says about `verified`, as UNTRUSTED metadata (display only). `verified` above is Kriya's: a skill inside the workspace cannot self-attest it.")
    verified_at: Optional[str] = Field(default=None, description="Date (YYYY-MM-DD) the skill was last marked verified - advisory provenance for a human to judge staleness, not used to automatically re-trigger anything.")
    verified_context: Optional[str] = Field(default=None, description="Best-effort description of what was actually verified (e.g. a version mentioned in the goal, or 'promoted from X') - advisory provenance only, same as verified_at.")
    source_path: Optional[str] = Field(default=None, description="Filesystem path to this skill's folder, set by discover_and_load - not part of skill.yaml itself.")
    integration_decisions: List[SkillIntegrationDecision] = Field(default_factory=list, description="SKILL-INTEGRATION-DECISION-AUTHORITY-001: the integration decisions this skill declares. Read only from a skill whose metadata Kriya may believe (the `verified` rule: not a skill inside the workspace); empty otherwise.")
    integration_decisions_error: Optional[str] = Field(default=None, description="Why this skill's `integration_decisions` metadata is structurally invalid (None: valid or absent). The skill still loads; a run that applies it stops before planning.")


@dataclass(frozen=True)
class HeldSkillVerification:
    """A passing Runtime Verification run's proof for one skill (P-B, S7 close #2), held in memory until the run's owner has
    finished verifying the candidate. ``context`` is the advisory provenance `mark_verified` records; ``rule_texts`` is the
    rules snapshot taken when the run's context was built (None: the skill had no snapshot, so no rule is flipped)."""

    skill_name: str
    context: str
    rule_texts: Optional[Tuple[str, ...]]


class SkillEngine:
    """Discovers, validates, and manages engineering skills."""

    def __init__(
        self, skills_dir: str, load_global: bool = True,
        load_cwd: Optional[bool] = None, workspace_path: Optional[str] = None,
        *, operator: bool = False, project_overlay: Optional[str] = None, disabled: Iterable[str] = (),
    ) -> None:
        # DESKTOP-CONFIG-001: skills the operator turned off (``skills.disabled``, names or folder names, case-insensitive). A disabled skill is
        # not loaded at all - no instructions, rules or decisions reach a run - and is reported as found-but-disabled, never as missing knowledge
        # silently: a library it would have covered is simply "not covered" for the knowledge gate.
        self.disabled = frozenset(str(name).strip().lower() for name in disabled if str(name).strip())
        self.disabled_found: Dict[str, str] = {}
        # C-04: who this engine writes for. ``operator`` False (the default) is a RUN: it never writes the shipped library, writes an
        # explicit root outside the project only when that root is bound to this project, and never commits to Git (its learning is one
        # transaction, the run shadow). True is a person's own `kriya skills ...` command. ``project_overlay`` is the project's own skills
        # location under its state root (CONFIG's answer, `is_project_skill_overlay`), when ``skills_dir`` is that location.
        self.operator = bool(operator)
        self.project_overlay = os.path.realpath(project_overlay) if project_overlay else None
        self._root_classes: Dict[str, SkillPathClass] = {}
        self._run_writes_blocked: Optional[Tuple[str, str]] = None
        self._persisting = False       # True only inside `apply_held_verifications`: the end-of-run persistence, after the candidate's commit
        # MA7.4 - "no flag required for safety": defaults to os.getcwd() when
        # a caller doesn't supply one, rather than skipping the write-safety
        # check entirely - every documented incident of durable lesson #4
        # ([[kriya_backlog_and_lessons]]) happened precisely because SOME
        # caller (a live-validation run, a standalone test script, an ad hoc
        # sweep) never threaded real workspace context through, and "the
        # check silently doesn't run without an explicit opt-in" would just
        # reproduce that exact failure mode one level down. See
        # is_accidental_shared_skill_write's own docstring for what this
        # actually protects against.
        #
        # One deliberate exception: if the CALLER explicitly points
        # `skills_dir` itself AT (or inside) the shared install directory -
        # `kriya skills promote`/`approve`'s own real construction,
        # SkillEngine(global_skills_dir, ...) - that's a strong, explicit
        # signal of intent to author a global skill, not an accidental
        # cross-project write, regardless of the human's actual cwd when
        # they ran the command. Treat that case as if workspace_path IS the
        # Kriya install, so is_accidental_shared_skill_write correctly
        # recognizes it as intentional rather than hard-blocking a
        # legitimate, already-confirmed CLI action.
        if workspace_path:
            self.workspace_path = os.path.abspath(workspace_path)
        else:
            _global_skills_dir = get_global_skills_dir()
            _kriya_install_dir = os.path.dirname(_global_skills_dir)
            _supplied = os.path.abspath(skills_dir)
            if path_relation(_global_skills_dir, _supplied) is PathRelation.WITHIN:
                self.workspace_path = _kriya_install_dir
            else:
                self.workspace_path = os.getcwd()
        self.skills_dirs = []
        # Backward compatibility: the historic load_global=False flag disabled
        # both implicit sources. New config callers pass load_cwd explicitly.
        if load_cwd is None:
            load_cwd = load_global

        # 1. Determine Kriya Installation Directory
        KRIYA_INSTALL_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        global_skills = os.path.abspath(os.path.join(KRIYA_INSTALL_DIR, "skills"))

        # 2. Add global skills first (lowest precedence) if load_global is True
        if load_global and os.path.exists(global_skills):
            self.skills_dirs.append(global_skills)

        # 3. Add the CWD-based skills directory (an IMPLICIT guess, used when
        # a project's config doesn't set paths.skills explicitly) before the
        # explicitly supplied directory, not after - found live, 2026-08-12
        # (SME architecture review): discover_and_load() below documents
        # "later paths override earlier ones" as deliberate precedence, but
        # this method previously added supplied_dir BEFORE local_cwd_skills,
        # so a same-named skill present in both silently let the implicit
        # CWD guess win over an explicitly configured paths.skills - the
        # opposite of expected precedence whenever supplied_dir differs from
        # CWD/skills (e.g. an absolute path elsewhere).
        local_cwd_skills = os.path.abspath(os.path.join(os.getcwd(), "skills"))
        if load_cwd and os.path.exists(local_cwd_skills) and local_cwd_skills not in self.skills_dirs:
            self.skills_dirs.append(local_cwd_skills)

        # 4. Add the explicitly supplied skills directory LAST (highest
        # precedence) - an explicit configuration should always win over an
        # implicit guess.
        supplied_dir = os.path.abspath(skills_dir)
        if supplied_dir not in self.skills_dirs:
            self.skills_dirs.append(supplied_dir)

        self.skills_dir = supplied_dir
        self.canonical_skills_dir = supplied_dir
        self._shadow: Optional[RunShadow] = None
        self._project_identity: Optional[str] = None      # resolved on first use (`project_identity`); "" = could not be established
        self._skills: Dict[str, Skill] = {}
        self._held_verifications: Dict[str, HeldSkillVerification] = {}
        # W3-1: declines of THIS run about a workspace-owned skill (its skill.yaml is project bytes, not authority); dropped with
        # the held verifications at the run's end, never written to the project.
        self._run_gap_acknowledged: Set[str] = set()
        # Whether the commit of the last `_set_skill_yaml_fields` write succeeded (False = the file is written but the repository
        # holds an uncommitted change); None before any write or when the write itself did not happen.
        self.last_write_committed: Optional[bool] = None

    @classmethod
    def from_config(cls, config: Any, workspace_path: Optional[str] = None, *, operator: bool = False) -> "SkillEngine":
        from kriya.config.resolution import is_project_skill_overlay

        return cls(
            config.paths.skills,
            load_global=config.skills.load_global,
            load_cwd=config.skills.load_cwd,
            disabled=config.skills.disabled,
            workspace_path=workspace_path,
            operator=operator,
            project_overlay=config.paths.skills if is_project_skill_overlay(config) else None,
        )

    @staticmethod
    def gate_library_roots(config: Any) -> List[str]:
        """C-05 (S3): the READ-ONLY skill roots that count for this project's knowledge gate beside its own ``paths.skills``. The shipped
        library, when ``paths.skills`` is the project's overlay (the per-project default) and ``skills.load_global`` is on: those projects used
        to have the shipped library AS their skills root, so its skills keep counting, while another project's scaffolds no longer do. Empty
        for an explicit ``paths.skills`` (the gate reads that directory only, as before) and for a configuration with no project identity."""
        from kriya.config.resolution import is_project_skill_overlay

        if getattr(getattr(config, "skills", None), "load_global", False) is not True or not is_project_skill_overlay(config):
            return []
        return [get_global_skills_dir()]

    # -- knowledge truth (C-06) ---------------------------------------------------------------------------------------
    # Storage presence is not knowledge. What a skill folder holds becomes knowledge only through the two decisions below, made here and
    # nowhere else: which of its rules are trusted for this project, and whether a library is covered by a loaded skill with a trusted rule.

    @property
    def project_identity(self) -> Optional[str]:
        """The identity of the project this engine works for (its workspace's authority root); None when it cannot be established."""
        if self._project_identity is None:
            try:
                from kriya.context.workspace_identity import workspace_identity

                self._project_identity = workspace_identity(self.workspace_path) or ""
            except Exception as error:  # noqa: BLE001 - an unidentifiable workspace trusts no project-bound verification; never a default identity
                logger.debug(f"No project identity for '{self.workspace_path}': {error}")
                self._project_identity = ""
        return self._project_identity or None

    def _trusted_rules(self, folder_path: str, rules: List[str]) -> List[str]:
        """C-06: the rules of the skill in ``folder_path`` that are trusted for this project. The ONE trust decision.

        * A skill inside the workspace is project-supplied bytes: none of its rules is trusted, whatever its files say (the rule-level B3;
          SKILL-RULE-PROVENANCE-PROJECT-SUPPLIED-001). A passing run of THIS run still promotes them run-locally (`reclassify_held_rules`).
        * A provenance file that cannot be read trusts nothing (INT-07).
        * A rule WITH a record was written by a run: trusted only when the record says a run verified it (a literal true) and, where the
          record names the projects that verified it, this project is one of them.
        * A rule with NO record in a skill Kriya or the operator owns was authored by that owner: trusted. Every rule a run writes gets a
          record (`create_skill`, `record_rule_provenance`), so a run cannot produce such a rule."""
        if not rules or not self._skill_verification_is_authoritative(folder_path):
            return []
        records = read_rule_provenance(folder_path)
        if records is None:
            return []
        by_text = {record.get("text"): record for record in records}
        trusted = []
        for rule in rules:
            record = by_text.get(rule)
            if record is None or (record.get("verified") is True and self._verification_binds(record)):
                trusted.append(rule)
        return trusted

    def _verification_binds(self, record: Dict[str, Any]) -> bool:
        """Whether a verified record's verification holds for this project: no ``verified_for`` list (shipped, or an operator's), or this
        project in it. A list that is not a list, or an engine with no project identity, binds nothing."""
        if "verified_for" not in record:
            return True
        projects = record["verified_for"]
        return isinstance(projects, list) and self.project_identity is not None and self.project_identity in projects

    def covers_library(self, aliases: Iterable[str], roots: Iterable[str]) -> bool:
        """C-06: THE answer to "does this project hold knowledge of this library": a LOADED skill, under one of ``roots`` (the skills roots
        that count for the caller's gate), whose name or tags name one of ``aliases`` (token equality, `mentions_term`) AND that holds at
        least one trusted rule. A folder, an empty skill, a scaffold, a skill that failed to load and a skill with only unverified rules
        are all "not covered". Read-only."""
        wanted = [alias for alias in aliases if isinstance(alias, str) and alias.strip()]
        counted = [self.canonical_path(os.path.abspath(root)) for root in roots]
        for skill in self._skills.values():
            if not skill.trusted_rules or not skill.source_path:
                continue
            durable = self.canonical_path(skill.source_path)
            if not any(path_relation(root, durable) is PathRelation.WITHIN for root in counted):
                continue
            labels = [skill.name, *(tag for tag in skill.tags if isinstance(tag, str))]
            if any(mentions_term(label, alias) for label in labels for alias in wanted):
                return True
        return False

    # -- the one write entry (C-04) -----------------------------------------------------------------------------------
    # Every byte written under a skills root goes through `write_skill_path`: path class -> authority -> one atomic write. No other
    # function in the product opens a skills path for writing (tests/test_s4_skill_write_authority.py holds the structural guard).

    def _canonical_roots(self) -> List[str]:
        return list(dict.fromkeys([*self.skills_dirs, self.canonical_skills_dir]))

    def _root_of(self, durable: str) -> Optional[str]:
        """The skills root of this engine that holds the durable path, the most specific one first; None when none does."""
        holding = [root for root in self._canonical_roots() if path_relation(root, durable) is PathRelation.WITHIN]
        return max(holding, key=len) if holding else None

    def classify_path(self, path: str) -> SkillPathClass:
        """The path class of ``path`` (a path at or beneath one of this engine's skills roots; a run-shadow path counts as the durable
        path it stands for). The installation's skills directory is the shipped library whoever names it; a root is the project's when it
        is the project's overlay (CONFIG's identity-derived location) or lies in the repository the workspace belongs to; any other root of
        this engine is an explicit root outside the project. Everything else, and every relation that cannot be established, is unknown."""
        try:
            durable = os.path.abspath(self.canonical_path(path))
            if path_relation(get_global_skills_dir(), durable) is PathRelation.WITHIN:
                return SkillPathClass.PRODUCT_SHIPPED_READ_ONLY
            root = self._root_of(durable)
            if root is None:
                return SkillPathClass.FOREIGN_UNKNOWN
            if root not in self._root_classes:
                if self.project_overlay is not None and os.path.realpath(root) == self.project_overlay:
                    self._root_classes[root] = SkillPathClass.PROJECT_MUTABLE
                elif inside_bound_repository(root, os.path.realpath(self.workspace_path)):
                    self._root_classes[root] = SkillPathClass.PROJECT_MUTABLE
                else:
                    self._root_classes[root] = SkillPathClass.EXPLICIT_SHARED
            return self._root_classes[root]
        except Exception as error:  # noqa: BLE001 - a path that cannot be classified is written by nobody
            logger.debug(f"Skills path '{path}' could not be classified: {error}")
            return SkillPathClass.FOREIGN_UNKNOWN

    def authorize_skill_write(self, path: str) -> None:
        """Raises `SkillWriteRefused` (typed) unless this engine may write ``path``. A RUN writes the project's own roots and nothing else:
        never the shipped library, never an explicit root outside the project (a configured path is no write authority). An OPERATOR
        command writes what the person names, except the shipped library from another project's directory (MA7.4)."""
        path_class = self.classify_path(path)
        durable = os.path.abspath(self.canonical_path(path))
        if path_class is SkillPathClass.FOREIGN_UNKNOWN:
            raise SkillWriteRefused(f"Refusing to write '{durable}': it is under no skills root of this run, or its location cannot be established.",
                                    SKILL_WRITE_PATH_UNCLASSIFIED)
        if path_class is SkillPathClass.PRODUCT_SHIPPED_READ_ONLY:
            if not self.operator or is_accidental_shared_skill_write(durable, self.workspace_path):
                raise SkillWriteRefused(
                    f"Refusing to write '{durable}': it is in Kriya's own SHARED install skills directory ({get_global_skills_dir()}), the "
                    "shipped skill library a run never writes. What a run learns belongs to the project's own skills (paths.skills); a shared skill is changed by "
                    "'kriya skills promote' from the Kriya installation.", SKILL_WRITE_SHIPPED_READ_ONLY)
            return
        if self.operator:
            return
        if self._run_writes_blocked is not None:
            raise SkillWriteRefused(self._run_writes_blocked[1], self._run_writes_blocked[0])
        if path_class is SkillPathClass.PROJECT_MUTABLE:
            return
        raise SkillWriteRefused(
            f"Refusing to write '{durable}': the skills directory {self._root_of(durable)} is outside this project. A configured path gives a "
            "run no write authority there; a person changes it with the 'kriya skills' commands, and what a run learns belongs to the "
            "project's own skills (leave paths.skills unset, or set it inside the project).", SKILL_WRITE_EXPLICIT_ROOT_OPERATOR_ONLY)

    def _may_write(self, path: str) -> bool:
        try:
            self.authorize_skill_write(path)
        except SkillWriteRefused:
            return False
        return True

    @staticmethod
    def existing_text(path: str) -> str:
        """The present text of a skill file ('' when absent): an append is a whole-file write through `write_skill_path`."""
        if not os.path.exists(path):
            return ""
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()

    def write_skill_path(self, path: str, text: Optional[str]) -> None:
        """THE one write under a skills root (C-04): authorizes ``path`` (`authorize_skill_write`), then writes ``text`` with the canonical
        atomic writer, or removes the file when ``text`` is None. It never commits: see `commit_skill_change`."""
        self.authorize_skill_write(path)
        if text is None:
            if os.path.lexists(path):
                os.remove(path)
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        atomic_write_file(path, text)

    def commit_skill_change(self, path: str, message: str) -> bool:
        """The Git commit of a skill change an OPERATOR command made (`git_commit_if_tracked`'s contract). A run commits nothing here: its
        learning is one transaction, committed once by `persist_run_learning` after the candidate's own commit (no mid-run Git commit on
        any shape). The one exception is the run's own END: `apply_held_verifications` on an engine with no shadow persists after the
        candidate's commit, and commits what it persists."""
        if not self.operator and not self._persisting:
            return True
        return git_commit_if_tracked(path, message)

    def begin_run_learning(self, workspace_path: str, state_directory: str) -> None:
        """Starts this run's skill-learning transaction (the run shadow) on a shape that has no controller doing it (the direct and
        milestone shapes). When the transaction cannot be made the run goes on and every skill write of it is refused: learning is
        never written outside a transaction."""
        try:
            self.activate_run_shadow(workspace_path, state_directory)
        except RunShadowRefused as refusal:
            self._run_writes_blocked = (SKILL_WRITE_RUN_TRANSACTION_UNAVAILABLE,
                                        f"Refusing to write skills in this run: its learning transaction could not be started ({refusal.reason_code}: {refusal}).")
            logger.warning(self._run_writes_blocked[1])

    # -- the run-local shadow (GIT-MIDRUN-COMMITS-S3-001) -------------------------------------------------------------
    # While a shadow is active this engine's effective skills root is a run-local copy under the Kriya state directory:
    # `skills_dirs` stays the CANONICAL set (the identity the resume fingerprint hashes), `skills_dir` and every loaded
    # skill's `source_path` are the copy. See kriya/skills/run_shadow.py.

    def activate_run_shadow(self, workspace_path: str, state_directory: str) -> bool:
        """Starts the run-local shadow of every skills directory this run may write (C-04: the project's own roots, inside the bound
        repository or not - the overlay under the state directory too), and reloads the registry from it: until `persist_run_learning` nothing the run learns reaches a durable
        skills directory or a repository. False when there is no such directory, or a shadow is already active. Raises
        `RunShadowRefused` when a directory that must be shadowed cannot be."""
        if self._shadow is not None:
            return False
        writable = [d for d in self.skills_dirs if self.classify_path(d) is SkillPathClass.PROJECT_MUTABLE]
        shadow = RunShadow.create(writable, workspace_path, state_directory, every_root=True)
        if shadow is None:
            return False
        self._shadow = shadow
        self.skills_dir = shadow.effective(self.canonical_skills_dir)
        self.discover_and_load()
        return True

    @property
    def run_shadow_active(self) -> bool:
        return self._shadow is not None

    def effective_skills_dir(self, configured: str) -> str:
        """The directory a same-run reader or writer of `configured` (a configured skills root) must use: the shadow's copy
        while a shadow covers it, otherwise `configured` unchanged."""
        return self._shadow.effective(configured) if self._shadow is not None else configured

    def canonical_path(self, path: str) -> str:
        """`path` (a shadow path) as the durable path it will be flushed to; any other path unchanged."""
        return self._shadow.canonical(path) if self._shadow is not None else path

    def persist_run_learning(self) -> List[Dict[str, Any]]:
        """The end of a run whose candidate was verified AND committed: persists the held verifications (into the shadow
        when there is one), then flushes the shadow into the canonical skills as one transaction. Returns the failure records
        (empty = everything durable)."""
        failures: List[Dict[str, Any]] = list(self.apply_held_verifications())
        shadow, self._shadow = self._shadow, None
        if shadow is not None:
            failures.extend(shadow.flush("Kriya: persist the skills this run learned", git_commit_paths))
            self.skills_dir = self.canonical_skills_dir
            self.discover_and_load()
        return failures

    def discard_run_learning(self) -> None:
        """The end of a run whose candidate was NOT committed: drops the held verifications and the shadow, persisting
        nothing; the canonical skills were never touched."""
        self.discard_held_verifications()
        shadow, self._shadow = self._shadow, None
        if shadow is not None:
            shadow.discard()
            self.skills_dir = self.canonical_skills_dir
            self.discover_and_load()

    def _skill_verification_is_authoritative(self, folder_path: str) -> bool:
        """B3: whether the `verified` value in this skill folder's skill.yaml may be believed. A skill in the Kriya install's
        library is Kriya's ONLY when it is genuinely shipped (C-04: the product's own canonical metadata names every file the loader reads
        with exactly these bytes, `is_shipped_skill`); a folder or a rule a run left there is not, wherever it lies. A skill inside the
        workspace is project-supplied and may not attest its own verification; one elsewhere (an operator-chosen skills directory) is
        the operator's. Unknown relations fail closed."""
        durable = self.canonical_path(folder_path)
        if path_relation(get_global_skills_dir(), durable) is PathRelation.WITHIN:
            return is_shipped_skill(get_global_skills_dir(), durable)
        return path_relation(self.workspace_path, durable) is PathRelation.OUTSIDE

    def discover_and_load(self) -> None:
        """Walks the skills directories to discover and parse skills (later paths override earlier ones)."""
        self._skills = {}
        self.disabled_found = {}
        for directory in (self._shadow.effective(d) for d in self.skills_dirs) if self._shadow is not None else self.skills_dirs:
            if not os.path.exists(directory):
                continue
            
            for folder in os.listdir(directory):
                folder_path = os.path.join(directory, folder)
                if not os.path.isdir(folder_path) or folder.startswith(".") or folder.startswith("_"):
                    continue

                yaml_path = os.path.join(folder_path, "skill.yaml")
                if not os.path.exists(yaml_path):
                    logger.debug(f"Directory '{folder}' is missing 'skill.yaml'. Skipping.")
                    continue

                try:
                    # Load metadata
                    with open(yaml_path, "r", encoding="utf-8") as f:
                        meta = yaml.safe_load(f) or {}

                    name = meta.get("name", folder).lower()
                    if self.disabled and (name in self.disabled or folder.lower() in self.disabled):
                        self._skills.pop(folder.lower(), None)  # a later root's same-named skill is off too: the name is what was disabled
                        self.disabled_found[folder.lower()] = folder_path
                        logger.info(f"Skill '{name}' at {folder_path} is disabled by skills.disabled; not loaded")
                        continue

                    # Load instructions
                    instructions = ""
                    instructions_path = os.path.join(folder_path, "instructions.md")
                    if os.path.exists(instructions_path):
                        with open(instructions_path, "r", encoding="utf-8") as f:
                            instructions = f.read()

                    # Load rules
                    rules = []
                    rules_path = os.path.join(folder_path, "rules.txt")
                    if os.path.exists(rules_path):
                        with open(rules_path, "r", encoding="utf-8") as f:
                            rules = [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]

                    # Load examples
                    examples = {}
                    examples_dir = os.path.join(folder_path, "examples")
                    if os.path.exists(examples_dir) and os.path.isdir(examples_dir):
                        for file in os.listdir(examples_dir):
                            file_path = os.path.join(examples_dir, file)
                            if os.path.isfile(file_path) and not file.startswith("."):
                                try:
                                    with open(file_path, "r", encoding="utf-8") as f:
                                        examples[file] = f.read()
                                except Exception as ex:
                                    logger.warning(f"Could not read example file '{file}' in skill '{name}': {ex}")

                    # B3: only a literal boolean true is a claim, and only a skill outside the workspace may be believed.
                    claimed_verified = meta.get("verified") is True
                    claimed_gap_acknowledged = meta.get("verification_gap_acknowledged") is True
                    # SKILL-INTEGRATION-DECISION-AUTHORITY-001: decision metadata is authority (it makes a plan invalid), so it is read
                    # only where `verified` is believed; a skill inside the workspace gets no new trust level. Malformed metadata is
                    # kept as a typed error on the skill, never dropped with it: the run that applies the skill stops before planning.
                    decisions, decisions_error = (
                        parse_integration_decisions(meta.get("integration_decisions"))
                        if self._skill_verification_is_authoritative(folder_path) else ([], None))
                    # Build Skill object
                    skill = Skill(
                        name=meta.get("name", folder),
                        description=meta.get("description", "No description provided."),
                        category=meta.get("category", "General"),
                        tags=meta.get("tags", []),
                        instructions=instructions,
                        rules=rules,
                        trusted_rules=self._trusted_rules(folder_path, rules),
                        examples=examples,
                        supported_versions=meta.get("supported_versions", "*"),
                        verified=claimed_verified and self._skill_verification_is_authoritative(folder_path),
                        verified_claim=claimed_verified,
                        # W3-1: a decline recorded in a skill.yaml INSIDE the workspace is project-controlled bytes, so it is not authority
                        # (the same rule as `verified`): only a skill Kriya or the operator owns can suppress the human gap prompt across runs.
                        verification_gap_acknowledged=claimed_gap_acknowledged and self._skill_verification_is_authoritative(folder_path),
                        verified_at=meta.get("verified_at"),
                        verified_context=meta.get("verified_context"),
                        source_path=folder_path,
                        integration_decisions=decisions,
                        integration_decisions_error=decisions_error,
                    )

                    self._skills[folder.lower()] = skill
                    logger.info(f"Loaded skill '{skill.name}' from {folder_path}")

                except Exception as e:
                    logger.error(f"Failed to load skill from '{folder}': {e}", exc_info=True)

    def list_skills(self) -> List[Skill]:
        """Returns all discovered skills."""
        return list(self._skills.values())

    def manifest_for(self, names: List[str]) -> List[Dict[str, Any]]:
        """Return a stable local provenance manifest for active prompt inputs."""
        manifest = []
        for name in sorted(set(names), key=str.lower):
            skill = self.get_skill(name)
            canonical = json.dumps({
                "name": skill.name,
                "description": skill.description,
                "tags": skill.tags,
                "instructions": skill.instructions,
                "rules": skill.rules,
                "examples": skill.examples,
                "supported_versions": skill.supported_versions,
                "verified": skill.verified,
                # only when declared: the identity of every skill that declares none is what it was
                **({"integration_decisions": [decision.model_dump() for decision in skill.integration_decisions]}
                   if skill.integration_decisions else {}),
            }, sort_keys=True, separators=(",", ":"))
            manifest.append({
                "name": skill.name,
                "source_path": self.canonical_path(skill.source_path) if skill.source_path else skill.source_path,
                "content_hash": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
                "verified": skill.verified,
                "supported_versions": skill.supported_versions,
            })
        return manifest

    def get_skill(self, name: str) -> Skill:
        """Retrieves a skill by name."""
        skill = self._resolve_skill(name)
        if skill is None:
            raise KeyError(f"Skill '{name}' not found.")
        return skill

    def find_skills_by_tag(self, tag: str) -> List[Skill]:
        """Finds all skills tagged with the specified keyword."""
        tag_lower = tag.lower()
        return [s for s in self._skills.values() if any(t.lower() == tag_lower for t in s.tags)]

    @staticmethod
    def _safe_skill_name(name: str) -> str:
        import re
        safe_name = re.sub(r'[^a-z0-9-_]+', '-', name.lower()).strip('-')
        if not safe_name:
            raise ValueError(f"Invalid skill name '{name}'.")
        return safe_name

    def skill_path_for(self, name: str) -> str:
        """Where a NEW skill called ``name`` would be created (the sanitized folder under ``skills_dir``). Pure."""
        return os.path.join(self.skills_dir, self._safe_skill_name(name))

    def new_skill_refusal(self, name: str) -> Optional[str]:
        """Why a NEW skill called ``name`` may not be created here (None = it may): the target is Kriya's own shared install skills directory
        and the workspace is a different project (MA7.4). The one predicate ``create_skill`` enforces; a caller may ask first to avoid
        spending work (a model call) on a skill that will be refused."""
        try:
            self.authorize_skill_write(os.path.join(self.skill_path_for(name), "skill.yaml"))
        except SkillWriteRefused as refusal:
            return f"Refusing to create skill '{name}': {refusal}"
        return None

    def _write_skill_file(self, path: str, text: str) -> None:
        """The Skills owner's own file writes go through the one entry (C-04; WAVE8 OI-120: the canonical atomic, durable writer)."""
        self.write_skill_path(path, text)

    def create_skill_skeleton(self, name: str) -> str:
        """Creates folder structure and default files for a new skill."""
        safe_name = self._safe_skill_name(name)
        return self.create_skill(
            name, {"name": name, "description": f"Custom template skill for {name}.", "category": "General", "tags": [safe_name]},
            f"# instructions for {name}\n\nAdd guidelines here.\n", "# Add architectural rules here (one per line)\n",
            commit_message=f"Kriya: create skill skeleton '{name}'")

    def create_skill(self, name: str, metadata: Dict[str, Any], instructions: str, rules_text: str, *, commit_message: Optional[str]) -> str:
        """Creates ONE new skill folder (skill.yaml, instructions.md, rules.txt, examples/) - the Skills owner's only creation path, used
        by the skeleton command AND by the analyzer's conventions bootstrap (WAVE8 OI-120: model-derived text no longer reaches a skill
        through a second, plain-``open()`` writer). ``commit_message=None`` writes the files only and commits NOTHING (the analyzer's
        bootstrap never committed into the repository mid-run and still does not). Refuses an existing skill, and - like every other Skills write (MA7.4) - a write that
        would land in Kriya's own shared install skills directory for an unrelated workspace. Every file goes through the canonical
        atomic writer. The new skill is unverified: a workspace skill cannot attest itself."""
        skill_path = self.skill_path_for(name)
        if os.path.exists(skill_path):
            raise FileExistsError(f"Skill '{os.path.basename(skill_path)}' already exists at {skill_path}")
        self.authorize_skill_write(os.path.join(skill_path, "skill.yaml"))     # typed, before anything is created
        os.makedirs(skill_path, exist_ok=True)
        os.makedirs(os.path.join(skill_path, "examples"), exist_ok=True)
        self._write_skill_file(os.path.join(skill_path, "skill.yaml"), yaml.safe_dump(metadata, default_flow_style=False))
        self._write_skill_file(os.path.join(skill_path, "instructions.md"), instructions)
        self._write_skill_file(os.path.join(skill_path, "rules.txt"), rules_text)
        created_rules = [line.strip() for line in rules_text.splitlines() if line.strip() and not line.strip().startswith("#")]
        if created_rules:
            # C-06: a rule this entry writes is unverified until a committed run proves it; without a record it would read as authored by
            # the owner of the skills root and be trusted (and could close the knowledge gate) on the next load.
            self._write_skill_file(_rule_provenance_path(skill_path), json.dumps(
                [{"text": rule, "verified": False, "source": "skill_creation", "added_at": date.today().isoformat()} for rule in created_rules], indent=2))
        logger.info(f"Created skill '{name}' at {skill_path}")
        if commit_message is not None:
            self.commit_skill_change(skill_path, commit_message)
        return skill_path

    def _resolve_skill(self, skill_name: str) -> Optional[Skill]:
        safe_lookup = re.sub(r'[^a-z0-9-_]+', '-', skill_name.lower()).strip('-')
        if safe_lookup in self._skills:
            return self._skills[safe_lookup]
        for skill in self._skills.values():
            if skill.name.lower() == skill_name.lower():
                return skill
        return None

    def _set_skill_yaml_fields(self, skill_name: str, fields: Dict[str, Any], commit_message: str) -> bool:
        """Writes one or more fields back to a skill's skill.yaml in a single read-
        modify-write (and a single git commit, if tracked) and keeps the in-memory
        Skill object consistent. Returns False (logged, non-fatal) if the skill isn't
        known or has no resolvable source_path rather than raising - callers treat this
        as best-effort bookkeeping, not something that should block generation."""
        self.last_write_committed = None
        skill = self._resolve_skill(skill_name)
        if not skill or not skill.source_path:
            logger.warning(f"Cannot update skill '{skill_name}': not found or has no known source path.")
            return False
        if fields.get("verification_gap_acknowledged") is False:
            self._run_gap_acknowledged.discard(skill.name)       # the run-local acknowledgement ends with the one the file records

        # MA7.4 - HARD refusal, not a warning: durable lesson #4's real
        # incidents (see is_accidental_shared_skill_write's own docstring)
        # all happened at exactly this write - a run for one workspace
        # overwriting a DIFFERENT, shared skill file's real verification
        # data. self.workspace_path always has a real value (defaults to
        # os.getcwd() in __init__, never None) - this check cannot be
        # silently skipped by a caller forgetting to pass one.
        yaml_path = os.path.join(skill.source_path, "skill.yaml")
        try:
            self.authorize_skill_write(yaml_path)
        except SkillWriteRefused as refusal:
            logger.error(f"Refusing to write skill.yaml for '{skill_name}' ({refusal.reason_code}): {refusal}")
            return False
        try:
            meta = {}
            if os.path.exists(yaml_path):
                with open(yaml_path, "r", encoding="utf-8") as f:
                    meta = yaml.safe_load(f) or {}
            meta.update(fields)
            self._write_skill_file(yaml_path, yaml.safe_dump(meta, default_flow_style=False))
            for field, value in fields.items():
                setattr(skill, field, value)
            self.last_write_committed = self.commit_skill_change(yaml_path, commit_message)
            return True
        except Exception as e:
            logger.warning(f"Failed to update skill '{skill_name}': {e}")
            return False

    def _set_skill_yaml_field(self, skill_name: str, field: str, value: Any) -> bool:
        return self._set_skill_yaml_fields(skill_name, {field: value}, f"Kriya: set {field}={value} on skill '{skill_name}'")

    def mark_verified(self, skill_name: str, context: str = "") -> bool:
        """Marks a skill verified - called after a Runtime Verification Gate run that
        used this skill passes, or when a human explicitly promotes a rule into it via
        `kriya skills promote`. Also clears any prior gap-acknowledgment, since a newly
        verified skill has nothing left to ask about, and records `context` (e.g. the
        version actually verified, or "promoted from X") plus today's date as advisory
        provenance - visible via `kriya skills list`/`show` for a human to judge
        staleness themselves later (e.g. a pinned version gets yanked, or a new major
        version changes the config shape) - nothing here automatically re-triggers
        anything; that's a deliberate choice over guessing at staleness automatically.

        B3: for a skill inside the workspace the `verified: true` written here is a compatibility/display record only - a later
        load reads it back as an untrusted claim (`verified_claim`), never as verification (see `_skill_verification_is_authoritative`)."""
        fields = {
            "verified": True,
            "verification_gap_acknowledged": False,
            "verified_at": date.today().isoformat(),
        }
        if context:
            fields["verified_context"] = context
        suffix = f" ({context})" if context else ""
        return self._set_skill_yaml_fields(skill_name, fields, f"Kriya: mark skill '{skill_name}' verified{suffix}")

    def hold_verifications(self, held: Iterable[HeldSkillVerification]) -> None:
        """Queues skill verifications (latest per skill wins) WITHOUT touching any file or repository. A skill's
        verification is persisted by `mark_verified` as a commit into whatever git work tree holds the skill - the run's
        own workspace repository by default - so doing it while a candidate is still being verified would advance that
        repository's HEAD under the gates (GIT_METADATA_STALE). The run's owner calls `apply_held_verifications` only
        after the candidate's terminal verification has succeeded and been committed, or `discard_held_verifications`."""
        for item in held:
            self._held_verifications[item.skill_name] = item

    def is_effectively_verified(self, skill: Skill) -> bool:
        """The run-local verification truth: durably verified OR holding a valid verification earned by a passing Runtime
        Verification run of THIS engine's run. A held verification is evidence of the current run only (it lives in this
        object's memory, is dropped when the run's owner discards it and is never reconstructed after a restart), and
        durable ``skill.verified`` is NOT advanced to make this true - persisting it is what must wait for the terminal
        boundary."""
        return bool(skill.verified) or skill.name in self._held_verifications

    def reclassify_held_rules(self, skill_name: str, trusted: List[str], unverified: List[str]) -> Tuple[List[str], List[str]]:
        """Moves the rules a held verification covers (its snapshot) from ``unverified`` to ``trusted``, preserving order: the
        rule-level counterpart of `is_effectively_verified`, so a later work unit of the same run does not caution against a
        rule this run already proved."""
        held = self._held_verifications.get(skill_name)
        if held is None or not held.rule_texts:
            return trusted, unverified
        proven = set(held.rule_texts)
        return trusted + [r for r in unverified if r in proven], [r for r in unverified if r not in proven]

    def discard_held_verifications(self) -> int:
        """Drops every held verification, persisting nothing; returns how many were dropped."""
        count = len(self._held_verifications)
        self._held_verifications = {}
        self._run_gap_acknowledged = set()
        return count

    def apply_held_verifications(self) -> List[Dict[str, str]]:
        """Persists the held verifications through the unchanged `mark_verified` / `mark_rules_verified` and empties the
        queue. Returns one ``skill_verification`` failure record per skill that could NOT be persisted (a refused or failed
        `mark_verified`, or an exception); such a skill is neither marked verified nor has its rules flipped. It never
        raises: the candidate's verification result is already established, and a bookkeeping failure must not rewrite it."""
        held, self._held_verifications = list(self._held_verifications.values()), {}
        self._run_gap_acknowledged = set()
        failures: List[Dict[str, str]] = []
        self._persisting = True
        try:
            self._apply_held(held, failures)
        finally:
            self._persisting = False
        return failures

    def _is_shipped_for_this_run(self, skill_name: str) -> bool:
        """True when a RUN would be refused writing this skill because it lives in the shipped library (SKILL_WRITE_SHIPPED_READ_ONLY). Such a
        held verification is not persisted - by design, not a bookkeeping failure - and is never attempted (live run 86235690 logged three
        ERROR refusals for exactly this after a successful commit)."""
        if self.operator:
            return False
        skill = self._resolve_skill(skill_name)
        return bool(skill and skill.source_path) and \
            self.classify_path(os.path.join(skill.source_path, "skill.yaml")) is SkillPathClass.PRODUCT_SHIPPED_READ_ONLY

    def _apply_held(self, held: List[HeldSkillVerification], failures: List[Dict[str, str]]) -> None:
        shipped = [item.skill_name for item in held if self._is_shipped_for_this_run(item.skill_name)]
        if shipped:
            logger.info("Not recording %d verification(s) in Kriya's shipped skill library, which a run never changes: %s",
                        len(shipped), ", ".join(sorted(shipped)))
        for item in held:
            if item.skill_name in shipped:
                continue
            try:
                skill = self.get_skill(item.skill_name)
                if not self.mark_verified(item.skill_name, context=item.context):
                    failures.append({
                        "operation": "skill_verification", "skill": item.skill_name,
                        "error": "skill.yaml was not updated; the skill was not marked verified",
                    })
                    continue
                if self.last_write_committed is False:
                    failures.append({
                        "operation": "skill_verification_commit", "skill": item.skill_name,
                        "error": "skill.yaml was updated but its Git commit failed; the repository holds an uncommitted change",
                    })
                if skill.source_path and item.rule_texts is not None:
                    if mark_rules_verified(skill.source_path, list(item.rule_texts), project=self.project_identity, engine=self) is False:
                        failures.append({
                            "operation": "skill_verification_commit", "skill": item.skill_name,
                            "error": "the rule provenance was updated but its Git commit failed; "
                                     "the repository holds an uncommitted change",
                        })
            except Exception as ex:  # noqa: BLE001 - bookkeeping after a settled verification must never raise; reported, not hidden
                failures.append({
                    "operation": "skill_verification", "skill": item.skill_name,
                    "error": f"{type(ex).__name__}: {ex}",
                })

    def is_gap_acknowledged(self, skill: Skill) -> bool:
        """Whether the human gap prompt is suppressed for ``skill``: a decline Kriya or the operator owns (``skill.yaml`` outside the
        workspace) or one recorded by THIS run for a workspace skill. A workspace skill.yaml's own claim never counts (W3-1)."""
        return bool(skill.verification_gap_acknowledged) or skill.name in self._run_gap_acknowledged

    def mark_gap_acknowledged(self, skill_name: str) -> bool:
        """Marks that the user was asked to strengthen this unverified skill and
        declined, so the rest of this run (and, for a skill Kriya or the operator owns, future runs)
        don't keep re-asking about the same skill.

        W3-1: a skill inside the workspace is project-supplied, and what its skill.yaml says about an acknowledgement is not
        authority (`discover_and_load`), so a decline about it lives only in this engine's in-memory Skill for the run - the same
        run-local owner that holds verifications - and is never written into the project's bytes: the next run asks again."""
        skill = self._resolve_skill(skill_name)
        if skill and skill.source_path and (not self._skill_verification_is_authoritative(skill.source_path) or not self._may_write(skill.source_path)):
            # ... and a skill this engine may not write (C-04: the shipped library, the operator's explicit root, for a run) keeps the
            # decline for the run only as well: a run never writes there, and asking again next run is the fail-safe direction.
            self.last_write_committed = None
            self._run_gap_acknowledged.add(skill.name)
            skill.verification_gap_acknowledged = True       # until the next discover_and_load; `is_gap_acknowledged` is what survives it
            return True
        return self._set_skill_yaml_field(skill_name, "verification_gap_acknowledged", True)

    def mark_unverified(self, skill_name: str) -> bool:
        """Explicit human action resetting a skill's verified status (e.g. they know
        it's stale - a version bump, a deprecated approach) - deliberately manual, not
        triggered automatically by a failing Runtime Verification run, since failure
        attribution to one specific skill among several active ones is unreliable and
        auto-demoting risks skills flip-flopping for reasons unrelated to the skill
        itself. Also clears verification_gap_acknowledged so future runs ask about it
        again rather than silently staying unverified forever."""
        return self._set_skill_yaml_fields(
            skill_name,
            {"verified": False, "verification_gap_acknowledged": False},
            f"Kriya: reset skill '{skill_name}' to unverified"
        )
