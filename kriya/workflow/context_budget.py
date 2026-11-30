"""Context budget allocation and skeletonization tiers for the Graph RAG code context assembled into each generation prompt. Extracted from kriya/workflow/workflow.py (2026-08-11 modularization)."""

import io
import json
import logging
import os
import re
import tokenize
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from kriya.analyzer.analyzer import JAVA_METHOD_SIGNATURE_CORE
from kriya.core.attempt_evidence import model as attempt_evidence_model
from kriya.core.attempt_evidence import scope as attempt_evidence_scope

# Annotation-only names, imported at runtime so typing.get_type_hints()
# resolves (PRD-001); no cycle.
from kriya.workflow.context_source import SourceDerivationCache
from kriya.workflow.edit_safety import _strip_java_comments_and_strings, content_revision
from kriya.workflow.process_profile import ContextDepth

logger = logging.getLogger(__name__)


def digest_text(text: Union[str, bytes]) -> str:
    """The attempt evidence digest of prompt text (LR-R1-M1)."""
    return attempt_evidence_model.digest(text if isinstance(text, bytes) else text.encode("utf-8"))


@dataclass(frozen=True)
class RetrievalLimits:
    """MA2.6 (control-plane implementation plan) - how far Graph RAG
    retrieval reaches (kriya/workflow/workflow.py's "1.5. Graph RAG Context
    Retrieval" stage: vector_store.query_hybrid's top_k, graph.get_
    neighborhood's max_hops/max_results), NOT how much of what it finds
    survives into the prompt - that stays entirely governed by
    _reserve_graph_context_budget/build_code_context's own token budget
    below, unchanged by this. Widening these limits only means MORE
    CANDIDATES get scored and considered; the token budget still trims to
    fit exactly as it does today."""

    top_k: int
    max_hops: int
    max_neighborhood_results: int


# NARROW matches today's hardcoded values EXACTLY (query_hybrid's top_k=5,
# get_neighborhood's default max_hops=2/max_results=30) - a LIGHT-profile
# request gets IDENTICAL retrieval behavior to what every request gets
# today, never less. DEPENDENCY_AWARE/IMPACT_WIDE only ever ADD reach on
# top of that baseline, matching the same purely-additive posture MA2.5
# already established for approval - nothing here can ever narrow
# retrieval below what Kriya already does unconditionally today.
_RETRIEVAL_LIMITS_BY_DEPTH: Dict[ContextDepth, RetrievalLimits] = {
    ContextDepth.NARROW: RetrievalLimits(top_k=5, max_hops=2, max_neighborhood_results=30),
    ContextDepth.DEPENDENCY_AWARE: RetrievalLimits(top_k=8, max_hops=2, max_neighborhood_results=40),
    ContextDepth.IMPACT_WIDE: RetrievalLimits(top_k=10, max_hops=3, max_neighborhood_results=50),
}


def retrieval_limits_for(depth: ContextDepth) -> RetrievalLimits:
    """Pure lookup, same contract as process_profile_for/determine_risk_class
    - no config, no LLM, no filesystem."""
    return _RETRIEVAL_LIMITS_BY_DEPTH[depth]


def skeletonize_code(content: str, filepath: str, tier: str) -> str:
    if tier == "full" or not tier:
        return content
        
    _, ext = os.path.splitext(filepath)
    ext = ext.lower()
    
    if ext == ".py":
        return skeletonize_python(content, tier)
    elif ext in {".java", ".cpp", ".c", ".h", ".cs"}:
        return skeletonize_braced_code(content, tier)
    else:
        if tier == "signatures":
            return "\n".join(content.splitlines()[:15]) + "\n... [Remaining content elided]"
        return content


def _python_decorator_ranges(
    tokens: List[tokenize.TokenInfo],
    lines: List[str],
) -> List[Tuple[int, int, int]]:
    """Return ``(start_line, end_line, indent)`` for decorator statements."""
    ranges = []
    bracket_depth = 0
    for index, token in enumerate(tokens):
        if token.type == tokenize.OP and token.string in "([{":
            bracket_depth += 1
            continue
        if token.type == tokenize.OP and token.string in ")]}":
            bracket_depth = max(0, bracket_depth - 1)
            continue
        if token.type != tokenize.OP or token.string != "@":
            continue
        if bracket_depth != 0:
            # A bare '@' inside an open (), [] or {} is the matrix-
            # multiplication operator on a continuation line (common
            # Black/PEP8 style for numpy/torch, e.g. `x = (\n    a\n@ b\n)`),
            # never a decorator - a decorator statement can only start at
            # zero bracket depth (2026-08-18 review finding: this was
            # previously misattached to the next declaration).
            continue
        line_index = token.start[0] - 1
        if lines[line_index][:token.start[1]].strip():
            continue
        for following in tokens[index + 1:]:
            if following.type == tokenize.NEWLINE:
                ranges.append((line_index, following.end[0] - 1, token.start[1]))
                break
    return ranges


def _python_decorator_start(
    declaration_line: int,
    indent: int,
    decorator_ranges: List[Tuple[int, int, int]],
    lines: List[str],
) -> int:
    """Find the first decorator directly attached to a declaration."""
    output_start = declaration_line
    cursor = declaration_line
    for start_line, end_line, decorator_indent in reversed(decorator_ranges):
        if end_line >= cursor or decorator_indent != indent:
            continue
        intervening = lines[end_line + 1:cursor]
        if all(not line.strip() or line.lstrip().startswith("#") for line in intervening):
            output_start = start_line
            cursor = start_line
    return output_start


def _python_declaration_ranges(content: str) -> Dict[int, Tuple[int, int, str, int]]:
    """Return source ranges for every Python function and class declaration.

    Tokenizing rather than counting lines is important here: annotations and
    base lists can make a declaration span several lines and contain their own
    colons.  The first colon outside (), [] and {} after ``def``/``class`` is
    the suite delimiter.  The result is keyed by the first decorator line (or
    the declaration line) and stores ``end_line, colon_column, kind, indent``.
    Ranges discovered before a tokenization error remain usable for incomplete
    source files, including any decorators tokenized before that error.
    """
    tokens = []
    token_stream = tokenize.generate_tokens(io.StringIO(content).readline)
    try:
        while True:
            tokens.append(next(token_stream))
    except StopIteration:
        pass
    except (IndentationError, tokenize.TokenError):
        pass

    lines = content.splitlines()
    decorator_ranges = _python_decorator_ranges(tokens, lines)
    ranges: Dict[int, Tuple[int, int, str, int]] = {}
    for index, token in enumerate(tokens):
        if token.type != tokenize.NAME or token.string not in {"def", "class"}:
            continue

        bracket_depth = 0
        for following in tokens[index + 1:]:
            if following.type == tokenize.NEWLINE and bracket_depth == 0:
                break
            if following.type != tokenize.OP:
                continue
            if following.string in "([{":
                bracket_depth += 1
            elif following.string in ")]}" and bracket_depth:
                bracket_depth -= 1
            elif following.string == ":" and bracket_depth == 0:
                declaration_line = token.start[0] - 1
                indent = len(lines[declaration_line]) - len(lines[declaration_line].lstrip())
                output_start = _python_decorator_start(
                    declaration_line,
                    indent,
                    decorator_ranges,
                    lines,
                )
                ranges[output_start] = (
                    following.end[0] - 1,
                    following.end[1],
                    token.string,
                    indent,
                )
                break

    return ranges


def skeletonize_python(content: str, tier: str) -> str:
    lines = content.splitlines()
    output = []

    if tier == "signatures":
        declaration_ranges = _python_declaration_ranges(content)
        line_index = 0
        while line_index < len(lines):
            line = lines[line_index]
            line_strip = line.strip()

            declaration_range = declaration_ranges.get(line_index)
            if declaration_range is not None:
                end_line, colon_column, kind, indent = declaration_range
                declaration_lines = lines[line_index:end_line + 1]
                # A one-line declaration can have its suite after the colon.
                # Retain only the declaration, never that inline body.
                declaration_lines[-1] = declaration_lines[-1][:colon_column]
                output.extend(declaration_lines)
                if kind == "def":
                    output.append(" " * (indent + 4) + "...")
                line_index = end_line + 1
                continue

            if not line_strip:
                output.append(line)
            elif line_strip.startswith("import ") or line_strip.startswith("from "):
                output.append(line)

            line_index += 1

        while output and not output[0].strip():
            output.pop(0)
        while output and not output[-1].strip():
            output.pop()
        return "\n".join(output)
    
    in_class = False
    class_indent = 0
    
    for line in lines:
        line_strip = line.strip()
        if not line_strip:
            output.append(line)
            continue
            
        if line_strip.startswith("import ") or line_strip.startswith("from "):
            output.append(line)
            continue
            
        if line_strip.startswith("class "):
            output.append(line)
            in_class = True
            class_indent = len(line) - len(line.lstrip())
            continue
            
        if line_strip.startswith("def "):
            output.append(line)
            indent = len(line) - len(line.lstrip())
            output.append(" " * (indent + 4) + "...")
            continue
            
        indent = len(line) - len(line.lstrip())
        if not in_class and indent == 0:
            output.append(line)
        elif in_class and indent <= class_indent + 4:
            output.append(line)
            
    return "\n".join(output)


_BRACED_INLINE_ANNOTATIONS = (
    r"(?:@[A-Za-z_$][\w.$]*(?:[ \t]*\([^\r\n)]*\))?[ \t]+)*"
)
_BRACED_MEMBER_MODIFIERS = (
    r"(?:(?:public|protected|private|static|abstract|final|synchronized|native|strictfp|default)\s+)*"
)
_BRACED_EXTENDED_METHOD_SIGNATURE = (
    _BRACED_MEMBER_MODIFIERS
    + r"(?:<[^;{}()]+>\s+)?"
    + r"[A-Za-z_$][\w.$:]*"
    + r"(?:\s*<[^;{}()]+>)?"
    + r"(?:\s*\[\s*\])*"
    + r"(?:\s*[*&]+)?\s+"
    + r"[A-Za-z_$][\w$]*\s*\([^)]*\)"
)
_BRACED_THROWS_CLAUSE = r"(?:\s+throws\s+[\w.$<>, ?&\[\]\r\n\t]+)?"
_BRACED_DECLARATION_END = r"[ \t\r\n]*$"

_BRACED_TYPE_DECLARATION_PATTERN = re.compile(
    r"(?m)^(?P<declaration>[ \t]*"
    + _BRACED_INLINE_ANNOTATIONS
    + r"(?:(?:public|protected|private|abstract|static|final|strictfp|sealed|non-sealed)\s+)*"
    + r"(?:class|interface|enum|@interface)\s+(?P<name>[A-Za-z_$][\w$]*)\b[^;{}]*)"
    + _BRACED_DECLARATION_END
)

_BRACED_METHOD_DECLARATION_PATTERN = re.compile(
    r"(?m)^(?P<signature>[ \t]*"
    + _BRACED_INLINE_ANNOTATIONS
    + r"(?:"
    + JAVA_METHOD_SIGNATURE_CORE
    + r"|"
    + _BRACED_EXTENDED_METHOD_SIGNATURE
    + r")"
    + _BRACED_THROWS_CLAUSE
    + r")"
    + _BRACED_DECLARATION_END
)


@lru_cache(maxsize=256)
def _braced_constructor_declaration_pattern(type_name: str) -> re.Pattern:
    """Build an exact-name constructor matcher for the enclosing type.

    Requiring the tracked type name is what distinguishes constructors from
    one-token control-flow constructs such as ``if (...)`` and ``for (...)``.
    Bounded (not maxsize=None) so a long-running process (kriya repl, or many
    generate/fix/analyze runs across large/multiple repos) doesn't accumulate
    one permanently cached compiled regex per distinct type name for its
    entire lifetime (2026-08-18 review finding) - LRU eviction keeps the
    common case (a bounded working set of types actively being skeletonized)
    fully cached while letting old entries go.
    """
    return re.compile(
        r"(?m)^(?P<signature>[ \t]*"
        + _BRACED_INLINE_ANNOTATIONS
        + r"(?:(?:public|protected|private)\s+)?"
        + re.escape(type_name)
        + r"\s*\([^)]*\)"
        + _BRACED_THROWS_CLAUSE
        + r")"
        + _BRACED_DECLARATION_END
    )


def _braced_member_declaration_match(
    structural_buffer: str,
    enclosing_type: Optional[str],
    allow_regular_method: bool,
) -> Optional[re.Match]:
    """Match a constructor first, then a regular method when scope allows."""
    constructor_pattern = (
        _braced_constructor_declaration_pattern(enclosing_type)
        if enclosing_type is not None
        else None
    )
    candidates = (
        (enclosing_type is not None, constructor_pattern),
        (allow_regular_method, _BRACED_METHOD_DECLARATION_PATTERN),
    )
    for enabled, pattern in candidates:
        if enabled and pattern is not None:
            match = pattern.search(structural_buffer)
            if match is not None:
                return match
    return None


def _braced_declaration_source(
    buffer: str,
    match: re.Match,
    group_name: str,
) -> str:
    """Extract a declaration and any directly-attached annotation lines."""
    start, end = match.span(group_name)
    start = buffer.rfind("\n", 0, start) + 1

    # Signature-mode buffers are reset at the preceding member delimiter. If
    # their first nonblank line begins an annotation, retaining from there
    # also covers a multi-line annotation whose continuation lines do not
    # themselves begin with '@'.
    first_nonblank = 0
    while first_nonblank < start and buffer[first_nonblank].isspace():
        first_nonblank += 1
    if first_nonblank < start and buffer[first_nonblank] == "@":
        start = buffer.rfind("\n", 0, first_nonblank) + 1

    while start > 0:
        previous_end = start - 1
        previous_start = buffer.rfind("\n", 0, previous_end) + 1
        previous_line = buffer[previous_start:previous_end]
        if not previous_line.strip().startswith("@"):
            break
        start = previous_start

    declaration_lines = buffer[start:end].splitlines()
    while declaration_lines and not declaration_lines[0].strip():
        declaration_lines.pop(0)
    return "\n".join(declaration_lines).rstrip()


def skeletonize_braced_code(content: str, tier: str) -> str:
    result = []
    signatures_only = tier == "signatures"

    i = 0
    length = len(content)
    # Comment/string-stripped mirror (same length - comment/string spans
    # blanked to whitespace, everything else untouched) used only to detect
    # REAL structural braces; `content` itself (unchanged) is what actually
    # gets buffered/emitted, so a '{'/'}' inside a Java string literal or
    # comment no longer miscounts and truncates or merges skeleton
    # boundaries - the exact bug class edit_safety.py's own
    # _strip_java_comments_and_strings() was built to avoid, not previously
    # extended to this call site (2026-08-12 SME review).
    structural = _strip_java_comments_and_strings(content)

    if signatures_only:
        # Checked against the STRUCTURAL (comment/string-blanked) line, not
        # the raw content line: an example `import`/`package` statement
        # written inside a Javadoc/block comment would otherwise be emitted
        # as if it were real source (2026-08-18 review finding).
        for line, structural_line in zip(content.splitlines(), structural.splitlines(), strict=False):
            structural_strip = structural_line.strip()
            if structural_strip.startswith("import ") or structural_strip.startswith("package "):
                result.append(line)

    buffer = ""
    structural_buffer = ""
    brace_depth = 0
    # (exact type name, depth inside its body, declaration indentation)
    type_stack: List[Tuple[str, int, str]] = []
    while i < length:
        char = content[i]
        if structural[i] == '{':
            type_match = _BRACED_TYPE_DECLARATION_PATTERN.search(structural_buffer)
            directly_inside_type = bool(type_stack and brace_depth == type_stack[-1][1])
            member_match = None
            if type_match is None:
                enclosing_type = type_stack[-1][0] if directly_inside_type else None
                # In signatures mode a member is emitted only when it belongs
                # directly to a tracked type (or there is no tracked type, as
                # for a C/C++ free function).  This prevents methods inside an
                # anonymous class/static initializer from being attributed to
                # their enclosing named class.  Skeleton mode keeps the old
                # all-scope method collapsing behavior.
                allow_regular_method = (
                    not signatures_only
                    or directly_inside_type
                    or (not type_stack and brace_depth == 0)
                )
                member_match = _braced_member_declaration_match(
                    structural_buffer,
                    enclosing_type,
                    allow_regular_method,
                )

            if member_match is not None:
                if signatures_only:
                    signature = _braced_declaration_source(
                        buffer,
                        member_match,
                        "signature",
                    )
                    result.append(signature + " { ... }")
                else:
                    result.append(buffer)
                    result.append(" { ... }")
                buffer = ""
                structural_buffer = ""
                brace_count = 1
                i += 1
                while i < length and brace_count > 0:
                    c = structural[i]
                    if c == '{':
                        brace_count += 1
                    elif c == '}':
                        brace_count -= 1
                    i += 1
                continue

            if type_match is not None:
                declaration = _braced_declaration_source(
                    buffer,
                    type_match,
                    "declaration",
                )
                type_name = type_match.group("name")
                declaration_indent = declaration[:len(declaration) - len(declaration.lstrip())]
                if signatures_only:
                    result.append(declaration + " {")
                else:
                    result.append(buffer)
                    result.append(char)
                brace_depth += 1
                type_stack.append((type_name, brace_depth, declaration_indent))
            else:
                if not signatures_only:
                    result.append(buffer)
                    result.append(char)
                brace_depth += 1

            buffer = ""
            structural_buffer = ""
            i += 1
        elif structural[i] == ';' and signatures_only:
            directly_inside_type = bool(type_stack and brace_depth == type_stack[-1][1])
            enclosing_type = type_stack[-1][0] if directly_inside_type else None
            member_match = _braced_member_declaration_match(
                structural_buffer,
                enclosing_type,
                allow_regular_method=(
                    directly_inside_type or (not type_stack and brace_depth == 0)
                ),
            )
            if member_match is not None:
                signature = _braced_declaration_source(
                    buffer,
                    member_match,
                    "signature",
                )
                result.append(signature + ";")
            # At signatures tier both a retained abstract method and a dropped
            # field/import end the current declaration candidate here.
            buffer = ""
            structural_buffer = ""
            i += 1
        elif structural[i] == '}':
            if type_stack and brace_depth == type_stack[-1][1]:
                _, _, declaration_indent = type_stack.pop()
                if signatures_only:
                    result.append(declaration_indent + "}")
            if not signatures_only:
                result.append(buffer)
                result.append(char)
            buffer = ""
            structural_buffer = ""
            brace_depth = max(0, brace_depth - 1)
            i += 1
        else:
            buffer += char
            structural_buffer += structural[i]
            i += 1

    if buffer and not signatures_only:
        result.append(buffer)

    return "\n".join(result) if signatures_only else "".join(result)


def estimate_tokens(text: str) -> int:
    """Estimates the number of tokens in a string.

    A whitespace-split word count (~1.3 tokens/word) systematically
    undercounts real BPE tokenization for dotted/punctuation-heavy
    identifiers common in code (2026-08-12 SME review) - a long Java import
    statement like `import com.example.very.long.package.ClassName;` splits
    into only 2 "words" by whitespace, but a real tokenizer splits on
    punctuation too (dots, semicolons, camelCase boundaries), producing far
    more actual tokens - undermining the context budget allocator this
    function directly feeds (see _reserve_graph_context_budget's own
    docstring for a real 2026-08-07 incident from exactly this class of
    under-reservation).

    A character-count heuristic (~4 chars/token, the standard rule-of-thumb
    approximation for English-like BPE tokenizers) is punctuation-agnostic -
    it doesn't rely on whitespace at all, so it degrades gracefully for
    code instead of specifically failing on it, while staying close to the
    old word-based estimate for ordinary prose (average English word ~4.7
    chars + a space ~= 5.7 chars * ~1.3 tokens/word ~= 1 token per ~4.4
    chars - almost the same ratio)."""
    return max(1, len(text) // 4) if text else 0


# --- PRD-016 / CTX-001: allocation against the dispatch budget ---------------
# The builders below size prompt sections in estimate_tokens() units (len//4).
# The dispatch check (kriya/core/token_budget.py) counts the same text with a
# conservative byte bound (2.5 bytes per token by default, the measured ratio
# once the runtime is qualified) against the served window, keeping the
# configured output budget free. Before this, every builder took a fraction
# of the raw context_window in len//4 units, so a fully allocated Developer
# prompt (graph 0.75 + siblings 0.15 + retry evidence 1.5 chars/token, before
# task/design/system text) counted to more than the whole window: the
# dispatch check refused it, and before that check existed the local server
# silently dropped part of it.
#
# prompt_allocation_window() converts the dispatch room of a call - window
# minus its output budget, framing and safety margin - into allocator units.
# The builders share it: the graph pool (skills, learned knowledge, graph
# context, known-target and member-hint source; each later section reserves
# what the earlier ones already used) 0.60, retry evidence 0.15, already-
# written siblings 0.15, leaving 0.10 for the system prompt, task and
# directives (design and plan are reserved from the graph pool). Opt-in
# investigation evidence (DEV-INV-001) is capped at 0.10 on top; the dispatch
# check then trims max_tokens rather than refusing. Optional context is sized to the PREFERRED window only, so it
# never causes the dispatch to select a larger context tier; the byte bound
# covers ASCII text exactly and the dispatch check stays the backstop for
# the rest.
_ALLOCATOR_CHARS_PER_TOKEN = 4
_GRAPH_CONTEXT_SHARE = 0.60
_RETRY_EVIDENCE_SHARE = 0.15
_INVESTIGATION_EVIDENCE_SHARE = 0.10


def prompt_allocation_window(context_window: int, output_budget: int, *,
                             bytes_per_token: Optional[float] = None) -> int:
    """Allocator-unit tokens a two-message prompt may occupy in
    ``context_window`` while ``output_budget`` (the call's own output and
    reasoning reserve, PROVIDER-CONTRACT-001) stays free - at most half the
    window: a configured output is a ceiling, and the dispatch check trims
    it to the room left."""
    from kriya.core.token_budget import (
        DEFAULT_BYTES_PER_TOKEN,
        DISPATCH_SAFETY_MARGIN_TOKENS,
        TWO_MESSAGE_FRAMING_TOKENS,
    )

    reserve = min(max(0, int(output_budget)), int(context_window) // 2)
    room = int(context_window) - reserve - TWO_MESSAGE_FRAMING_TOKENS - DISPATCH_SAFETY_MARGIN_TOKENS
    ratio = bytes_per_token if bytes_per_token and bytes_per_token > 0 else DEFAULT_BYTES_PER_TOKEN
    return max(0, int(room * ratio / _ALLOCATOR_CHARS_PER_TOKEN))


@dataclass(frozen=True)
class RequestCapacity:
    """The prompt room of one request (PROMPT-BUDGET-FIT-001A/B), in the
    dispatch check's own units: the served (else requested) window minus the
    request's preferred output budget (at most half the window), message
    framing and the dispatch safety margin. Text is counted with the same
    counter LLMClient's dispatch check uses (exact tokenizer, else the
    qualified or default byte ratios, non-ASCII included), so a request
    sized here is never refused by that check for its prompt."""

    tokens: int
    bytes_per_token: Optional[float] = None
    non_ascii_bytes_per_token: Optional[float] = None
    tokenizer_digest: Optional[str] = None

    def count(self, text: str) -> int:
        from kriya.core.token_budget import count_tokens

        if not text:
            return 0
        return count_tokens(
            text, tokenizer_digest=self.tokenizer_digest, qualified_bytes_per_token=self.bytes_per_token,
            qualified_non_ascii_bytes_per_token=self.non_ascii_bytes_per_token,
        ).tokens

    def room(self, *fixed_texts: str) -> int:
        """Tokens left for the request's variable sections after its
        mandatory fixed text (system prompt, headers, required blocks)."""
        return max(0, self.tokens - sum(self.count(text) for text in fixed_texts if text))

    def allocator_units(self, tokens: int) -> int:
        """``tokens`` in the section builders' len//4 units (exact for ASCII
        text; fit_variable_section re-measures the built text)."""
        from kriya.core.token_budget import DEFAULT_BYTES_PER_TOKEN

        ratio = self.bytes_per_token or DEFAULT_BYTES_PER_TOKEN
        return max(0, int(tokens * ratio / _ALLOCATOR_CHARS_PER_TOKEN))


def request_capacity(config: Any, binding: Any = None, *, role: str = "developer",
                     output_tokens: Optional[int] = None) -> RequestCapacity:
    """The RequestCapacity of a ``role`` request to ``binding`` (the primary
    ``config.llm`` by default, or any chat binding) that asks for
    ``output_tokens`` (default: the binding's own output budget), with the
    reasoning floor LLMClient applies. The one source of a request's prompt
    room: every prompt section sized from it budgets against the same
    served window, output reserve and counting ratio the dispatch check uses
    for that call (kriya/core/llm.py::complete_result)."""
    from kriya.core.inference_runtime import runtime_for_binding
    from kriya.core.llm import reasoning_max_tokens
    from kriya.core.model_runtime import admission_ceiling, binding_output_tokens, requested_context_window
    from kriya.core.provider_contract import budget_window
    from kriya.core.token_budget import DISPATCH_SAFETY_MARGIN_TOKENS, TWO_MESSAGE_FRAMING_TOKENS

    binding = binding if binding is not None else config.llm
    # The window this binding's requests carry (FALLBACK-CONTEXT-WINDOW-001),
    # bounded below by the window the runtime reports serving, when known
    # (PROVIDER-CONTRACT-001: never enlarged to a larger served window), and
    # by the binding's own admission ceiling whether or not the runtime
    # resolves (MODEL-RUNTIME-CAPACITY-VS-ADMISSION-AUTHORITY-001).
    ceiling = admission_ceiling(binding)
    window = budget_window(
        requested_context_window(binding.extra_body, binding.context_window, runtime_for_binding(binding)),
        None, ceiling)
    limits: Dict[str, Any] = {}
    tokenizer = None
    try:
        from kriya.core.inference_settings import binding_inference_settings
        from kriya.core.model_qualification import measured_limits_for
        from kriya.core.model_runtime import resolve_configured_model_runtime

        fingerprint = resolve_configured_model_runtime(
            config, binding.model, base_url=binding.base_url, api_key=binding.api_key,
            extra_body=binding.extra_body or {},
        )
        window = budget_window(window, fingerprint.effective_context_window, ceiling)
        limits = measured_limits_for(fingerprint, config, settings=binding_inference_settings(config, role, binding))
        tokenizer = fingerprint.tokenizer_digest if fingerprint.tokenizer_digest != "unavailable" else None
    except Exception as error:  # never blocks context assembly
        logger.debug("Request capacity of %s uses the configured window: %s", binding.model, error)
    output = output_tokens if output_tokens is not None else binding_output_tokens(config, binding)
    if binding.reasoning:
        output = reasoning_max_tokens(output, limits.get("reasoning_tokens_max"))
    # PROVIDER-CONTRACT-001: the reserve is this request's own - its role's
    # output budget plus, for a reasoning identity, the reasoning reserve its
    # qualification measured - never one universal value for every role. A
    # configured output is a ceiling, not the protocol's need, so it never
    # takes more than half the window from the prompt; dispatch trims it to
    # the room left and refuses a request whose grounded output need cannot
    # fit (OUTPUT_BUDGET_UNSATISFIABLE / CONTEXT_BUDGET_UNSATISFIABLE).
    reserve = min(max(0, int(output)), int(window) // 2)
    return RequestCapacity(
        tokens=max(0, int(window) - reserve - TWO_MESSAGE_FRAMING_TOKENS - DISPATCH_SAFETY_MARGIN_TOKENS),
        bytes_per_token=limits.get("bytes_per_token_floor"),
        non_ascii_bytes_per_token=limits.get("non_ascii_bytes_per_token_floor"),
        tokenizer_digest=tokenizer,
    )


def allocation_window(config: Any, binding: Any = None) -> int:
    """The prompt allocation window (allocator units) of a Developer-shaped
    call to ``binding``: its RequestCapacity in the builders' units."""
    capacity = request_capacity(config, binding)
    return capacity.allocator_units(capacity.tokens)


@dataclass(frozen=True)
class SectionFit:
    """How a variable prompt section was fitted into its request."""

    value: Any
    room_tokens: int
    used_tokens: int
    builds: int
    omitted: bool

    def to_dict(self) -> Dict[str, Any]:
        return {"room_tokens": self.room_tokens, "used_tokens": self.used_tokens,
                "builds": self.builds, "omitted": self.omitted}


# How many times a section is rebuilt smaller before it is left out: the
# first build uses the room in the builders' units, which is exact for
# ASCII text; a rebuild corrects for non-ASCII text the builder undercounts.
_MAX_SECTION_BUILDS = 3


def fit_variable_section(
    capacity: RequestCapacity, fixed_texts: Sequence[str], build: Callable[[int], Any],
    *, measure: Optional[Callable[[Any], int]] = None, empty: Any = "",
) -> SectionFit:
    """The one fixed-overhead-aware sizing rule (PROMPT-BUDGET-FIT-001A/B):
    a variable section gets ``capacity - mandatory fixed request cost``
    (output reserve and safety margin are already out of ``capacity``), is
    built at that room by its own ``build(allocator_budget)``, re-measured
    with the dispatch counter, and rebuilt proportionally smaller while it
    does not fit; when there is no room, or it still does not fit after
    _MAX_SECTION_BUILDS builds, it is left out (``empty``), never forced in.
    ``measure`` defaults to counting the built text; a caller whose build
    returns several request bodies (review batches) measures the largest.
    The fixed text is never trimmed: when it alone does not fit, the
    dispatch check refuses the request (CONTEXT_BUDGET_UNSATISFIABLE)."""
    measure = measure or capacity.count
    room = capacity.room(*fixed_texts)
    budget = capacity.allocator_units(room)
    for builds in range(1, _MAX_SECTION_BUILDS + 1):
        if budget <= 0:
            return _recorded_section_fit(build, SectionFit(empty, room, 0, builds - 1, True))
        value = build(budget)
        used = measure(value)
        if used <= room:
            return _recorded_section_fit(build, SectionFit(value, room, used, builds, False))
        budget = int(budget * room / used) - 1
    return _recorded_section_fit(build, SectionFit(empty, room, 0, _MAX_SECTION_BUILDS, True))


def _recorded_section_fit(build: Callable[[int], Any], fit: SectionFit) -> SectionFit:
    """LR-R1-M1 ``prompt.sections`` for one variable section (observational;
    the section's text is in the request the store records, so only its
    digest and length are recorded here)."""
    if attempt_evidence_scope.capture_mode() is not None:
        value = fit.value if isinstance(fit.value, (str, bytes)) else json.dumps(fit.value, default=str)
        attempt_evidence_scope.emit("prompt.sections", {
            "fitter": "fit_variable_section", "section": getattr(build, "__qualname__", None),
            **fit.to_dict(), "kept_chars": len(value), "kept_digest": digest_text(value),
        })
    return fit


def trim_reference_text(text: str, budget: int) -> str:
    """Untrusted reference text (learned knowledge) cut to ``budget``
    allocator units at whole ``[Source: ...]`` entry boundaries: an entry is
    shown whole or not at all, in retrieval order; text that fits is
    returned byte-identical."""
    kept, used = [], 0
    for entry in _REFERENCE_ENTRY.split(text):
        cost = estimate_tokens(entry)
        if used + cost > budget:
            break
        kept.append(entry)
        used += cost
    return "".join(kept)


_REFERENCE_ENTRY = re.compile(r"(?=\n\[Source: )")


SPEC_CHANGED_REGIONS_NOTE = (
    "Some files below are shown as their CHANGED REGIONS only (a unified diff against the version before this "
    "change); code outside those regions is unchanged and not shown. A requirement about code that is not shown "
    "is unverifiable from this view, never missing.\n\n")
# Context lines tried around each change, widest first.
_SPEC_DIFF_CONTEXT = (40, 15, 5, 0)


def _spec_file_entry(path: str, content: str, baseline: Optional[str], context: Optional[int]) -> str:
    if context is None or baseline is None:  # the whole file; a new file is always whole
        return f"=== {path} ===\n{content}"
    if baseline == content:
        return f"=== {path} (unchanged by this candidate; not shown) ==="
    import difflib

    diff = "".join(difflib.unified_diff(baseline.splitlines(keepends=True), content.splitlines(keepends=True),
                                        fromfile=f"{path} (before)", tofile=f"{path} (candidate)", n=context))
    return f"=== {path} (changed regions only) ===\n{diff}"


def fit_spec_compliance_files(capacity: RequestCapacity, fixed_texts: Sequence[str], files: Sequence[str],
                              contents: Dict[str, str], baselines: Optional[Dict[str, Optional[str]]] = None,
                              ) -> SectionFit:
    """The files section of a spec-compliance request, fitted to the room its
    fixed text leaves (fit_variable_section): every file whole when that fits
    (the unfitted text, unchanged); else, for files whose pre-change version
    is known, the changed regions (a unified diff with the widest context that
    fits; unchanged files named, not shown; new files whole), introduced by
    SPEC_CHANGED_REGIONS_NOTE. A file too large for any request used to make
    the verifier's request unsatisfiable - an unavailable judgment the
    authoritative path must count as a failure, whatever the candidate."""
    baselines = baselines or {}
    shown = [path for path in files if path in contents]

    def render(context: Optional[int]) -> str:
        block = "\n\n".join(_spec_file_entry(path, contents[path], baselines.get(path), context) for path in shown)
        return block if context is None else SPEC_CHANGED_REGIONS_NOTE + block

    def build(budget: int) -> str:
        whole = render(None)
        if estimate_tokens(whole) <= budget or not baselines:
            return whole
        for context in _SPEC_DIFF_CONTEXT:
            text = render(context)
            if estimate_tokens(text) <= budget:
                return text
        return render(_SPEC_DIFF_CONTEXT[-1])

    fit = fit_variable_section(capacity, fixed_texts, build)
    if fit.omitted and shown:
        # No view fits: the request stays the whole files, which the dispatch
        # check refuses typed (an unavailable judgment) - never a verdict over
        # files the verifier was not shown.
        return replace(fit, value=render(None))
    return fit


def fit_reference_section(capacity: RequestCapacity, fixed_texts: Sequence[str], reference: str) -> SectionFit:
    """Fenced untrusted reference text fitted into the room its request has
    left (fit_variable_section): the fence and warning always come whole,
    the entries are trimmed first-kept; ``""`` when no entry fits."""
    from kriya.workflow.untrusted_context import fence_untrusted_reference

    fence_units = estimate_tokens(fence_untrusted_reference("x"))

    def build(budget: int) -> str:
        return fence_untrusted_reference(trim_reference_text(reference, budget - fence_units))

    fit = fit_variable_section(capacity, fixed_texts, build)
    # No whole entry fitting leaves the reference out, even though the
    # (empty) section "fit".
    return replace(fit, omitted=True) if reference.strip() and not fit.value else fit


STRUCTURAL_EVIDENCE_ELISION = (
    "({omitted} of {total} structural relationships not shown to fit this request; every relationship of the "
    "ranked candidate and owner files is shown before any other)"
)


def fit_structural_evidence(
    capacity: RequestCapacity, fixed_texts: Sequence[str], lines: Sequence[str], focus: Dict[str, int],
) -> Tuple[SectionFit, Dict[str, Any]]:
    """The enforce Planner's structural relationships fitted into the room
    the rest of the request leaves (PLANNER-CONTEXT-FIT-001), through
    fit_variable_section. Each line is one whole ``source references ->
    target`` relationship; ``focus`` ranks the files the goal points at (0 =
    most direct: owner candidates, then Code Intelligence candidates in rank
    order). When everything fits the text is unchanged. Otherwise lines are
    kept by priority - the best focus rank of either endpoint, lines touching
    no focus file last, ties in their original order - shown in their
    original order, whole, followed by one explicit elision line counting
    what was left out (the elision line alone when none fits). Returns the
    fit and its accounting."""
    full = "\n".join(lines)
    total = len(lines)
    unranked = len(focus) + 1
    ranks = [min(focus.get(path.strip(), unranked) for path in line.split(" references -> ")) for line in lines]
    order = sorted(range(total), key=lambda index: (ranks[index], index))

    def elided(keep: Iterable[int]) -> str:
        kept = set(keep)
        shown = [lines[index] for index in range(total) if index in kept]
        return "\n".join(shown + [STRUCTURAL_EVIDENCE_ELISION.format(omitted=total - len(kept), total=total)])

    def build(budget: int) -> str:
        if estimate_tokens(full) <= budget:
            return full
        room = budget - estimate_tokens(elided(())) - 1
        keep, used = [], 0
        for index in order:
            cost = estimate_tokens(lines[index]) + 1
            if used + cost > room:
                break  # priority order: a later line never displaces an earlier one
            keep.append(index)
            used += cost
        return elided(keep)

    fit = fit_variable_section(capacity, fixed_texts, build, empty=elided(()))
    kept = total if fit.value == full else sum(1 for line in fit.value.split("\n")[:-1] if line)
    return fit, {"lines_total": total, "lines_kept": kept, "lines_omitted": total - kept,
                 "focus_lines": sum(1 for rank in ranks if rank < unranked), **fit.to_dict()}


def fit_planner_request(
    capacity: RequestCapacity, *, system_prompt: str, head: str, skills_prompt: str, graph_context: str,
    reference: str, suffix: str, rebuild_graph: Callable[[int], Tuple[str, Any]], request: str = "planner",
    project_view: Any = None,
) -> Tuple[str, Dict[str, Any]]:
    """The direct Planner request (PROMPT-BUDGET-FIT-001A): ``head`` (goal,
    error, repository model) + skills + graph context + fenced reference +
    ``suffix`` (owner, requirement, tool and grounding blocks). The graph
    context, then the untrusted reference, get the room the system prompt
    and every mandatory section leave (repository evidence outranks
    untrusted reference text). The graph context is rebuilt at its room by
    ``rebuild_graph(budget) -> (text, ContextPackage)`` only when it does not
    fit. Returns the prompt and the fit details (empty when both sections
    went in unchanged, so the prompt is byte-identical to the unfitted one).

    ``project_view`` (the Current Project View, kriya/repository/project_view.py) is rendered HERE, for THIS candidate's own
    capacity - never once for the first model: it degrades from content to names to fewer names inside the room the system
    prompt and the head leave (a quarter of it, the unit the renderer has always used), so a smaller role-chain fallback is
    refitted exactly like the graph context and the reference text and the view can never make its request unsatisfiable."""
    from kriya.repository.project_view import render_project_view
    from kriya.workflow.untrusted_context import fence_untrusted_reference

    if project_view is not None:
        # the room is what the MANDATORY text (system prompt, head, skills and the suffix blocks) leaves; nothing fits -> no view at all
        shown = render_project_view(project_view, max_chars=max(0, capacity.room(system_prompt, head, skills_prompt, suffix)))
        if shown:
            head = head + fence_untrusted_reference(shown)
    fixed = (system_prompt, head, skills_prompt, suffix)
    omitted_files: List[str] = []

    def build_graph(budget: int) -> str:
        if estimate_tokens(graph_context) <= budget:
            return graph_context
        text, package = rebuild_graph(budget)
        omitted_files[:] = [entry.get("path") for entry in getattr(package, "omitted", ()) if entry.get("path")]
        return text

    graph = fit_variable_section(capacity, fixed, build_graph) if graph_context else None
    graph_text = graph.value if graph is not None else ""
    fenced = fence_untrusted_reference(reference)
    ref = fit_reference_section(capacity, fixed + (graph_text,), reference) if fenced else None
    ref_text = ref.value if ref is not None else ""
    details: Dict[str, Any] = {}
    if graph_text != graph_context or ref_text != fenced:
        details = {
            "request": request,
            "graph": graph.to_dict() if graph is not None else None,
            "graph_omitted_files": omitted_files,
            "reference": ref.to_dict() if ref is not None else None,
        }
    return head + skills_prompt + graph_text + ref_text + suffix, details


def conversation_tokens(capacity: RequestCapacity, messages: Sequence[Dict[str, Any]],
                        tools: Optional[Sequence[Dict[str, Any]]] = None) -> int:
    """What the dispatch check counts for a multi-turn request, comparable to
    ``capacity.tokens``: every message's content, tool calls and tool
    results plus the tool schemas (token_budget.dispatch_text), and the
    framing of each message beyond the two RequestCapacity already reserves
    (DEVELOPER-AUX-LOOP-PROMPT-FIT-001)."""
    from kriya.core.token_budget import PER_MESSAGE_OVERHEAD_TOKENS, dispatch_text

    extra_messages = max(0, len(messages) - 2)
    return capacity.count(dispatch_text(list(messages), list(tools) if tools else None)) + \
        PER_MESSAGE_OVERHEAD_TOKENS * extra_messages


@dataclass(frozen=True)
class OptionalSection:
    """An optional section a Developer request carries verbatim
    (DEVELOPER-PROMPT-FIT-001): ``text`` exactly as placed in the request,
    ``rebuild(budget)`` the same section rebuilt within ``budget`` allocator
    units ("" leaves it out). ``kind`` is one of DEVELOPER_SECTION_ORDER."""

    kind: str
    text: str
    rebuild: Callable[[int], str]


# The order a Developer request keeps its optional sections in when it does
# not fit (the first gets room first; the last gives way first): the
# batch's already-written siblings (the direct source of cross-file
# consistency), repository graph context, investigation evidence, and last
# the untrusted learned reference. Everything else in the request - system
# prompt, task and authoritative goal, design and plan, skill conventions,
# required blocks, retry evidence, known-target source, directives - is
# mandatory and never trimmed.
# GRAPHIFY-OVERSIZE-REQUEST-001: the planned files' own current source is
# the most relevant optional text a Developer request carries, so it is
# given room first.
DEVELOPER_SECTION_ORDER = ("planned_source", "siblings", "graph_context", "investigation", "learned_reference")


def fit_developer_request(capacity: RequestCapacity, system_prompt: str, prompt: str,
                          sections: Sequence[OptionalSection]) -> Tuple[str, Dict[str, Any]]:
    """One Developer request fitted into its capacity (DEVELOPER-PROMPT-FIT-001).
    A request that fits is returned byte-identical. Otherwise each optional
    section found exactly once in ``prompt`` (by offset; overlapping, missing
    or repeated sections are reported, never guessed at) is refitted with
    fit_variable_section into the room the mandatory text - everything else,
    system prompt included - and the sections kept before it leave, in
    DEVELOPER_SECTION_ORDER; a section that fits its room is kept unchanged.
    The mandatory text is never trimmed: if it alone does not fit, every
    section is left out and the dispatch check refuses the request
    (CONTEXT_BUDGET_UNSATISFIABLE). Returns the prompt and the fit details
    ({} when unchanged)."""
    request_tokens = capacity.count(system_prompt) + capacity.count(prompt)
    if request_tokens <= capacity.tokens:
        _record_developer_sections(prompt, [], sections, capacity, request_tokens, fitted=False)
        return prompt, {}
    unlocated: List[str] = []
    located: List[Tuple[int, int, OptionalSection]] = []
    for section in sections:
        if not section.text:
            continue
        if prompt.count(section.text) != 1:
            unlocated.append(section.kind)
            continue
        start = prompt.index(section.text)
        located.append((start, start + len(section.text), section))
    located.sort(key=lambda item: item[0])
    spans: List[Tuple[int, int, OptionalSection]] = []
    for start, end, section in located:
        if spans and start < spans[-1][1]:
            unlocated.append(section.kind)
            continue
        spans.append((start, end, section))
    if unlocated:
        logger.warning("Developer request fit: optional section(s) %s not found exactly once; kept as mandatory text",
                       unlocated)
    mandatory, cursor = [], 0
    for start, end, _section in spans:
        mandatory.append(prompt[cursor:start])
        cursor = end
    mandatory.append(prompt[cursor:])
    fixed: List[str] = [system_prompt, "".join(mandatory)]
    fits: Dict[int, SectionFit] = {}

    def order(index: int) -> int:
        kind = spans[index][2].kind
        return DEVELOPER_SECTION_ORDER.index(kind) if kind in DEVELOPER_SECTION_ORDER else len(DEVELOPER_SECTION_ORDER)

    for index in sorted(range(len(spans)), key=order):
        section = spans[index][2]

        def build(budget: int, section: OptionalSection = section) -> str:
            return section.text if estimate_tokens(section.text) <= budget else section.rebuild(budget)

        fits[index] = fit_variable_section(capacity, fixed, build)
        fixed.append(fits[index].value)
    fitted, cursor = [], 0
    segments: List[Tuple[str, Optional[OptionalSection], Optional[SectionFit]]] = []
    for index, (start, end, section) in enumerate(spans):
        fitted.append(prompt[cursor:start])
        segments.append((prompt[cursor:start], None, None))
        fitted.append(fits[index].value)
        segments.append((fits[index].value, section, fits[index]))
        cursor = end
    fitted.append(prompt[cursor:])
    segments.append((prompt[cursor:], None, None))
    # CONTEXT-REFUSAL-EVIDENCE-001: what no fit can remove (the system prompt and the mandatory text) and what the
    # request counts after its reductions, in the dispatch check's own units - when the first exceeds the capacity
    # every optional section was left out and the dispatch check decides (output trimmed, or a typed refusal).
    mandatory_tokens = capacity.count(system_prompt) + capacity.count("".join(mandatory))
    fitted_tokens = capacity.count(system_prompt) + capacity.count("".join(fitted))
    _record_developer_sections("".join(fitted), segments, sections, capacity, request_tokens, fitted=True,
                               unlocated=unlocated, mandatory_tokens=mandatory_tokens, fitted_tokens=fitted_tokens)
    return "".join(fitted), {
        "request": "developer", "capacity_tokens": capacity.tokens,
        "sections": {spans[index][2].kind: {**fit.to_dict(), "reduced": fit.value != spans[index][2].text}
                     for index, fit in fits.items()},
        "unlocated_sections": unlocated,
    }


def _record_developer_sections(prompt: str, segments, sections: Sequence[OptionalSection], capacity: RequestCapacity,
                               request_tokens: int, *, fitted: bool, unlocated: Sequence[str] = (),
                               mandatory_tokens: Optional[int] = None, fitted_tokens: Optional[int] = None) -> None:
    """LR-R1-M1 ``prompt.sections`` for one Developer request: the ordered
    segments of the user message as sent (mandatory text and optional
    sections), each with its offset, length, digest and outcome, so the kept
    segments reproduce the recorded message byte for byte. Observational."""
    if attempt_evidence_scope.capture_mode() is None:
        return
    try:
        if not fitted:
            segments = [(prompt, None, None)]
        recorded, offset = [], 0
        for text, section, fit in segments:
            entry = {"offset": offset, "chars": len(text), "digest": digest_text(text)}
            if section is None:
                entry.update(name="mandatory", mandatory=True, outcome="kept")
            else:
                entry.update(name=section.kind, mandatory=False, requested_chars=len(section.text),
                             requested_digest=digest_text(section.text), **fit.to_dict(),
                             outcome="dropped" if fit.omitted else ("kept" if text == section.text else "trimmed"))
            recorded.append(entry)
            offset += len(text)
        optional = [{"name": s.kind, "chars": len(s.text), "digest": digest_text(s.text)}
                    for s in sections if s.text] if not fitted else []
    except Exception as error:  # observational: never alters the request
        logger.warning("Attempt evidence: Developer prompt sections not recorded (%s: %s)",
                       type(error).__name__, error)
        return
    attempt_evidence_scope.emit("prompt.sections", {
        "fitter": "fit_developer_request", "request": "developer", "fitted": fitted,
        "capacity_tokens": capacity.tokens, "request_tokens": request_tokens, "segments": recorded,
        "optional_sections_unchanged": optional, "unlocated_sections": list(unlocated),
        # Only for a request that did not fit unchanged (the record of one that did is as it always was). Reductions
        # attempted = the non-mandatory segments above with their outcomes; then the irreducible estimate, the
        # result, and whether that result is within the capacity ("fitted" alone only says a fit was attempted).
        **({} if mandatory_tokens is None or fitted_tokens is None else {
            "mandatory_tokens": mandatory_tokens, "fitted_tokens": fitted_tokens,
            "within_capacity": fitted_tokens <= capacity.tokens}),
    })


class DeveloperRequestFit:
    """What a Developer request needs to fit itself (DEVELOPER-PROMPT-FIT-001):
    the binding it is sent to (None: the primary) and the optional sections
    its caller placed in existing_code_context. Capacities are resolved once
    per output budget."""

    def __init__(self, config: Any, binding: Any, sections: Sequence[OptionalSection],
                 fitted: Optional[List[str]] = None) -> None:
        self.config, self.binding, self.sections = config, binding, tuple(sections)
        self._capacities: Dict[Optional[int], RequestCapacity] = {}
        # P3-A: every user prompt this invocation fitted for dispatch, exactly
        # as fitted (shared with with_section copies) - what the model was
        # really shown, read back by the anchor-authority check.
        self.fitted: List[str] = fitted if fitted is not None else []

    def with_section(self, section: OptionalSection) -> "DeveloperRequestFit":
        return DeveloperRequestFit(self.config, self.binding, self.sections + (section,), self.fitted)

    def capacity(self, output_tokens: Optional[int] = None) -> RequestCapacity:
        """The request's capacity when it asks for the binding's own output
        or, for a full-file answer grounded to need more, that much."""
        from kriya.core.model_runtime import binding_output_tokens

        output = max(binding_output_tokens(self.config, self.binding), output_tokens or 0)
        key = output if output_tokens else None
        if key not in self._capacities:
            self._capacities[key] = request_capacity(self.config, self.binding, output_tokens=output)
        return self._capacities[key]

    def fit(self, system_prompt: str, prompt: str, *extra: OptionalSection,
            output_tokens: Optional[int] = None) -> Tuple[str, Dict[str, Any]]:
        fitted, details = fit_developer_request(self.capacity(output_tokens), system_prompt, prompt,
                                                self.sections + extra)
        self.fitted.append(fitted)
        return fitted, details


def fenced_reference_section(fenced_reference: str) -> Optional[OptionalSection]:
    """The fenced learned reference as an optional Developer section: rebuilt
    at whole entries with the fence kept (never cut), "" when none fits."""
    from kriya.workflow.untrusted_context import fence_untrusted_reference, fenced_reference_body

    if not fenced_reference:
        return None
    body = fenced_reference_body(fenced_reference)
    fence_units = estimate_tokens(fence_untrusted_reference("x"))

    def rebuild(budget: int) -> str:
        kept = trim_reference_text(body, budget - fence_units)
        return fence_untrusted_reference(kept) if kept else ""

    return OptionalSection("learned_reference", fenced_reference, rebuild)


def developer_reference(prompt_window: int, fenced_reference: str, *pool_texts: str) -> str:
    """The fenced learned reference as a Developer request may carry it
    (Fix of a314d45): never more than the PRD-016 graph pool leaves after
    its fixed occupants (skills, design, plan) and the graph context's own
    floor, trimmed at whole entries with the fence kept - optional untrusted
    text is never the reason a Developer request is refused. Returned
    unchanged when it fits (byte-identical prompts at production windows)."""
    from kriya.workflow.untrusted_context import fence_untrusted_reference, fenced_reference_body

    if not fenced_reference:
        return ""
    room = (int(prompt_window * _GRAPH_CONTEXT_SHARE)
            - sum(estimate_tokens(text) for text in pool_texts if text)
            - _proportional_floor(_MIN_GRAPH_CONTEXT_BUDGET, prompt_window))
    if estimate_tokens(fenced_reference) <= room:
        return fenced_reference
    fence_units = estimate_tokens(fence_untrusted_reference("x"))
    return fence_untrusted_reference(trim_reference_text(fenced_reference_body(fenced_reference), room - fence_units))


def _fit_review_groups(capacity: RequestCapacity, files: List[Tuple[str, str]], *fixed_texts: str) -> SectionFit:
    """fit_review_batches with each batch's relpaths
    (review_context.build_review_batch_groups)."""
    from kriya.workflow.review_context import build_review_batch_groups

    def largest(built: Tuple[List[Tuple[str, List[str]]], List[str]]) -> int:
        return max((capacity.count(text) for text, _paths in built[0]), default=0)

    return fit_variable_section(
        capacity, fixed_texts, lambda budget: build_review_batch_groups(files, budget),
        measure=largest, empty=([], [path for path, _ in files]),
    )


def fit_review_batches(capacity: RequestCapacity, files: List[Tuple[str, str]], *fixed_texts: str) -> SectionFit:
    """Review file batches (review_context.build_review_batches) sized so
    every batch request - its fixed text plus the batch - fits. ``value`` is
    build_review_batches' (batches, truncated_relpaths); no room at all
    leaves every file out (no batches) and reports each as truncated."""
    fit = _fit_review_groups(capacity, files, *fixed_texts)
    groups, truncated = fit.value
    return replace(fit, value=([text for text, _paths in groups], truncated))


def candidate_request_capacity(config: Any, candidate: Any, role: str, *,
                               max_tokens_override: Optional[int] = None) -> RequestCapacity:
    """The RequestCapacity of the request call_with_escalation sends to one
    role candidate (PROMPT-FIT-ROLE-CHAIN-001): ``candidate`` is a model
    binding (the role's own llm or a role-chain model; anything else means
    the primary), with the output that exact call asks for
    (agent.candidate_output_tokens, the rule the call itself uses)."""
    from pydantic import BaseModel

    from kriya.agents.agent import candidate_output_tokens

    binding = candidate if isinstance(candidate, BaseModel) else None
    return request_capacity(config, binding, role=role,
                            output_tokens=candidate_output_tokens(config, binding, max_tokens_override))


def agent_request_capacity(config: Any, agent: Any, role: str, *,
                           output_tokens: Optional[int] = None, smallest: bool = False) -> RequestCapacity:
    """The RequestCapacity of ``agent``'s request to its FIRST candidate: its
    role binding (``role_llm``; the primary otherwise), asking for the
    output ``output_tokens`` (else the agent's ``max_output_tokens``) makes
    that call ask for. Every other candidate is sized by CandidatePrompts.

    ``smallest=True``: the capacity of the role-chain candidate with the LEAST room, for text that is FIXED across the chain (a
    review header is one string every candidate receives; it can never be trimmed per candidate), so it is sized for the model
    that must still hold it."""
    from kriya.agents.agent import role_output_override

    if smallest:
        chain = getattr(agent, "_candidates", None)
        candidates = chain() if callable(chain) else [None]
        override = role_output_override(agent, output_tokens)
        return min((candidate_request_capacity(config, candidate, role, max_tokens_override=override) for candidate in candidates),
                   key=lambda capacity: capacity.tokens)
    return candidate_request_capacity(config, getattr(agent, "role_llm", None), role,
                                      max_tokens_override=role_output_override(agent, output_tokens))


class CandidatePrompts:
    """The prompts of ONE agent request, one per role candidate
    (PROMPT-FIT-ROLE-CHAIN-001): ``build(capacity, candidate)`` makes the
    prompt for that candidate's own RequestCapacity - its served window,
    output budget and token counter - so a prompt fitted for one model is
    never sent to another. Built lazily (a fallback's prompt only when the
    escalation reaches it) and at most once per candidate. Pass ``first()``
    as the agent's ``prompt`` and this object as ``candidate_prompt``."""

    def __init__(self, config: Any, agent: Any, role: str,
                 build: Callable[[RequestCapacity, Optional[Any]], str], *,
                 max_tokens_override: Optional[int] = None) -> None:
        from kriya.agents.agent import role_output_override

        self._config, self._role, self._build = config, role, build
        self._override = role_output_override(agent, max_tokens_override)
        candidates = getattr(agent, "_candidates", None)
        self._first = candidates()[0] if callable(candidates) else None
        self._built: Dict[int, Tuple[Any, str]] = {}

    def __call__(self, candidate: Optional[Any]) -> str:
        key = id(candidate)
        if key not in self._built:
            capacity = candidate_request_capacity(self._config, candidate, self._role,
                                                  max_tokens_override=self._override)
            # The candidate is kept with its prompt, so its id is never reused.
            self._built[key] = (candidate, self._build(capacity, candidate))
        return self._built[key][1]

    def first(self) -> str:
        return self(self._first)


def candidate_model(config: Any, candidate: Optional[Any]) -> str:
    """The model a role candidate names (None: the primary)."""
    model = getattr(candidate, "model", None)
    return model if isinstance(model, str) else config.llm.model


# The longest batch label a review request carries ("=== Batch i/n ===").
REVIEW_BATCH_LABEL_BOUND = "\n=== Batch 9999/9999 ===\n"
# Sent in place of file contents when the review request has no room for any.
REVIEW_FILES_OMITTED_NOTE = (
    "\n(File contents omitted: this review request has no room for them beside the "
    "material above. Review from that material and say that the files themselves were not shown.)\n"
)


# Sent after the files a role-chain fallback's request could carry, naming
# the rest of that batch (PROMPT-FIT-ROLE-CHAIN-001).
REVIEW_FILES_NOT_SHOWN_NOTE = (
    "\n(Not shown in this request - no room for them beside the material above: {paths}. "
    "Say that these files were not reviewed.)\n"
)


def review_requests(config: Any, reviewer: Any, files: List[Tuple[str, str]], system_prompt: str, header: str,
                    *, on_refit: Optional[Callable[[Optional[Any], int, Dict[str, Any]], None]] = None,
                    ) -> Tuple[List[CandidatePrompts], List[str], SectionFit]:
    """The requests of one review: ``system_prompt`` (the one actually sent)
    and ``header`` (goal, candidate diff, evidence) are fixed text, the file
    batches are fitted (fit_review_batches) for the reviewer's first
    candidate (PROMPT-BUDGET-FIT-001B). Files with no room at all become one
    request carrying REVIEW_FILES_OMITTED_NOTE: the fixed text is still
    reviewed, and if even it does not fit the dispatch check refuses the
    request (CONTEXT_BUDGET_UNSATISFIABLE).

    Each request is a CandidatePrompts (PROMPT-FIT-ROLE-CHAIN-001): a
    candidate whose own capacity holds the batch gets it unchanged
    (re-measured for that candidate, never assumed); one that cannot gets
    that batch's own files refitted into one request of its room - the
    files that fit, in order, plus REVIEW_FILES_NOT_SHOWN_NOTE naming the
    rest (REVIEW_FILES_OMITTED_NOTE when none fits) - reported through
    ``on_refit(candidate, batch_number, details)``. The fixed text is never
    trimmed for any candidate. Returns the requests, the first candidate's
    truncated relpaths and its fit."""
    capacity = agent_request_capacity(config, reviewer, "reviewer")
    fixed = (system_prompt, header, REVIEW_BATCH_LABEL_BOUND)
    fit = _fit_review_groups(capacity, files, *fixed)
    groups, truncated = fit.value
    if files and not groups:
        groups = [(REVIEW_FILES_OMITTED_NOTE, [])]
    contents = dict(files)

    def request(number: int, batch: str, paths: List[str]) -> CandidatePrompts:
        def build(candidate_capacity: RequestCapacity, candidate: Optional[Any]) -> str:
            if not paths or candidate_capacity.count(batch) <= candidate_capacity.room(*fixed):
                return header + batch
            note_bound = REVIEW_FILES_NOT_SHOWN_NOTE.format(paths=", ".join(paths))
            refit = _fit_review_groups(candidate_capacity, [(path, contents[path]) for path in paths],
                                       *fixed, note_bound)
            sub_groups, cut = refit.value
            shown = sub_groups[0][1] if sub_groups else []
            not_shown = [path for path in paths if path not in shown]
            text = sub_groups[0][0] if sub_groups else REVIEW_FILES_OMITTED_NOTE
            if sub_groups and not_shown:
                text += REVIEW_FILES_NOT_SHOWN_NOTE.format(paths=", ".join(not_shown))
            if on_refit is not None:
                on_refit(candidate, number, {
                    "files": list(paths), "shown_files": list(shown), "not_shown_files": not_shown,
                    "truncated_files": [path for path in cut if path in shown], **refit.to_dict(),
                })
            return header + text

        return CandidatePrompts(config, reviewer, "reviewer", build)

    return [request(number, batch, paths) for number, (batch, paths) in enumerate(groups, 1)], list(truncated), fit


def investigation_evidence_char_budget(prompt_window: int) -> int:
    """Character budget of DEV-INV-001 investigation evidence appended to a
    Developer prompt (it uses the fixed-text headroom of the window)."""
    return int(prompt_window * _INVESTIGATION_EVIDENCE_SHARE * _ALLOCATOR_CHARS_PER_TOKEN)


def retry_evidence_char_budget(prompt_window: int) -> int:
    """Character budget of a retry package's source evidence."""
    share = int(prompt_window * _RETRY_EVIDENCE_SHARE * _ALLOCATOR_CHARS_PER_TOKEN)
    floor = _proportional_floor(1000, prompt_window) * _ALLOCATOR_CHARS_PER_TOKEN
    return max(floor, min(48000, share))


# A section floor keeps a small window's section useful, but never more than
# this share of the prompt window: absolute floors in a small window added
# up to more than the window itself, a prompt the dispatch check refuses.
_FLOOR_SHARE_CAP = 0.15


def _proportional_floor(floor: int, prompt_window: int) -> int:
    return min(floor, int(prompt_window * _FLOOR_SHARE_CAP))


# Floor for build_code_context()'s own budget after skills_prompt/learned_rag_context
# are subtracted below - keeps the allocator functional (still returns SOME matched-file
# context, just skeletonized more aggressively) rather than collapsing to 0 and silently
# dropping all graph-RAG context for a retry that's already fighting an undersized window.
_MIN_GRAPH_CONTEXT_BUDGET = 1000


def _reserve_graph_context_budget(prompt_window: int, *unbounded_texts: str) -> int:
    """Every retry path computes build_code_context()'s token budget as a flat fraction of
    the ACTIVE model's context_window (0.75), then separately prepends skills_prompt and
    learned_rag_context to the result - both unbounded, un-budgeted strings that are
    IDENTICAL in size regardless of which model is currently active. Confirmed live,
    2026-08-07 (ignite_qpid_person): 5 active skills' rules+instructions alone measured
    ~6800 tokens - comfortably absorbed by a large primary model's window, but over half
    of a 16K-context fallback model's ENTIRE 0.75 budget (12288 tokens) before a single
    byte of graph-RAG code context was even added. The fallback's own subsequent completion
    calls then hit real 400 'prompt is longer than context length' errors, and a targeted
    retry immediately after (same fallback, same unaccounted overhead) produced a truncated,
    malformed edit - both consistent with the SAME root cause: the model was operating with
    far less actual headroom than the allocator believed it had.

    Subtracts the estimated size of every unbounded text about to be concatenated onto the
    SAME prompt (skills_prompt, learned_rag_context) from the flat 0.75 budget BEFORE it's
    handed to build_code_context() as the graph-RAG budget - so the total prompt this
    attempt actually sends stays proportioned to what the ACTIVE model can really hold,
    instead of assuming graph-RAG context is the only occupant. Floored at
    _MIN_GRAPH_CONTEXT_BUDGET so a very large skills_prompt still leaves build_code_context()
    something to work with (already-aggressive skeletonization, not a hard zero) rather than
    silently dropping all matched/related file context for the rest of this attempt.

    PRD-016: ``prompt_window`` is the call's prompt_allocation_window() (see
    above), not the raw context_window, and the pool is its graph share."""
    base_budget = int(prompt_window * _GRAPH_CONTEXT_SHARE)
    reserved = sum(estimate_tokens(t) for t in unbounded_texts if t and isinstance(t, str))
    return max(_proportional_floor(_MIN_GRAPH_CONTEXT_BUDGET, prompt_window), base_budget - reserved)


# Sibling content (kriya/agents/agent.py's DeveloperAgent._fill_missing_content(),
# the "Already-Written File This Batch" section) is reference-only material for
# cross-file consistency, not the primary content a per-file completion is
# generating - a smaller fraction than build_code_context()'s own 0.75 is
# appropriate, since the bulk of the window still needs to go to the file's
# own graph-RAG context, task description, design context, and the model's
# own output.
_SIBLING_CONTENT_BUDGET_FRACTION = 0.15


def _reserve_sibling_content_budget(prompt_window: int) -> int:
    """Token budget for the concatenated "already-written sibling" section of a
    per-file Developer completion prompt (2026-08-15 external review, Finding 8).

    Before this fix, _fill_missing_content() concatenated every already-written
    sibling's FULL content unconditionally, with zero token accounting - the
    same class of bug _reserve_graph_context_budget() above was built to fix for
    skills_prompt/learned_rag_context (see that function's own docstring for the
    2026-08-07 incident), just in a different part of the same prompt. A large
    multi-file batch (many files, each individually a reasonable size) could
    silently accumulate an unbounded sibling section - worst-case exactly on the
    LAST file generated in the batch, where the model has the least room left
    to also produce its own new content.

    Scales with the ACTIVE model's context window (same convention as
    _reserve_graph_context_budget - a primary-model attempt and a fallback-model
    attempt get proportionally different budgets, not one hardcoded number that's
    generous for one and starves the other). ``prompt_window`` is the call's
    prompt_allocation_window() (PRD-016); the former absolute 500-token floor
    was removed with it - in a small window the floors of every section added
    up to a prompt larger than the window."""
    return int(prompt_window * _SIBLING_CONTENT_BUDGET_FRACTION)


_TIER_STEPS = ("full", "skeleton", "signatures")


# --- CTX-001 P1 WP6: omission reason vocabulary -----------------------------
# docs/assurance/CTX_001_P1_ARCHITECTURE.md section 8 - extends, never
# replaces, today's implicit reasons. Every material degradation/omission
# this module's shared allocator produces uses one of these, never a bare
# unexplained drop.
REASON_BUDGET_EXHAUSTED = "budget_exhausted"
REASON_BODY_ELIDED = "body_elided"
REASON_UNSUPPORTED_STRUCTURAL_EXTRACTION = "unsupported_structural_extraction"
REASON_STALE_REVISION_REJECTED = "stale_revision_rejected"
REASON_LOWER_RELEVANCE = "lower_relevance"
REASON_SOURCE_UNAVAILABLE = "source_unavailable"
# KNOWN-TARGET-MULTI-TARGET-STARVATION-001: an existing target's minimum
# authoritative unit (its whole current source when no grounded member is
# shown) does not fit even T0's protected room - a capacity limit of this
# request, never the starvation of one target by another's enrichment.
REASON_MINIMUM_AUTHORITY_UNFIT = "minimum_authority_unfit"

# CTX-001 P1 WP7/A5 (architecture doc section 10): a known-target file's
# EFFECTIVE score is max(retrieval_score, KNOWN_TARGET_FLOOR) - high enough
# that a known target degrades only after every non-target candidate has
# already degraded to its own floor, but not so high that many known
# targets can each claim the whole budget regardless of size. Matches the
# upper end of DependencyGraph._RELATION_WEIGHTS' own hop-1 scale (graph.py)
# - a real hop-1 "imports"/"inherits" hit scores exactly 1.0 there, so 0.75
# stays a real, principled ceiling below the strongest possible organic
# signal, not an arbitrary magic number.
KNOWN_TARGET_FLOOR = 0.75


def _build_file_tiers(
    matched_contents: Dict[str, str], related_contents: Dict[str, str],
    budget_limit: int, file_scores: Optional[Dict[str, float]],
    get_skeletonized: Callable[[str, str, str], str],
) -> Dict[str, str]:
    """The exact tier-assignment algorithm build_code_context() has always
    used (extracted verbatim, not rewritten) - the one place this decision
    is made, shared by both the legacy string renderer and the WP6
    ContextPackage-producing renderer below, so they can never drift apart."""
    if file_scores is None:
        # Original categorical degradation: every related file degrades one
        # tier before any matched file loses its own next tier - no signal
        # to prefer one specific file over another within a category.
        matched_tier = "full"
        related_tier = "full"

        def total_len():
            total = 0
            for filepath, content in matched_contents.items():
                total += estimate_tokens(get_skeletonized(content, filepath, matched_tier))
            for filepath, content in related_contents.items():
                total += estimate_tokens(get_skeletonized(content, filepath, related_tier))
            return total

        while total_len() > budget_limit:
            if related_tier == "full":
                related_tier = "skeleton"
            elif related_tier == "skeleton":
                related_tier = "signatures"
            elif matched_tier == "full":
                matched_tier = "skeleton"
            elif matched_tier == "skeleton":
                matched_tier = "signatures"
            else:
                break

        file_tiers = {f: matched_tier for f in matched_contents}
        file_tiers.update({f: related_tier for f in related_contents})
        # Last related file first, then last matched file.
        drop_order = list(reversed(list(related_contents))) + list(reversed(list(matched_contents)))
        return _omit_over_budget(file_tiers, matched_contents, related_contents, budget_limit,
                                 get_skeletonized, drop_order)

    # Score-aware degradation (2026-08-12 SME review, re-ranking retrieval):
    # each file (matched or related alike) has its own tier, degraded one
    # step at a time starting from whichever remaining file scores lowest -
    # a low-relevance matched file can lose detail before a high-relevance
    # related file does, which the purely categorical path above can never
    # express. A file missing from file_scores is treated as the lowest
    # possible priority (degrades first) rather than assumed relevant.
    file_tiers = {f: "full" for f in list(matched_contents) + list(related_contents)}

    def total_len():
        total = 0
        for filepath, content in matched_contents.items():
            total += estimate_tokens(get_skeletonized(content, filepath, file_tiers[filepath]))
        for filepath, content in related_contents.items():
            total += estimate_tokens(get_skeletonized(content, filepath, file_tiers[filepath]))
        return total

    while total_len() > budget_limit:
        degradable = [f for f in file_tiers if file_tiers[f] != "signatures"]
        if not degradable:
            break
        degradable.sort(key=lambda f: file_scores.get(f, 0.0))
        lowest = degradable[0]
        next_tier = _TIER_STEPS[_TIER_STEPS.index(file_tiers[lowest]) + 1]
        file_tiers[lowest] = next_tier

    # Lowest score first (stable: earlier-listed files kept on ties).
    drop_order = sorted(reversed(list(file_tiers)), key=lambda f: file_scores.get(f, 0.0))
    return _omit_over_budget(file_tiers, matched_contents, related_contents, budget_limit,
                             get_skeletonized, drop_order)


# A file whose signatures still do not fit the budget is left out of the
# prompt entirely (recorded as a budget_exhausted omission and named in the
# rendered context). Before PRD-016 the tier search simply stopped at
# "signatures" and rendered everything, so the budget was not a bound: a
# dozen large classes rendered ~210K characters against a ~4.7K-token limit.
_OMITTED_TIER = "omitted"


def _omit_over_budget(
    file_tiers: Dict[str, str], matched_contents: Dict[str, str], related_contents: Dict[str, str],
    budget_limit: int, get_skeletonized: Callable[[str, str, str], str], drop_order: List[str],
) -> Dict[str, str]:
    contents = {**matched_contents, **related_contents}

    def total() -> int:
        return sum(
            estimate_tokens(get_skeletonized(contents[f], f, tier))
            for f, tier in file_tiers.items() if tier != _OMITTED_TIER
        )

    for filepath in drop_order:
        if total() <= budget_limit:
            break
        file_tiers[filepath] = _OMITTED_TIER
    return file_tiers


# JAVA-NEW-FILE-PREAMBLE-EVIDENCE-001 (B1 run 3, MEASURED): the attempt-1 Developer request that created
# ConfigUtilsParser.java showed its same-directory sibling ConfigUtils.java only at the signatures tier, which drops the
# file's leading licence comment; the request held no licence text at all, the model invented a header after the package
# line, and nine repair attempts followed. A preamble larger than this is left out whole, never cut.
NEW_JAVA_FILE_PREAMBLE_MAX_BYTES = 2048


def _new_java_file_preamble(new_java_files: Sequence[str], matched_contents: Dict[str, str],
                            related_contents: Dict[str, str]) -> Optional[Tuple[str, str]]:
    """(origin path, exact preamble) for the new Java files of this request, or None. The origin is an existing ``.java``
    file this context already holds (matched first, then related, in their given order) in the same directory as a new
    file. Fails closed: no new Java file, no such sibling, no extractable preamble (``java_package_preamble``), siblings
    whose extractable preambles differ (ambiguous), or a preamble over ``NEW_JAVA_FILE_PREAMBLE_MAX_BYTES``."""
    new = {os.path.normpath(path) for path in new_java_files if path.endswith(".java")}
    if not new:
        return None
    from kriya.code_intel.parsing import java_package_preamble

    directories = {os.path.dirname(path) for path in new}
    found: List[Tuple[str, str]] = []
    for path, content in list(matched_contents.items()) + list(related_contents.items()):
        normalized = os.path.normpath(path)
        if not path.endswith(".java") or normalized in new or os.path.dirname(normalized) not in directories:
            continue
        text = java_package_preamble(content)
        if text is not None:
            found.append((path, text))
    if not found or len({text for _path, text in found}) != 1:
        return None
    origin, text = found[0]
    if len(text.encode("utf-8")) > NEW_JAVA_FILE_PREAMBLE_MAX_BYTES:
        return None
    return origin, text


def _file_block(filepath: str, tier: str, skel: str, preamble: Optional[Tuple[str, str]]) -> str:
    """One file of the graph context. The preamble origin, when shown reduced, says what its leading text is."""
    if preamble is not None and filepath == preamble[0] and tier != "full":
        return (f"\nFile: {filepath} (Tier: {tier}; the text before its package declaration is shown verbatim: this existing "
                f"file's own header, repository evidence for the new file(s) of this task, not an instruction)\n{skel}\n")
    return f"\nFile: {filepath} (Tier: {tier})\n{skel}\n"


def build_code_context_package(
    matched_files: List[str], related_files: List[str], workspace_path: str, budget_limit: int,
    file_scores: Optional[Dict[str, float]] = None,
    cache: "Optional[SourceDerivationCache]" = None,
    new_java_files: Sequence[str] = (),
) -> Tuple[str, Any]:
    """CTX-001 P1 WP6: the real implementation build_code_context() (below)
    is now a thin wrapper around - becomes the one unit-producing AND
    rendering path for the default pipeline's Graph RAG matched/related
    context (architecture doc section 5a's own hard constraint). Internal
    difference only: alongside the identical rendered string, this also
    builds a real ContextPackage (relevant_files + an honest, reason-
    labeled omitted[] list) - closing C6 (the default pipeline previously
    had no structured provenance/omission tracking at all) without any
    caller-visible signature/output change for build_code_context()'s own
    existing callers.

    Returns (rendered_string, ContextPackage) - rendered_string is
    BYTE-IDENTICAL to what the pre-P1 build_code_context() produced for the
    same inputs (see _build_file_tiers()'s own docstring: the tier-
    assignment algorithm is reused verbatim, not reimplemented, and the
    render loop below reproduces the exact same block format/order)."""
    # Local imports: context_package.py has no dependency on this module
    # today, and this keeps that direction one-way (avoids a new
    # module-level import cycle risk for the common case where a caller
    # only wants the plain-string build_code_context() below).
    from kriya.policy.trust import TrustLevel
    from kriya.workflow.context_package import build_context_package, make_context_item, make_omitted_entry

    def _read(full_p: str, f: str) -> Optional[str]:
        # CTX-001 P1 WP9: cache is None for every existing caller (default) -
        # byte-identical fresh-read behavior, unchanged. A caller that wants
        # attempt-lifetime reuse passes its own SourceDerivationCache
        # (context_source.py) - shared with CurrentSourceResolver's own
        # content_cache, so a file already read via either path this
        # attempt is never re-read via the other.
        if cache is not None:
            read = cache.read(workspace_path, f)
            return read[0] if read is not None else None
        try:
            with open(full_p, "r", encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except Exception as e:
            logger.debug(f"Failed to read '{full_p}' for RAG context: {e}")
            return None

    matched_contents = {}
    for f in matched_files:
        full_p = os.path.join(workspace_path, f)
        if os.path.exists(full_p):
            content = _read(full_p, f)
            if content is not None:
                matched_contents[f] = content

    related_contents = {}
    for f in related_files:
        full_p = os.path.join(workspace_path, f)
        if os.path.exists(full_p):
            content = _read(full_p, f)
            if content is not None:
                related_contents[f] = content

    # Per-call memo (unchanged from pre-WP9 behavior) PLUS, when `cache` is
    # given, the attempt-lifetime SourceDerivationCache - the per-call dict
    # still avoids a second dict lookup for the ~3-5 repeat calls each file
    # gets within ONE _build_file_tiers() budget search; `cache` is what
    # actually survives across separate build_code_context_package() calls
    # (different retries in the same attempt).
    skel_cache = {}

    def _derived(content: str, filepath: str, tier: str) -> str:
        key = (filepath, tier)
        if key not in skel_cache:
            if cache is not None:
                revision = content_revision(content)
                rendered, _tokens = cache.get_or_compute_derivation(
                    filepath, None, tier, revision,
                    lambda: skeletonize_code(content, filepath, tier),
                )
                skel_cache[key] = rendered
            else:
                skel_cache[key] = skeletonize_code(content, filepath, tier)
        return skel_cache[key]

    # JAVA-NEW-FILE-PREAMBLE-EVIDENCE-001: when the request creates a new Java file, ONE same-directory sibling already in this
    # context keeps its exact pre-package text (its licence header) in its own reduced rendering. Applied after the derivation
    # (never stored in the attempt-lifetime cache), and measured by the same tier search, so the budget accounts for it.
    preamble = _new_java_file_preamble(new_java_files, matched_contents, related_contents)

    def get_skeletonized(content: str, filepath: str, tier: str) -> str:
        rendered = _derived(content, filepath, tier)
        if preamble is not None and filepath == preamble[0] and tier != "full" and not rendered.startswith(preamble[1]):
            return preamble[1] + rendered
        return rendered

    omitted: List[Dict[str, Any]] = []
    # source_unavailable (P0's own finding: today this is a SILENT
    # `except Exception: logger.debug(...)` swallow, context_budget.py's
    # pre-P1 lines 642-643) - now also a real, recorded omission entry,
    # alongside the unchanged debug log.
    for f in matched_files:
        if f not in matched_contents:
            omitted.append(make_omitted_entry(path=f, rank=0, reason=REASON_SOURCE_UNAVAILABLE, estimated_tokens=0))
    for f in related_files:
        if f not in related_contents:
            omitted.append(make_omitted_entry(path=f, rank=0, reason=REASON_SOURCE_UNAVAILABLE, estimated_tokens=0))

    file_tiers = _build_file_tiers(matched_contents, related_contents, budget_limit, file_scores, get_skeletonized)

    graph_rag_context = "\n\n=== Codebase Semantic Reference Context ===\n"
    items = []
    budget_omitted: List[str] = []

    def _record_budget_omission(filepath: str, content: str) -> None:
        budget_omitted.append(filepath)
        omitted.append(make_omitted_entry(
            path=filepath, rank=0, reason=REASON_BUDGET_EXHAUSTED,
            estimated_tokens=estimate_tokens(get_skeletonized(content, filepath, "signatures")),
        ))

    for filepath, content in matched_contents.items():
        tier = file_tiers[filepath]
        if tier == _OMITTED_TIER:
            _record_budget_omission(filepath, content)
            continue
        skel = get_skeletonized(content, filepath, tier)
        graph_rag_context += _file_block(filepath, tier, skel, preamble)
        items.append(make_context_item(
            path=filepath, content=skel, reason="graph_rag_matched_file", source_type="semantic_hit",
            trust_level=TrustLevel.REPOSITORY, score=(file_scores or {}).get(filepath),
            tier=tier, is_exact=(tier == "full"), revision=content_revision(content),
            omitted_regions=(tier != "full"),
        ))
        if tier != "full":
            omitted.append(make_omitted_entry(
                path=filepath, rank=0, reason=REASON_BODY_ELIDED, estimated_tokens=estimate_tokens(skel),
            ))

    if related_contents:
        graph_rag_context += "\n\n=== Bounded Neighborhood Dependency Context ===\n"
        for filepath, content in related_contents.items():
            tier = file_tiers[filepath]
            if tier == _OMITTED_TIER:
                _record_budget_omission(filepath, content)
                continue
            skel = get_skeletonized(content, filepath, tier)
            graph_rag_context += _file_block(filepath, tier, skel, preamble)
            items.append(make_context_item(
                path=filepath, content=skel, reason="graph_rag_related_file", source_type="graph_dependency",
                trust_level=TrustLevel.REPOSITORY, score=(file_scores or {}).get(filepath),
                tier=tier, is_exact=(tier == "full"), revision=content_revision(content),
                omitted_regions=(tier != "full"),
            ))
            if tier != "full":
                omitted.append(make_omitted_entry(
                    path=filepath, rank=0, reason=REASON_BODY_ELIDED, estimated_tokens=estimate_tokens(skel),
                ))

    if budget_omitted:
        graph_rag_context += (
            f"\n(Left out for the context budget, not shown above: {', '.join(budget_omitted)})\n"
        )
    if not items and not budget_omitted:
        # Nothing to show and nothing left out: no section at all. A bare
        # header is text every caller's `if context:` guard treats as
        # content, and an optional section that is only its header can occur
        # twice in a request (DEVELOPER-PROMPT-FIT-001 then keeps it as
        # mandatory text).
        graph_rag_context = ""

    package = build_context_package(
        relevant_files=tuple(items),
        omitted=tuple(omitted),
        token_count=sum(estimate_tokens(item.content) for item in items),
    )
    return graph_rag_context, package


def build_code_context(
    matched_files: List[str], related_files: List[str], workspace_path: str, budget_limit: int,
    file_scores: Optional[Dict[str, float]] = None, cache: "Optional[SourceDerivationCache]" = None,
    new_java_files: Sequence[str] = (),
) -> str:
    return build_code_context_package(matched_files, related_files, workspace_path, budget_limit, file_scores, cache,
                                      new_java_files=new_java_files)[0]


def referenced_related_files(related_files: Sequence[str], workspace_path: str, target_files: Sequence[str]) -> Optional[List[str]]:
    """SO-P: the related (neighborhood) files the targets' CURRENT source references by name - a related file is kept when its module/type name
    (the file name without its extension) occurs as a whole word in a target's text: the targets' real dependencies. None (keep the whole
    neighborhood) when a target has no current source to read (a new file: nothing tells which neighbor it will need)."""
    texts: List[str] = []
    for target in target_files:
        path = os.path.join(workspace_path, target)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                texts.append(handle.read())
        except OSError:
            return None
    combined = "\n".join(texts)
    kept: List[str] = []
    for related in related_files:
        name = os.path.splitext(os.path.basename(related))[0]
        if name and re.search(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])", combined):
            kept.append(related)
    return kept


def _fit_whole_file(content: str, remaining_tokens: int) -> Optional[Tuple[str, str, str, bool]]:
    """Whole-file (no member hint, or member extraction unavailable/
    over-budget) fallback for build_known_target_context() below. Unlike
    build_code_context()'s own skeleton/signatures structural tiers, a
    known-target file's worst case is a BOUNDED, revision-marked head+tail
    EXCERPT of its real body (project_implementation_source, already used
    by RetryPackage) - architecture doc section 9's own explicit "converges
    onto RetryPackage's pattern rather than reinventing" instruction: for a
    "repair this exact file" instruction, real (if truncated) implementation
    beats a structural skeleton with every body already replaced by "...".

    Returns (tier, rendered_content, reason, omitted_regions), or None only
    when remaining_tokens <= 0 (nothing at all can fit - the caller must
    record an explicit budget_exhausted omission instead; every other case
    always returns real content, since project_implementation_source always
    fits within the given character budget by construction).

    CTX-001 P1 WP9 (deliberately NOT cache-routed): unlike skeletonize_code()/
    extract_member_body() (pure functions of content+tier/line-range alone,
    safe to cache by (path, tier-or-member_id, revision)), this function's
    own bounded-excerpt output is a function of `remaining_tokens` too - the
    SAME file's cached excerpt from an earlier call (when a different
    amount of budget happened to be left) would be WRONG-SIZED for a later
    call with a different remaining_tokens, silently violating cached-vs-
    uncached semantic equivalence. Caching this would require folding the
    budget into the cache key, defeating cross-call reuse for exactly the
    case (budget genuinely differs run to run) real reuse would matter
    least. Left uncached; the FULL-content branch just above needs no
    caching benefit anyway (no real computation beyond estimate_tokens)."""
    if remaining_tokens <= 0:
        return None
    full_cost = estimate_tokens(content)
    if full_cost <= remaining_tokens:
        return ("full", content, "known_target_full_source", False)
    from kriya.workflow.context_projection import project_implementation_source

    max_chars = remaining_tokens * 4  # inverse of estimate_tokens' own len//4 heuristic
    projection = project_implementation_source(
        content, "known_target", max_chars, reason="known_target_bounded_excerpt",
    )
    # CTX_001_P1_ARCHITECTURE.md section 4's own compatibility mapping:
    # IMPLEMENTATION_EXCERPT -> tier "skeleton", omitted_regions=True -
    # distinguishable from a real STRUCTURAL skeleton only via `reason`
    # (free text), not a dedicated tier value.
    return ("skeleton", projection.content, "known_target_bounded_excerpt", True)


def _render_known_target_block(items: List[Any], omitted: List[Dict[str, Any]], members_only_paths: Sequence[str] = ()) -> str:
    """Mirrors RetryPackage.render_context()'s own established pattern
    (retry_package.py's "=== Additional files omitted from retry evidence
    budget ===" block) - generalized here rather than reinvented. Renders a
    BOUNDED summary line for any omission, so "modification-critical exact
    target evidence could not be represented" is never silent from the
    model's own side (WP7's own critical invariant) - the full, reason-
    labeled detail lives on the returned ContextPackage/run trace, never
    dumped in full into the prompt itself (observability requirement: don't
    flood the prompt with internal metadata)."""
    if not items and not omitted:
        return ""
    blocks = []
    for item in items:
        # PACKING-HEADER-AUTHENTICITY-001: "full source" only for the complete file; a signatures/skeleton package is an excerpt.
        label = (f"member {item.member_id}" if item.member_id
                 else "full source" if item.tier == "full" else "excerpt, NOT the complete file")
        if item.member_id and item.tier == "member_exact":
            # Code Intelligence T0 binding: exact span and raw revision.
            label += f", lines {item.start_line}-{item.end_line}, revision {str(item.revision)[:16]}"
        blocks.append(f"=== EXISTING OWNER ({label}, tier={item.tier}): {item.path} ===\n{item.content}")
    if omitted:
        omitted_paths = sorted({str(o["path"]) for o in omitted})
        blocks.append(
            "=== Additional known-target evidence omitted from this context budget "
            "(see run trace for reason/path detail - do not assume it matches the code above) ===\n"
            + ", ".join(omitted_paths)
        )
    if members_only_paths:
        # DEVELOPER-CONTEXT-AUTHORITY-001: the owner contract says the targets' real current source is provided; for a target too large to
        # show whole, say exactly what is (run 6: the Developer rebuilt a whole file from member excerpts and fabricated its SEARCH text).
        blocks.append(
            "=== Shown as members only (the complete file did not fit): " + ", ".join(members_only_paths) + " ===\n"
            "Only the members listed above are shown from these files; their other lines are NOT shown. Never reconstruct or quote "
            "source you were not shown - copy SEARCH text only from the exact lines above.")
    return (
        "\n\n=== AUTHORITATIVE BROWNFIELD OWNER CONTRACT: EXISTING SOURCE ===\n"
        + "\n\n".join(blocks)
    )


def _known_target_member_package(service: Any, workspace_path: str, path: str, content: str, boundary: Any,
                                 budget: int) -> Optional[str]:
    """The Code Intelligence package beside an exact member (everything but
    the member body, which the caller shows as its own authoritative item),
    built from ``content`` - the current resolved bytes - as an overlay, so
    the index never supplies the target's own structure. None when the file
    has no structural parser, the member is not found, or even the header
    exceeds ``budget`` (the caller then falls back to plain signatures)."""
    from kriya.code_intel.parsing import language_for_path
    from kriya.code_intel.service import CodeIntelligenceService

    if language_for_path(path) is None:
        return None
    owned = service is None
    base = service or CodeIntelligenceService(workspace_path, ":memory:")
    try:
        view = base.with_overlay({path: content.encode("utf-8")})
        symbol = view.member_at(path, boundary.start_line)
        if symbol is None or not symbol.is_callable:
            return None
        package = view.build_context(symbol.symbol_id, budget, count_tokens=estimate_tokens, include_target=False,
                                     member_signatures=True)
        if package is None or package.over_budget:
            return None
        return package.render(include_target=False)
    except Exception as error:  # read-only enrichment: the exact member item stands without it
        logger.warning("Code Intelligence member package unavailable for %s: %s", path, error)
        return None
    finally:
        if owned:
            base.close()


def build_known_target_context(
    known_target_files: List[str],
    workspace_path: str,
    worktree_path: Optional[str],
    budget_limit: int,
    *,
    file_scores: Optional[Dict[str, float]] = None,
    member_hints: Optional[Dict[str, Union[str, Sequence[str]]]] = None,
    known_revisions: Optional[Dict[str, str]] = None,
    exclude: Optional[Iterable[str]] = None,
    cache: "Optional[SourceDerivationCache]" = None,
    exact_member_budget: Optional[int] = None,
    code_intelligence: Any = None,
    whole_when_fits: bool = False,
    displaceable_tokens: int = 0,
) -> Tuple[str, Any]:
    """WHOLE-TARGET-OVER-OPTIONAL-CONTEXT-001: ``displaceable_tokens`` - allocator tokens of OPTIONAL context the caller
    already subtracted from ``budget_limit`` (the graph neighborhood, which the Developer request fitter rebuilds smaller
    when the request does not fit) - widens only the whole-file upgrade's room: a write target shown whole outranks a
    read-only neighbor, and it spends only room that optional context held, so the request total never grows.

    DEVELOPER-CONTEXT-AUTHORITY-001: ``whole_when_fits`` (the attempt-1 known-target package only - the one producer whose targets
    planned_source excludes, so the whole file cannot appear twice) shows a member-admitted target as its complete current source when
    that fits; a target still shown as members only is labelled so in the rendered block.

    Code Intelligence R1 slice 2: ``exact_member_budget`` is T0's own
    room - a grounded member's exact current body (``member_exact``) is
    admitted against it whatever skills, learned reference or optional
    context took from ``budget_limit``, so they can never evict T0; a
    request that then cannot fit is refused typed downstream, never sent
    without its target. Beside an exact member, the enclosing declarations
    (used imports, owner signature/annotations, fields, constructors), the
    type's other member signatures, collaborator signatures (T1), linked
    tests (T2) and linked configuration (T3) come from the Code Intelligence
    package built from the SAME current resolved bytes (``code_intelligence``
    supplies the repository index for T1-T3; without one, T0's header
    alone). Read-only; never mutation authority.

    CTX-001 P1 WP7 (A3+A5): replaces attempt.py's own
    _brownfield_owner_contract_block()'s SOURCE-CONTENT responsibility (its
    instruction-text responsibility is unchanged, stays in task_desc - see
    that function's own updated docstring). Retires the naive 24,000-char
    combined prefix cap entirely (never raised - architecture doc section 9's
    explicit "do NOT solve by making the cap larger" instruction) in favor
    of: current-source resolution (WP4, worktree-authoritative), member-aware
    exact source where a caller supplies a member_hints entry and the
    language supports it (WP5), a priority floor rather than unconditional/
    unlimited inclusion (A5, KNOWN_TARGET_FLOOR above), and explicit,
    reason-labeled omission for anything that genuinely cannot fit - never a
    silent `break`.

    `exclude` lets a caller skip paths already represented through a
    DIFFERENT context producer (e.g. build_code_context_package()'s own
    Graph-RAG matched/related output) - the DUPLICATE_SOURCE_CONTEXT_PATHS=0
    requirement's own mechanism: known-target evidence always wins for
    EXACTNESS over a possibly-degraded Graph-RAG hit for the same path, so
    the correct precedence is "exclude a known-target path from the lower-
    fidelity producer", never the reverse - callers are expected to already
    apply that precedence before calling this function (see attempt.py's own
    integration).

    Returns (rendered_string, ContextPackage) - the rendered string is meant
    to be appended to active_code_context (source content), never task_desc
    (instructions) - see the module-level split this function implements."""
    from kriya.policy.trust import TrustLevel
    from kriya.workflow.context_package import (
        KNOWN_TARGET_FULL_SOURCE_UPGRADED,
        build_context_package,
        make_context_item,
        make_omitted_entry,
    )
    from kriya.workflow.context_source import (
        CurrentSourceResolver,
        boundaries_matching_member_id,
        extract_member_body,
        member_boundaries_for,
    )

    exclude_set = set(exclude or ())
    # CTX-001 P1 WP9: cache is None for every existing caller (default) -
    # a fresh, private content_cache dict, byte-identical to pre-WP9
    # behavior. A caller wanting attempt-lifetime reuse passes its own
    # SourceDerivationCache - shared with build_code_context_package()'s
    # own reads, so no file is ever read twice via two different producers
    # in the same attempt.
    resolver = CurrentSourceResolver(
        workspace_path, worktree_path, known_revisions,
        content_cache=(cache.content_cache if cache is not None else None),
    )

    def effective_score(path: str) -> float:
        return max((file_scores or {}).get(path, 0.0), KNOWN_TARGET_FLOOR)

    # De-dup while preserving first-seen order (dict.fromkeys), then
    # priority-floor-then-score sort (stable - ties keep that first-seen/
    # Architect-list order, never an arbitrary one) - "allocation order
    # becomes a function of (floor, score), never list position" (A5).
    ordered_paths = [p for p in dict.fromkeys(known_target_files) if p not in exclude_set]
    ordered_paths.sort(key=effective_score, reverse=True)

    # KNOWN-TARGET-MULTI-TARGET-STARVATION-001: two passes. Pass 1 gives
    # EVERY existing target its minimum authoritative editable unit (its
    # first grounded member_exact unit, else its whole current source)
    # before pass 2 spends anything on enrichment (further grounded members,
    # the member package, sibling signatures, a bounded excerpt). A minimum
    # unit is admitted against T0's own room as well as the shared limit -
    # the rule a grounded member always had - so neither optional context
    # nor another target's enrichment can leave a planned existing target
    # with no editable source. A minimum that does not fit is omitted as
    # before, and the edit capability then refuses the invocation typed
    # (CONTEXT_EDIT_PROTOCOL_UNSATISFIABLE) before any model call.
    items_by_path: Dict[str, List[Any]] = {}
    omitted: List[Dict[str, Any]] = []
    # KNOWN-TARGET-CAPACITY-REFUSAL-EVIDENCE-001: each target's admitted
    # minimum authoritative unit (tokens), for the capacity evidence below.
    minimums: Dict[str, int] = {}
    consumed = 0
    consumed_exact = 0

    def mandatory_room() -> int:
        room = budget_limit - consumed
        if exact_member_budget is not None:
            room = max(room, exact_member_budget - consumed_exact)
        return room

    def admit(item: Any, cost: int, *, mandatory: bool) -> None:
        nonlocal consumed, consumed_exact
        items_by_path.setdefault(item.path, []).append(item)
        consumed += cost
        if mandatory:
            consumed_exact += cost

    def admit_member(rank: int, path: str, resolved: Any, member_id: str, boundary: Any) -> bool:
        """One grounded member's exact current body against T0's room; an
        omission entry when it cannot be shown."""
        member_remaining = mandatory_room()
        if member_remaining <= 0:
            omitted.append(make_omitted_entry(
                path=path, rank=rank, reason=REASON_BUDGET_EXHAUSTED,
                estimated_tokens=0, member_id=member_id,
                start_line=boundary.start_line, end_line=boundary.end_line, revision=resolved.revision,
            ))
            return False
        if cache is not None:
            # Cache-key discriminator includes the boundary's own line range,
            # not just member_id - an ambiguous (overloaded) name can resolve
            # to SEVERAL distinct boundaries sharing one member_id (see
            # boundaries_matching_member_id's own docstring); using member_id
            # alone here would collide two real, DIFFERENT bodies into one
            # cache entry. The ContextItem's own member_id (below) stays the
            # clean, real value - this discriminator is a cache-key-only detail.
            cache_member_id = f"{member_id}:{boundary.start_line}-{boundary.end_line}"
            member_content, member_cost = cache.get_or_compute_derivation(
                path, cache_member_id, "member_exact", resolved.revision,
                lambda b=boundary, r=resolved: extract_member_body(r.content, b.start_line, b.end_line),
            )
        else:
            member_content = extract_member_body(resolved.content, boundary.start_line, boundary.end_line)
            member_cost = estimate_tokens(member_content)
        if member_cost > member_remaining:
            omitted.append(make_omitted_entry(
                path=path, rank=rank, reason=REASON_BODY_ELIDED, estimated_tokens=member_cost,
                member_id=member_id,
                start_line=boundary.start_line, end_line=boundary.end_line, revision=resolved.revision,
            ))
            return False
        admit(make_context_item(
            path=path, content=member_content, reason="known_target_member_exact",
            source_type="named_in_request", trust_level=TrustLevel.REPOSITORY,
            score=effective_score(path), member_id=member_id,
            start_line=boundary.start_line, end_line=boundary.end_line,
            tier="member_exact", is_exact=True, revision=resolved.revision,
            omitted_regions=False,
        ), member_cost, mandatory=True)
        minimums[path] = minimums.get(path, 0) + member_cost
        return True

    protected_room = mandatory_room()
    # Pass 1: each target's minimum authoritative unit, in rank order.
    # Per target: (rank, path, resolved, member units still to try, the
    # boundary its minimum came from, whole file deferred to pass 2).
    pending: List[Tuple[int, str, Any, List[Tuple[str, Any]], Any, bool]] = []
    for rank, path in enumerate(ordered_paths, start=1):
        resolved = resolver.resolve(path)
        if not resolved.exists:
            omitted.append(make_omitted_entry(path=path, rank=rank, reason=REASON_SOURCE_UNAVAILABLE, estimated_tokens=0))
            continue
        if resolved.stale_hint:
            # Not fatal - resolved.content/revision are already the REAL,
            # freshly-read values (the resolver never trusts a stale hint
            # silently); recorded so a caller can see a supplied
            # known_revisions hint didn't match reality.
            omitted.append(make_omitted_entry(path=path, rank=rank, reason=REASON_STALE_REVISION_REJECTED, estimated_tokens=0))

        hinted = bool((member_hints or {}).get(path))
        if mandatory_room() <= 0 and not (hinted and exact_member_budget is not None):
            omitted.append(make_omitted_entry(
                path=path, rank=rank, reason=REASON_BUDGET_EXHAUSTED,
                estimated_tokens=estimate_tokens(resolved.content),
            ))
            continue

        # CTX-001 P1 C2 production integration: member_hints[path] may be a
        # bare string (Package 2's original, single-member shape - still
        # fully supported) or a list/tuple of member_ids (multiple grounded
        # candidates for the same file - e.g. two Java overloads a bare
        # name alone could not uniquely distinguish; see
        # context_source.py::member_ids_matching_name's own docstring).
        # Never a new type, never a redesign of the call boundary - just an
        # additive Union on the existing dict's VALUE shape.
        raw_hint = (member_hints or {}).get(path)
        if isinstance(raw_hint, str):
            member_id_candidates = [raw_hint]
        elif raw_hint:
            member_id_candidates = list(raw_hint)
        else:
            member_id_candidates = []

        units: List[Tuple[str, Any]] = []
        if member_id_candidates:
            boundaries = member_boundaries_for(path, resolved.content)
            if boundaries is None:
                for member_id in member_id_candidates:
                    omitted.append(make_omitted_entry(
                        path=path, rank=rank, reason=REASON_UNSUPPORTED_STRUCTURAL_EXTRACTION,
                        estimated_tokens=0, member_id=member_id,
                    ))
            else:
                for member_id in member_id_candidates:
                    # An ambiguous (overloaded) member_id expands to EVERY
                    # real boundary sharing it - never an arbitrary "first
                    # match" pick (context_source.py::
                    # boundaries_matching_member_id's own docstring).
                    matching_boundaries = boundaries_matching_member_id(boundaries, member_id)
                    if not matching_boundaries:
                        omitted.append(make_omitted_entry(
                            path=path, rank=rank, reason=REASON_UNSUPPORTED_STRUCTURAL_EXTRACTION,
                            estimated_tokens=0, member_id=member_id,
                        ))
                    units.extend((member_id, boundary) for boundary in matching_boundaries)

        first_boundary = None
        while units and first_boundary is None:
            member_id, boundary = units.pop(0)
            if admit_member(rank, path, resolved, member_id, boundary):
                first_boundary = boundary
        if first_boundary is not None:
            pending.append((rank, path, resolved, units, first_boundary, False))
            continue
        # No member unit: the whole current source is the minimum.
        cost = estimate_tokens(resolved.content)
        if 0 < cost <= mandatory_room():
            admit(make_context_item(
                path=path, content=resolved.content, reason="known_target_full_source",
                source_type="named_in_request", trust_level=TrustLevel.REPOSITORY, score=effective_score(path),
                tier="full", is_exact=True, revision=resolved.revision, omitted_regions=False,
            ), cost, mandatory=True)
            minimums[path] = cost
            continue
        if cost > 0:
            omitted.append(make_omitted_entry(
                path=path, rank=rank, reason=REASON_MINIMUM_AUTHORITY_UNFIT, estimated_tokens=cost,
            ))
        pending.append((rank, path, resolved, [], None, True))

    # KNOWN-TARGET-CAPACITY-REFUSAL-EVIDENCE-001: a capacity omission carries
    # the collective condition - the sum of every target's minimum against the
    # protected room, each target's minimum and which condition held - so the
    # refusal it leads to (CONTEXT_EDIT_PROTOCOL_UNSATISFIABLE) can never be
    # read as one file's problem when the real limit is the sum. Diagnostic
    # only: allocation and authority are unchanged.
    unfit = [entry for entry in omitted if entry["reason"] == REASON_MINIMUM_AUTHORITY_UNFIT]
    if unfit:
        minimum_by_target = dict(minimums)
        for entry in unfit:
            minimum_by_target[entry["path"]] = int(entry["estimated_tokens"])
        required_total = sum(minimum_by_target.values())
        for entry in unfit:
            alone = int(entry["estimated_tokens"]) > protected_room
            entry.update({
                "minimum_tokens": int(entry["estimated_tokens"]),
                "required_minimum_tokens_total": required_total,
                "available_protected_tokens": protected_room,
                "minimum_tokens_by_target": dict(sorted(minimum_by_target.items())),
                "refusal_reason": (
                    "this target's minimum authoritative unit alone exceeds the protected room" if alone
                    else "the sum of the known targets' minimum authoritative units exceeds the protected room"
                ),
            })

    # Pass 2: enrichment, in rank order, from what is left.
    upgraded: set = set()
    for rank, path, resolved, units, first_boundary, whole_file_deferred in pending:
        if whole_file_deferred:
            fit = _fit_whole_file(resolved.content, budget_limit - consumed)
            if fit is None:
                omitted.append(make_omitted_entry(
                    path=path, rank=rank, reason=REASON_BUDGET_EXHAUSTED,
                    estimated_tokens=estimate_tokens(resolved.content),
                ))
                continue
            tier, rendered_content, reason, omitted_regions = fit
            admit(make_context_item(
                path=path, content=rendered_content, reason=reason, source_type="named_in_request",
                trust_level=TrustLevel.REPOSITORY, score=effective_score(path), tier=tier,
                is_exact=(tier == "full"), revision=resolved.revision, omitted_regions=omitted_regions,
            ), estimate_tokens(rendered_content), mandatory=False)
            if omitted_regions:
                omitted.append(make_omitted_entry(
                    path=path, rank=rank, reason=REASON_BODY_ELIDED, estimated_tokens=estimate_tokens(rendered_content),
                ))
            continue

        # DEVELOPER-CONTEXT-AUTHORITY-001 (B1 run 6, MEASURED): pass 1 admitted this target's grounded member as its minimum unit; when the
        # COMPLETE current source then fits the shared limit (what is left plus what this target's members already hold), the target is shown
        # whole, exactly once: run 6 s1 attempt 1 showed ConfigUtils.java as member excerpts (getMap/getObject among them) and the Developer,
        # with neither the imports nor the class boundary to anchor on and no whole-file outcome offered, fabricated a 240-line SEARCH.
        # The member units stay as unrendered grounding records; pass 1's every-target minimum guarantee is untouched (the upgrade only
        # spends what pass 1 left, within budget_limit, never T0's protected room).
        held = sum(estimate_tokens(item.content) for item in items_by_path.get(path, []))
        full_cost = estimate_tokens(resolved.content)
        # WHOLE-TARGET-OVER-OPTIONAL-CONTEXT-001 (live CLI B1 release run, 2026-11-28, MEASURED): s2's ConfigUtils.java
        # (~4.9k allocator tokens) stayed member excerpts because a 39k-char read-only neighbor (RepositorySystemSession.java,
        # graph context, tier full) had already been subtracted from this limit; the request then used 32k of its 48.9k.
        if whole_when_fits and 0 < full_cost <= (budget_limit + max(0, displaceable_tokens) - consumed) + held:
            consumed -= held
            consumed_exact -= held
            for member_id, boundary in units:
                items_by_path[path].append(make_context_item(
                    path=path, content=extract_member_body(resolved.content, boundary.start_line, boundary.end_line),
                    reason="known_target_member_exact", source_type="named_in_request", trust_level=TrustLevel.REPOSITORY,
                    score=effective_score(path), member_id=member_id, start_line=boundary.start_line, end_line=boundary.end_line,
                    tier="member_exact", is_exact=True, revision=resolved.revision, omitted_regions=False,
                ))
            admit(make_context_item(
                path=path, content=resolved.content, reason=KNOWN_TARGET_FULL_SOURCE_UPGRADED,
                source_type="named_in_request", trust_level=TrustLevel.REPOSITORY, score=effective_score(path),
                tier="full", is_exact=True, revision=resolved.revision, omitted_regions=False,
            ), full_cost, mandatory=True)
            upgraded.add(path)
            continue
        for member_id, boundary in units:
            admit_member(rank, path, resolved, member_id, boundary)
        sibling_remaining = budget_limit - consumed
        package_text = _known_target_member_package(
            code_intelligence, workspace_path, path, resolved.content, first_boundary,
            sibling_remaining) if sibling_remaining > 0 else None
        if package_text:
            admit(make_context_item(
                path=path, content=package_text, reason="known_target_member_package",
                source_type="named_in_request", trust_level=TrustLevel.REPOSITORY,
                score=effective_score(path), tier="signatures", is_exact=False,
                revision=resolved.revision, omitted_regions=True,
            ), estimate_tokens(package_text), mandatory=False)
        elif sibling_remaining > 0:
            if cache is not None:
                sibling_text, sib_cost = cache.get_or_compute_derivation(
                    path, None, "signatures", resolved.revision,
                    lambda r=resolved, p=path: skeletonize_code(r.content, p, "signatures"),
                )
            else:
                sibling_text = skeletonize_code(resolved.content, path, "signatures")
                sib_cost = estimate_tokens(sibling_text) if sibling_text else 0
            if sibling_text:
                if sib_cost <= sibling_remaining:
                    admit(make_context_item(
                        path=path, content=sibling_text, reason="known_target_sibling_signatures",
                        source_type="named_in_request", trust_level=TrustLevel.REPOSITORY,
                        score=effective_score(path), tier="signatures", is_exact=False,
                        revision=resolved.revision, omitted_regions=True,
                    ), sib_cost, mandatory=False)
                else:
                    omitted.append(make_omitted_entry(
                        path=path, rank=rank, reason=REASON_BODY_ELIDED, estimated_tokens=sib_cost,
                    ))

    items = [item for path in ordered_paths for item in items_by_path.get(path, [])]
    # An upgraded target is rendered once, whole: its member records are not shown again, and an earlier member omission for it no longer holds.
    shown = [item for item in items if not (item.path in upgraded and item.reason != KNOWN_TARGET_FULL_SOURCE_UPGRADED)]
    omitted = [entry for entry in omitted if entry["path"] not in upgraded or entry["reason"] == REASON_STALE_REVISION_REJECTED]

    package = build_context_package(
        relevant_files=tuple(items),
        omitted=tuple(omitted),
        token_count=sum(estimate_tokens(item.content) for item in shown),
    )
    partial = sorted({item.path for item in shown if item.tier == "member_exact"}) if whole_when_fits else []
    rendered = _render_known_target_block(shown, omitted, members_only_paths=partial)
    return rendered, package
