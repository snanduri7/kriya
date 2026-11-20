"""The normalized structural symbol model (Code Intelligence R1).

Every fact here is STRUCTURAL: it comes from a concrete syntax tree of the
exact raw bytes named by ``source_digest``. Nothing is type-resolved; a
qualified name is the lexical package/module path plus the enclosing
declarations, never a claim about what a reference resolves to. Semantic
enrichment (compiler, JDTLS) is a later, separately-provenanced layer.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import Enum
from typing import Optional, Tuple


class ParseState(str, Enum):
    PARSED = "PARSED"
    # The tree has error/missing nodes: symbols outside them are still real,
    # but the file is not a complete structural account.
    PARTIALLY_PARSED = "PARTIALLY_PARSED"
    UNSUPPORTED = "UNSUPPORTED"
    PARSE_FAILED = "PARSE_FAILED"


STRUCTURAL_PROVENANCE = "tree-sitter-structural"


@dataclass(frozen=True)
class Span:
    """1-indexed inclusive lines plus the exact byte range [start, end)."""

    start_line: int
    end_line: int
    start_byte: int
    end_byte: int

    def contains_line(self, line: int) -> bool:
        return self.start_line <= line <= self.end_line

    @property
    def line_count(self) -> int:
        return self.end_line - self.start_line + 1


@dataclass(frozen=True)
class Symbol:
    """One declaration. ``symbol_id`` is durable for unchanged structure:
    language + path + qualified name + (for callables) the lexical parameter
    types, so overloads get distinct ids. ``lookup_key`` is the qualified
    name a caller searches by (several overloads share it)."""

    symbol_id: str
    language: str
    kind: str
    name: str
    lookup_key: str
    path: str
    source_digest: str
    declaration: Span
    signature: Span
    body: Optional[Span]
    parent_id: Optional[str]
    modifiers: Tuple[str, ...] = ()
    annotations: Tuple[str, ...] = ()
    parameter_types: Tuple[str, ...] = ()
    return_type: Optional[str] = None
    signature_text: str = ""
    doc_summary: str = ""
    # Supertypes as written (type arguments removed): a Java superclass or an
    # interface's extended interfaces, a Python class's statically named bases.
    extends: Tuple[str, ...] = ()
    implements: Tuple[str, ...] = ()
    provenance: str = STRUCTURAL_PROVENANCE

    @property
    def is_callable(self) -> bool:
        return self.kind in CALLABLE_KINDS

    @property
    def is_type(self) -> bool:
        return self.kind in TYPE_KINDS


TYPE_KINDS = frozenset({"class", "interface", "enum", "record", "annotation_type"})
CALLABLE_KINDS = frozenset({"method", "constructor", "function", "annotation_element"})
# Configuration structure (config_parsing.py): localization and read-only
# context evidence, never mutation authority.
CONFIG_KINDS = frozenset({"bean", "bean_property", "bean_constructor_arg", "component_scan", "config_import",
                          "config_key"})


@dataclass(frozen=True)
class ParserIdentity:
    """Everything that can change what the structural parser produces for
    the same bytes. A stored structure under another identity is never
    reused."""

    tree_sitter: str
    java_grammar: str
    python_grammar: str
    structural_parser: str
    pyyaml: str = "unavailable"

    @property
    def digest(self) -> str:
        text = f"{self.tree_sitter}|{self.java_grammar}|{self.python_grammar}|{self.structural_parser}|{self.pyyaml}"
        return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class FileStructure:
    path: str
    language: str
    source_digest: str
    state: ParseState
    parser_digest: str
    symbols: Tuple[Symbol, ...] = ()
    imports: Tuple[str, ...] = ()
    # Java package or Python module path ("" when there is none).
    namespace: str = ""
    # Distinct invoked method names (Java method invocations), in first-use
    # order: name-based reference evidence, never a resolved call target.
    calls: Tuple[str, ...] = ()
    error_count: int = 0
    detail: str = ""

    def symbol_at_line(self, line: int, kinds: Optional[frozenset] = None) -> Optional[Symbol]:
        """The most specific (smallest) declaration containing ``line``."""
        best: Optional[Symbol] = None
        for symbol in self.symbols:
            if kinds is not None and symbol.kind not in kinds:
                continue
            if symbol.declaration.contains_line(line) and (
                best is None or symbol.declaration.line_count < best.declaration.line_count
            ):
                best = symbol
        return best


@dataclass(frozen=True)
class Invocation:
    """One written method invocation (Java). ``receiver`` is the expression written before the dot, whitespace removed
    (``ConfigUtils``, ``a.b.ConfigUtils``, ``this``, ``session.getData()``), or None for an unqualified call.
    ``receiver_is_name`` is True when that expression is a plain (possibly dotted) name - the only shape that can name
    a type. Syntax only: nothing says what the name resolves to."""

    name: str
    line: int
    start_byte: int
    receiver: Optional[str]
    receiver_is_name: bool


# How ``CodeIntelligenceService.callers_of`` classifies one written call of the target's name. STRUCTURAL: syntax,
# imports and written supertypes only - never a compiler's resolution, and never which overload is called.
CALL_STRUCTURAL_CANDIDATE = "structural_candidate"  # the written receiver names the target's declaring type
CALL_AMBIGUOUS = "ambiguous"                        # nothing written decides it (an expression receiver, an inherited or imported name)
CALL_EXCLUDED = "excluded"                          # the written receiver names another type that does not inherit the target
CALL_CLASSES = (CALL_STRUCTURAL_CANDIDATE, CALL_AMBIGUOUS, CALL_EXCLUDED)

# Why a callers answer is, or is not, a complete enumeration (closed).
CALLERS_COMPLETE = "COMPLETE"                          # every indexed member that mentions the name was read
CALLERS_TARGET_NOT_FOUND = "TARGET_NOT_FOUND"          # the name is not a callable in the index
CALLERS_UNSUPPORTED_LANGUAGE = "UNSUPPORTED_LANGUAGE"  # invocation syntax is extracted for Java only
CALLERS_TOO_MANY_MENTIONS = "TOO_MANY_MENTIONS"        # more members mention the name than one answer reads
CALLERS_UNREADABLE_FILES = "UNREADABLE_FILES"          # a mentioning file is gone or not fully parsed: its calls are not all known
CALLERS_NO_TERM_INDEX = "NO_TERM_INDEX"                # the index has no identifier-term table (FTS5 unavailable)
CALLERS_STATES = (CALLERS_COMPLETE, CALLERS_TARGET_NOT_FOUND, CALLERS_UNSUPPORTED_LANGUAGE, CALLERS_TOO_MANY_MENTIONS,
                  CALLERS_UNREADABLE_FILES, CALLERS_NO_TERM_INDEX)


@dataclass(frozen=True)
class CallSite:
    path: str
    line: int
    receiver: Optional[str]
    classification: str  # one of CALL_CLASSES
    reason: str
    # The innermost declaration holding the call (a member, or the type for an initializer block); None outside any.
    enclosing_id: Optional[str]
    enclosing_key: str
    enclosing_kind: str
    in_test: bool


@dataclass(frozen=True)
class CallersResult:
    """The written calls of ``query``'s name, classified against its declaring type(s). ``sites`` is a complete
    enumeration of the calls inside indexed member declarations only when ``state`` is CALLERS_COMPLETE; any other
    state says why not, and ``mention_count`` then still says how many indexed members mention the name. A call that
    appears only in an initializer block of a file no member of which mentions the name is not found (members carry
    the index's terms). Overloads share one answer: a call site is never attributed to one of them."""

    query: str
    state: str  # one of CALLERS_STATES
    targets: Tuple[Symbol, ...] = ()
    sites: Tuple[CallSite, ...] = ()
    mention_count: Optional[int] = None
    unreadable: Tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return self.state == CALLERS_COMPLETE

    def of_class(self, classification: str) -> Tuple[CallSite, ...]:
        return tuple(site for site in self.sites if site.classification == classification)


def source_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
