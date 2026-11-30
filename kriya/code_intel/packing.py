"""Member-level context packing (T0..T2) for a localized mutation target.

T0 is the only mutation-authoritative part: the target member's exact
current bytes (path, raw sha256, span, symbol id) plus its enclosing header
(package/imports, enclosing type signatures, fields, constructor
signatures). T1 (collaborator signatures), T2 (linked tests) and T3 (linked
configuration: Spring beans of the enclosing type, component scans covering
its package, properties/YAML keys the member or its type references) are read
context; configuration is never mutation authority. T0 is never dropped: a budget that cannot hold it is reported as
``over_budget``, never satisfied by trimming the target. Rendering puts the
stable material first and the volatile member body last, so a provider's
prefix cache survives retries on the same file.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence, Tuple

from kriya.code_intel.delegation import blank_comments_and_strings, delegate_targets
from kriya.code_intel.model import Symbol

_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z0-9_.\-\[\]]+)(?::[^}]*)?\}")
_CONFIG_PROPERTIES_PREFIX_RE = re.compile(r'ConfigurationProperties\(\s*(?:(?:prefix|value)\s*=\s*)?"([^"]+)"')


def default_token_count(text: str) -> int:
    return max(1, len(text) // 4)


@dataclass
class ContextPackage:
    target: Symbol
    path: str
    source_digest: str
    member_text: str
    header: List[str] = field(default_factory=list)  # enclosing type/field/constructor SIGNATURES (never verbatim source)
    # PACKING-HEADER-AUTHENTICITY-001: the file's own package/import region, verbatim, and its 1-based line span; or,
    # when that region cannot be read unambiguously, the complete declared import list (normalized, labelled so).
    source_header: List[str] = field(default_factory=list)
    source_header_span: Optional[Tuple[int, int]] = None
    declared_imports: List[str] = field(default_factory=list)
    members: List[str] = field(default_factory=list)  # other members of the enclosing type (signatures)
    collaborators: List[Tuple[str, List[str]]] = field(default_factory=list)  # (type key, member signatures)
    # (callee lookup key, provenance label, source lines): the minimal source of a method the target member delegates to
    delegates: List[Tuple[str, str, List[str]]] = field(default_factory=list)
    tests: List[Tuple[str, str]] = field(default_factory=list)  # (symbol id, signature)
    config: List[Tuple[str, str]] = field(default_factory=list)  # (symbol id, "path:line  declaration")
    over_budget: bool = False
    dropped: List[str] = field(default_factory=list)
    include_target: bool = True

    def render(self, include_target: bool = True) -> str:
        """The package, stable material first. ``include_target=False``
        leaves the target body out (a caller that already shows the exact
        member as its own authoritative item)."""
        span = f"{self.target_span[0]}-{self.target_span[1]}"
        parts = [f"### Context for {self.target.lookup_key} ({self.path})"]
        if self.source_header and self.source_header_span:
            parts.append(f"#### File header (verbatim current source, lines {self.source_header_span[0]}-"
                         f"{self.source_header_span[1]} of {self.path}, read-only)\n" + "\n".join(self.source_header))
        elif self.declared_imports:
            parts.append("#### Declared imports (the complete list, normalized - NOT verbatim source lines, read-only)\n"
                         + "\n".join(self.declared_imports))
        if self.header:
            parts.append("#### Enclosing declarations (signatures only - NOT verbatim source, read-only)\n"
                         + "\n".join(self.header))
        if self.members:
            parts.append("#### Other members of the enclosing type (signatures, read-only)\n"
                         + "\n".join(self.members))
        for key, signatures in self.collaborators:
            parts.append(f"#### Collaborator {key} (signatures, read-only)\n" + "\n".join(signatures))
        for key, label, source in self.delegates:
            parts.append(f"#### Delegate callee {key} (source, read-only, {label})\n" + "\n".join(source))
        if self.tests:
            parts.append("#### Linked tests (read-only)\n" + "\n".join(sig for _, sig in self.tests))
        if self.config:
            parts.append("#### Linked configuration (read-only)\n" + "\n".join(line for _, line in self.config))
        if include_target:
            parts.append(f"#### Target member (authoritative source) {self.path}:{span} sha256={self.source_digest}"
                         f" id={self.target.symbol_id}\n{self.member_text}")
        return "\n\n".join(parts)

    @property
    def target_span(self) -> Tuple[int, int]:
        return self.target.declaration.start_line, self.target.declaration.end_line


_TYPE_REFERENCE_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*)\b")
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MAX_HEADER_MEMBERS = 40
_MAX_COLLABORATOR_SIGNATURES = 12
_MAX_DELEGATE_SOURCES = 3  # overloads of the one delegated method
_MAX_DELEGATE_LINES = 40
_MAX_DELEGATE_CHARS = 2400
_DELEGATE_LABEL = "DERIVED_DETERMINISTIC: the target member returns the result of this method (its last return)"


_HEADER_DECLARATION_RE = re.compile(r"^(package|import|from|using|#include)\b")
_MAX_VERBATIM_HEADER_LINES = 200


def _verbatim_import_region(data: Optional[bytes], first_declaration_line: int) -> Optional[Tuple[Tuple[int, int], List[str]]]:
    """The file's own package/import region, byte-for-byte (PACKING-HEADER-AUTHENTICITY-001): from the first top-level
    package/import-style line to the last one before ``first_declaration_line`` (1-based), extended while a bracket
    opened in it is still open (a parenthesized multi-line import). Returns ((first, last) 1-based, lines) or None when
    there is no such line, the bytes are not UTF-8, or the region exceeds _MAX_VERBATIM_HEADER_LINES."""
    if data is None:
        return None
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return None
    limit = min(len(lines), max(0, first_declaration_line - 1))
    hits = [index for index in range(limit) if _HEADER_DECLARATION_RE.match(lines[index])]
    if not hits:
        return None
    first, last = hits[0], hits[-1]
    depth = sum(line.count("(") - line.count(")") for line in lines[first:last + 1])
    while depth > 0 and last + 1 < limit:
        last += 1
        depth += lines[last].count("(") - lines[last].count(")")
    if depth != 0 or last - first + 1 > _MAX_VERBATIM_HEADER_LINES:
        return None
    return (first + 1, last + 1), lines[first:last + 1]


def build_package(service, symbol_id: str, budget_tokens: Optional[int] = None,
                  count_tokens: Callable[[str], int] = default_token_count,
                  max_collaborators: int = 4, max_tests: int = 6, max_config: int = 8,
                  include_target: bool = True, member_signatures: bool = False,
                  priority_names: Sequence[str] = ()) -> Optional[ContextPackage]:
    """``include_target`` decides whether budgets count the target body
    (False when a caller shows it separately); ``member_signatures`` adds
    the enclosing type's other members as an optional tier. ``priority_names``: method names the goal itself named; a
    collaborator's signatures are RANKED, never taken in file order: the method(s) the target delegates to, then goal-named
    methods, then methods the member's text calls, then the rest (all bounded)."""
    member = service.get_member(symbol_id)
    if member is None:
        return None
    target = member.symbol
    structure = service.current_structure(member.path)
    symbols = list(structure.symbols) if structure else [target]
    by_id = {s.symbol_id: s for s in symbols}
    header: List[str] = []
    used = set(_IDENTIFIER_RE.findall(member.text))
    owner_chain = []
    parent = by_id.get(target.parent_id) if target.parent_id else None
    while parent is not None:
        owner_chain.insert(0, parent)
        parent = by_id.get(parent.parent_id) if parent.parent_id else None
    source_header: List[str] = []
    source_header_span: Optional[Tuple[int, int]] = None
    declared_imports: List[str] = []
    if structure is not None:
        # PACKING-HEADER-AUTHENTICITY-001 (live CLI B1 release run, 2026-11-28, MEASURED): this header used to list
        # only the imports the member uses, rendered as if it were the file's own header; the Developer anchored a
        # SEARCH on that subset (which matched only a sibling file) and the edit failed. The real region is shown
        # verbatim, else the complete declared list labelled as normalized - never a filtered list.
        first_declaration = (owner_chain[0] if owner_chain else target).declaration.start_line
        region = _verbatim_import_region(service.current_bytes(member.path), first_declaration)
        if region is not None:
            source_header_span, source_header = region
        else:
            if structure.language == "java" and structure.namespace:
                declared_imports.append(f"package {structure.namespace};")
            declared_imports.extend(f"import {i};" if structure.language == "java" else i for i in structure.imports)
    for owner in owner_chain:
        annotations = " ".join(f"@{a}" for a in owner.annotations if owner.language == "java")
        header.append(f"{annotations + ' ' if annotations else ''}{owner.signature_text}")
        siblings = [s for s in symbols if s.parent_id == owner.symbol_id and s.symbol_id != target.symbol_id
                    and s.kind in ("field", "attribute", "enum_constant", "constructor")]
        # Fields the member references first, then the rest (bounded).
        siblings.sort(key=lambda s: (s.name not in used, s.declaration.start_line))
        for sibling in siblings[:_MAX_HEADER_MEMBERS]:
            annotations = " ".join(f"@{a}" for a in sibling.annotations if sibling.language == "java")
            header.append(f"    {annotations + ' ' if annotations else ''}{sibling.signature_text}")
    package = ContextPackage(target, member.path, member.source_digest, member.text, header,
                             source_header=source_header, source_header_span=source_header_span,
                             declared_imports=declared_imports)
    package.include_target = include_target
    if budget_tokens is not None and count_tokens(package.render(include_target)) > budget_tokens:
        package.over_budget = True  # T0 stays whole; nothing optional is added
        return package
    owner_names = {o.name for o in owner_chain}
    owner_ids = {o.symbol_id for o in owner_chain}
    if member_signatures and owner_chain:
        for sibling in symbols:
            if sibling.parent_id == owner_chain[-1].symbol_id and sibling.is_callable and \
                    sibling.kind != "constructor" and sibling.symbol_id != target.symbol_id:
                _add_within_budget(package, package.members, f"    {sibling.signature_text}", budget_tokens,
                                   count_tokens, f"member:{sibling.symbol_id}")
    # Collaborators: the declared types of the fields the member uses, then
    # the types it names itself.
    field_types = [_TYPE_REFERENCE_RE.findall(s.return_type or "")[:1] for s in symbols
                   if s.parent_id in owner_ids and s.kind in ("field", "attribute") and s.name in used]
    candidates = [name for found in field_types for name in found] + _TYPE_REFERENCE_RE.findall(member.text)
    delegate_targets_ = delegate_targets(service, target, member.text) if target.language == "java" else []
    delegate_names = {t.name for t in delegate_targets_}
    called = _called_names(member.text)
    # A delegated callee's type is considered first so the collaborator cap can never displace it.
    delegate_type_names = list(dict.fromkeys(t.lookup_key.rsplit(".", 2)[-2] for t in delegate_targets_))
    # The delegate's source is the highest-value optional tier: admitted before the collaborator signatures so a tight budget
    # drops the signatures first.
    for callee in delegate_targets_[:_MAX_DELEGATE_SOURCES]:
        source = service.get_member(callee.symbol_id)
        if source is None:
            continue
        lines = source.text.splitlines()
        clipped = lines[:_MAX_DELEGATE_LINES]
        text = "\n".join(clipped)
        if len(text) > _MAX_DELEGATE_CHARS:
            text, clipped = text[:_MAX_DELEGATE_CHARS], text[:_MAX_DELEGATE_CHARS].splitlines()
        shown = clipped + ([f"    // ... ({len(lines) - len(clipped)} more lines not shown)"] if len(lines) > len(clipped) else [])
        label = f"{_DELEGATE_LABEL}; {callee.path}:{callee.declaration.start_line}-{callee.declaration.end_line}"
        _add_within_budget(package, package.delegates, (callee.lookup_key, label, shown), budget_tokens, count_tokens,
                           f"delegate:{callee.symbol_id}")
    for type_name in dict.fromkeys(delegate_type_names + candidates):
        if len(package.collaborators) >= max_collaborators or type_name in owner_names:
            continue
        types = [s for s in service.find_symbol(type_name) if s.is_type and s.name == type_name]
        if len(types) != 1:
            continue  # unknown or ambiguous: never guess a collaborator
        callables = [s for s in service.store.by_path(types[0].path) if s.parent_id == types[0].symbol_id and s.is_callable]
        signatures = [s.signature_text for s in _rank_signatures(callables, delegate_names, set(priority_names), called)
                      ][:_MAX_COLLABORATOR_SIGNATURES]
        if signatures:
            _add_within_budget(package, package.collaborators, (types[0].lookup_key, signatures), budget_tokens,
                               count_tokens, f"collaborator:{types[0].lookup_key}")
    for test in _linked_tests(service, target, owner_chain)[:max_tests]:
        _add_within_budget(package, package.tests, (test.symbol_id, test.signature_text), budget_tokens,
                           count_tokens, f"test:{test.symbol_id}")
    data = service.current_bytes(member.path) or b""
    referencing = [member.text] + [
        s.signature_text for s in symbols if s.parent_id in owner_ids and s.kind in ("field", "attribute")] + [
        data[o.declaration.start_byte:o.signature.start_byte].decode("utf-8", "replace") for o in owner_chain]
    namespace = structure.namespace if structure is not None else ""
    for entry in linked_configuration(service, owner_chain, namespace, referencing)[:max_config]:
        line = f"{entry.path}:{entry.declaration.start_line}  {entry.signature_text}"
        _add_within_budget(package, package.config, (entry.symbol_id, line), budget_tokens, count_tokens,
                           f"config:{entry.symbol_id}")
    return package


def linked_configuration(service, owners: List[Symbol], namespace: str, referencing: List[str]) -> List[Symbol]:
    """Deterministic configuration linkage (structural, never resolved):
    Spring beans whose ``class`` is the enclosing type's qualified name;
    ``component-scan`` packages containing ``namespace``; property keys that
    ``referencing`` (the member, the enclosing types' field signatures and
    annotations) names as ``${key}``; and keys under a
    ``@ConfigurationProperties`` prefix found there. Beans, scans, then keys;
    each symbol once."""
    found: List[Symbol] = []
    owner = owners[-1] if owners else None
    if owner is not None and owner.language == "java":
        found.extend(service.store.by_return_type(owner.lookup_key, kind="bean"))
        if namespace:
            found.extend(scan for scan in service.store.by_kind("component_scan")
                         if namespace == scan.lookup_key or namespace.startswith(scan.lookup_key + "."))
    for key in dict.fromkeys(key for text in referencing for key in _PLACEHOLDER_RE.findall(text)):
        found.extend(s for s in service.find_symbol(key) if s.kind == "config_key" and s.lookup_key == key)
    for prefix in dict.fromkeys(m for text in referencing for m in _CONFIG_PROPERTIES_PREFIX_RE.findall(text)):
        found.extend(service.store.by_lookup_prefix(prefix + ".", kind="config_key"))
    return list({s.symbol_id: s for s in found}.values())


def _called_names(member_text: str) -> set:
    """Method names the member's own text calls (``name(`` or ``.name(``), comments and strings blanked."""
    return set(re.findall(r"\b([A-Za-z_]\w*)\s*\(", blank_comments_and_strings(member_text)))


def _rank_signatures(callables: List[Symbol], delegates: set, goal_names: set, called: set) -> List[Symbol]:
    """Stable ranking of a collaborator's callables: the delegated method (every overload), goal-named, called by the
    target member, then the rest in declaration order."""
    def rank(symbol: Symbol) -> int:
        if symbol.name in delegates:
            return 0
        if symbol.name in goal_names:
            return 1
        if symbol.name in called:
            return 2
        return 3

    return sorted(callables, key=lambda s: (rank(s), s.declaration.start_line))


def _add_within_budget(package: ContextPackage, tier: list, item, budget: Optional[int], count_tokens,
                       label: str) -> None:
    """Add ``item`` to an optional tier only if the whole rendered package
    still fits (measured on the real rendering, headings included)."""
    tier.append(item)
    if budget is not None and count_tokens(package.render(package.include_target)) > budget:
        tier.pop()
        package.dropped.append(label)


def _linked_tests(service, target: Symbol, owners: List[Symbol]) -> List[Symbol]:
    """Deterministic test linkage by naming convention only: test callables
    whose name contains the target's name, in a test type named after the
    enclosing type (FooTest, FooTests, TestFoo) or a test_<module>.py file."""
    from kriya.code_intel.locate import is_test_path

    stem = target.name.lower().lstrip("_")
    owner = owners[-1].name if owners else ""
    test_types = {f"{owner}Test", f"{owner}Tests", f"Test{owner}"} if owner else set()
    found = []
    for candidate in service.find_symbol(f"test{target.name[:1].upper()}{target.name[1:]}") + service.find_symbol(
            f"test_{target.name}"):
        if is_test_path(candidate.path):
            found.append(candidate)
    for type_name in sorted(test_types):
        for test_type in service.find_symbol(type_name):
            for symbol in service.store.by_path(test_type.path):
                if symbol.is_callable and stem and stem in symbol.name.lower() and symbol not in found:
                    found.append(symbol)
    return sorted(dict((s.symbol_id, s) for s in found).values(), key=lambda s: s.symbol_id)
