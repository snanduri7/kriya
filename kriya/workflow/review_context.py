"""Budget-aware review-prompt batching, shared between the standalone `kriya review`
CLI command and the generation workflow's own Reviewer stage(s) (kriya/workflow/workflow.py).

Extracted from kriya/cli.py's `review` command (2026-08-15 SME review, stage 6, Finding 2)
so both callers get the same protection: with no size control at all, a file (or file
set) exceeding the model's context window gets silently truncated from the FRONT by the
backend, cutting off every "=== File: ... ===" framing marker along with it - the model
receives an unlabeled fragment of raw code with no indication it's even being asked to
review anything, produces a confused non-review response, and the caller has no signal
anything went wrong. Confirmed live as a real, severe bug for the CLI path; the
workflow.py Reviewer stage(s) had no equivalent protection at all until this fix.
"""
import difflib
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from kriya.analyzer.analyzer import chunk_file_syntactically
from kriya.analyzer.graph import DependencyGraph
from kriya.analyzer.java_members import JavaMember, extract_java_members
from kriya.context.workspace_identity import workspace_identity
from kriya.workflow.checkpoint import compute_workspace_fingerprint
from kriya.workflow.proposal_binding import EvidenceBinding, bind_evidence, sha256_file
from kriya.workflow.semantic_region_authority import stable_member_key


def build_reviewer_verified_evidence(gate_outcomes: List[Dict[str, Any]]) -> str:
    """Real, already-proven evidence Quality Gates established for this
    attempt, formatted for injection into ReviewerAgent's own prompt -
    closes a real, confirmed live incident (2026-08-25, ignite_qpid_protocol,
    a real Ignite+Qpid Java app): with ZERO visibility into what already
    passed, ReviewerAgent's own prompt is just goal text + raw file content
    (see workflow.py's Reviewer call sites) - nothing tells it the code
    ALREADY compiled and ACTUALLY RAN successfully moments earlier in the
    same run. The model confidently fabricated several SPECIFIC, plausible-
    sounding runtime exceptions (an IgniteException "instance already
    started", a NoClassDefFoundError for a management plugin class) for code
    that had, in the very same run, already been proven not to hit them -
    directly contradicting real evidence Kriya already had on hand
    (state.gate_outcomes) but never showed the Reviewer. ReviewerAgent's own
    system_prompt guideline #2 already warns against exactly this class of
    hallucination ("do not claim parameters/dependencies are missing unless
    absolutely certain") - the model simply doesn't reliably follow a prose
    instruction with no grounding evidence behind it, the same "instruction
    alone isn't enough, give it deterministic grounding" lesson this
    codebase has applied to several other agents already (see
    ground_java_entrypoint_in_no_build_file_projects, _self_heal_structured_
    plan_dict).

    Only run_verification and goal_spec_compliance are surfaced (not
    compile/test) - those two are exactly the gates whose real, SPECIFIC
    captured evidence (actual stdout, a deterministic PASS marker, or the
    spec-compliance agent's own real reasoning) can directly refute a
    plausible-sounding but wrong runtime-failure guess; a bare compile/test
    pass is already implied by "Files generated" reaching Review at all and
    adds no comparably falsifiable evidence. Returns "" when neither gate
    ran/passed (e.g. a goal with no runtime-observable behavior) - nothing
    to inject, never a fabricated claim of its own."""
    lines: List[str] = []
    for outcome in gate_outcomes:
        if outcome.get("type") == "run_verification" and outcome.get("success"):
            lines.append(
                "- Runtime verification ACTUALLY RAN the generated application and it PASSED. "
                f"Real captured output:\n{outcome.get('output', '')}"
            )
        elif outcome.get("type") == "goal_spec_compliance" and outcome.get("success"):
            lines.append(f"- Goal spec compliance check PASSED: {outcome.get('output', '')}")
    if not lines:
        return ""
    return (
        "\n=== Already Verified (real evidence, not a claim to take on faith) ===\n"
        "The following already happened for real, moments ago, before you were asked to "
        "review this code - do not contradict it with a hypothetical or speculative runtime "
        "failure (a specific exception you believe would be thrown, a class you believe is "
        "missing, etc.) unless you can point to something in the actual files above that this "
        "verification evidence does not cover.\n" + "\n".join(lines) + "\n\n"
    )


def build_review_batches(files: List[Tuple[str, str]], budget: int) -> Tuple[List[str], List[str]]:
    """Chunks and greedily batches (relpath, content) pairs into review-prompt blobs that
    each fit within `budget` tokens (the room its request leaves:
    context_budget.review_requests, PROMPT-BUDGET-FIT-001B), counted with
    workflow.py's estimate_tokens() heuristic - not duplicated here to avoid an import
    cycle with kriya.workflow.workflow.

    A single oversized file is truncated in place (kept chunks + an explicit "TRUNCATED"
    marker) rather than ever spanning batches - a file's own review always sees a
    contiguous prefix of itself, never a scattered/reordered view. The common case (a
    handful of small/medium files) produces exactly ONE batch: one combined call, full
    cross-file architectural context for the reviewer. Only degrades to multiple separate,
    independently-reviewed batches (no shared context between them) when the combined
    content genuinely wouldn't fit.

    Returns (batches, truncated_relpaths) - the caller decides how to surface a truncation
    warning (CLI: click.secho; workflow: logger.warning), kept UI-agnostic here.
    """
    groups, truncated_relpaths = build_review_batch_groups(files, budget)
    return [text for text, _paths in groups], truncated_relpaths


def build_review_batch_groups(
    files: List[Tuple[str, str]], budget: int,
) -> Tuple[List[Tuple[str, List[str]]], List[str]]:
    """build_review_batches' batches, each with the relpaths it carries (a
    role-chain fallback refits one batch's own files: PROMPT-FIT-ROLE-CHAIN-001)."""
    from kriya.workflow.workflow import estimate_tokens

    file_blobs: List[Tuple[str, str, int]] = []  # (rel, blob_text, token_estimate)
    truncated_relpaths: List[str] = []
    for rel, content in files:
        chunks = chunk_file_syntactically(content, max_lines=150, overlap=15)
        blob = ""
        for c_idx, chunk_data in enumerate(chunks, 1):
            suffix = f" (Part {c_idx})" if len(chunks) > 1 else ""
            blob += f"\n=== File: {rel}{suffix} ===\n{chunk_data['text']}\n"

        if estimate_tokens(blob) > budget:
            truncated_relpaths.append(rel)
            kept = ""
            for c_idx, chunk_data in enumerate(chunks, 1):
                suffix = f" (Part {c_idx})" if len(chunks) > 1 else ""
                candidate = kept + f"\n=== File: {rel}{suffix} ===\n{chunk_data['text']}\n"
                if estimate_tokens(candidate) > budget:
                    break
                kept = candidate
            blob = kept + f"\n=== File: {rel} - TRUNCATED: remainder omitted, file exceeds the review token budget ===\n"

        file_blobs.append((rel, blob, estimate_tokens(blob)))

    batches: List[Tuple[str, List[str]]] = []
    current_batch = ""
    current_paths: List[str] = []
    current_tokens = 0
    for rel, blob, tokens in file_blobs:
        if current_batch and current_tokens + tokens > budget:
            batches.append((current_batch, current_paths))
            current_batch = ""
            current_paths = []
            current_tokens = 0
        current_batch += blob
        current_paths.append(rel)
        current_tokens += tokens
    if current_batch:
        batches.append((current_batch, current_paths))

    return batches, truncated_relpaths


def build_candidate_diff_context(
    original_contents: Dict[str, str], final_contents: Dict[str, str], context_lines: int = 20,
) -> str:
    """Builds a dedicated, ALWAYS-PLACED-FIRST block showing the candidate's
    actual diff hunks (a real unified diff, via Python's own stdlib
    difflib - no new diff engine) plus `context_lines` of surrounding
    source on each side, for every file whose content actually changed.

    This closes a real, live-confirmed gap (2026-09-20): build_review_
    batches() above truncates an oversized file from a syntactic PREFIX
    (chunk 1, 2, 3, ... until the token budget runs out) with no awareness
    of WHERE the candidate's own change actually is - for a large file
    whose mutation sits deep in the middle (e.g. line 5362 of a 6000+ line
    file), prefix truncation can show the reviewer thousands of lines of
    untouched code while never reaching the changed region at all, and the
    Reviewer then correctly (but unhelpfully) reports "insufficient
    evidence" for a change it was never actually shown.

    This is the Reviewer's PRIMARY mutation evidence, meant to be placed
    ahead of (never instead of) the existing full-file content block - a
    diff hunk is reviewable on its own even when the surrounding full file
    is truncated elsewhere, directly answering "do not require full-file
    context when the mutation can be reviewed from exact changed evidence."
    Generic - keys only on (original content, final content) pairs, no
    language/framework/G1-specific logic.

    Returns "" when nothing actually changed (every current content is
    byte-identical to its own original, or there is no original at all,
    i.e. a brand-new file - the existing full-file content block already
    covers a new file completely, so no diff evidence is needed for it)."""
    sections = []
    for relpath in sorted(final_contents):
        final_text = final_contents[relpath]
        original_text = original_contents.get(relpath)
        if original_text is None or original_text == final_text:
            continue
        diff_lines = list(difflib.unified_diff(
            original_text.splitlines(keepends=True),
            final_text.splitlines(keepends=True),
            fromfile=f"{relpath} (before)", tofile=f"{relpath} (candidate)",
            n=context_lines,
        ))
        if not diff_lines:
            continue
        sections.append(f"=== Candidate diff: {relpath} ===\n" + "".join(diff_lines))
    if not sections:
        return ""
    return (
        "=== CANDIDATE MUTATION EVIDENCE (authoritative - review this FIRST) ===\n"
        "The following unified diff(s) show EXACTLY what this candidate changed, with "
        f"{context_lines} lines of real surrounding source context on each side - this is "
        "the primary evidence for reviewing the mutation itself, taking priority over the "
        "full file content shown below (which may be truncated by the review's own size "
        "budget for a large file). A changed region is fully interpretable from this "
        "evidence alone even when the surrounding full file is not shown in its entirety.\n\n"
        + "\n\n".join(sections) +
        "\n=== END CANDIDATE MUTATION EVIDENCE ===\n\n"
    )


# SO-P (owner GO 2026-11-26): an accepted enforce unit's review of an EXISTING large file. MEASURED (MR-2 run 9, commons-text s1): the Reviewer was
# sent the whole 66k-character candidate StringSubstitutor.java in 11 parts for a three-site change - 85 % of a 78k-character request, 58.8 s of
# prefill - on top of the authoritative diff. The view below keeps what the review needs: every member the candidate changed, WHOLE (after),
# the file's opening lines (package, imports, type declaration), a bounded window around a change outside any member, and the exact line ranges
# left out, by number. New files and small files stay whole; a view that would not save materially is not used.
ENFORCE_REVIEW_WHOLE_FILE_MAX_CHARS = 12000
_CHANGED_VIEW_HEAD_LINES = 40
_CHANGED_VIEW_WINDOW_LINES = 20


def _changed_final_lines(original_text: str, final_text: str) -> List[int]:
    """1-indexed lines of ``final_text`` a change touches (an insertion/replacement's lines; a deletion's neighbouring line)."""
    matcher = difflib.SequenceMatcher(a=original_text.splitlines(), b=final_text.splitlines(), autojunk=False)
    changed: List[int] = []
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "insert"):
            changed.extend(range(j1 + 1, j2 + 1))
        elif tag == "delete":
            changed.append(max(1, j1))
    return changed


def changed_member_view(relpath: str, original_text: str, final_text: str) -> Optional[str]:
    """The bounded review view of an edited existing file, or None when the whole file must be shown (no change, no member extractor for the
    language, or a view that would not be materially smaller than the file)."""
    from kriya.workflow.context_source import member_boundaries_for

    if original_text == final_text:
        return None
    members = member_boundaries_for(relpath, final_text)
    if members is None:
        return None
    lines = final_text.splitlines()
    regions: List[Tuple[int, int]] = [(1, min(len(lines), _CHANGED_VIEW_HEAD_LINES))]
    for line in _changed_final_lines(original_text, final_text):
        enclosing = [m for m in members if m.start_line <= line <= m.end_line]
        if enclosing:
            member = min(enclosing, key=lambda m: m.end_line - m.start_line)   # the innermost member, whole
            regions.append((member.start_line, member.end_line))
        else:
            regions.append((max(1, line - _CHANGED_VIEW_WINDOW_LINES), min(len(lines), line + _CHANGED_VIEW_WINDOW_LINES)))
    merged: List[List[int]] = []
    for start, end in sorted(regions):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    parts: List[str] = []
    cursor = 1
    for start, end in merged:
        if start > cursor:
            parts.append(f"... [unchanged lines {cursor}-{start - 1} not shown] ...")
        parts.append("\n".join(lines[start - 1:end]))
        cursor = end + 1
    if cursor <= len(lines):
        parts.append(f"... [unchanged lines {cursor}-{len(lines)} not shown] ...")
    view = (f"[REVIEW VIEW of {relpath} ({len(lines)} lines): every member this candidate changed is shown WHOLE as it now reads, with the "
            "file's opening lines; the unchanged regions are named by line number. The candidate diff above is the exact change.]\n" + "\n".join(parts))
    return view if len(view) < 0.6 * len(final_text) else None


def enforce_review_contents(original_contents: Dict[str, str], contents: Sequence[Tuple[str, str]]) -> Tuple[List[Tuple[str, str]], List[str]]:
    """The file contents an accepted enforce unit's Reviewer is shown: a large edited EXISTING file as its ``changed_member_view``, every other
    file whole. Returns (contents, the paths shown as a view)."""
    shown: List[Tuple[str, str]] = []
    viewed: List[str] = []
    for relpath, text in contents:
        original = original_contents.get(relpath)
        view = (changed_member_view(relpath, original, text)
                if original is not None and len(text) > ENFORCE_REVIEW_WHOLE_FILE_MAX_CHARS else None)
        shown.append((relpath, view if view is not None else text))
        if view is not None:
            viewed.append(relpath)
    return shown, viewed


# --- A1-P1 (Java Repository-Aware Code Review, 2026-09-09): bounded
# repository context for a single-Java-file `kriya review` target. ---
#
# Deliberately reuses, rather than re-implements, DependencyGraph
# (kriya/analyzer/graph.py) - the SAME per-file parser (_parse_java()) and
# the SAME weighted BFS ranking (get_neighborhood(), the existing
# relation-type/hop-distance scoring already used by the generation
# pipeline's own Graph RAG retrieval) that this codebase already has, run
# against a throwaway ":memory:" graph populated with only a small,
# deterministically-selected candidate set - never the whole repository,
# and never persisted to the real on-disk index databases (a `kriya
# review` invocation must not have side effects on paths.memory either).

_IGNORE_DIRS = {".git", ".kriya", "target", "build", "dist", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache"}


@dataclass(frozen=True)
class RelatedFile:
    relpath: str
    relation: str  # "implements" | "collaborator" | "test" | "neighbor"
    detail: str


@dataclass(frozen=True)
class ReviewRepositoryContext:
    target_type: str
    class_annotations: Tuple[str, ...] = ()
    implements: Tuple[str, ...] = ()
    extends: Optional[str] = None
    files_scanned: int = 0
    related_files: Tuple[RelatedFile, ...] = field(default_factory=tuple)


def _class_level_annotations(content: str, type_name: str) -> Tuple[str, ...]:
    """Deterministic, bounded: walks backward from the FIRST
    class/interface/enum/record declaration line naming `type_name`,
    collecting consecutive own-line `@Annotation` lines immediately above
    it - the same convention `java_members.py`'s own `_annotations_for()`
    already applies to members, extended here to the enclosing TYPE
    itself (deliberately out of that function's own scope - it is a
    member inventory, not a type-level one)."""
    if not type_name:
        return ()
    lines = content.splitlines()
    type_re = re.compile(r"\b(?:class|interface|enum|record)\s+" + re.escape(type_name) + r"\b")
    decl_idx = next((i for i, line in enumerate(lines) if type_re.search(line)), None)
    if decl_idx is None:
        return ()
    ann_re = re.compile(r"^\s*@([A-Za-z_$][\w$.]*)")
    found: List[str] = []
    idx = decl_idx - 1
    while idx >= 0:
        m = ann_re.match(lines[idx].strip())
        if not m:
            break
        found.insert(0, "@" + m.group(1))
        idx -= 1
    return tuple(found)


def build_review_repository_context(
    workspace_path: str,
    target_relpath: str,
    target_content: str,
    members: Optional[List[JavaMember]] = None,
    max_related_files: int = 8,
    max_scan_files: int = 500,
    max_file_bytes: int = 20480,
) -> ReviewRepositoryContext:
    """Bounded, deterministic repository context for one Java review
    target - NOT the entire repository. Priority order (matches the
    review's own required ordering): (1) the interface `target` declares
    `implements`, if its defining file is found among the bounded
    candidate set; (2) constructor-injected collaborator types (from
    `members`' own constructor parameter types); (3) a test file matching
    the `{Type}Test.java`/`Test{Type}.java` naming convention (the
    DependencyGraph has no "tested_by" relation type - this is the
    smallest deterministic linkage consistent with this codebase's own
    existing naming-convention checks elsewhere, e.g. `is_runnable_test_
    file`, not a fabricated graph edge); (4) remaining `get_neighborhood()`
    hits, in that function's own existing weighted-score order, until
    `max_related_files` is reached.

    Candidate selection itself (which files are even considered) is a
    cheap, bounded, whole-word TEXT pre-filter over `.java` files under
    `workspace_path` (skipping common build/VCS/venv directories, capped
    at `max_scan_files` files and `max_file_bytes` per file) - a file is a
    candidate only if it names the target type, its implemented
    interface, or one of its collaborator types, or matches the test
    naming convention. This keeps the graph actually built here small
    (never full-repository indexing) while still letting
    `get_neighborhood()`'s own real ranking operate on genuinely relevant
    files, not an arbitrary/unranked dump."""
    if members is None:
        members = extract_java_members(target_content)

    graph = DependencyGraph(":memory:")
    try:
        target_symbols, target_relations = graph._parse_java(target_relpath, target_content)
        type_name = next(
            (s["name"] for s in target_symbols if s.get("type") in ("class", "interface")), "",
        )
        implements = tuple(sorted({
            r["target"] for r in target_relations
            if r["type"] == "implements" and r["source"] == type_name
        }))
        extends_hits = [
            r["target"] for r in target_relations
            if r["type"] == "extends" and r["source"] == type_name
        ]
        extends = extends_hits[0] if extends_hits else None
        # `type_name` is the FQN the graph itself is keyed by (needed for
        # implements/extends relation lookups and get_neighborhood seeds
        # below); source-text matching (annotations above the declaration,
        # {Type}Test.java naming) needs the bare simple name instead, since
        # that's what actually appears in Java source/filenames.
        simple_type_name = type_name.rsplit(".", 1)[-1] if type_name else ""
        class_annotations = _class_level_annotations(target_content, simple_type_name)

        collaborator_types = sorted({
            pt for mm in members if mm.kind == "constructor" for pt in mm.parameter_types
            if pt and pt[:1].isupper()  # a plausible class/interface type, not a primitive
        })
        search_terms = {
            t for t in ([type_name, simple_type_name] + list(implements) + collaborator_types) if t
        }
        test_names = (
            {f"{simple_type_name}Test.java", f"Test{simple_type_name}.java"}
            if simple_type_name else set()
        )

        candidates: List[Tuple[str, str]] = []
        scanned = 0
        term_res = {t: re.compile(rf"(?<!\w){re.escape(t)}(?!\w)") for t in search_terms}
        for root, dirs, filenames in os.walk(workspace_path):
            dirs[:] = [d for d in dirs if d not in _IGNORE_DIRS and not d.startswith(".")]
            for fname in filenames:
                if not fname.endswith(".java") or scanned >= max_scan_files:
                    continue
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, workspace_path)
                if rel == target_relpath:
                    continue
                scanned += 1
                try:
                    if os.path.getsize(full) > max_file_bytes:
                        continue
                    with open(full, "r", encoding="utf-8", errors="replace") as fh:
                        content = fh.read()
                except OSError:
                    continue
                is_test_name = fname in test_names
                if is_test_name or any(p.search(content) for p in term_res.values()):
                    candidates.append((rel, content))

        graph.index_file(target_relpath, target_content, mtime=0.0)
        for rel, content in candidates:
            graph.index_file(rel, content, mtime=0.0)

        seed_symbols = [s for s in ([type_name] + list(implements) + collaborator_types) if s]
        neighborhood = graph.get_neighborhood(seed_symbols, max_hops=2, max_results=max_related_files * 3)

        related: List[RelatedFile] = []
        seen_files = {target_relpath}

        for iface in implements:
            for rel, content in candidates:
                if rel in seen_files:
                    continue
                if re.search(rf"\binterface\s+{re.escape(iface)}\b", content):
                    related.append(RelatedFile(rel, "implements", f"declares interface {iface} that {type_name} implements"))
                    seen_files.add(rel)
                    break

        for ctype in collaborator_types:
            for rel, content in candidates:
                if rel in seen_files:
                    continue
                if re.search(rf"\b(?:class|interface)\s+{re.escape(ctype)}\b", content):
                    related.append(RelatedFile(rel, "collaborator", f"constructor-injected dependency type {ctype}"))
                    seen_files.add(rel)
                    break

        for rel, _content in candidates:
            if rel in seen_files:
                continue
            if os.path.basename(rel) in test_names:
                related.append(RelatedFile(rel, "test", f"test file (naming convention: {os.path.basename(rel)})"))
                seen_files.add(rel)

        for hit in neighborhood:
            if len(related) >= max_related_files:
                break
            rel = hit.get("filepath")
            if not rel or rel in seen_files:
                continue
            related.append(RelatedFile(
                rel, "neighbor",
                f"{hit['relation_type']} relation to {hit['name']} (score={hit['score']:.2f})",
            ))
            seen_files.add(rel)

        return ReviewRepositoryContext(
            target_type=type_name,
            class_annotations=class_annotations,
            implements=implements,
            extends=extends,
            files_scanned=scanned,
            related_files=tuple(related[:max_related_files]),
        )
    finally:
        graph.close()


def format_review_repository_context(ctx: ReviewRepositoryContext) -> str:
    """Turns a ReviewRepositoryContext into the labeled prompt block. []/""
    fields are simply omitted, never fabricated as "none" noise the model
    has to read past."""
    if not ctx.target_type:
        return ""
    lines = ["\n=== Repository Evidence (deterministic, source/graph-derived - not model interpretation) ==="]
    lines.append(f"Target type: {ctx.target_type}")
    if ctx.class_annotations:
        lines.append(f"Class-level annotations: {', '.join(ctx.class_annotations)}")
    if ctx.implements:
        lines.append(f"Implements: {', '.join(ctx.implements)}")
    if ctx.extends:
        lines.append(f"Extends: {ctx.extends}")
    if ctx.related_files:
        lines.append("Related files (deterministic, bounded - not the entire repository):")
        for rf in ctx.related_files:
            lines.append(f"  - [{rf.relation}] {rf.relpath}: {rf.detail}")
    else:
        lines.append("Related files: none found by the bounded deterministic scan.")
    lines.append(
        f"(Scanned {ctx.files_scanned} candidate repository .java file(s); "
        f"{len(ctx.related_files)} included above, ranked deterministically.)\n"
    )
    return "\n".join(lines)


def format_java_member_inventory(members: List[JavaMember]) -> str:
    """Turns a deterministic member list into the labeled prompt block the
    Reviewer must treat as authoritative - it must not be expected to
    rediscover this itself, and must account for every member listed here
    (not invent additional ones, not silently skip one)."""
    if not members:
        return ""
    lines = ["\n=== Deterministic Symbol Inventory (machine-extracted - authoritative; do not invent members not listed here, and address every one) ==="]
    for m in members:
        ann = f" {' '.join(m.annotations)}" if m.annotations else ""
        throws = f" throws {', '.join(m.throws)}" if m.throws else ""
        lines.append(f"  -{ann} {m.signature}{throws}  [lines {m.start_line}-{m.end_line}]")
    lines.append("")
    return "\n".join(lines)


def check_member_coverage(review_text: str, members: List[JavaMember]) -> Dict[str, List[str]]:
    """Best-effort, deterministic, NON-gating coverage check: does the
    Reviewer's own (free-form) output text mention each deterministically-
    extracted member by name at least once? This is deliberately narrow -
    a bare name-presence text scan, not a semantic "was this member
    actually reviewed" judgment, since ReviewerAgent's own output format
    is free-form prose (see this module's own module docstring / the
    A1-P1 handoff for why a real structured-coverage guarantee would need
    a Reviewer output-format change this task does not make). Returns
    {"covered": [...], "not_mentioned": [...]} - a caller (the CLI) can
    print a footer note; nothing here gates success or raises."""
    covered: List[str] = []
    not_mentioned: List[str] = []
    for m in members:
        pattern = re.compile(rf"(?<!\w){re.escape(m.name)}(?!\w)")
        (covered if pattern.search(review_text) else not_mentioned).append(m.name)
    return {"covered": covered, "not_mentioned": not_mentioned}


_JAVA_REPO_ROOT_MARKERS = (".git", "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle")


def find_java_repo_root(java_file_path: str, max_levels: int = 12) -> str:
    """Walks upward from a single Java file's own directory looking for a
    repository/build-root marker (.git, pom.xml, a Gradle build/settings
    file), bounded at `max_levels` - this is the workspace root
    `build_review_repository_context()`'s bounded scan uses, not an
    invitation to index arbitrary ancestor directories. Falls back to the
    file's own containing directory (still a valid, if narrower, workspace)
    if no marker is found within the bound - never raises, never walks
    past the filesystem root."""
    current = os.path.dirname(os.path.abspath(java_file_path))
    fallback = current
    for _ in range(max_levels):
        if any(os.path.exists(os.path.join(current, marker)) for marker in _JAVA_REPO_ROOT_MARKERS):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return fallback


# =====================================================================
# A1-E2: Deterministic Review Evidence Adjudication
#
# ReviewerAgent may REQUEST a confidence level (PROVEN_ISSUE /
# STRONG_STATIC_INDICATION / REQUIRES_PROFILING_OR_RUNTIME_EVIDENCE) for a
# finding, but is never authoritative for the FINAL confidence - Kriya
# computes that deterministically from whether the model's own cited
# evidence references actually resolve to evidence Kriya supplied for this
# exact call. This directly targets the gap two live A1 runs demonstrated:
# a model can correctly spot a real static pattern (condition) while
# asserting a stronger practical consequence than any supplied evidence
# establishes - self-invocation in run 1 ("risking uncommitted state"),
# delete()'s implicit persistence in run 2 ("will not be persisted") - and
# both times self-assigned PROVEN ISSUE for it. This mechanism is
# deliberately pattern-agnostic: it never inspects what a finding is
# ABOUT, only whether the model backed its own requested confidence with
# evidence IDs Kriya actually gave it. No Spring/JPA/framework-specific
# rule exists anywhere below.
#
# IDs are Kriya-generated, never derived from model output (see
# `kriya/workflow/attempt.py::_spec_requirements_contradicting_authority`'s
# own docstring for why fuzzy-matching a model's own free-text claims back
# onto ground truth is the wrong pattern in this codebase) - the model can
# only ever CITE an ID Kriya already assigned and displayed to it; an ID it
# invents cannot, by construction, appear in the registry, so "invalid
# reference" and "fabricated reference" are the same code path, not two.
# =====================================================================

CONFIDENCE_PROVEN_ISSUE = "PROVEN_ISSUE"
CONFIDENCE_STRONG_STATIC_INDICATION = "STRONG_STATIC_INDICATION"
CONFIDENCE_REQUIRES_RUNTIME = "REQUIRES_PROFILING_OR_RUNTIME_EVIDENCE"
CONFIDENCE_EVIDENCE_INSUFFICIENT = "EVIDENCE_INSUFFICIENT"  # internal-only; never a valid model request

_VALID_REQUESTED_CONFIDENCES = frozenset({
    CONFIDENCE_PROVEN_ISSUE, CONFIDENCE_STRONG_STATIC_INDICATION, CONFIDENCE_REQUIRES_RUNTIME,
})

# User-facing labels (spaces, matching the pre-existing A1-P1/A1-R1 vocabulary
# reviewers/users already saw) for the three real report-facing tiers - the
# internal EVIDENCE_INSUFFICIENT state never reaches the user under that name,
# see format_adjudicated_review()'s own rendering.
_CONFIDENCE_DISPLAY_LABELS = {
    CONFIDENCE_PROVEN_ISSUE: "PROVEN ISSUE",
    CONFIDENCE_STRONG_STATIC_INDICATION: "STRONG STATIC INDICATION",
    CONFIDENCE_REQUIRES_RUNTIME: "REQUIRES PROFILING OR RUNTIME EVIDENCE",
}


def build_member_evidence_ids(members: Sequence[JavaMember]) -> Dict[str, JavaMember]:
    """Kriya-generated, deterministic M1..Mn ids in the members' own
    existing order (already sorted by start_line by extract_java_members).
    Same ordered input always produces the same ids - no randomness, no
    dependency on anything the model says."""
    return {f"M{i}": m for i, m in enumerate(members, 1)}


def build_relation_evidence_ids(related_files: Sequence[RelatedFile]) -> Dict[str, RelatedFile]:
    """Kriya-generated, deterministic R1..Rn ids in the related files' own
    existing priority order (already ranked by build_review_repository_context)."""
    return {f"R{i}": rf for i, rf in enumerate(related_files, 1)}


def format_member_evidence_registry(member_ids: Dict[str, JavaMember]) -> str:
    """The ID-annotated Deterministic Symbol Inventory shown to the model in
    structured-review mode - the human-readable signature stays present,
    the leading id is the only thing a finding may cite as a CONDITION/
    CONSEQUENCE evidence reference."""
    lines = [
        "\n=== Deterministic Symbol Inventory (machine-extracted - authoritative; "
        "cite members ONLY by the id shown, e.g. M1 - do not invent members or ids "
        "not listed here, and address every one) ==="
    ]
    for mid, m in member_ids.items():
        ann = f" {' '.join(m.annotations)}" if m.annotations else ""
        throws = f" throws {', '.join(m.throws)}" if m.throws else ""
        lines.append(f"  - {mid} |{ann} {m.signature}{throws}  [lines {m.start_line}-{m.end_line}]")
    lines.append("")
    return "\n".join(lines)


def format_relation_evidence_registry(ctx: "ReviewRepositoryContext", relation_ids: Dict[str, RelatedFile]) -> str:
    """The ID-annotated Repository Evidence shown to the model in
    structured-review mode. An id proves ONLY the relation/detail text
    printed next to it - never that related file's unseen contents (the
    A1-R1 evidence-boundary rule, preserved here at the data-supply layer
    too, not just in prompt wording)."""
    lines = ["\n=== Repository Evidence (deterministic, source/graph-derived - not model interpretation) ==="]
    if ctx.target_type:
        lines.append(f"Target type: {ctx.target_type}")
    if ctx.class_annotations:
        lines.append(f"Class-level annotations: {' '.join(ctx.class_annotations)}")
    if ctx.implements:
        lines.append(f"Implements: {', '.join(ctx.implements)}")
    if ctx.extends:
        lines.append(f"Extends: {ctx.extends}")
    lines.append(
        "Related artifacts (cite ONLY by the id shown, e.g. R1 - an id proves only its own "
        "relation/detail text below, never that file's unseen contents):"
    )
    if not relation_ids:
        lines.append("  (none found by the bounded deterministic scan)")
    for rid, rf in relation_ids.items():
        lines.append(f"  - {rid} | [{rf.relation}] {rf.relpath}: {rf.detail}")
    lines.append(f"(Scanned {ctx.files_scanned} candidate repository .java file(s); {len(relation_ids)} included above, ranked deterministically.)")
    lines.append("")
    return "\n".join(lines)


@dataclass(frozen=True)
class StructuredFinding:
    """One finding as the model reported it - REQUESTED, not final,
    confidence. Parsed defensively from the model's raw JSON; every field
    has a safe default so a partially-malformed single finding degrades to
    EVIDENCE_INSUFFICIENT rather than crashing the whole response."""
    finding_id: str
    title: str
    member_id: Optional[str]
    requested_confidence: str
    condition_evidence_ids: Tuple[str, ...] = ()
    consequence_evidence_ids: Tuple[str, ...] = ()
    runtime_dependency_declared: bool = False
    explanation: str = ""
    recommendation: Optional[str] = None


@dataclass(frozen=True)
class AdjudicatedFinding:
    """Kriya's own final verdict for one finding - the only thing the
    formatter is allowed to render as the finding's confidence."""
    finding: StructuredFinding
    final_confidence: str
    downgrade_reason: Optional[str]
    invalid_condition_ids: Tuple[str, ...]
    invalid_consequence_ids: Tuple[str, ...]


def parse_structured_findings(raw: Any) -> List[StructuredFinding]:
    """Defensive parse of the model's own `findings` JSON array into
    StructuredFinding records - never raises; a malformed individual entry
    is simply skipped (matches this codebase's own established `.get()`/
    isinstance-guarded parsing convention for json_mode agent responses,
    e.g. SpecComplianceAgent.check()), a malformed top-level shape yields
    an empty list rather than crashing the whole review."""
    if not isinstance(raw, list):
        return []
    out: List[StructuredFinding] = []
    for i, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            continue
        finding_id = str(item.get("finding_id") or f"F{i}")
        title = str(item.get("title") or "")
        member_id = item.get("member_id")
        member_id = str(member_id) if member_id else None
        requested = str(item.get("requested_confidence") or "").strip().upper().replace(" ", "_").replace("-", "_")
        cond_ids = tuple(str(x) for x in (item.get("condition_evidence_ids") or []) if x)
        cons_ids = tuple(str(x) for x in (item.get("consequence_evidence_ids") or []) if x)
        runtime_dep = bool(item.get("runtime_dependency_declared", False))
        explanation = str(item.get("explanation") or "")
        recommendation = item.get("recommendation")
        recommendation = str(recommendation) if recommendation else None
        out.append(StructuredFinding(
            finding_id=finding_id, title=title, member_id=member_id,
            requested_confidence=requested, condition_evidence_ids=cond_ids,
            consequence_evidence_ids=cons_ids, runtime_dependency_declared=runtime_dep,
            explanation=explanation, recommendation=recommendation,
        ))
    return out


def adjudicate_findings(
    findings: Sequence[StructuredFinding],
    member_ids: Dict[str, JavaMember],
    relation_ids: Dict[str, RelatedFile],
) -> List[AdjudicatedFinding]:
    """The evidence-authority gate itself. Deliberately NOT asserting "the
    consequence evidence logically proves the consequence" - that would be
    a technical-correctness engine, explicitly out of scope. It enforces
    only: a finding cannot claim PROVEN_ISSUE without citing, for BOTH
    condition and consequence, at least one id that actually resolves to
    evidence Kriya supplied for this exact call. An unknown/invented id is
    never treated as satisfying that requirement - it simply isn't in
    `known_ids`, so it can't count, by construction (no special-cased
    "fabrication detected" branch is needed).

    Precedence when a finding requests PROVEN_ISSUE: a declared runtime
    dependency is checked BEFORE evidence completeness - the model's own
    honest admission that the consequence depends on runtime information
    overrides everything else, since no amount of supplied static evidence
    could make that consequence PROVEN anyway."""
    known_ids = set(member_ids) | set(relation_ids)
    results: List[AdjudicatedFinding] = []
    for f in findings:
        invalid_condition_ids = tuple(i for i in f.condition_evidence_ids if i not in known_ids)
        invalid_consequence_ids = tuple(i for i in f.consequence_evidence_ids if i not in known_ids)
        valid_condition = any(i in known_ids for i in f.condition_evidence_ids)
        valid_consequence = any(i in known_ids for i in f.consequence_evidence_ids)

        final_confidence: str
        reason: Optional[str] = None

        if f.requested_confidence == CONFIDENCE_PROVEN_ISSUE:
            if f.runtime_dependency_declared:
                final_confidence = CONFIDENCE_REQUIRES_RUNTIME
                reason = "runtime dependency declared - a static review cannot establish a runtime-dependent consequence as proven"
            elif valid_condition and valid_consequence:
                final_confidence = CONFIDENCE_PROVEN_ISSUE
            elif valid_condition:
                final_confidence = CONFIDENCE_STRONG_STATIC_INDICATION
                reason = "no consequence evidence reference resolved to evidence supplied for this review - the condition alone does not establish the claimed consequence"
            else:
                final_confidence = CONFIDENCE_EVIDENCE_INSUFFICIENT
                reason = "no condition evidence reference resolved to evidence supplied for this review"
        elif f.requested_confidence == CONFIDENCE_STRONG_STATIC_INDICATION:
            if valid_condition:
                final_confidence = CONFIDENCE_STRONG_STATIC_INDICATION
            else:
                final_confidence = CONFIDENCE_EVIDENCE_INSUFFICIENT
                reason = "no condition evidence reference resolved to evidence supplied for this review"
        elif f.requested_confidence == CONFIDENCE_REQUIRES_RUNTIME:
            final_confidence = CONFIDENCE_REQUIRES_RUNTIME
        else:
            final_confidence = CONFIDENCE_EVIDENCE_INSUFFICIENT
            reason = f"unrecognized requested confidence {f.requested_confidence!r}"

        results.append(AdjudicatedFinding(
            finding=f, final_confidence=final_confidence, downgrade_reason=reason,
            invalid_condition_ids=invalid_condition_ids, invalid_consequence_ids=invalid_consequence_ids,
        ))
    return results


def compute_member_coverage(member_ids: Dict[str, JavaMember], returned_member_review_ids: Sequence[str]) -> Dict[str, List[str]]:
    """Deterministic id-set comparison (exact, not name-presence text
    scanning like the older, never-wired check_member_coverage() above) -
    prefer this for the structured A1 path per explicit instruction.
    Returns {"missing": [...], "invented": [...]} - "missing" ids are in
    the supplied inventory but never accounted for in the model's own
    member_reviews; "invented" ids were returned but never actually
    supplied (a fabricated member id, structurally impossible to be a real
    member since ids only ever come from Kriya's own registry)."""
    expected = set(member_ids)
    returned = {str(i) for i in returned_member_review_ids if i}
    missing = sorted(expected - returned, key=lambda mid: int(mid[1:]))
    invented = sorted(returned - expected)
    return {"missing": missing, "invented": invented}


def _validate_run_guidance_statement_ids(evidence_ids: Sequence[str], known_ids: set) -> Tuple[str, ...]:
    return tuple(i for i in evidence_ids if i in known_ids)


def parse_and_validate_run_guidance(raw: Any, member_ids: Dict[str, JavaMember], relation_ids: Dict[str, RelatedFile]) -> Tuple[List[Tuple[str, Tuple[str, ...]]], List[str]]:
    """Parses the model's own `run_guidance` object into (statements,
    gaps). Each statement is (text, valid_evidence_ids) - an evidence id
    that doesn't resolve is silently dropped from that statement (same
    "invalid reference never counts as authority" rule the finding
    adjudicator applies), never used to lend the statement unearned
    authority. A statement with NO evidence ids at all is still rendered -
    it is understood to be grounded directly in the always-fully-visible
    TARGET SOURCE (which needs no id, unlike a related artifact's unseen
    contents), not a free pass to assert unrelated facts; this function
    does not and cannot judge that, it only enforces the id-resolution
    boundary, exactly like adjudicate_findings()."""
    known_ids = set(member_ids) | set(relation_ids)
    if not isinstance(raw, dict):
        return [], []
    statements: List[Tuple[str, Tuple[str, ...]]] = []
    raw_statements = raw.get("statements")
    if isinstance(raw_statements, list):
        for item in raw_statements:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            ids = tuple(str(x) for x in (item.get("evidence_ids") or []) if x)
            valid_ids = _validate_run_guidance_statement_ids(ids, known_ids)
            statements.append((text, valid_ids))
    gaps_raw = raw.get("not_determinable")
    gaps = [str(g) for g in gaps_raw if g] if isinstance(gaps_raw, list) else []
    return statements, gaps


def parse_member_reviews(raw: Any) -> Dict[str, Tuple[str, str]]:
    """Defensive parse of the model's own `member_reviews` JSON array into
    {member_id: (status, note)} - preserves the model's own per-member
    explanation instead of discarding it after coverage-checking (the gap
    A1-R3 exposed: the prior implementation extracted only the bare id).
    A malformed individual entry (not a dict, or missing member_id) is
    simply skipped, matching this module's other defensive-parse
    functions; a duplicate member_id keeps the LAST entry, deterministic
    given the input's own order.

    `note` is advisory explanation only - it is never read by
    adjudicate_findings() (which only ever sees `findings`, never
    `member_reviews`), never contributes a condition/consequence evidence
    reference, and cannot upgrade or otherwise influence any finding's
    confidence. It is rendered for the user's benefit only."""
    if not isinstance(raw, list):
        return {}
    out: Dict[str, Tuple[str, str]] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        member_id = item.get("member_id")
        if not member_id:
            continue
        status = str(item.get("status") or "")
        note = str(item.get("note") or "")
        out[str(member_id)] = (status, note)
    return out


def format_adjudicated_review(
    summary: str,
    member_ids: Dict[str, JavaMember],
    member_reviews: Dict[str, Tuple[str, str]],
    coverage: Dict[str, List[str]],
    adjudicated: Sequence[AdjudicatedFinding],
    recommendations: Sequence[str],
    run_guidance_statements: Sequence[Tuple[str, Tuple[str, ...]]],
    run_guidance_gaps: Sequence[str],
) -> str:
    """Renders Kriya's own adjudicated structured result into the same
    readable Markdown report shape `kriya review` has always produced -
    the user never sees raw JSON, and every rendered fact traces back to
    the validated structured result, never straight from the model's own
    unvalidated prose. Transparent about downgrades on purpose: when Kriya
    changes a requested confidence, the report says so explicitly rather
    than silently substituting its own verdict.

    `member_reviews` is {member_id: (status, note)} (see
    parse_member_reviews()) - rendered in the "## Member Review" section
    below in Kriya's own deterministic M1..Mn order (never the model's own
    return order), using Kriya's own signature from `member_ids`, never a
    model-provided one - the note is advisory prose only and plays no part
    in the Findings section's confidence adjudication above/below it."""
    lines = ["## Review Status: Reviewed (Kriya-adjudicated evidence confidence)", ""]
    if summary:
        lines += ["### Overview", summary.strip(), ""]

    lines += ["### Member Coverage", ""]
    accounted = len(set(member_reviews) & set(member_ids))
    lines.append(f"{accounted}/{len(member_ids)} deterministic member(s) accounted for.")
    if coverage["missing"]:
        lines.append(f"**Missing (never addressed by the review):** {', '.join(coverage['missing'])}")
    if coverage["invented"]:
        lines.append(f"**Invented (not part of the supplied inventory - ignored):** {', '.join(coverage['invented'])}")
    lines.append("")

    lines += ["## Member Review", ""]
    for mid, member in member_ids.items():  # Kriya's own deterministic M1..Mn order
        lines.append(f"### {mid} — {member.signature}")
        if mid in member_reviews:
            status, note = member_reviews[mid]
            lines.append(f"Status: {status or 'unspecified'}")
            if note:
                lines.append(note.strip())
        else:
            lines.append("Status: not reviewed")
            lines.append("No review was provided for this member.")
        lines.append("")
    if coverage["invented"]:
        lines.append(f"*(Ignored - not part of the supplied deterministic inventory: {', '.join(coverage['invented'])})*")
        lines.append("")

    lines += ["### Findings", ""]
    if not adjudicated:
        lines.append("No findings reported.")
    for af in adjudicated:
        f = af.finding
        member_note = f" ({f.member_id})" if f.member_id and f.member_id in member_ids else ""
        display_confidence = _CONFIDENCE_DISPLAY_LABELS.get(
            af.final_confidence, "EVIDENCE INSUFFICIENT - not enough supplied evidence to support any confidence tier",
        )
        lines.append(f"#### {f.title}{member_note}")
        lines.append(f"**{display_confidence}**")
        requested_label = _CONFIDENCE_DISPLAY_LABELS.get(f.requested_confidence, f.requested_confidence)
        if af.final_confidence != f.requested_confidence:
            lines.append(f"*(Reviewer requested: {requested_label}; Kriya downgraded: {af.downgrade_reason})*")
        if f.explanation:
            lines.append(f.explanation.strip())
        if af.invalid_condition_ids or af.invalid_consequence_ids:
            invalid_all = sorted(set(af.invalid_condition_ids) | set(af.invalid_consequence_ids))
            lines.append(f"*(Unresolvable evidence reference(s) ignored: {', '.join(invalid_all)})*")
        if f.recommendation:
            lines.append(f"Recommendation: {f.recommendation.strip()}")
        lines.append("")

    if recommendations:
        lines += ["### Recommendations", ""]
        for r in recommendations:
            lines.append(f"- {r}")
        lines.append("")

    lines += ["## How to Run the Application", ""]
    for text, ids in run_guidance_statements:
        suffix = f" (evidence: {', '.join(ids)})" if ids else ""
        lines.append(f"- {text}{suffix}")
    if run_guidance_gaps:
        lines.append("")
        lines.append("Not determinable from the supplied repository evidence: " + ", ".join(run_guidance_gaps) + ".")
    if not run_guidance_statements and not run_guidance_gaps:
        lines.append("No run guidance was returned.")

    return "\n".join(lines)


def build_structured_review_report(
    raw_response: Dict[str, Any],
    member_ids: Dict[str, JavaMember],
    relation_ids: Dict[str, RelatedFile],
) -> str:
    """Orchestrates the whole structured-response -> adjudicated Markdown
    pipeline for the A1 single-Java-file review path. `raw_response` is
    already-parsed JSON (a dict) - a total call/parse failure is the
    caller's (ReviewerAgent.run_structured_review()) responsibility to
    surface as a clear error BEFORE reaching here; this function only
    handles a successfully-parsed-but-possibly-incomplete response,
    degrading missing/malformed pieces to empty rather than raising."""
    summary = str(raw_response.get("summary") or "")
    findings = parse_structured_findings(raw_response.get("findings"))
    adjudicated = adjudicate_findings(findings, member_ids, relation_ids)

    member_reviews = parse_member_reviews(raw_response.get("member_reviews"))
    coverage = compute_member_coverage(member_ids, list(member_reviews.keys()))

    recommendations_raw = raw_response.get("recommendations")
    recommendations = [str(r) for r in recommendations_raw if r] if isinstance(recommendations_raw, list) else []

    run_guidance_statements, run_guidance_gaps = parse_and_validate_run_guidance(
        raw_response.get("run_guidance"), member_ids, relation_ids,
    )

    return format_adjudicated_review(
        summary=summary, member_ids=member_ids, member_reviews=member_reviews,
        coverage=coverage, adjudicated=adjudicated, recommendations=recommendations,
        run_guidance_statements=run_guidance_statements, run_guidance_gaps=run_guidance_gaps,
    )


# =====================================================================
# A2: review finding -> proposed modification (advisory only, read-only)
#
# This module has zero imports of DeveloperAgent/AuthorizedFileWriter/
# WorkflowEngine (and must stay that way - it's the structural half of A2's
# zero-write proof, see tests/test_review_context.py's A2 section). A
# ProposedModification is built ENTIRELY from objects Kriya itself already
# produced for this exact review call (an AdjudicatedFinding from
# adjudicate_findings(), plus the same member_ids/relation_ids evidence
# registries) - never from a second, independent model call, and never
# written to disk. It is data + a formatter, nothing else.
# =====================================================================

PROPOSAL_AUTHORITY_ADVISORY_ONLY = "ADVISORY_ONLY"
PROPOSAL_APPROVAL_NOT_APPROVED = "NOT_APPROVED"


@dataclass(frozen=True)
class ProposedModification:
    """A2's output shape - see build_proposed_modification()'s docstring for
    how each field is grounded. `authority`/`approval` are fixed at
    construction time (never derived from the finding) - a proposal built
    from a PROVEN_ISSUE finding is exactly as advisory/unapproved as one
    built from an EVIDENCE_INSUFFICIENT finding; only `final_confidence`
    (and the language gated by it) varies with the finding's own strength.
    `proposal_id`/`source_finding_id` are invocation-local identifiers, not
    a global ID architecture - see format_proposed_modification()'s footer.

    A3-P0 additive fields (all default to "empty" so every pre-existing
    caller that doesn't pass `workspace_root` to build_proposed_modification()
    is completely unaffected): `target_member_key`/`target_member_kind` are
    the durable CORR-018 identity for `target_member` (never a source line
    number or A1's own `M#` id - see `semantic_region_authority.py`'s
    `stable_member_key()`); `workspace_id`/`workspace_fingerprint`/
    `target_file_sha256`/`evidence_bindings` are the durable content binding
    `kriya/workflow/proposal_binding.py::verify_proposal_bindings()` checks
    against - see that module's own docstring for what each one actually
    proves and its known limitations (the workspace_fingerprint's dirty-
    state coarseness in particular)."""
    proposal_id: str
    source_finding_id: str
    target_file: str
    target_member: str
    problem_statement: str
    proposed_change: str
    must_preserve: Tuple[str, ...]
    verification: Tuple[str, ...]
    evidence: Tuple[str, ...]
    assumptions: Tuple[str, ...]
    final_confidence: str
    authority: str = PROPOSAL_AUTHORITY_ADVISORY_ONLY
    approval: str = PROPOSAL_APPROVAL_NOT_APPROVED
    target_member_key: Optional[str] = None
    target_member_kind: Optional[str] = None
    workspace_id: str = ""
    workspace_fingerprint: Optional[str] = None
    target_file_sha256: str = ""
    evidence_bindings: Tuple[EvidenceBinding, ...] = ()


def _describe_evidence_id(eid: str, member_ids: Dict[str, JavaMember], relation_ids: Dict[str, RelatedFile], role: str) -> str:
    if eid in member_ids:
        m = member_ids[eid]
        return f"{eid} ({role}) - {m.signature}"
    rf = relation_ids[eid]
    return f"{eid} ({role}) - [{rf.relation}] {rf.relpath}: {rf.detail}"


def build_proposed_modification(
    finding_id: str,
    adjudicated: Sequence[AdjudicatedFinding],
    member_ids: Dict[str, JavaMember],
    relation_ids: Dict[str, RelatedFile],
    target_file: str,
    workspace_root: Optional[str] = None,
) -> ProposedModification:
    """Builds one advisory ProposedModification for `finding_id` out of
    `adjudicated` - the SAME AdjudicatedFinding list already computed for
    this review call (adjudicate_findings()'s output), never a fresh model
    call. Raises ValueError (never fabricates a fallback) when:

    - `finding_id` isn't in `adjudicated` (invocation-local lookup only -
      an id from a different review call is simply unknown here);
    - the finding carries no `recommendation` - there's nothing concrete to
      propose, and inventing one would violate the grounding requirement;
    - the finding cites zero evidence ids that actually resolve against
      `member_ids`/`relation_ids` for THIS call (an invented/unresolvable
      id doesn't count - same known_ids rule as adjudicate_findings()) -
      a proposal must be traceable to real evidence, not just a title;
    - (A3-P0, only when `workspace_root` is given) the finding isn't tied to
      a specific deterministic member - refusing to build a durably-bound
      proposal a future A3 could later execute ambiguously (Part 9 of the
      A3-P0 investigation's own explicit fail-closed instruction).

    `target_member`/evidence descriptions are read from `member_ids`/
    `relation_ids` (Kriya's own registries), never from the finding's own
    free-text - the same "Kriya's registry is ground truth" rule
    format_adjudicated_review() already follows for member signatures.

    The rendered confidence is always the finding's ADJUDICATED
    (`final_confidence`), never `requested_confidence` - a finding
    downgraded from PROVEN_ISSUE to STRONG_STATIC_INDICATION produces a
    proposal that only ever claims STRONG_STATIC_INDICATION; the downgrade
    itself is disclosed transparently in `assumptions` (same "say so
    explicitly" convention as format_adjudicated_review()), not hidden.

    `workspace_root` (A3-P0, optional, default None): when given, this
    function ALSO populates the durable binding fields (`target_member_key`,
    `workspace_id`, `workspace_fingerprint`, `target_file_sha256`,
    `evidence_bindings`) by reading real file bytes from disk (read-only -
    see `kriya/workflow/proposal_binding.py`'s own zero-write proof) -
    every pre-existing caller that omits it gets exactly today's behavior,
    unchanged (those fields stay at their "empty" defaults)."""
    match = next((af for af in adjudicated if af.finding.finding_id == finding_id), None)
    if match is None:
        known = ", ".join(af.finding.finding_id for af in adjudicated) or "(none)"
        raise ValueError(f"Unknown finding id {finding_id!r} for this review - this review returned: {known}")

    f = match.finding
    if not f.recommendation:
        raise ValueError(f"Finding {finding_id} has no recommendation - nothing concrete to propose")

    known_ids = set(member_ids) | set(relation_ids)
    valid_condition = tuple(i for i in f.condition_evidence_ids if i in known_ids)
    valid_consequence = tuple(i for i in f.consequence_evidence_ids if i in known_ids)
    if not valid_condition and not valid_consequence:
        raise ValueError(
            f"Finding {finding_id} cites no evidence id that resolved for this review - "
            "refusing to build a proposal that isn't traceable to real evidence"
        )

    member = member_ids.get(f.member_id) if f.member_id else None
    target_member = f"{f.member_id} - {member.signature}" if member else "N/A (not tied to a specific deterministic member)"

    evidence = tuple(
        _describe_evidence_id(eid, member_ids, relation_ids, "condition") for eid in valid_condition
    ) + tuple(
        _describe_evidence_id(eid, member_ids, relation_ids, "consequence") for eid in valid_consequence
    )

    must_preserve = [
        "unrelated public APIs",
        "unrelated service/application behavior",
        "existing repository contracts, unless the approved change specifically requires altering them",
    ]
    if member:
        must_preserve.append(f"the existing signature of {member.signature}, unless the approved change explicitly requires modifying it")
    must_preserve.append(f"all files other than {target_file}, unless the approved change explicitly requires touching them")

    verification = ["compile", "existing regression tests"]
    if member:
        verification.append(f"a targeted test for the reviewed behavior of {member.signature}")
    if match.final_confidence == CONFIDENCE_REQUIRES_RUNTIME or f.runtime_dependency_declared:
        verification.append(
            "profiling/runtime evidence - this finding's consequence is runtime-dependent and "
            "cannot be treated as resolved by static verification alone"
        )

    assumptions = []
    if match.final_confidence != f.requested_confidence:
        assumptions.append(
            f"Kriya downgraded this finding's confidence from {f.requested_confidence} to "
            f"{match.final_confidence} ({match.downgrade_reason}) - this proposal reflects only "
            f"the downgraded ({match.final_confidence}) confidence, never the originally requested one."
        )
    if match.final_confidence in (CONFIDENCE_EVIDENCE_INSUFFICIENT, CONFIDENCE_REQUIRES_RUNTIME):
        assumptions.append(
            f"This finding's final confidence is {match.final_confidence} - treat the proposed "
            "change as a starting point for investigation, not a confirmed defect, until further "
            "evidence is gathered."
        )
    if not assumptions:
        assumptions.append("None beyond the evidence cited above.")

    problem_statement = f.title.strip() if f.title else f"(untitled finding {finding_id})"
    if f.explanation:
        problem_statement += " - " + f.explanation.strip()

    # A3-P0 durable identity - the CORR-018 stable key, computed from Kriya's
    # own registry fields (never model text), independent of whether
    # workspace_root binding was requested at all.
    target_member_key = (
        stable_member_key(target_file, member.enclosing_type, member.kind, member.name, member.parameter_types)
        if member else None
    )
    target_member_kind = member.kind if member else None

    workspace_id = ""
    workspace_fingerprint: Optional[str] = None
    target_file_sha256 = ""
    evidence_bindings: Tuple[EvidenceBinding, ...] = ()
    if workspace_root is not None:
        if target_member_key is None:
            raise ValueError(
                f"Finding {finding_id} is not tied to a specific deterministic member - refusing to "
                "build a durably-bound proposal (workspace_root was given) that a future A3 could "
                "later execute ambiguously"
            )
        workspace_id = workspace_identity(workspace_root)
        workspace_fingerprint = compute_workspace_fingerprint(workspace_root)
        target_file_sha256 = sha256_file(os.path.join(workspace_root, target_file))
        evidence_bindings = tuple(
            bind_evidence(eid, member_ids, relation_ids, workspace_root, target_file)
            for eid in (valid_condition + valid_consequence)
        )

    return ProposedModification(
        proposal_id="P1",
        source_finding_id=finding_id,
        target_file=target_file,
        target_member=target_member,
        problem_statement=problem_statement,
        proposed_change=f.recommendation.strip(),
        must_preserve=tuple(must_preserve),
        verification=tuple(verification),
        evidence=evidence,
        assumptions=tuple(assumptions),
        final_confidence=match.final_confidence,
        target_member_key=target_member_key,
        target_member_kind=target_member_kind,
        workspace_id=workspace_id,
        workspace_fingerprint=workspace_fingerprint,
        target_file_sha256=target_file_sha256,
        evidence_bindings=evidence_bindings,
    )


def format_proposed_modification(proposal: ProposedModification) -> str:
    """Renders a ProposedModification as standalone Markdown, printed
    AFTER the normal `## Findings`-bearing review report - never merged
    into format_adjudicated_review()'s own output, so the A1 report's
    shape/behavior is completely unaffected by A2 existing at all."""
    display_confidence = _CONFIDENCE_DISPLAY_LABELS.get(proposal.final_confidence, proposal.final_confidence)
    lines = [
        "## Proposed Modification (advisory only)",
        "",
        f"Proposal ID: {proposal.proposal_id}",
        "",
        "Source Finding:",
        proposal.source_finding_id,
        "",
        "Target:",
        proposal.target_file,
        f"Member: {proposal.target_member}",
        "",
        "Problem:",
        proposal.problem_statement,
        "",
        "Proposed Change:",
        proposal.proposed_change,
        "",
        f"Confidence: {display_confidence}",
        "",
        "Evidence:",
    ]
    lines += [f"- {e}" for e in proposal.evidence] if proposal.evidence else ["- (none)"]
    lines += ["", "Must Preserve:"]
    lines += [f"- {p}" for p in proposal.must_preserve]
    lines += ["", "Verification:"]
    lines += [f"- {v}" for v in proposal.verification]
    lines += ["", "Assumptions / Uncertainty:"]
    lines += [f"- {a}" for a in proposal.assumptions]
    if proposal.workspace_id:  # A3-P0: only present when build_proposed_modification() got workspace_root
        fp_display = f"{proposal.workspace_fingerprint[:16]}..." if proposal.workspace_fingerprint else "unavailable (not a git repo)"
        lines += [
            "",
            "Binding:",
            f"- Workspace: {proposal.workspace_id[:12]}...",
            f"- Workspace fingerprint: {fp_display}",
            f"- Target member key: {proposal.target_member_key}",
            f"- Target file SHA-256: {proposal.target_file_sha256[:12]}...",
            f"- Evidence bindings: {len(proposal.evidence_bindings)}",
        ]
    lines += [
        "",
        f"Authority: {proposal.authority}",
        f"Approval: {proposal.approval}",
        "",
        "This proposal has not been approved and no source files were modified. Kriya cannot act "
        "on it further until a user explicitly approves it through a separate, future step. "
        f"'{proposal.proposal_id}'/'{proposal.source_finding_id}' are identifiers local to this "
        "review invocation only, not a persistent global registry.",
    ]
    return "\n".join(lines)
