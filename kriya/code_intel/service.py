"""CodeIntelligenceService: the one seam workflow code uses for structure.

- ``BaselineIndex``: the persisted ``StructuralStore`` for the repository
  revision last indexed (each file bound to its raw digest + parser identity).
- ``CandidateOverlay``: a candidate's added/changed files and deletions,
  parsed in memory. Overlay entries shadow the baseline file-for-file; a
  tombstone hides a baseline file; unchanged files answer from the baseline.
  Discarding the overlay discards its state - nothing is ever written.

Localization answers from the index. Mutation input never does: ``get_member``
and ``member_at`` read the CURRENT bytes (overlay, else the workspace file),
bind them by sha256, and re-parse when the index holds another revision, so
an index that no longer matches the repository can never become mutation
authority.
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from kriya.code_intel import locate as loc
from kriya.code_intel import model as ci
from kriya.code_intel.model import (
    CONFIG_KINDS,
    CallersResult,
    CallSite,
    FileStructure,
    Invocation,
    ParseState,
    Span,
    Symbol,
    source_digest,
)
from kriya.code_intel.parsing import is_structural_path, java_invocations, parse_file

# The RETRIEVAL public contract for the kernel's structural parses (tests/architecture/module_map.py: code_intel.parsing is not public).
from kriya.code_intel.parsing import parse_text as parse_text
from kriya.code_intel.parsing import python_module_name as python_module_name
from kriya.code_intel.store import StructuralStore, identifier_terms
from kriya.config.environment import child_environment
from kriya.platform import git_argv, git_environment

# Kinds a localization result may name (types are kept: a goal can target one).
_LOCATABLE = frozenset({"method", "constructor", "function", "field", "attribute", "variable", "enum_constant",
                        "annotation_element", "class", "interface", "enum", "record", "annotation_type",
                        *CONFIG_KINDS})


# Members mentioning a name that one ``callers_of`` answer reads; a name mentioned more widely is refused with its
# count (CALLERS_TOO_MANY_MENTIONS), never cut short.
MAX_CALLER_MENTIONS = 200
_CALL_CLASS_ORDER = {ci.CALL_STRUCTURAL_CANDIDATE: 0, ci.CALL_AMBIGUOUS: 1, ci.CALL_EXCLUDED: 2}


@dataclass(frozen=True)
class MemberSource:
    """A member's exact current source. ``text`` is the decoded byte range
    ``span`` of the file whose raw sha256 is ``source_digest``."""

    symbol: Symbol
    path: str
    source_digest: str
    span: Span
    text: str
    # True when the baseline index held exactly these bytes.
    index_current: bool


@dataclass
class RefreshReport:
    parsed: List[str] = field(default_factory=list)
    unchanged: int = 0
    removed: List[str] = field(default_factory=list)
    states: Dict[str, str] = field(default_factory=dict)  # non-PARSED states


class CandidateOverlay:
    """path -> raw bytes (added/changed) or None (deleted)."""

    def __init__(self, files: Mapping[str, Optional[bytes]]) -> None:
        self.data: Dict[str, bytes] = {p: b for p, b in files.items() if b is not None}
        self.tombstones = frozenset(p for p, b in files.items() if b is None)
        self.structures: Dict[str, FileStructure] = {
            p: parse_file(p, b) for p, b in self.data.items() if is_structural_path(p)}

    @property
    def shadowed(self) -> frozenset:
        return frozenset(self.data) | self.tombstones

    def symbols(self) -> Iterable[Symbol]:
        for structure in self.structures.values():
            yield from structure.symbols


def discover_source_files(root: str) -> List[str]:
    """Tracked and untracked-not-ignored files with a structural parser
    (code or configuration)."""
    result = subprocess.run(git_argv(["git", "ls-files", "--cached", "--others", "--exclude-standard"]), cwd=root,
                            capture_output=True, text=True, env=git_environment(child_environment()))
    if result.returncode != 0:
        from kriya.config.resolution import foreign_root_within

        found = []
        foreign_root = foreign_root_within(root)  # C-05 (S3): another repository/root nested here is never listed (git's own listing omits it too)
        for dirpath, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if not d.startswith(".")
                       and not foreign_root(os.path.relpath(os.path.join(dirpath, d), root))]
            found.extend(os.path.relpath(os.path.join(dirpath, f), root) for f in files)
        candidates = found
    else:
        candidates = result.stdout.splitlines()
    return sorted(p for p in candidates if is_structural_path(p) and os.path.isfile(os.path.join(root, p)))


class CodeIntelligenceService:
    def __init__(self, workspace_root: str, db_path: str, overlay: Optional[CandidateOverlay] = None,
                 _store: Optional[StructuralStore] = None) -> None:
        self.workspace_root = workspace_root
        self.db_path = db_path
        self.store = _store or StructuralStore(db_path)
        self.overlay = overlay

    @classmethod
    def for_config(cls, cfg, workspace_root: str) -> "CodeIntelligenceService":
        from kriya.memory.project_store import claim_project_store

        return cls(workspace_root, claim_project_store(cfg, "dependency_graph.db", workspace_root))  # C-05: the project's own store, stamped

    def close(self) -> None:
        self.store.close()

    def with_overlay(self, files: Mapping[str, Optional[bytes]]) -> "CodeIntelligenceService":
        """A view of the baseline shadowed by a candidate (shares the store)."""
        return CodeIntelligenceService(self.workspace_root, self.db_path, CandidateOverlay(files), _store=self.store)

    def current_view(self) -> "CodeIntelligenceService":
        """A view whose every answer reflects the workspace's CURRENT bytes:
        files changed, added or deleted since indexing are parsed in memory as
        an overlay (nothing is written); unchanged files answer from the
        baseline. Never mutates the persisted index."""
        known = self.store.file_states()
        present = discover_source_files(self.workspace_root)
        drift: Dict[str, Optional[bytes]] = {}
        for path in present:
            with open(os.path.join(self.workspace_root, path), "rb") as handle:
                data = handle.read()
            if known.get(path, ("",))[0] != source_digest(data):
                drift[path] = data
        drift.update({path: None for path in set(known) - set(present)})
        return self.with_overlay(drift) if drift else self

    def structured_paths(self) -> frozenset:
        """Every path this view holds structure for (a file the parser
        found UNSUPPORTED, or a deleted one, is not covered)."""
        stored = set(self.store.file_states())
        if self.overlay:
            stored -= self.overlay.shadowed
            stored |= {p for p, st in self.overlay.structures.items() if st.state is not ParseState.UNSUPPORTED}
        return frozenset(stored)

    def has_baseline(self) -> bool:
        """True when the store holds structure of the current parser identity."""
        return bool(self.store.file_states())

    def without_overlay(self) -> "CodeIntelligenceService":
        return CodeIntelligenceService(self.workspace_root, self.db_path, None, _store=self.store)

    # -- baseline refresh -------------------------------------------------

    def refresh(self, paths: Optional[Iterable[str]] = None) -> RefreshReport:
        """Bring the baseline up to the files' current bytes. ``paths=None``
        refreshes every source file and removes vanished ones."""
        report = RefreshReport()
        full = paths is None
        wanted = discover_source_files(self.workspace_root) if full else list(paths)
        known = self.store.file_states()
        for path in wanted:
            absolute = os.path.join(self.workspace_root, path)
            if not os.path.isfile(absolute):
                if path in known:
                    self.store.remove(path)
                    report.removed.append(path)
                continue
            with open(absolute, "rb") as handle:
                data = handle.read()
            if known.get(path, ("",))[0] == source_digest(data):
                report.unchanged += 1
                continue
            structure = parse_file(path, data)
            if structure.state is ParseState.UNSUPPORTED:
                if path in known:
                    self.store.remove(path)
                continue
            self.store.publish(structure, data)
            report.parsed.append(path)
            if structure.state is not ParseState.PARSED:
                report.states[path] = structure.state.value
        if full:
            for path in sorted(set(known) - set(wanted)):
                self.store.remove(path)
                report.removed.append(path)
        return report

    # -- symbol queries (overlay aware) ----------------------------------

    def _shadowed(self) -> frozenset:
        return self.overlay.shadowed if self.overlay else frozenset()

    def _overlay_symbols(self) -> Iterable[Symbol]:
        return self.overlay.symbols() if self.overlay else ()

    def find_symbol(self, name: str) -> List[Symbol]:
        """Exact qualified key, else qualified suffix (``Class.member``), else
        simple name."""
        shadowed = self._shadowed()
        found = self.store.by_lookup_key(name, shadowed) + [s for s in self._overlay_symbols() if s.lookup_key == name]
        if not found and "." in name:
            found = self.store.by_lookup_suffix(name, shadowed) + [
                s for s in self._overlay_symbols() if s.lookup_key.endswith("." + name)]
        if not found:
            found = self.store.by_name(name, shadowed) + [s for s in self._overlay_symbols() if s.name == name]
        return sorted(found, key=lambda s: s.symbol_id)

    def _by_name(self, name: str) -> List[Symbol]:
        return self.store.by_name(name, self._shadowed()) + [s for s in self._overlay_symbols() if s.name == name]

    def _declared_members(self, type_symbol: Symbol, member: str) -> List[Symbol]:
        """The members named ``member`` that ``type_symbol`` itself declares (overloads included)."""
        key = f"{type_symbol.lookup_key}.{member}"
        return self.store.by_lookup_key(key, self._shadowed()) + [s for s in self._overlay_symbols() if s.lookup_key == key]

    def inherited_members(self, owner: str, member: str) -> List[Symbol]:
        """PLAN-TARGET-GROUNDING-001: the declarations of ``member`` that the type(s) named ``owner`` INHERIT, found at the
        nearest supertype level that declares it - empty when the owner declares ``member`` itself, when no supertype does,
        or when ``owner`` names no type. STRUCTURAL: supertypes are the names a declaration writes after ``extends`` /
        ``implements`` (type arguments removed) resolved by simple name; nothing is type-resolved, so an ambiguous simple
        name contributes every type of that name. Bounded by MAX_INHERITANCE_DEPTH and a visited set (a cycle ends).
        A goal saying ``Element.absUrl`` where only ``Node`` declares ``absUrl`` is the case it exists for."""
        found: Dict[str, Symbol] = {}
        for owner_type in (s for s in self.find_symbol(owner) if s.is_type):
            if self._declared_members(owner_type, member):
                continue
            seen = {owner_type.symbol_id}
            level = [owner_type]
            for _depth in range(loc.MAX_INHERITANCE_DEPTH):
                upper: List[Symbol] = []
                for current in level:
                    for written in (*current.extends, *current.implements):
                        for supertype in (s for s in self._by_name(written.rsplit(".", 1)[-1]) if s.is_type):
                            if supertype.symbol_id not in seen:
                                seen.add(supertype.symbol_id)
                                upper.append(supertype)
                declared = [m for supertype in upper for m in self._declared_members(supertype, member)]
                if declared:
                    found.update({m.symbol_id: m for m in declared})
                    break
                level = upper
                if not level:
                    break
        return sorted(found.values(), key=lambda s: s.symbol_id)[:loc.MAX_SIMPLE_MATCHES]

    def _resolve_path(self, mentioned: str) -> List[str]:
        mentioned = mentioned.replace("\\", "/")
        if os.path.isabs(mentioned):
            relative = os.path.relpath(mentioned, self.workspace_root)
            if not relative.startswith(".."):
                mentioned = relative
        tombstones = self.overlay.tombstones if self.overlay else frozenset()
        # The longest path suffix that names indexed files: tool output
        # carries absolute paths of another root (a worktree, a container).
        parts = mentioned.strip("/").split("/")
        for start in range(len(parts)):
            suffix = "/".join(parts[start:])
            found = [p for p in self.overlay.data if p == suffix or p.endswith("/" + suffix)] if self.overlay else []
            found += [p for p in self.store.paths_with_suffix(suffix) if p not in tombstones and p not in found]
            if found:
                return found
        return []

    # -- current bytes ----------------------------------------------------

    def _current(self, path: str) -> Optional[bytes]:
        if self.overlay:
            if path in self.overlay.tombstones:
                return None
            if path in self.overlay.data:
                return self.overlay.data[path]
        absolute = os.path.join(self.workspace_root, path)
        if not os.path.isfile(absolute):
            return None
        with open(absolute, "rb") as handle:
            return handle.read()

    def current_bytes(self, path: str) -> Optional[bytes]:
        """The CURRENT raw bytes of ``path`` (overlay, else workspace)."""
        return self._current(path)

    def current_structure(self, path: str) -> Optional[FileStructure]:
        if self.overlay and path in self.overlay.structures:
            return self.overlay.structures[path]
        data = self._current(path)
        return parse_file(path, data) if data is not None and is_structural_path(path) else None

    def member_at(self, path: str, line: int) -> Optional[Symbol]:
        """The most specific declaration containing ``line`` of the CURRENT
        file (the index answers only when it holds exactly those bytes)."""
        data = self._current(path)
        if data is None:
            return None
        if (not self.overlay or path not in self.overlay.data) and self.store.file_digest(path) == source_digest(data):
            containing = self.store.containing(path, line)
            return min(containing, key=lambda s: (s.declaration.line_count, s.symbol_id)) if containing else None
        structure = self.current_structure(path)
        return structure.symbol_at_line(line) if structure else None

    def get_member(self, symbol_id: str) -> Optional[MemberSource]:
        """The member's exact current source, bound to the current digest.
        A member whose file changed since indexing is re-found by id in the
        current bytes (by qualified key + parameter types when ids moved)."""
        indexed = self._lookup_id(symbol_id)
        if indexed is None:
            return None
        data = self._current(indexed.path)
        if data is None:
            return None
        digest = source_digest(data)
        symbol = indexed
        if digest != indexed.source_digest:
            structure = parse_file(indexed.path, data)
            symbol = next((s for s in structure.symbols if s.symbol_id == symbol_id), None) or next(
                (s for s in structure.symbols if s.lookup_key == indexed.lookup_key
                 and s.parameter_types == indexed.parameter_types), None)
            if symbol is None:
                return None
        span = symbol.declaration
        return MemberSource(symbol, symbol.path, digest, span,
                            data[span.start_byte:span.end_byte].decode("utf-8", "replace"),
                            index_current=digest == indexed.source_digest and not (
                                self.overlay and indexed.path in self.overlay.data))

    def build_context(self, symbol_id: str, budget_tokens: Optional[int] = None, **options):
        """The T0..T2 member package for a localized target (packing.py)."""
        from kriya.code_intel.packing import build_package

        return build_package(self, symbol_id, budget_tokens, **options)

    def symbol(self, symbol_id: str) -> Optional[Symbol]:
        """The symbol ``symbol_id`` names in the CURRENT view (overlay, else
        the index of the current parser identity), or None."""
        return self._lookup_id(symbol_id)

    def _lookup_id(self, symbol_id: str) -> Optional[Symbol]:
        if self.overlay:
            hit = next((s for s in self.overlay.symbols() if s.symbol_id == symbol_id), None)
            if hit is not None:
                return hit
            path = symbol_id.split(":", 1)[-1].split("#", 1)[0]
            if path in self.overlay.shadowed:
                return None
        return self.store.by_id(symbol_id)

    # -- localization -----------------------------------------------------

    def search(self, text: str, limit: int = 10) -> List[loc.LocateHit]:
        evidence: Dict[str, loc.Evidence] = {}
        meta: Dict[str, tuple] = {}
        self._credit_fts(text, evidence, meta, limit)
        return loc.rank(evidence, meta, limit)

    def _credit(self, evidence, meta, symbol: Symbol, channel: str, weight: float) -> None:
        if symbol.kind not in _LOCATABLE:
            return
        evidence.setdefault(symbol.symbol_id, loc.Evidence()).add(channel, weight)
        meta[symbol.symbol_id] = (symbol.path, symbol.lookup_key, symbol.kind)

    def _credit_fts(self, text: str, evidence, meta, limit: int) -> None:
        terms = [t for t in identifier_terms(text) if t not in loc._STOP and len(t) > 2]
        shadowed = self._shadowed()
        hits = self.store.search(terms, limit, shadowed)
        overlay_hits = self._overlay_term_hits(terms)
        merged = sorted(hits + overlay_hits, key=lambda h: -h[1])[:limit]
        if not merged:
            return
        top = merged[0][1]
        symbols = {s.symbol_id: s for s in self._symbols_by_id([h[0] for h in merged])}
        about_tests = loc.mentions_tests(text)
        for symbol_id, score in merged:
            symbol = symbols.get(symbol_id)
            if symbol is None or self._names_scope(symbol):
                continue  # lexical similarity never promotes a scope (type/constructor)
            weight = loc.FTS_MAX * score / top
            if not about_tests and loc.is_test_path(symbol.path):
                weight *= loc.TEST_CODE_FACTOR
            self._credit(evidence, meta, symbol, "fts", weight)

    def _overlay_term_hits(self, terms) -> List[tuple]:
        if not self.overlay or not terms:
            return []
        wanted = set(terms)
        hits = []
        for structure in self.overlay.structures.values():
            data = self.overlay.data[structure.path]
            for symbol in structure.symbols:
                body = data[symbol.declaration.start_byte:symbol.declaration.end_byte].decode("utf-8", "replace")
                names = set(identifier_terms(symbol.lookup_key))
                overlap = 4 * len(wanted & names) + len(wanted & set(identifier_terms(body)))
                if overlap:
                    hits.append((symbol.symbol_id, float(overlap)))
        return hits

    def _symbols_by_id(self, ids: List[str]) -> List[Symbol]:
        overlay = {s.symbol_id: s for s in self._overlay_symbols()}
        stored = self.store.by_ids([i for i in ids if i not in overlay])
        return [overlay.get(i) or stored[i] for i in ids if i in overlay or i in stored]

    def locate(self, text: str, limit: int = 10,
               semantic: Optional[Sequence[Mapping[str, object]]] = None) -> List[loc.LocateHit]:
        """Deterministic localization of ``text`` (goal, compiler output,
        stack trace) to members, best first, each with its channels.
        ``semantic``: the query's vector hits (best first, each with its
        indexed ``filepath``/``span_start``/``span_end``) - the vector
        channel; None or empty leaves it out."""
        signals = loc.extract_signals(text)
        evidence: Dict[str, loc.Evidence] = {}
        meta: Dict[str, tuple] = {}
        # Qualified keys of the types the query names: they scope every member
        # of their body, nested types' members included.
        owners: set = set()
        # The types the query names (by name, not by a mentioned path): their
        # construction sites are evidence too.
        named_types: Dict[str, Symbol] = {}

        for mentioned, line in signals.file_lines:
            for path in self._resolve_path(mentioned):
                member = self.member_at(path, line)
                if member is not None:
                    self._credit(evidence, meta, member, "file_line", loc.FILE_LINE)
        for owner, method, line in signals.frames:
            types = [s for s in self.find_symbol(owner.split("$", 1)[0]) if s.is_type]
            for owner_type in types:
                member = self.member_at(owner_type.path, line)
                if member is not None:
                    self._credit(evidence, meta, member, "stack_frame", loc.FILE_LINE)
                for candidate in self.find_symbol(f"{owner_type.lookup_key}.{method}"):
                    self._credit(evidence, meta, candidate, "stack_frame_method", loc.QUALIFIED_SUFFIX)
        for name in signals.qualified:
            exact = self.store.by_lookup_key(name, self._shadowed()) + [
                s for s in self._overlay_symbols() if s.lookup_key == name]
            matches = exact or self.store.by_lookup_suffix(name, self._shadowed()) + [
                s for s in self._overlay_symbols() if s.lookup_key.endswith("." + name)]
            weight = loc.QUALIFIED_EXACT if exact else loc.QUALIFIED_SUFFIX
            if matches and len(matches) <= loc.MAX_SIMPLE_MATCHES:
                for symbol in matches:
                    if self._names_scope(symbol):
                        self._credit(evidence, meta, symbol, "qualified_symbol", loc.OWNER_NAMED)
                        owners.add(self._scope_key(symbol))
                        if symbol.is_type:
                            named_types[symbol.symbol_id] = symbol
                        continue
                    self._credit(evidence, meta, symbol, "qualified_symbol", weight)
                    if symbol.parent_id:
                        owners.add(symbol.lookup_key.rsplit(".", 1)[0])
            if not matches and "." in name:
                owner_name, member_name = name.rsplit(".", 1)
                for symbol in self.inherited_members(owner_name, member_name):
                    self._credit(evidence, meta, symbol, "inherited_member", loc.INHERITED_MEMBER)
                    if symbol.parent_id:
                        owners.add(symbol.lookup_key.rsplit(".", 1)[0])
        for mentioned in signals.paths:
            for path in self._resolve_path(mentioned):
                for symbol in self._file_types(path):
                    self._credit(evidence, meta, symbol, "path", loc.PATH_MENTIONED)
                    owners.add(symbol.lookup_key)
        for word in signals.words:
            matches = self._by_name(word)
            prose = loc.is_prose_word(word)
            if prose:
                # A plain lower-case word ("abbreviate", "daylight") names a
                # callable at most; it is weaker evidence than a code-shaped
                # identifier and never names a field or variable.
                matches = [s for s in matches if s.is_callable or self._names_scope(s)]
            weight = loc.specificity(len(matches))
            if weight is not None and prose:
                weight *= loc.PROSE_FACTOR
            if weight is None:
                continue
            for symbol in matches:
                if self._names_scope(symbol):
                    # A type name in a goal is the scope of the change, not
                    # its target: it boosts the type's members instead.
                    self._credit(evidence, meta, symbol, "simple_symbol", loc.OWNER_NAMED * weight)
                    owners.add(self._scope_key(symbol))
                    if symbol.is_type:
                        named_types[symbol.symbol_id] = symbol
                    continue
                self._credit(evidence, meta, symbol, "simple_symbol", loc.SIMPLE_SYMBOL * weight)
        for literal in signals.strings:
            hits = self.store.search([" ".join(identifier_terms(literal))], loc.MAX_SIMPLE_MATCHES + 1,
                                     self._shadowed()) if identifier_terms(literal) else []
            weight = loc.specificity(len(hits))
            if weight is not None:
                for symbol in self._symbols_by_id([h[0] for h in hits]):
                    self._credit(evidence, meta, symbol, "string_literal", loc.STRING_LITERAL * weight)
        about_tests = loc.mentions_tests(text)
        for type_symbol in named_types.values():
            self._credit_construction_sites(type_symbol, about_tests, evidence, meta)
        self._credit_fts(text, evidence, meta, limit=50)
        if semantic:
            self._credit_semantic(semantic, about_tests, evidence, meta)
        if owners:
            for symbol in self._symbols_by_id(list(evidence)):
                if not self._names_scope(symbol) and any(symbol.lookup_key.startswith(key + ".") for key in owners):
                    evidence[symbol.symbol_id].add("owner_named", loc.OWNER_NAMED)
        return loc.rank(evidence, meta, limit)

    def _credit_construction_sites(self, type_symbol: Symbol, about_tests: bool, evidence, meta) -> None:
        """The construction-site channel: the innermost callables (outside
        the type itself) whose CURRENT body constructs ``type_symbol``, each
        crediting ``CONSTRUCTION_SITE`` divided by the number of sites; test
        code discounted unless the query is about tests."""
        term = type_symbol.name.lower()
        ids = self.store.body_mentions(term, loc.MAX_TYPE_MENTIONS, self._shadowed())
        if ids is None:
            return
        ids += [i for i, _ in self._overlay_term_hits([term])]
        scope = self._scope_key(type_symbol) + "."
        bodies: Dict[str, Optional[bytes]] = {}
        sites: List[Symbol] = []
        for symbol in self._symbols_by_id(list(dict.fromkeys(ids))):
            if (not symbol.is_callable or self._names_scope(symbol) or symbol.lookup_key.startswith(scope)
                    or symbol.language != type_symbol.language):
                continue
            if symbol.path not in bodies:
                bodies[symbol.path] = self._current(symbol.path)
            data = bodies[symbol.path]
            if data is None:
                continue
            body = data[symbol.declaration.start_byte:symbol.declaration.end_byte].decode("utf-8", "replace")
            if loc.constructs(symbol.language, type_symbol.name, body):
                sites.append(symbol)
        # A nested callable that constructs it is the site, not its encloser.
        innermost = [s for s in sites if not any(
            o is not s and o.path == s.path and s.declaration.start_byte <= o.declaration.start_byte
            and o.declaration.end_byte <= s.declaration.end_byte for o in sites)]
        weight = loc.specificity(len(innermost))
        if weight is None:
            return
        for symbol in innermost:
            factor = loc.TEST_CODE_FACTOR if not about_tests and loc.is_test_path(symbol.path) else 1.0
            self._credit(evidence, meta, symbol, "constructs", loc.CONSTRUCTION_SITE * weight * factor)

    def _credit_semantic(self, chunks, about_tests: bool, evidence, meta) -> None:
        """The vector channel. Each chunk hit (best first) credits the
        members its indexed span holds: the declarations inside the span, or
        else the smallest declaration containing it. Rank-weighted within
        the query; test code is discounted unless the query is about tests,
        exactly as for FTS; types and constructors only scope."""
        by_path: Dict[str, List[Symbol]] = {}
        shadowed = self._shadowed()
        rank = 0
        for chunk in chunks:
            path, start, end = chunk.get("filepath"), chunk.get("span_start"), chunk.get("span_end")
            if not path or start is None or end is None or path in shadowed:
                continue
            if path not in by_path:
                by_path[path] = [s for s in self.store.by_path(path)
                                 if s.kind in _LOCATABLE and not self._names_scope(s)]
            symbols = by_path[path]
            inside = [s for s in symbols if start <= s.declaration.start_line and s.declaration.end_line <= end]
            if not inside:
                containing = [s for s in symbols if s.declaration.start_line <= start <= s.declaration.end_line]
                inside = [min(containing, key=lambda s: (s.declaration.line_count, s.symbol_id))] if containing else []
            weight = loc.semantic_weight(rank)
            rank += 1
            if not about_tests and loc.is_test_path(path):
                weight *= loc.TEST_CODE_FACTOR
            for symbol in inside:
                self._credit(evidence, meta, symbol, "vector", weight)

    # -- callers ------------------------------------------------------------

    def callers_of(self, name: str, limit: int = MAX_CALLER_MENTIONS) -> CallersResult:
        """The written calls of the method(s) ``name`` resolves to (``find_symbol``: qualified key, ``Type.member``
        suffix, or simple name), each classified against the declaring type(s) from syntax, the file's imports and
        written supertypes (model.CALL_CLASSES). Candidate files are those of the indexed members whose body mentions
        the name; each is read in its CURRENT bytes and its invocations come from the syntax tree. Bounded: more than
        ``limit`` mentioning members is CALLERS_TOO_MANY_MENTIONS with the count and no sites. Java only."""
        targets = [s for s in self.find_symbol(name) if s.is_callable and s.kind != "constructor"]
        if not targets:
            return CallersResult(name, ci.CALLERS_TARGET_NOT_FOUND)
        java = tuple(s for s in targets if s.language == "java")
        if not java:
            return CallersResult(name, ci.CALLERS_UNSUPPORTED_LANGUAGE, tuple(targets))
        member = java[0].name
        owners = sorted({s.lookup_key.rsplit(".", 1)[0] for s in java if s.name == member and "." in s.lookup_key})
        term = member.lower()
        if not self.store.fts_available:
            return CallersResult(name, ci.CALLERS_NO_TERM_INDEX, java)
        mention_count = self.store.body_mention_count(term)
        ids = self.store.body_mentions(term, limit, self._shadowed())
        if ids is None:
            return CallersResult(name, ci.CALLERS_TOO_MANY_MENTIONS, java, mention_count=mention_count)
        ids = list(dict.fromkeys(ids + [i for i, _ in self._overlay_term_hits([term])]))
        if len(ids) > limit:
            return CallersResult(name, ci.CALLERS_TOO_MANY_MENTIONS, java, mention_count=len(ids))
        paths = sorted({s.path for s in self._symbols_by_id(ids) if s.language == "java"})
        sites, unreadable = self._written_calls(paths, member, lambda invocation, scope, structure: min(
            (self._classify_call(invocation, owner, member, scope, structure) for owner in owners),
            key=lambda verdict: _CALL_CLASS_ORDER[verdict[0]]))
        state = ci.CALLERS_UNREADABLE_FILES if unreadable else ci.CALLERS_COMPLETE
        return CallersResult(name, state, java, tuple(sites), len(ids), tuple(unreadable))

    def _written_calls(self, paths: List[str], member: str, classify: Any) -> tuple:
        """(sites, unreadable paths): every written invocation of ``member`` in the CURRENT bytes of ``paths`` (Java), each classified by
        ``classify(invocation, scope, structure)`` - the one site reader of ``callers_of`` and ``external_callers_of``."""
        sites: List[CallSite] = []
        unreadable: List[str] = []
        for path in paths:
            data = self._current(path)
            structure = self.current_structure(path) if data is not None else None
            invocations = java_invocations(data, member) if data is not None else None
            if structure is None or invocations is None or structure.state is ParseState.PARSE_FAILED:
                unreadable.append(path)
                continue
            if structure.state is not ParseState.PARSED:
                unreadable.append(path)  # the calls found below are real; the file's account is not complete
            in_test = loc.is_test_path(path)
            for invocation in invocations:
                enclosing = structure.symbol_at_line(invocation.line)
                scope = "" if enclosing is None else (
                    enclosing.lookup_key if enclosing.is_type else enclosing.lookup_key.rsplit(".", 1)[0])
                classification, reason = classify(invocation, scope, structure)
                sites.append(CallSite(
                    path, invocation.line, invocation.receiver, classification, reason,
                    enclosing.symbol_id if enclosing else None, enclosing.lookup_key if enclosing else "",
                    enclosing.kind if enclosing else "", in_test))
        return sites, unreadable

    def external_callers_of(self, owner: str, member: str, limit: int = MAX_CALLER_MENTIONS) -> CallersResult:
        """MR-2 run 7 (LOCALIZATION-EXTERNAL-CALLEE-FLOOR-001): the written calls of ``owner.member`` where ``owner`` is a type this
        repository does NOT declare (a dependency's - Validate of commons-lang3 called from commons-text), found exactly like
        ``callers_of``: the indexed members whose body mentions the member's name (the term index), read in their CURRENT bytes, each
        invocation from the syntax tree. With no declaration to resolve against, a site is a CANDIDATE, never a proven identity: the
        receiver names ``owner`` and the file imports a type of that simple name (or statically imports the member) - structural
        candidate; an unqualified call or an expression receiver - ambiguous; a receiver naming another type - excluded. ``targets`` is
        empty (nothing is declared here). A declared ``owner`` is not external: CALLERS_TARGET_NOT_FOUND. Bounded and Java only, like
        ``callers_of``."""
        simple = owner.rsplit(".", 1)[-1]
        if any(s.is_type for s in self._by_name(simple)):
            return CallersResult(f"{owner}.{member}", ci.CALLERS_TARGET_NOT_FOUND)
        name = f"{simple}.{member}"
        if not self.store.fts_available:
            return CallersResult(name, ci.CALLERS_NO_TERM_INDEX)
        term = member.lower()
        mention_count = self.store.body_mention_count(term)
        ids = self.store.body_mentions(term, limit, self._shadowed())
        if ids is None:
            return CallersResult(name, ci.CALLERS_TOO_MANY_MENTIONS, mention_count=mention_count)
        ids = list(dict.fromkeys(ids + [i for i, _ in self._overlay_term_hits([term])]))
        if len(ids) > limit:
            return CallersResult(name, ci.CALLERS_TOO_MANY_MENTIONS, mention_count=len(ids))
        paths = sorted({s.path for s in self._symbols_by_id(ids) if s.language == "java"})

        def classify(invocation: Invocation, _scope: str, structure: FileStructure) -> tuple:
            receiver = invocation.receiver
            imported = any(not entry.startswith("static ") and entry.rsplit(".", 1)[-1] == simple for entry in structure.imports)
            if receiver is None:
                if any(entry.startswith("static ") and entry.endswith((f".{simple}.{member}", f".{simple}.*"))
                       for entry in structure.imports):
                    return ci.CALL_STRUCTURAL_CANDIDATE, f"static import of {simple}.{member} (external type)"
                return ci.CALL_AMBIGUOUS, "unqualified call; the external type is not resolved"
            if not invocation.receiver_is_name:
                return ci.CALL_AMBIGUOUS, f"the receiver '{receiver[:60]}' is an expression; its type is not resolved"
            if receiver.rsplit(".", 1)[-1] == simple and (imported or "." in receiver):
                return ci.CALL_STRUCTURAL_CANDIDATE, f"the receiver names {simple} (external type, written or imported by name)"
            return ci.CALL_EXCLUDED, f"the receiver '{receiver[:60]}' does not name {simple}"

        sites, unreadable = self._written_calls(paths, member, classify)
        state = ci.CALLERS_UNREADABLE_FILES if unreadable else ci.CALLERS_COMPLETE
        return CallersResult(name, state, (), tuple(sites), len(ids), tuple(unreadable))

    def _classify_call(self, invocation: Invocation, owner: str, member: str, scope: str,
                       structure: FileStructure) -> tuple:
        """(class, reason) of one written call of ``member`` against the declaring type ``owner`` (its qualified
        key). ``scope`` is the qualified key of the type the call is written in."""
        simple = owner.rsplit(".", 1)[-1]
        inside = scope == owner or scope.startswith(owner + ".")
        receiver = invocation.receiver
        if receiver is None:
            if inside:
                return ci.CALL_STRUCTURAL_CANDIDATE, f"unqualified call inside {simple}"
            if f"static {owner}.{member}" in structure.imports or f"static {owner}.*" in structure.imports:
                return ci.CALL_STRUCTURAL_CANDIDATE, f"static import of {simple}.{member}"
            return ci.CALL_AMBIGUOUS, "unqualified call outside the declaring type (an inherited or statically imported name)"
        if receiver == "this" and inside and scope == owner:
            return ci.CALL_STRUCTURAL_CANDIDATE, f"this.{member} inside {simple}"
        if not invocation.receiver_is_name:
            return ci.CALL_AMBIGUOUS, f"the receiver '{receiver[:60]}' is an expression; its type is not resolved"
        if receiver == owner:
            return ci.CALL_STRUCTURAL_CANDIDATE, f"the receiver is the fully qualified {simple}"
        last = receiver.rsplit(".", 1)[-1]
        if last == simple:
            if "." in receiver:
                if owner.endswith("." + receiver):
                    return ci.CALL_STRUCTURAL_CANDIDATE, f"the receiver '{receiver}' names {simple} through its enclosing type"
                return ci.CALL_EXCLUDED, f"the receiver '{receiver}' names another type called {simple}"
            if owner in structure.imports or inside or owner == f"{structure.namespace}.{simple}":
                return ci.CALL_STRUCTURAL_CANDIDATE, f"the receiver names {simple} (imported, same package or enclosing)"
            if any(not entry.startswith("static ") and entry.endswith("." + simple) for entry in structure.imports):
                return ci.CALL_EXCLUDED, f"the file imports another type called {simple}"
            if any(s.is_type and s.lookup_key != owner for s in self._by_name(simple)):
                return ci.CALL_AMBIGUOUS, f"several types are called {simple} and the file imports none of them by name"
            return ci.CALL_STRUCTURAL_CANDIDATE, f"the receiver names {simple}, the only type of that name in the repository"
        named = [s for s in self._by_name(last) if s.is_type]
        if named:
            if self._inherits_named(named, simple):
                return ci.CALL_AMBIGUOUS, f"the receiver type {last} inherits from a type called {simple}"
            return ci.CALL_EXCLUDED, f"the receiver names the type {last}, which does not inherit from {simple}"
        if last[:1].isupper() and any(c.islower() for c in last) and not self._by_name(last):
            return ci.CALL_EXCLUDED, (f"the receiver '{receiver}' is written as a type name the repository does not "
                                      f"declare; a type outside the repository cannot inherit {simple}.{member}")
        return ci.CALL_AMBIGUOUS, f"the receiver '{receiver[:60]}' is a variable or field; its type is not resolved"

    def _inherits_named(self, types: List[Symbol], simple: str) -> bool:
        """True when a written supertype chain of ``types`` reaches a type called ``simple`` (by simple name,
        bounded like ``inherited_members``)."""
        seen = {s.symbol_id for s in types}
        level = list(types)
        for _depth in range(loc.MAX_INHERITANCE_DEPTH):
            upper: List[Symbol] = []
            for current in level:
                for written in (*current.extends, *current.implements):
                    written_simple = written.rsplit(".", 1)[-1]
                    if written_simple == simple:
                        return True
                    for supertype in (s for s in self._by_name(written_simple) if s.is_type):
                        if supertype.symbol_id not in seen:
                            seen.add(supertype.symbol_id)
                            upper.append(supertype)
            level = upper
            if not level:
                break
        return False

    @staticmethod
    def _scope_key(symbol: Symbol) -> str:
        """The qualified key a scope symbol names: a type's own, a
        constructor's enclosing type's."""
        return symbol.lookup_key.rsplit(".", 1)[0] if symbol.kind == "constructor" else symbol.lookup_key

    @staticmethod
    def _names_scope(symbol: Symbol) -> bool:
        """A type, or a constructor (named exactly like its type)."""
        return symbol.is_type or symbol.kind == "constructor"

    def _file_types(self, path: str) -> List[Symbol]:
        if self.overlay and path in self.overlay.structures:
            symbols = list(self.overlay.structures[path].symbols)
        else:
            symbols = self.store.by_path(path)
        return [s for s in symbols if s.is_type and s.parent_id is None]
