"""PLAN-TARGET-GROUNDING-001 (b)/(c): deterministic facts about where the goal's own names live.

The enforce Planner chooses write targets from a file list, a ranked localization map and structural relationships.
Two measured mistakes were not failures of reasoning but of missing facts that Kriya could read exactly:

- a goal that says ``Element.absUrl`` where only Element's supertype declares ``absUrl`` (jsoup): the Planner planned
  the owner the goal named, a file that does not contain the method, in four of four runs;
- a goal about a missing dependency (python-slugify): the Planner planned ``setup.py``, a four-line shim whose own text
  says the metadata lives in ``pyproject.toml``, which holds the dependency declaration.

This module derives those facts - never from model output, only from the current repository files and the structural
index - and renders them as a small, bounded block labelled DERIVED_DETERMINISTIC. It states what was found; it never
says what to change, and a fact that was not found is simply absent. The one place it can refuse a plan is
``delegating_shim_targets``: a manifest edit aimed at a file that delegates to another file which the goal's own
package name occurs in, with that other file unplanned (``validate_plan``, PLAN_TARGETS_DELEGATING_SHIM).
"""
from __future__ import annotations

import ast
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

# Dependency / packaging manifests whose text can declare a name the goal mentions. Matched by base name.
_MANIFEST_NAMES = frozenset({
    "pyproject.toml", "setup.py", "setup.cfg", "Pipfile", "pom.xml", "build.gradle", "build.gradle.kts",
    "settings.gradle", "settings.gradle.kts", "package.json", "Cargo.toml", "go.mod", "MANIFEST.in",
})
_REQUIREMENTS_RE = re.compile(r"^requirements[\w.-]*\.txt$")
_WALK_SKIP = frozenset({".git", ".kriya", ".hg", ".svn", "node_modules", "target", "build", "dist", ".venv", "venv",
                        "__pycache__", ".gradle", ".idea", ".tox"})
_MANIFEST_DEPTH = 2          # directories below the workspace root that are searched
_MAX_MANIFEST_BYTES = 256 * 1024
_MAX_LINE_CHARS = 160
_MAX_TOKENS = 24
_MAX_MANIFEST_HITS = 6
_MAX_MEMBER_FACTS = 6
_MAX_DELEGATE_FACTS = 4
MAX_BLOCK_CHARS = 1800
# PLAN-CALLER-EVIDENCE-001: the callers block has its OWN bound, so the facts above keep the budget they always had (measured on the B1 goal: six manifest lines already
# use about 900 of the 1800 characters). Its size is the demonstrated need: the B1 goal's two methods, four call sites in three files and the declaring file come to
# about 1,600 characters with this repository's path lengths; 2,400 leaves room for one more file-rich member before the list is cut and says so.
_MAX_CALLER_NAMES = 4        # goal-named callables whose callers are read
_MAX_CALLER_FILES = 8        # calling files listed for one of them; the rest are counted, never dropped silently
MAX_CALLER_BLOCK_CHARS = 2400
# What the callers block says when the caller query itself failed: the same NOT ENUMERATED wording as a query that could not enumerate, never an empty answer.
CALLERS_QUERY_FAILED_LINE = 'callers of the goal-named members: NOT ENUMERATED - the caller query failed ({}). This is not "no callers".'

# A hyphen- or underscore-joined name (a package/module/dependency spelling): ``text-unidecode``, ``text_unidecode``.
_COMPOUND_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)+\b")
_BACKTICK_RE = re.compile(r"`([A-Za-z][\w.-]{2,39})`")
# A line that only describes the project (its own name, summary, links) is not a declaration of anything the goal could be
# about: a goal that names the project's package must not match ``name = "<package>"``.
_METADATA_LINE_RE = re.compile(
    r"^\s*(?:name|description|summary|readme|homepage|home-page|repository|documentation|authors?|maintainers?|license|"
    r"keywords|version|url|urls|packages|artifactId|groupId)\b\s*[=:]", re.IGNORECASE)


def _canonical(token: str) -> str:
    return token.lower().replace("_", "-")


def goal_package_tokens(goal: str) -> List[str]:
    """Canonical spellings (lower case, ``_`` -> ``-``) of the compound names and code-formatted names a goal writes,
    in first-mention order, bounded. ``text_unidecode`` and ``text-unidecode`` are one token."""
    seen: Dict[str, None] = {}
    for match in list(_COMPOUND_RE.finditer(goal or "")) + list(_BACKTICK_RE.finditer(goal or "")):
        raw = match.group(1) if match.re is _BACKTICK_RE else match.group(0)
        token = _canonical(raw)
        if 3 <= len(token) <= 40 and not token.startswith("test-"):
            seen.setdefault(token, None)
    return list(seen)[:_MAX_TOKENS]


def _is_manifest(name: str) -> bool:
    return name in _MANIFEST_NAMES or bool(_REQUIREMENTS_RE.match(name))


def manifest_files(workspace_path: str) -> List[str]:
    """Workspace-relative paths of the manifests within ``_MANIFEST_DEPTH`` directories of the root, sorted."""
    found: List[str] = []
    root = os.path.abspath(workspace_path)
    for directory, subdirs, files in os.walk(root):
        depth = 0 if directory == root else os.path.relpath(directory, root).count(os.sep) + 1
        subdirs[:] = sorted(d for d in subdirs if d not in _WALK_SKIP and not d.startswith("."))
        if depth >= _MANIFEST_DEPTH:
            subdirs[:] = []
        for name in sorted(files):
            if _is_manifest(name):
                found.append(os.path.relpath(os.path.join(directory, name), root).replace(os.sep, "/"))
    return sorted(found)


def _read_text(workspace_path: str, rel: str) -> Optional[str]:
    path = os.path.join(workspace_path, rel)
    try:
        if os.path.getsize(path) > _MAX_MANIFEST_BYTES:
            return None
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


@dataclass(frozen=True)
class ManifestHit:
    token: str
    path: str
    line: int
    text: str


def manifest_hits(goal: str, workspace_path: str) -> List[ManifestHit]:
    """Where the goal's compound names occur in the workspace's manifests (whole-token, ``_`` ~ ``-``), first hit per
    (token, file), ordered by file then line, bounded."""
    tokens = goal_package_tokens(goal)
    if not tokens:
        return []
    patterns = {token: re.compile(r"(?<![A-Za-z0-9._-])" + re.escape(token) + r"(?![A-Za-z0-9_-])") for token in tokens}
    hits: List[ManifestHit] = []
    for rel in manifest_files(workspace_path):
        text = _read_text(workspace_path, rel)
        if text is None:
            continue
        found: set = set()
        for number, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith(("#", "//", "<!--")) or "://" in stripped or _METADATA_LINE_RE.match(line):
                continue  # a comment, a link or a project-description line declares nothing
            canonical = _canonical(line)
            for token, pattern in patterns.items():
                if token not in found and pattern.search(canonical):
                    found.add(token)
                    hits.append(ManifestHit(token, rel, number, line.strip()[:_MAX_LINE_CHARS]))
    return hits[:_MAX_MANIFEST_HITS]


def is_bare_setup_shim(source: str) -> bool:
    """A Python ``setup.py`` whose only statements are a docstring, imports and ONE ``setup()`` call without arguments:
    it declares nothing itself, so any metadata comes from elsewhere. Anything else (arguments, assignments, control
    flow other than an ``if __name__`` guard around that single call) is not a shim."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False
    calls = 0
    body = list(tree.body)
    for node in body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            func = node.value.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            if name == "setup" and not node.value.args and not node.value.keywords:
                calls += 1
                continue
        return False
    return calls == 1


def _static_project_table(pyproject_text: str) -> bool:
    return re.search(r"^\[project\]\s*$", pyproject_text, re.MULTILINE) is not None


def delegating_shims(workspace_path: str) -> Dict[str, str]:
    """{shim path: delegate path} for the delegating shims the workspace contains: a bare ``setup.py`` beside a
    ``pyproject.toml`` that carries a static ``[project]`` table (the metadata lives there)."""
    shims: Dict[str, str] = {}
    for rel in manifest_files(workspace_path):
        if os.path.basename(rel) != "setup.py":
            continue
        directory = os.path.dirname(rel)
        delegate = f"{directory}/pyproject.toml" if directory else "pyproject.toml"
        setup_text = _read_text(workspace_path, rel)
        project_text = _read_text(workspace_path, delegate)
        if setup_text is not None and project_text is not None and is_bare_setup_shim(setup_text) \
                and _static_project_table(project_text):
            shims[rel] = delegate
    return shims


def delegating_shim_targets(goal: str, workspace_path: str) -> Dict[str, str]:
    """The planning constraint: {shim: delegate} for the shims whose DELEGATE contains a name the goal writes. Without
    such a hit the goal gives no reason to suspect the shim, and an edit of it is left to the ordinary gates."""
    shims = delegating_shims(workspace_path)
    if not shims:
        return {}
    delegates_hit = {hit.path for hit in manifest_hits(goal, workspace_path)}
    return {shim: delegate for shim, delegate in shims.items() if delegate in delegates_hit}


@dataclass
class GoalFacts:
    members: List[str] = field(default_factory=list)
    manifests: List[ManifestHit] = field(default_factory=list)
    shims: Dict[str, str] = field(default_factory=dict)
    delegates: List[str] = field(default_factory=list)
    callers: List[str] = field(default_factory=list)

    def empty(self) -> bool:
        return not (self.members or self.manifests or self.shims or self.delegates or self.callers)


def member_facts(view: Any, goal: str) -> List[str]:
    """One line per goal-stated ``Owner.member`` that ``Owner`` does not declare and a supertype does."""
    from kriya.code_intel import locate as loc

    lines: List[str] = []
    for name in loc.extract_signals(goal).qualified:
        if "." not in name:
            continue
        owner, member = name.rsplit(".", 1)
        owner_types = [s for s in view.find_symbol(owner) if s.is_type]
        if not owner_types:
            continue
        inherited = view.inherited_members(owner, member)
        if not inherited:
            continue
        declared = ", ".join(f"{s.lookup_key} at {s.path}:{s.declaration.start_line}" for s in inherited[:3])
        more = f" (+{len(inherited) - 3} more)" if len(inherited) > 3 else ""
        lines.append(f"{owner}.{member}: {owner_types[0].lookup_key} ({owner_types[0].path}) does not declare "
                     f"{member}; a supertype declares it: {declared}{more}")
        if len(lines) >= _MAX_MEMBER_FACTS:
            break
    return lines


def delegate_facts(view: Any, goal: str) -> List[str]:
    """BACKEND-READINESS-V2 (T2): one line per goal-named ``Owner.member`` whose returned value is computed by another
    project method. Live: the goal named ``Element.absUrl``; its declaration (Node.absUrl) only ends in
    ``return StringUtil.resolve(...)``, so the behaviour the goal describes lives in the callee, yet two candidates were
    written into the delegate (one reimplemented the resolution there and broke eight existing tests, the other fixed
    only half of it). The Planner had even listed the callee as a preserved reference. Read from the member's own source and
    the structural index: the LAST ``return`` of a Java member whose expression calls ``Type.method(`` on a project type that
    declares ``method`` (another file), for a goal-named member with exactly ONE declaration. Names where the value comes
    from; never says what to change. Java only."""
    from kriya.code_intel import locate as loc
    from kriya.code_intel.delegation import delegate_targets

    lines: List[str] = []
    for name in loc.extract_signals(goal).qualified:
        if "." not in name:
            continue
        owner, member = name.rsplit(".", 1)
        declared = [s for s in view.find_symbol(f"{owner}.{member}") if s.is_callable and s.path.endswith(".java")]
        declared = declared or [s for s in view.inherited_members(owner, member) if s.is_callable and s.path.endswith(".java")]
        if len(declared) != 1:
            continue  # an overloaded name (a setup call in an example) does not say which declaration the goal means
        for symbol in declared:
            source = view.get_member(symbol.symbol_id)
            targets = delegate_targets(view, symbol, source.text) if source else []
            if not targets:
                continue
            callee_type, callee = targets[0].lookup_key.rsplit(".", 2)[-2:]
            where = ", ".join(f"{t.path}:{t.declaration.start_line}" for t in targets[:3])
            more = f" (+{len(targets) - 3} more)" if len(targets) > 3 else ""
            lines.append(f"{symbol.lookup_key} ({symbol.path}:{symbol.declaration.start_line}) returns the result of "
                         f"{callee_type}.{callee}(...); that method is declared at {where}{more}")
            if len(lines) >= _MAX_DELEGATE_FACTS:
                return lines
    return lines


def _caller_lines(result: Any) -> List[str]:
    """The lines for one ``CallersResult``: one summary line that always states the totals and whether the enumeration is complete, then one line per calling file
    (production before test). A state that enumerated nothing says so and says it is NOT "no callers"."""
    # The states and call classes through the PUBLIC code-intelligence module (the service), which holds the model as ``ci``.
    from kriya.code_intel.service import MAX_CALLER_MENTIONS, ci

    targets = list(result.targets)
    keys = ", ".join(dict.fromkeys(t.lookup_key for t in targets))
    declared = "; ".join(f"{t.path}:{t.declaration.start_line}" for t in targets[:3]) + (f" (+{len(targets) - 3} more)" if len(targets) > 3 else "")
    overloads = (f"; {len(targets)} declarations share this name and a call is not attributed to one of them" if len(targets) > 1 else "")
    head = f"callers of {keys} (declared {declared}{overloads})"
    if result.state == ci.CALLERS_UNSUPPORTED_LANGUAGE:
        return [f"{head}: NOT ENUMERATED - call sites are read for Java only. This is not \"no callers\"."]
    if result.state == ci.CALLERS_NO_TERM_INDEX:
        return [f"{head}: NOT ENUMERATED - this index has no identifier-term table. This is not \"no callers\"."]
    if result.state == ci.CALLERS_TOO_MANY_MENTIONS:
        return [f"{head}: NOT ENUMERATED - {result.mention_count} indexed members mention this name, more than the {MAX_CALLER_MENTIONS} one answer reads. "
                "This is not \"no callers\"."]
    if result.state not in (ci.CALLERS_COMPLETE, ci.CALLERS_UNREADABLE_FILES):
        return [f"{head}: NOT ENUMERATED - the index answered {result.state}. This is not \"no callers\"."]
    structural, ambiguous = result.of_class(ci.CALL_STRUCTURAL_CANDIDATE), result.of_class(ci.CALL_AMBIGUOUS)
    excluded = result.of_class(ci.CALL_EXCLUDED)
    listed = [*structural, *ambiguous]
    unreadable = list(result.unreadable)
    completeness = ("COMPLETE for the indexed members" if result.state == ci.CALLERS_COMPLETE else
                    f"INCOMPLETE - {len(unreadable)} mentioning file(s) could not be read in full ({', '.join(unreadable[:3])}"
                    f"{f' (+{len(unreadable) - 3} more)' if len(unreadable) > 3 else ''}); their calls are not all known")
    by_file: Dict[str, List[Any]] = {}
    for site in listed:
        by_file.setdefault(site.path, []).append(site)
    production = sum(1 for site in listed if not site.in_test)
    found = (f"{len(listed)} written call site(s) in {len(by_file)} file(s) - {production} production, {len(listed) - production} test; "
             f"{len(structural)} name the declaring type, {len(ambiguous)} ambiguous{' (nothing written decides the receiver)' if ambiguous else ''}"
             if listed else "no written call found in the indexed members")
    other = f"; {len(excluded)} call(s) of the same name on another type are not counted" if excluded else ""
    lines = [f"{head}: {found}{other}. {completeness}."]
    declaring = {t.path for t in targets}
    ordered = sorted(by_file, key=lambda path: (all(site.in_test for site in by_file[path]), path))
    for path in ordered[:_MAX_CALLER_FILES]:
        sites = by_file[path]
        classes = {site.classification for site in sites}
        kind = "names the declaring type" if classes == {ci.CALL_STRUCTURAL_CANDIDATE} else "ambiguous" if classes == {ci.CALL_AMBIGUOUS} else "mixed"
        where = "test" if all(site.in_test for site in sites) else "production"
        lines.append(f"  {path}:{','.join(str(line) for line in sorted({site.line for site in sites}))} [{where}; {kind}]"
                     f"{' (the declaring file)' if path in declaring else ''}")
    if len(ordered) > _MAX_CALLER_FILES:
        rest = ordered[_MAX_CALLER_FILES:]
        lines.append(f"  (+{len(rest)} more file(s) with {sum(len(by_file[path]) for path in rest)} call site(s) not listed)")
    return lines


def caller_facts(view: Any, goal: str) -> List[str]:
    """PLAN-CALLER-EVIDENCE-001: where the callables the goal names as ``Owner.member`` are called, from the structural index over the current files
    (``CodeIntelligenceService.callers_of``, the query ``find_callers`` answers with). MEASURED (Brownfield B1 run 2): the goal said "migrate every existing caller of
    the two ConfigUtils methods", the Planner request held no caller of either, and the Planner planned two unrelated files and a scope that excluded the module holding
    two of the three real callers. Evidence only: nothing here selects, adds or authorizes a planned file. A name that is not an indexed callable gets no line (the
    block's own rule: a name with no line was not found)."""
    from kriya.code_intel import locate as loc

    lines: List[str] = []
    seen: set = set()
    read = skipped = 0
    for name in dict.fromkeys(loc.extract_signals(goal).qualified):
        if "." not in name:
            continue
        targets = [s for s in view.find_symbol(name)
                   if s.is_callable and s.kind != "constructor" and (s.lookup_key == name or s.lookup_key.endswith("." + name))]
        identity = tuple(sorted(s.symbol_id for s in targets))
        if not targets or identity in seen:
            continue
        seen.add(identity)
        if read >= _MAX_CALLER_NAMES:
            skipped += 1
            continue
        read += 1
        result = view.callers_of(name)
        if result.targets:
            lines.extend(_caller_lines(result))
    if skipped:
        lines.append(f"(+{skipped} more goal-named member(s): their callers were not read)")
    return lines


def external_callee_member_hints(view: Any, goal: str) -> Dict[str, List[str]]:
    """LOCALIZATION-EXTERNAL-CALLEE-FLOOR-001 (MR-2 run 7). MEASURED: the commons-text goal said "replace each of the 11 calls of the form
    Validate.isTrue(x != null, ...)"; the model-consulted localization (at most 3 targets by its own contract) chose two of the four
    StringSubstitutor setters, the Developer's package held only those two members, and the two String setters stayed unmigrated -
    ``caller_facts`` answers nothing for Validate: it is a dependency's type, not an indexed callable of this repository.

    For every ``Type.member`` the goal names whose type this repository does not declare, the written call sites the term index and the
    syntax tree find (``CodeIntelligenceService.external_callers_of``), keeping only structural candidates (the receiver names that type
    and the file imports it by name), mapped to the member holding each call: path -> member ids (``Type.member`` relative to the file's
    package, the member-hint form). Evidence for context only: the known-target package keeps only the unit's own target files and
    validates every id against the current member boundaries; nothing here authorizes a file or claims complete coverage. A callee the
    repository declares is ``caller_facts``'s; a bounded or unreadable answer contributes nothing."""
    from kriya.code_intel import locate as loc
    from kriya.code_intel.service import ci

    hints: Dict[str, List[str]] = {}
    for name in dict.fromkeys(loc.extract_signals(goal).qualified):
        owner, _, member = name.rpartition(".")
        simple = owner.rpartition(".")[2]
        if not owner or not simple[:1].isupper() or not member[:1].islower() or view.find_symbol(name):
            continue
        result = view.external_callers_of(owner, member)
        if result.state not in (ci.CALLERS_COMPLETE, ci.CALLERS_UNREADABLE_FILES):
            continue
        for site in result.sites:
            if site.classification != ci.CALL_STRUCTURAL_CANDIDATE or not site.enclosing_key or site.enclosing_kind not in ("method", "constructor"):
                continue
            structure = view.current_structure(site.path)
            namespace = getattr(structure, "namespace", "") or ""
            prefix = f"{namespace}." if namespace else ""
            member_id = site.enclosing_key[len(prefix):] if prefix and site.enclosing_key.startswith(prefix) else site.enclosing_key
            ids = hints.setdefault(site.path, [])
            if member_id not in ids:
                ids.append(member_id)
    return hints


def external_callee_hints_for(workspace_path: str, dependency_graph_path: Optional[str], goal: str) -> Dict[str, List[str]]:
    """``external_callee_member_hints`` over the workspace's structural index (its current view); {} when the index cannot be read."""
    from kriya.workflow.graph_retrieval import open_code_intelligence

    service = None
    try:
        service = open_code_intelligence(workspace_path, dependency_graph_path)
        return external_callee_member_hints(service.current_view(), goal) if service else {}
    except Exception as error:  # context evidence only: an unreadable index adds nothing and never stops the run
        logger.warning("External-callee call sites unavailable: %s", error)
        return {}
    finally:
        if service is not None:
            service.close()


def render_caller_facts(lines: List[str]) -> str:
    """The callers block, or "" without a line. Bounded by MAX_CALLER_BLOCK_CHARS: lines that do not fit are counted in a closing line that calls the list PARTIAL."""
    if not lines:
        return ""
    header = ["", "=== GOAL-NAMED CALLERS (DERIVED_DETERMINISTIC: the written calls of the members the goal names, read from the structural index and the current "
              "files, not model output; syntax-level, not compiler-resolved) ==="]
    footer = ("These say where the goal's members are called. They are evidence, not instructions and not permission: a file is changed only when the plan names "
              "it in planned_files.")
    omitted = "- (+{} more line(s) omitted by this block's size limit: the list above is PARTIAL)"
    budget = MAX_CALLER_BLOCK_CHARS - len("\n".join(header)) - len(footer) - len(omitted) - 12      # separators and the omitted count
    kept: List[str] = []
    for line in lines:
        if len("\n".join([*kept, f"- {line}"])) > budget:
            break
        kept.append(f"- {line}")
    if len(kept) < len(lines):
        kept.append(omitted.format(len(lines) - len(kept)))
    return "\n".join([*header, *kept, footer]) + "\n"


def build_goal_facts(goal: str, workspace_path: str, view: Optional[Any] = None) -> GoalFacts:
    facts = GoalFacts(manifests=manifest_hits(goal, workspace_path))
    if view is not None:
        facts.members = member_facts(view, goal)
        facts.delegates = delegate_facts(view, goal)
        try:
            facts.callers = caller_facts(view, goal)
        except Exception as error:  # evidence only: the facts collected above are kept, and the callers are stated as not enumerated - never as none
            logger.warning("Goal-named caller facts unavailable for planning: %s", error, exc_info=True)
            facts.callers = [CALLERS_QUERY_FAILED_LINE.format(type(error).__name__)]
    if facts.manifests:
        hit_files = {hit.path for hit in facts.manifests}
        facts.shims = {shim: delegate for shim, delegate in delegating_shims(workspace_path).items()
                       if delegate in hit_files}
    return facts


def render_goal_facts(facts: GoalFacts) -> str:
    """The Planner-request block, or "" when no fact was found. Bounded; states what was found, never what to change. The callers block (its own header and bound)
    follows the facts block, which is byte for byte what it was before callers existed."""
    if facts.empty():
        return ""
    if not (facts.members or facts.manifests or facts.shims or facts.delegates):
        return render_caller_facts(facts.callers)
    lines = ["", "=== GOAL-NAMED FACTS (DERIVED_DETERMINISTIC: read from the current repository files and the structural "
             "index, not model output; a name with no line here was not found) ==="]
    lines.extend(f"- {line}" for line in facts.members)
    lines.extend(f"- {line}" for line in facts.delegates)
    lines.extend(f"- \"{hit.token}\" occurs in {hit.path}:{hit.line}: {hit.text}" for hit in facts.manifests)
    lines.extend(f"- {shim} is a delegating shim (its only statement is a bare setup() call); the packaging metadata "
                 f"it delegates to is declared in {delegate}" for shim, delegate in sorted(facts.shims.items()))
    lines.append("These say where the goal's names live. They are not instructions about what to change.")
    return "\n".join(lines)[:MAX_BLOCK_CHARS] + "\n" + render_caller_facts(facts.callers)


def goal_facts_block(dependency_graph_path: Optional[str], workspace_path: str, goal: str) -> str:
    """The rendered block for ``goal`` over the workspace and its structural index (``dependency_graph_path``; None or a
    missing index leaves the member facts out). Never raises into planning: an unreadable index is logged and the
    manifest facts still render."""
    from kriya.workflow.graph_retrieval import open_code_intelligence

    service = None
    try:
        service = open_code_intelligence(workspace_path, dependency_graph_path)
        return render_goal_facts(build_goal_facts(goal, workspace_path, service.current_view() if service else None))
    except Exception as error:  # evidence only: planning proceeds without the block
        logger.warning("Goal-named facts unavailable for planning: %s", error)
        return ""
    finally:
        if service is not None:
            service.close()


_DEVELOPER_FACTS_CACHE: Dict[Tuple[Any, ...], str] = {}


def developer_goal_facts(goal_text: str, workspace_path: str, dependency_graph_path: Optional[str]) -> str:
    """The same GOAL-NAMED FACTS block the Planner was given, for the Developer's request (BACKEND-READINESS-V2, T2: measured,
    the Planner had it in 7 of 15 runs and the Developer in 0 of 52 requests). ``goal_text`` is a subtask goal that may
    carry the Planner's own strategy: only the user's authoritative section is read, so the Planner's word choices never
    become facts. Same function, same inputs, same output as the Planner's block; "" when no fact was found."""
    from kriya.agents.contracts import AUTHORITATIVE_GOAL_SECTION_HEADER, PLANNED_IMPLEMENTATION_SECTION_HEADER

    text = goal_text
    if AUTHORITATIVE_GOAL_SECTION_HEADER in text:
        text = text.split(AUTHORITATIVE_GOAL_SECTION_HEADER, 1)[1].split(PLANNED_IMPLEMENTATION_SECTION_HEADER, 1)[0]
    # One block per (goal, workspace, index state): the Developer request is rebuilt for every attempt and file.
    try:
        stamp = os.stat(dependency_graph_path).st_mtime_ns if dependency_graph_path else None
    except OSError:
        stamp = None
    key = (text, workspace_path, dependency_graph_path, stamp)
    if key not in _DEVELOPER_FACTS_CACHE:
        if len(_DEVELOPER_FACTS_CACHE) >= 16:
            _DEVELOPER_FACTS_CACHE.clear()
        _DEVELOPER_FACTS_CACHE[key] = goal_facts_block(dependency_graph_path, workspace_path, text)
    return _DEVELOPER_FACTS_CACHE[key]


ORIGINAL_SOURCE_HEADER = ("=== GOAL-NAMED ORIGINAL SOURCE (DERIVED_DETERMINISTIC, READ-ONLY: the exact current bytes, before this run's "
                          "changes, of members the goal names that live outside the files this unit may write; read from the "
                          "workspace through the read authority, never from this run's candidate) ===")
_MAX_ORIGINAL_MEMBERS = 6
_MAX_ORIGINAL_CHARS = 12000


@dataclass(frozen=True)
class OriginalMemberSource:
    path: str
    member_id: str
    start_line: int
    end_line: int
    file_revision: str
    body: str
    # The owner file's own top-level import declarations, verbatim (a body's meaning depends on them: ``toList()`` is
    # ``Collectors.toList`` - a mutable list - only through ``import static java.util.stream.Collectors.toList``).
    imports: str = ""


_IMPORT_LINE = re.compile(r"^(?:import\s|from\s+\S+\s+import\s)")


def _import_declarations(content: str) -> str:
    return "\n".join(line for line in content.splitlines() if _IMPORT_LINE.match(line))


def _authoritative_goal_text(goal_text: str) -> str:
    from kriya.agents.contracts import AUTHORITATIVE_GOAL_SECTION_HEADER, PLANNED_IMPLEMENTATION_SECTION_HEADER

    if AUTHORITATIVE_GOAL_SECTION_HEADER in goal_text:
        return goal_text.split(AUTHORITATIVE_GOAL_SECTION_HEADER, 1)[1].split(PLANNED_IMPLEMENTATION_SECTION_HEADER, 1)[0]
    return goal_text


def goal_named_original_members(view: Any, goal: str, workspace_path: str, write_scope: Sequence[str]) -> List[OriginalMemberSource]:
    """CLI-LIVE2-EXTRACTION-ORIGINAL-SOURCE-001: the members the goal names as ``Owner.member`` (the same structural-index
    resolution as ``caller_facts``: indexed callables, never a constructor) whose declaring file is NOT in ``write_scope``,
    each as its exact current workspace body. MEASURED (CLI live2): s1 had to create the class the logic of
    ``ConfigUtils.parseCommaSeparatedNames``/``...UniqueNames`` moves into; ConfigUtils.java belonged to the later unit s2,
    so none of s1's three Developer requests held either body and the model re-wrote the logic non-equivalently.

    Evidence only, never authority: no path is added to any write scope or known-target package; a file the read authority
    denies, a member the current file no longer has (validated against the file's own member boundaries, nothing invented)
    or an unsupported language contributes nothing. The workspace is the pre-mutation copy (the candidate lives in the
    run's worktree), so a repair after a later unit rewrote the owner still sees the ORIGINAL behaviour. Bounded."""
    from kriya.code_intel import locate as loc
    from kriya.policy.filesystem import AuthorizedFileReader, PolicyDeniedError
    from kriya.workflow.context_source import (
        CurrentSourceResolver,
        boundaries_matching_member_id,
        extract_member_body,
        member_boundaries_for,
    )

    scope = set(write_scope)
    reader = AuthorizedFileReader(workspace_path)
    resolver = CurrentSourceResolver(workspace_path, None)
    found: List[OriginalMemberSource] = []
    seen: set = set()
    for name in dict.fromkeys(loc.extract_signals(goal).qualified):
        if "." not in name or len(found) >= _MAX_ORIGINAL_MEMBERS:
            continue
        for symbol in view.find_symbol(name):
            if not (symbol.is_callable and symbol.kind != "constructor"
                    and (symbol.lookup_key == name or symbol.lookup_key.endswith("." + name))):
                continue
            if symbol.path in scope or (symbol.path, symbol.lookup_key) in seen:
                continue
            seen.add((symbol.path, symbol.lookup_key))
            try:
                reader.raise_if_denied(os.path.join(workspace_path, symbol.path))
            except PolicyDeniedError:
                continue
            resolved = resolver.resolve(symbol.path)
            if not resolved.exists:
                continue
            boundaries = member_boundaries_for(symbol.path, resolved.content) or []
            namespace = getattr(view.current_structure(symbol.path), "namespace", "") or ""
            local = symbol.lookup_key[len(namespace) + 1:] if namespace and symbol.lookup_key.startswith(namespace + ".") else symbol.lookup_key
            for boundary in boundaries_matching_member_id(boundaries, local):
                if len(found) >= _MAX_ORIGINAL_MEMBERS:
                    break
                found.append(OriginalMemberSource(symbol.path, local, boundary.start_line, boundary.end_line, resolved.revision,
                                                  extract_member_body(resolved.content, boundary.start_line, boundary.end_line),
                                                  _import_declarations(resolved.content)))
    return found


def render_original_members(members: Sequence[OriginalMemberSource]) -> str:
    """The Developer-request block, or "" when nothing was found. A member that would pass the character bound is named
    as omitted, never cut."""
    if not members:
        return ""
    blocks: List[str] = []
    used = 0
    omitted: List[str] = []
    headed: set = set()
    for item in members:
        block = (f"--- {item.path}::{item.member_id} (lines {item.start_line}-{item.end_line}, file revision "
                 f"{item.file_revision[:16]}) ---\n{item.body}")
        if item.path not in headed and item.imports:
            block = f"--- {item.path} import declarations (verbatim) ---\n{item.imports}\n{block}"
        if used + len(block) <= _MAX_ORIGINAL_CHARS:
            headed.add(item.path)
        if used + len(block) > _MAX_ORIGINAL_CHARS:
            omitted.append(f"{item.path}::{item.member_id}")
            continue
        blocks.append(block)
        used += len(block)
    lines = ["", "", ORIGINAL_SOURCE_HEADER, *blocks]
    if omitted:
        lines.append("Omitted (size bound): " + ", ".join(omitted))
    lines.append("These are the bodies as they exist before this run. This unit cannot edit their files.")
    return "\n".join(lines) + "\n"


def developer_goal_original_source(goal_text: str, workspace_path: str, dependency_graph_path: Optional[str],
                                   write_scope: Optional[Sequence[str]]) -> Tuple[str, List[OriginalMemberSource]]:
    """``goal_named_original_members`` for one bounded unit (its write allow-list), over the user's authoritative goal only
    (the Planner's strategy text never names what is fetched). ("", []) for a unit without an allow-list (every file is
    then writable: there is no "outside" to show) or when the index cannot be read."""
    if not write_scope:
        return "", []
    from kriya.workflow.graph_retrieval import open_code_intelligence

    service = None
    try:
        service = open_code_intelligence(workspace_path, dependency_graph_path)
        if service is None:
            return "", []
        members = goal_named_original_members(service.current_view(), _authoritative_goal_text(goal_text), workspace_path, write_scope)
        return render_original_members(members), members
    except Exception as error:  # context evidence only: an unreadable index adds nothing and never stops the run
        logger.warning("Goal-named original source unavailable: %s", error)
        return "", []
    finally:
        if service is not None:
            service.close()


def shim_plan_errors(plan_files: List[Tuple[str, str, str]], shims: Dict[str, str]) -> List[str]:
    """Pure helper for ``validate_plan``: ``plan_files`` is [(subtask id, path, action)]. One error naming each subtask
    that MODIFIES a shim while the shim's delegate is planned by no subtask."""
    planned = {path for _sid, path, _action in plan_files}
    return [f"{sid}:{path}" for sid, path, action in plan_files
            if action == "modify" and path in shims and shims[path] not in planned]


# --- PLAN-NEW-TYPE-FILE-001 (B1 run 6, 2026-11-23, MEASURED) -----------------------------------------------------------------------------------------------------------
# The operator's goal said "move the logic ... into a new public utility class in the same module"; both Planner drafts planned only `modify ConfigUtils.java` for the
# unit whose own description was "Create a new public utility class", validation passed, and the Developer - allowed to touch only ConfigUtils.java - put a second public
# class into it (javac: "class CommaSeparatedUtils is public, should be declared in a file named CommaSeparatedUtils.java"). Java places a PUBLIC top-level type in its own
# file, so such a goal is executable only by a plan that CREATES a new .java file in a main source root. The obligation is read from the operator's goal alone (never from
# Planner prose, `provides` names or javac text), by one anchored phrase, and only where the repository is a Java source layout; anything it cannot read with certainty
# (a nested/inner/static/test type, an unverified module, no `src/main/java`) yields NO obligation - a missed obligation leaves the earlier behaviour, a wrong one would
# refuse a valid plan. A type name binds only when the goal states it explicitly ("named X", "called X", or a `code span`); a name is never invented. The obligation is a
# planning constraint for ``validate_plan`` (PLAN_NEW_TYPE_FILE_UNPLANNED), never a requirement claim: the sealed contract and its closers are untouched.
# The phrase is case-insensitive; a stated name is a Java type name (an upper-case first letter), so "named after ..." binds nothing.
_NEW_PUBLIC_TYPE_RE = re.compile(
    r"\b(?i:new\s+public\s+(?:(?:final|abstract|utility|helper)\s+)*(?P<kind>class|interface|enum|record))\b"
    r"(?:\s+(?i:named|called)\s+`?(?P<named>[A-Z][\w$]*)`?|\s+`(?P<span>[A-Z][\w$]*)`)?")
# Words that, between the match and the end of its clause, make the type a member of another type (no file of its own) or otherwise uncertain.
_NOT_TOP_LEVEL_RE = re.compile(r"\b(?:nested|inner|inside|within|member)\b", re.IGNORECASE)
_CLAUSE_END_RE = re.compile(r"[,.;:\n]")
_GOAL_MODULE_RE = re.compile(r"\bin\s+the\s+`?(?P<module>[A-Za-z0-9][\w.-]*)`?\s+module\b", re.IGNORECASE)
_JAVA_MAIN_ROOT = "src/main/java"
_JAVA_BUILD_FILES = ("pom.xml", "build.gradle", "build.gradle.kts")


@dataclass(frozen=True)
class RequiredNewType:
    """One new public top-level Java type the operator's goal requires - a NECESSARY planning condition (a plan that creates no file for it cannot satisfy the goal),
    never a proof that a plan satisfies the goal. ``source_root`` is the repository-relative main source root the type's file must be created
    under (``<module>/src/main/java/``) when the goal names one existing module, else None: any ``.../src/main/java/`` root. ``name`` only when the goal states it."""
    kind: str
    name: Optional[str]
    source_root: Optional[str]
    statement: str


def _java_module_root(workspace_path: str, module: str) -> Optional[str]:
    """``<module>/src/main/java/`` when ``module`` is a directory of the workspace with a Java build file and that source root, else None."""
    if module in (".", "..") or "/" in module or "\\" in module:
        return None
    directory = os.path.join(workspace_path, module)
    if not os.path.isdir(os.path.join(directory, *_JAVA_MAIN_ROOT.split("/"))):
        return None
    if not any(os.path.isfile(os.path.join(directory, name)) for name in _JAVA_BUILD_FILES):
        return None
    return f"{module}/{_JAVA_MAIN_ROOT}/"


def _has_java_main_root(workspace_path: str) -> bool:
    """A Java main source root at the workspace root or one directory below it (a Maven/Gradle module)."""
    if os.path.isdir(os.path.join(workspace_path, *_JAVA_MAIN_ROOT.split("/"))):
        return True
    try:
        entries = sorted(os.listdir(workspace_path))
    except OSError:
        return False
    return any(entry not in _WALK_SKIP and os.path.isdir(os.path.join(workspace_path, entry, *_JAVA_MAIN_ROOT.split("/"))) for entry in entries)


def required_new_java_types(goal: str, workspace_path: str) -> List[RequiredNewType]:
    """The new public top-level Java types the operator's goal requires (see the PLAN-NEW-TYPE-FILE-001 note above). Empty when the goal states none with certainty or
    the workspace has no Java main source root."""
    text = goal or ""
    matches = []
    for match in _NEW_PUBLIC_TYPE_RE.finditer(text):
        clause_end = _CLAUSE_END_RE.search(text, match.end())
        tail = text[match.end():clause_end.start() if clause_end else len(text)]
        if _NOT_TOP_LEVEL_RE.search(tail):
            continue
        matches.append(match)
    if not matches or not _has_java_main_root(workspace_path):
        return []
    modules = {root for root in (_java_module_root(workspace_path, m.group("module")) for m in _GOAL_MODULE_RE.finditer(text)) if root}
    source_root = next(iter(modules)) if len(modules) == 1 else None    # two named modules: which one holds the type is not established
    required = [RequiredNewType(kind=m.group("kind").lower(), name=m.group("named") or m.group("span"), source_root=source_root, statement=m.group(0))
                for m in matches]
    # A rerun on a workspace that already holds the NAMED type's file (an earlier run delivered it) owes no second create: the type is identified exactly by its
    # file name under the required root. An UNNAMED type cannot be identified in an existing tree, so its obligation stands (fail-closed: the operator restates the goal).
    return [need for need in required if not (need.name and _type_file_exists(workspace_path, need.source_root, need.name))]


def _type_file_exists(workspace_path: str, source_root: Optional[str], name: str) -> bool:
    """Whether ``<name>.java`` exists under ``source_root`` (else under any main source root at the workspace root or one directory below)."""
    roots = [source_root] if source_root else [_JAVA_MAIN_ROOT + "/"] + [
        f"{entry}/{_JAVA_MAIN_ROOT}/" for entry in sorted(os.listdir(workspace_path)) if entry not in _WALK_SKIP]
    target = f"{name}.java"
    for root in roots:
        top = os.path.join(workspace_path, *root.strip("/").split("/"))
        if not os.path.isdir(top):
            continue
        for _directory, subdirectories, files in os.walk(top):
            subdirectories[:] = [d for d in subdirectories if d not in _WALK_SKIP]
            if target in files:
                return True
    return False


def new_type_plan_errors(plan_files: List[Tuple[str, str, str, str]], required: List[RequiredNewType]) -> List[RequiredNewType]:
    """Pure helper for ``validate_plan``: ``plan_files`` is [(subtask id, path, action, execution role)]. The required types no planned file can hold: a ``create`` of a
    ``.java`` file by a non-verification unit under the required source root (any main source root when none is established), named ``<name>.java`` when the goal names
    the type. Named obligations are matched first; each planned file satisfies at most one obligation."""
    candidates = [path for _sid, path, action, role in plan_files
                  if action == "create" and path.endswith(".java") and role != "verification" and f"/{_JAVA_MAIN_ROOT}/" in f"/{path}"]

    def fits(path: str, need: RequiredNewType) -> bool:
        if need.source_root is not None and not path.startswith(need.source_root):
            return False
        return need.name is None or os.path.basename(path) == f"{need.name}.java"

    unmet: List[RequiredNewType] = []
    for need in sorted(required, key=lambda item: item.name is None):
        chosen = next((path for path in candidates if fits(path, need)), None)
        if chosen is None:
            unmet.append(need)
        else:
            candidates.remove(chosen)
    return unmet


# INVARIANT-SCOPE-RECONCILIATION-001 (B1 run 10): a goal requirement that explicitly requires migrating callers ("Migrate every
# existing caller of the two ConfigUtils methods in this repository") - the verb and "caller(s)" in one sentence.
_CALLER_MIGRATION_RE = re.compile(
    r"\b(?:migrate|update|change|switch|port|rewrite|move)\b[^.;]*\bcallers?\b|\bcallers?\b[^.;]*\b(?:migrate|update|change|switch|port|rewrite|move)d?\b",
    re.IGNORECASE)


def goal_authorized_caller_paths(view: Any, goal: str, requirement_texts: List[str]) -> List[str]:
    """INVARIANT-SCOPE-RECONCILIATION-001: the files the GOAL itself authorizes changing as callers - the production files
    holding a written call that names the declaring type (CALL_STRUCTURAL_CANDIDATE, not a test, from an enumeration the index
    calls COMPLETE) of a member the goal names as ``Owner.member``, counted only when a goal requirement explicitly requires
    migrating callers and names that member's owner type. The goal is the authority; the structural index only says which files
    those are. Anything less certain (an ambiguous receiver, an incomplete or failed enumeration, no such requirement) adds
    nothing: this never widens a write scope, it only lets plan validation tell a goal-authorized file from an unauthorized one."""
    from kriya.code_intel import locate as loc
    from kriya.code_intel.service import ci

    migrating = [text for text in requirement_texts if _CALLER_MIGRATION_RE.search(text or "")]
    if not migrating or view is None:
        return []
    paths: List[str] = []
    for name in dict.fromkeys(loc.extract_signals(goal).qualified):
        if "." not in name:
            continue
        owner = name.rsplit(".", 2)[-2]
        if not any(re.search(rf"\b{re.escape(owner)}\b", text) for text in migrating):
            continue
        result = view.callers_of(name)
        if result.state != ci.CALLERS_COMPLETE or not result.targets:
            continue
        declaring = {target.path for target in result.targets}
        paths.extend(site.path for site in result.of_class(ci.CALL_STRUCTURAL_CANDIDATE)
                     if not site.in_test and site.path not in declaring)
    return sorted(set(paths))


def goal_authorized_callers(dependency_graph_path: Optional[str], workspace_path: str, goal: str,
                            requirement_texts: List[str]) -> List[str]:
    """``goal_authorized_caller_paths`` over the workspace's structural index; [] (nothing authorized) when the index cannot be
    read - never a guess."""
    from kriya.workflow.graph_retrieval import open_code_intelligence

    if not any(_CALLER_MIGRATION_RE.search(text or "") for text in requirement_texts):
        return []
    service = None
    try:
        service = open_code_intelligence(workspace_path, dependency_graph_path)
        return goal_authorized_caller_paths(service.current_view() if service else None, goal, requirement_texts)
    except Exception as error:  # nothing authorized: an advisory contradiction then stays a validation error
        logger.warning("Goal-authorized callers unavailable: %s", error)
        return []
    finally:
        if service is not None:
            service.close()
