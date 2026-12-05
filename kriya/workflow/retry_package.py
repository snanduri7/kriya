"""Bounded, revision-grounded evidence packages for generation retries."""

import os
import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence

from kriya.workflow.context_projection import FileProjection, project_implementation_source
from kriya.workflow.failure import Failure
from kriya.workflow.open_findings import OpenFinding, anchored_excerpt, render_open_findings

_OMISSION = "\n... [middle omitted from retry evidence; canonical evidence remains local] ...\n"


def _bounded_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_OMISSION):
        return text[:max_chars]
    remaining = max_chars - len(_OMISSION)
    head = remaining // 2
    return text[:head] + _OMISSION + text[-(remaining - head):]


_EDIT_REFERENCE = re.compile(r"\bedit #(\d+)\b")


def _render_latest_feedback(feedback: Failure, max_chars: int) -> str:
    """The last answer's own verdict, and - when it was a refused edit - the refused SEARCH/REPLACE pairs themselves
    (REPAIR-DELIVERY-FEEDBACK-001, live-7 s6: the model was told only "1 unclosed '{'" about a file it was shown balanced, never saw the
    edit that was refused, and sent it again byte for byte). The pairs are the model's own text, quoted back as evidence of what was NOT
    applied (never source authority: the authoritative current implementation above stays the file). Bounded per pair and in total; the
    pair(s) the verdict names ("edit #N") come first and are never dropped for the others."""
    verdict = _bounded_text(f"[{feedback.type}] {feedback.message}", max_chars)
    edits = list(feedback.attempted_edits or [])
    if not edits:
        return verdict
    named = [int(number) - 1 for number in _EDIT_REFERENCE.findall(feedback.message or "") if 0 < int(number) <= len(edits)]
    order = list(dict.fromkeys(named + list(range(len(edits)))))
    per_pair = max(400, max_chars // 2)
    blocks: List[str] = []
    used = 0
    omitted = 0
    for index in order:
        edit = edits[index]
        block = (f"edit #{index + 1}\nSEARCH:\n{_bounded_text(edit.get('search') or '', per_pair // 2)}\n"
                 f"REPLACE:\n{_bounded_text(edit.get('replace') or '', per_pair // 2)}")
        if index not in named and used + len(block) > max_chars:
            omitted += 1
            continue
        blocks.append(block)
        used += len(block)
    tail = f"\n({omitted} other refused pair(s) omitted)" if omitted else ""
    return (f"{verdict}\n\nYour refused answer, NOT applied (the authoritative current implementation shown above is unchanged):\n"
            + "\n\n".join(blocks) + tail)


@dataclass(frozen=True)
class RetryPackage:
    """Canonical local evidence projected into a bounded model-facing view.
    Validator output and repository bytes only: text fetched during the run
    is not retry evidence (C-10, ``GenerationState.external_references``)."""

    failure_type: str
    authoritative_error: str
    target_files: tuple[str, ...]
    target_projections: tuple[FileProjection, ...]
    reference_projections: tuple[FileProjection, ...]
    source_context: Dict[str, str]
    omitted_files: tuple[str, ...]
    open_findings: tuple[OpenFinding, ...] = ()
    # OWNER-RECOVERY-PERMITTED-SCOPE-001 (owner ruling 2): the latest attempt's own failure when it did not become the active failure
    # above (advisory Developer feedback: a no-op edit, a rejected attribution, ...). A separate fact, never a replacement of the
    # unresolved failure. MEASURED, D live-4: without it three repair requests were byte-identical (the no-op was never shown).
    latest_feedback: str = ""

    def render_error(self) -> str:
        rendered = (
            f"Failure type: {self.failure_type}\n"
            f"Authoritative validator evidence:\n{self.authoritative_error}"
        )
        unresolved = self._unresolved_block()
        if unresolved:
            rendered += "\n\n" + unresolved
        if self.latest_feedback:
            rendered += "\n\n" + self._latest_feedback_block()
        return rendered

    def _latest_feedback_block(self) -> str:
        return ("Feedback on your previous response (the failure above is still unresolved; this is why your last answer "
                f"did not resolve it):\n{self.latest_feedback}")

    def _unresolved_block(self) -> str:
        """The open candidate findings other than the failure already rendered above (D1)."""
        return render_open_findings([f for f in self.open_findings if f.failure_type != self.failure_type])

    def prior_error_text(self) -> str:
        """The authoritative error plus any still-open finding, for the Developer agent's ``prior_error_context``."""
        text = self.authoritative_error
        unresolved = self._unresolved_block()
        if unresolved:
            text = f"{text}\n\n{unresolved}"
        if self.latest_feedback:
            text = f"{text}\n\n{self._latest_feedback_block()}"
        return text

    def render_context(self) -> str:
        blocks: List[str] = []
        for projection in self.reference_projections:
            blocks.append(
                "=== Existing dependency/reference file (read-only unless the fix "
                f"requires it): {projection.path} ===\n{projection.render()}"
            )
        for projection in self.target_projections:
            blocks.append(
                f"=== Authoritative current implementation to repair: {projection.path} ===\n"
                f"{projection.render()}"
            )
            source = self.source_context.get(projection.path)
            if source:
                blocks.append(
                    f"=== Validator source location for {projection.path} ===\n{source}"
                )
        if self.omitted_files:
            blocks.append(
                "=== Additional files omitted from retry evidence budget ===\n"
                + ", ".join(self.omitted_files)
            )
        return "\n\n".join(blocks)


def build_retry_package(
    *,
    failure: Failure,
    worktree_path: str,
    all_files: Iterable[str],
    target_files: Optional[Sequence[str]],
    source_context: Optional[Dict[str, str]],
    max_chars: int,
    max_error_chars: int = 6000,
    known_revisions: Optional[Dict[str, str]] = None,
    open_findings: Sequence[OpenFinding] = (),
    latest_feedback: Optional[Failure] = None,
) -> RetryPackage:
    """Build a deterministic package without sending or resolving data remotely.

    Targets receive 70% of the source budget and are always considered first.
    Reference files share the remainder.  Every included projection carries the
    SHA-256 revision of its complete canonical source, even when its middle is
    omitted from the model-facing excerpt.

    known_revisions (path -> already-computed SHA-256) lets a caller skip
    re-hashing content it already validated moments earlier in the same
    attempt (e.g. state.validated_file_revisions, captured right after the
    Quality Gates compile check succeeded) - this function still always reads
    the file itself, since the actual content is needed for the projection,
    not just its hash.
    """
    ordered_files = sorted(set(all_files))
    requested_targets = tuple(dict.fromkeys(target_files or failure.likely_files))
    target_set = set(requested_targets)
    targets = [path for path in ordered_files if path in target_set]
    references = [path for path in ordered_files if path not in target_set]

    target_budget = int(max_chars * 0.7) if targets else 0
    reference_budget = max_chars - target_budget
    target_per_file = max(1000, target_budget // max(1, len(targets)))
    reference_per_file = max(600, reference_budget // max(1, len(references)))

    target_projections: List[FileProjection] = []
    reference_projections: List[FileProjection] = []
    omitted: List[str] = []
    consumed = 0

    def add(paths: List[str], per_file: int, destination: List[FileProjection], reason: str) -> None:
        nonlocal consumed
        for path in paths:
            try:
                with open(
                    os.path.join(worktree_path, path), "r",
                    encoding="utf-8", errors="replace",
                ) as fh:
                    content = fh.read()
            except OSError:
                omitted.append(path)
                continue
            remaining = max_chars - consumed
            if remaining <= 0:
                omitted.append(path)
                continue
            projection = project_implementation_source(
                content,
                path,
                min(per_file, remaining),
                reason=reason,
                known_revision=(known_revisions or {}).get(path),
            )
            destination.append(projection)
            consumed += len(projection.content)

    add(targets, target_per_file, target_projections, "implicated_by_authoritative_failure")
    add(references, reference_per_file, reference_projections, "dependency_reference")

    error = failure.raw_output or failure.message
    # REPAIR-PROMPT-CONTEXT-BUDGET-001: the CURRENT failure is cut the way a carried finding is (OPEN-FINDING-EVIDENCE-001) - around the
    # lines that report the validator's own locations - and only falls back to both ends when the output reports none of them.
    located = tuple(dict.fromkeys((location.filepath, location.line) for location in failure.file_locations if location.line))
    anchored = anchored_excerpt(error, located, max_error_chars) if len(error) > max_error_chars else None
    return RetryPackage(
        failure_type=failure.type,
        authoritative_error=anchored if anchored is not None else _bounded_text(error, max_error_chars),
        target_files=requested_targets,
        target_projections=tuple(target_projections),
        reference_projections=tuple(reference_projections),
        source_context={
            path: _bounded_text(text, 2000)
            for path, text in (source_context or {}).items()
            if path in target_set
        },
        omitted_files=tuple(omitted),
        open_findings=tuple(open_findings),
        latest_feedback=(_render_latest_feedback(latest_feedback, max_error_chars)
                         if latest_feedback is not None and latest_feedback is not failure else ""),
    )
