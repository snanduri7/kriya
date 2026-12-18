"""GENERATED-CONTRACT-CONTEXT-001: the build-generated Java sources a verification gate's build produced, kept as read-only reference.

Why. A brownfield class may implement a type that exists only after the build runs (an OpenAPI-generated ``*Api`` interface, a
protobuf message, an annotation-processor product). Its declaration is not repository content, so no index, retrieval or
investigation tool can show it, and the Developer has to guess the contract it implements (MEASURED, release run
20261127T112356-84aecb02: the generated ``VetsApi`` - a ``default`` method carrying ``GET /vets`` - was in none of the 62 model-facing
requests; both models oscillated between a non-overriding signature that does not compile and one that lets the generated default
answer 501).

What. The gate view (kriya/tools/gate_view.py) is the only place the build's output exists, and it is discarded when the gate ends.
Just before that, the validator hands the view to :func:`capture_from_view`: the ``*.java`` files under the generated-source
directories of the output roots the gate's own toolchain commands registered (Maven ``<root>/generated-sources``, Gradle
``<root>/generated``) are read - never a symlink, never outside the view, bounded in count and bytes - into the run's sink. The
newest capture that found any file replaces the previous one, so a candidate that changes the generator's input is shown the
regenerated contract on its next attempt.

What it is not. Not repository content and not edit authority: the snapshot is evidence for the Developer's context only
(kriya/workflow/generated_contracts.py renders the bounded part a planned file implements); it never enters a write scope, a
target list or a binding. A git-less execution copy (the verification-authority export, a seeding export) has no view, so nothing
from those runs is ever captured. No sink (outside a run, every unit test that does not open one): nothing is captured.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import os
import threading
from dataclasses import dataclass, field
from typing import Dict, Iterator, Optional, Sequence, Tuple

from kriya.platform.filesystem_semantics import PathRelation, path_relation

# Generated-source directories below a registered toolchain output root (``target`` for Maven, ``build`` for Gradle).
_GENERATED_DIRECTORIES = ("generated-sources", "generated")
MAX_FILES = 4000
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class GeneratedSourceSnapshot:
    """``files``: view-relative path (the same relative path the build wrote, e.g.
    ``target/generated-sources/openapi/src/main/java/a/b/VetsApi.java``) -> its text. ``gate``: the gate whose build produced it.
    ``truncated``: a bound was reached and some generated files are not here (a type not found in a truncated snapshot is unknown,
    never "not generated")."""

    files: Dict[str, str]
    gate: str
    truncated: bool = False
    digest: str = ""


@dataclass
class GeneratedSourceSink:
    """The run's latest snapshot. Gates may run on worker threads (asyncio.to_thread copies this context, so they share the object)."""

    _snapshot: Optional[GeneratedSourceSnapshot] = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    captures: int = 0

    def offer(self, snapshot: GeneratedSourceSnapshot) -> None:
        if not snapshot.files:
            return  # a build that generated nothing (or failed before generating) never erases what an earlier build produced
        with self._lock:
            self._snapshot = snapshot
            self.captures += 1

    def snapshot(self) -> Optional[GeneratedSourceSnapshot]:
        with self._lock:
            return self._snapshot


_SINK: contextvars.ContextVar[Optional[GeneratedSourceSink]] = contextvars.ContextVar("kriya_generated_source_sink", default=None)


@contextlib.contextmanager
def capture_scope() -> Iterator[GeneratedSourceSink]:
    """The whole run: every gate view closed inside it offers its generated sources to one sink."""
    sink = GeneratedSourceSink()
    token = _SINK.set(sink)
    try:
        yield sink
    finally:
        _SINK.reset(token)


def current_snapshot() -> Optional[GeneratedSourceSnapshot]:
    sink = _SINK.get()
    return sink.snapshot() if sink is not None else None


def _within(root: str, path: str) -> bool:
    return path_relation(root, path) is PathRelation.WITHIN   # the root itself or beneath it, by filesystem identity


def collect_generated_sources(view_root: str, output_roots: Sequence[str], gate: str) -> GeneratedSourceSnapshot:
    """The bounded snapshot of ``view_root``'s generated Java sources below ``output_roots`` (view-relative). Never raises for
    an unreadable entry: it is left out (and the snapshot marked truncated, since what is missing is then unknown)."""
    files: Dict[str, str] = {}
    total = 0
    truncated = False
    for output_root in sorted(set(output_roots)):
        if not output_root or output_root.startswith("..") or os.path.isabs(output_root):
            continue
        for generated in _GENERATED_DIRECTORIES:
            base = os.path.join(view_root, output_root, generated)
            if os.path.islink(base) or not os.path.isdir(base) or not _within(view_root, base):
                continue
            for directory, subdirectories, names in os.walk(base, followlinks=False):
                subdirectories[:] = sorted(d for d in subdirectories if not os.path.islink(os.path.join(directory, d)))
                for name in sorted(names):
                    if not name.endswith(".java"):
                        continue
                    path = os.path.join(directory, name)
                    if os.path.islink(path) or not os.path.isfile(path) or not _within(view_root, path):
                        continue
                    relative = os.path.relpath(path, view_root).replace(os.sep, "/")
                    if relative in files:
                        continue
                    try:
                        size = os.path.getsize(path)
                        if len(files) >= MAX_FILES or size > MAX_FILE_BYTES or total + size > MAX_TOTAL_BYTES:
                            truncated = True
                            continue
                        with open(path, "rb") as handle:
                            data = handle.read(MAX_FILE_BYTES + 1)
                    except OSError:
                        truncated = True
                        continue
                    if len(data) > MAX_FILE_BYTES:
                        truncated = True
                        continue
                    files[relative] = data.decode("utf-8", "replace")
                    total += len(data)
    digest = hashlib.sha256(
        "\0".join(f"{path}\0{hashlib.sha256(text.encode('utf-8')).hexdigest()}" for path, text in sorted(files.items())).encode("utf-8")
    ).hexdigest() if files else ""
    return GeneratedSourceSnapshot(files=files, gate=gate, truncated=truncated, digest=digest)


def capture_from_view(view_root: str, output_roots: Sequence[str], gate: str) -> Tuple[int, bool]:
    """Offer ``view_root``'s generated sources to the run's sink (no sink: nothing is read). Returns (files captured, truncated)."""
    sink = _SINK.get()
    if sink is None or not output_roots:
        return 0, False
    snapshot = collect_generated_sources(view_root, output_roots, gate)
    sink.offer(snapshot)
    return len(snapshot.files), snapshot.truncated
