"""Scripted Developer answers in whichever response protocol the prompt asks for.

Test scripts are written in the historical legacy shape (FIX ANALYSIS / SEARCH /
REPLACE / FILE CONTENT / NO CHANGE NEEDED, or raw content). When the system
prompt carries the structured protocol contract (the production default,
FILE-INTEGRITY-CONTRACT-001), the same intent is rendered as sentinel blocks.
The intent is read by the real legacy parser, so a malformed scripted answer
is passed through unchanged and stays malformed under either protocol.
Imported by bare name (tests/ is on sys.path), like _plugin_test_support.
"""
import re

from kriya.agents.response_protocol import (
    EDITS,
    FILE,
    INVALID,
    NO_CHANGE,
    SENTINEL_PREFIX,
    parse_legacy_repair,
    structured_contract,
)

_LEGACY_MARKERS = ("FIX ANALYSIS:", "SEARCH:", "REPLACE:", "FILE CONTENT:", "NO CHANGE NEEDED")
# The contract line present exactly when analysis is required, i.e. when the
# legacy protocol would have parsed the answer with parse_legacy_repair
# (agent.py: analysis_required=repair_protocol); taken from the contract
# itself so it cannot drift from the prompt.
_ANALYSIS_REQUIRED_LINE = structured_contract(
    "x", analysis_required=True, allow_edit=False, allow_file=True, allow_no_change=False).splitlines()[1]


def wants_structured(system_prompt: str) -> bool:
    return "<<<KRIYA:" in (system_prompt or "")


def sentinel(filepath: str, *, analysis: str = "", content=None, edits=(), no_change: bool = False,
             redirect_to: str = None) -> str:
    """Render one intent as a structured-protocol response (``redirect_to``: the typed
    W3-4 REDIRECT line, placed after the analysis and before the outcome block)."""
    parts = [analysis] if analysis else []
    if redirect_to is not None:
        parts.append(f'<<<KRIYA:REDIRECT to="{redirect_to}">>>')
    if no_change:
        parts.append(f'<<<KRIYA:NO_CHANGE path="{filepath}">>>')
    elif content is not None:
        body = content[:-1] if content.endswith("\n") else content
        end = "<<<KRIYA:END_FILE>>>" if content.endswith("\n") or not content else "<<<KRIYA:END_FILE no_final_newline>>>"
        parts.append(f'<<<KRIYA:FILE path="{filepath}">>>' + (f"\n{body}" if content else "") + f"\n{end}")
    else:
        pairs = "".join(f"<<<KRIYA:SEARCH>>>\n{search}\n<<<KRIYA:REPLACE>>>\n" + (f"{replace}\n" if replace else "")
                        for search, replace in edits)
        parts.append(f'<<<KRIYA:EDIT path="{filepath}">>>\n{pairs}<<<KRIYA:END_EDIT>>>')
    return "\n".join(parts) + "\n"


# The two texts a request carries when a FAILURE is being repaired: the task's prior-error section (kriya/workflow/retry_prompts.py)
# and the retry loops' self-consistency nudge (appended only when apply_fix_analysis). Neither is in a no-failure request.
_PREVIOUS_ERROR_SECTION = "=== Previous Error to Fix ==="


def no_failure_alternatives_request(system_prompt: str, filepath: str, prompt) -> bool:
    """EDIT-FIRST-ALTERNATIVES-001 (2bae24f): a plain modification of an existing file - no failure being repaired - whose
    capability authorizes both the anchored edit and the whole file is asked as repair_with_patch: analysis required, the EDIT
    block first and the whole file (FILE) as its alternative. Before 2bae24f the same request was REPAIR_WITH_FULL_FILE (no
    analysis, FILE only), where a raw scripted answer was the whole file. Recognized only with the user ``prompt`` in hand
    (unknown -> False, the answer stays as written): the contract offers both blocks for ``filepath``, requires analysis, and
    the prompt carries neither failure text. A failure's repair is never this request."""
    if prompt is None or _ANALYSIS_REQUIRED_LINE not in system_prompt:
        return False
    if f'<<<KRIYA:EDIT path="{filepath}">>>' not in system_prompt or f'<<<KRIYA:FILE path="{filepath}">>>' not in system_prompt:
        return False
    from kriya.agents.agent import DeveloperAgent

    return _PREVIOUS_ERROR_SECTION not in prompt and DeveloperAgent.SELF_CONSISTENCY_NUDGE.strip() not in prompt


def as_requested(answer: str, system_prompt: str, filepath: str = None, prompt: str = None) -> str:
    """``answer`` (legacy-shaped) in the protocol ``system_prompt`` asks for;
    ``filepath`` defaults to the path the structured contract names; ``prompt`` (the user message, when the caller has it)
    lets a no-failure alternatives request (no_failure_alternatives_request) read a raw answer as the whole file it always was."""
    if not wants_structured(system_prompt) or SENTINEL_PREFIX in answer:
        return answer  # already a sentinel answer (valid or not): never rewritten
    if filepath is None:
        filepath = re.search(r'path="([^"]+)"', system_prompt).group(1)
    legacy_marked = any(marker in answer for marker in _LEGACY_MARKERS)
    if not legacy_marked and no_failure_alternatives_request(system_prompt, filepath, prompt):
        # The raw-content reading the pre-2bae24f REPAIR_WITH_FULL_FILE request gave this answer, rendered as the FILE
        # alternative with the analysis the contract now requires; anything the raw reader refuses stays unchanged.
        from kriya.agents.agent import DeveloperAgent

        parsed = DeveloperAgent.parse_file_payload(answer, filepath)
        if parsed.kind != FILE:
            return answer
        return sentinel(filepath, analysis="the requested change.", content=parsed.content)
    if legacy_marked or _ANALYSIS_REQUIRED_LINE in system_prompt:
        # A repair request: legacy read it with the marker parser, so a raw
        # answer there was INVALID (no FIX ANALYSIS) and stays unchanged here.
        parsed = parse_legacy_repair(answer, filepath, patch_allowed=True)
    else:
        # Exactly what the legacy raw-content path reads (outer fence and
        # the multi-file JSON envelope unwrapped), so the rendered intent is
        # the one the scripted answer always had.
        from kriya.agents.agent import DeveloperAgent

        parsed = DeveloperAgent.parse_file_payload(answer, filepath)
    if parsed.kind == INVALID:
        return answer
    if parsed.kind == NO_CHANGE:
        return sentinel(filepath, analysis=parsed.analysis or "", no_change=True)
    if parsed.kind == EDITS:
        return sentinel(filepath, analysis=parsed.analysis or "", edits=parsed.edits)
    assert parsed.kind == FILE
    return sentinel(filepath, analysis=parsed.analysis or "", content=parsed.content)


def per_file_from_envelope(answer: str, system_prompt: str) -> str:
    """EDIT-FIRST-ALTERNATIVES-001 (2bae24f): scripts that answer every Developer call with the legacy multi-file JSON envelope
    ([{"filepath", "content" | "edits"}]) relied on a first modification of an existing file being requested as RAW content, which
    the raw-content parser unwrapped. That request is now the structured alternatives contract (EDIT first, the whole file as its
    alternative). For a structured PER-FILE request this renders the envelope's entry for that file as the same intent in the shape
    requested (content -> the FILE alternative, edits -> the EDIT alternative); every other request gets the envelope unchanged. An
    envelope without an entry for the requested file, or an unreadable one, is passed through unchanged (and stays refused)."""
    import json

    match = re.search(r'path="([^"]+)"', system_prompt or "")
    if not wants_structured(system_prompt) or match is None:
        return answer
    try:
        entries = json.loads(answer)
    except (TypeError, ValueError):
        return answer
    entry = next((e for e in entries if isinstance(e, dict) and e.get("filepath") == match.group(1)), None) \
        if isinstance(entries, list) else None
    if entry is None:
        return answer
    if entry.get("content") is not None:
        return sentinel(match.group(1), analysis="the requested change.", content=entry["content"])
    if entry.get("edits"):
        return sentinel(match.group(1), analysis="the requested change.",
                        edits=[(edit["search"], edit["replace"]) for edit in entry["edits"]])
    return answer


def whole_file_answer(content: str, system_prompt: str) -> str:
    """EDIT-FIRST-ALTERNATIVES-001 (2bae24f): a script's raw whole-file answer for a request that offers the FILE outcome for
    its own path (a first modification is now the structured alternatives contract, which a raw answer does not satisfy):
    rendered as that FILE block - the same whole-file intent. Any other request (no structured FILE offer for a per-file path)
    gets ``content`` unchanged."""
    match = re.search(r'path="([^"]+)"', system_prompt or "")
    if (not isinstance(content, str) or match is None or SENTINEL_PREFIX in content
            or f'<<<KRIYA:FILE path="{match.group(1)}">>>' not in (system_prompt or "")):
        return content
    return sentinel(match.group(1), analysis="the requested change.", content=content)


def developer_whole_files(llm) -> None:
    """Wrap a scripted ``llm.complete`` so its Developer per-file answers pass through whole_file_answer / per_file_from_envelope
    (raw whole files and legacy JSON envelopes alike); every other role's answer is returned unchanged."""
    from unittest.mock import AsyncMock

    scripted = llm.complete

    async def complete(system_prompt, *args, **kwargs):
        answer = await scripted(system_prompt, *args, **kwargs)
        if isinstance(answer, str) and answer.lstrip().startswith("[{"):
            return per_file_from_envelope(answer, system_prompt)
        return whole_file_answer(answer, system_prompt)
    llm.complete = AsyncMock(side_effect=complete)       # still a mock: call_args_list records the same calls


class FirstRequestPerFile:
    """per_file_from_envelope for the FIRST per-file request of each (unit, path) only - the request that was a raw-content
    request before EDIT-first (attempt 1). A later request for the same file repairs a failure, where the legacy envelope was
    always refused; it is returned unchanged, so the script's retry behaviour is exactly what it was."""

    def __init__(self):
        self.seen = set()

    def __call__(self, answer: str, system_prompt: str, unit=None) -> str:
        match = re.search(r'path="([^"]+)"', system_prompt or "")
        if match is None or not wants_structured(system_prompt):
            return answer
        key = (unit, match.group(1))
        if key in self.seen:
            return answer
        self.seen.add(key)
        return per_file_from_envelope(answer, system_prompt)
