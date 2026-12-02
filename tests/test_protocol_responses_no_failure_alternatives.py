"""TEST-PROTOCOL-STALE-ALTERNATIVES-001: tests/_protocol_responses.as_requested and the no-failure alternatives request.

EDIT-FIRST-ALTERNATIVES-001 (2bae24f) asks a plain modification of an existing file - no failure being repaired, both the anchored
edit and the whole file authorized - as repair_with_patch (analysis required, EDIT first, FILE as the alternative). Before it the
same request was REPAIR_WITH_FULL_FILE (no analysis, FILE only) and a scripted raw answer was that file. The helper treated the
new request as a legacy repair and left the raw answer untranslated, so every scripted run that modified an existing file ended
MODEL_EDIT_PROTOCOL_INVALID -> quality_gates_exhausted before its product control point (MEASURED 2026-12-02: the PRD-032
chaos commit/runtime/static-analysis/terminal-stop tests, candidate_verification_binding, S19 closer refusal).

Real DeveloperAgent request assembly; the production structured parser decides validity. Only the completion is scripted.
"""
import pytest
from _protocol_responses import as_requested, no_failure_alternatives_request
from test_e13_agents_characterization import _developer, _fill

from kriya.agents.agent import DeveloperAgent
from kriya.agents.response_protocol import FILE, INVALID, parse_structured

PATH = "src/calc.py"
WHOLE = "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"
BOTH = {PATH: ["anchored_edit", "full_file_replacement"]}
PREVIOUS_ERROR = "=== Previous Error to Fix ===\nAssertionError: sub(3, 1) == 2\n"


async def _request(answer, **kwargs):
    """(entry, system, user prompt) of one real per-file request; the suite's autouse seam (tests/conftest.py) is active."""
    agent, _llm, recorder = _developer([answer])
    entries = await _fill(agent, [PATH], edit_operations=BOTH, **kwargs)
    return entries[0], recorder.calls[0]["system"], recorder.calls[0]["prompt"]


def _verdict(answer, system):
    """The production parser's reading of ``answer`` under the contract ``system`` offers (EDIT and FILE both offered)."""
    return parse_structured(answer, PATH, patch_allowed=f'<<<KRIYA:EDIT path="{PATH}">>>' in system,
                            file_allowed=f'<<<KRIYA:FILE path="{PATH}">>>' in system)


@pytest.mark.asyncio
async def test_a_raw_whole_file_answer_to_the_no_failure_request_is_the_file_alternative():
    entry, system, user = await _request(WHOLE, default_operation="repair_with_full_file")
    assert "ALTERNATIVE 2 of 3 - replace the whole file:" in system          # the 2bae24f request shape, not a FILE-only one
    assert no_failure_alternatives_request(system, PATH, user)
    rendered = as_requested(WHOLE, system, prompt=user)
    parsed = _verdict(rendered, system)
    assert parsed.kind == FILE and parsed.content == WHOLE and parsed.analysis    # valid under the production protocol
    assert entry.get("content") == WHOLE and not entry.get("edits")           # and the real agent accepts it through the seam


@pytest.mark.asyncio
async def test_negative_control_without_the_user_prompt_the_raw_answer_stays_refused():
    _entry, system, _user = await _request(WHOLE, default_operation="repair_with_full_file")
    assert as_requested(WHOLE, system) == WHOLE                               # unknown request kind: never rewritten
    assert _verdict(WHOLE, system).kind == INVALID


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    dict(task="the task\n\n" + PREVIOUS_ERROR, prior_error_context="AssertionError: sub(3, 1) == 2"),
    dict(prior_error_context="AssertionError: sub(3, 1) == 2", extra_fix_instruction=DeveloperAgent.SELF_CONSISTENCY_NUDGE),
    dict(task="the task\n\n" + PREVIOUS_ERROR, prior_error_context="AssertionError: sub(3, 1) == 2",
         extra_fix_instruction=DeveloperAgent.SELF_CONSISTENCY_NUDGE),
], ids=["previous_error_section", "self_consistency_nudge", "both"])
async def test_a_raw_answer_to_a_failure_repair_stays_refused(failure):
    """A failure's repair offering both alternatives (repair_with_patch with the whole file authorized): legacy read a raw answer
    there as INVALID (no FIX ANALYSIS) and it stays INVALID - the retry behaviour of every scripted run is unchanged."""
    entry, system, user = await _request(WHOLE, default_operation="repair_with_patch", **failure)
    assert f'<<<KRIYA:EDIT path="{PATH}">>>' in system and f'<<<KRIYA:FILE path="{PATH}">>>' in system
    assert not no_failure_alternatives_request(system, PATH, user)
    assert as_requested(WHOLE, system, prompt=user) == WHOLE
    assert _verdict(WHOLE, system).kind == INVALID
    assert entry.get("content") is None and not entry.get("edits")


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", [
    f'the change.\n<<<KRIYA:EDIT path="{PATH}">>>\n<<<KRIYA:SEARCH>>>\nx\n<<<KRIYA:REPLACE>>>\ny\n<<<KRIYA:END_EDIT>>>\n'
    f'<<<KRIYA:FILE path="{PATH}">>>\n{WHOLE}<<<KRIYA:END_FILE>>>\n',                       # two alternatives at once
    f'the change.\n<<<KRIYA:FILE path="src/other.py">>>\n{WHOLE}<<<KRIYA:END_FILE>>>\n',  # a block for another file
    "FIX ANALYSIS: the change.\nSEARCH:\n",                                                  # a broken legacy repair
], ids=["two_alternatives", "foreign_path", "broken_legacy_markers"])
async def test_malformed_answers_to_the_no_failure_request_stay_refused(malformed):
    entry, system, user = await _request(malformed, default_operation="repair_with_full_file")
    assert no_failure_alternatives_request(system, PATH, user)
    rendered = as_requested(malformed, system, prompt=user)
    assert rendered == malformed and _verdict(rendered, system).kind == INVALID
    assert entry.get("content") is None and not entry.get("edits")


@pytest.mark.asyncio
async def test_a_file_only_request_is_not_the_alternatives_request():
    """Without anchored-edit authority the request is FILE-only (unchanged by 2bae24f) and keeps its own reading."""
    agent, _llm, recorder = _developer([WHOLE])
    await _fill(agent, [PATH], default_operation="repair_with_full_file", edit_operations={PATH: ["full_file_replacement"]})
    system, user = recorder.calls[0]["system"], recorder.calls[0]["prompt"]
    assert f'<<<KRIYA:EDIT path="{PATH}">>>' not in system
    assert not no_failure_alternatives_request(system, PATH, user)
