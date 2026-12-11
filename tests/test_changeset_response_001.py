"""CHANGESET-RESPONSE-001 (Run 9, unit s3, call 28, MEASURED): one per-file request carried the exact sources of all three
caller files and the unit goal "update all production callers"; the model answered with correct EDIT blocks for all three.
response_protocol refused the WHOLE answer ("block names X, expected Y"), the attempt was refused, and the retries ran the
run out of budget. A response may now answer the other files of its request's change set: each such block is a proposal for
that file, decided by the same operation contract, revision-bound anchor authority and writer as any per-file answer.

The workflow cases run the REAL direct workflow (D3 harness: the Developer scripted at LLMClient._request_once, gates
stubbed) and inspect the bytes that reach the workspace.
"""
import hashlib
from pathlib import Path

import pytest
from test_agentic_core_d3_self_correction_rebinding import GREEN, _run

from kriya.agents.response_protocol import (
    CONFLICTING_DEVELOPER_RESPONSE,
    EDITS,
    INVALID,
    INVALID_EDIT_PROTOCOL,
    parse_structured,
)

pytestmark = pytest.mark.usefixtures("requirements_closed", "complete_change_approved")

A, B, C = "pkg/a.py", "pkg/b.py", "pkg/c.py"
BASE3 = {"pkg/__init__.py": "", A: "def a():\n    return 1\n", B: "def b():\n    return 2\n", C: "def c():\n    return 3\n"}
GOAL3 = "Make a() return 10, b() return 20 and c() return 30 in pkg/a.py, pkg/b.py and pkg/c.py."
WANT = {A: "def a():\n    return 10\n", B: "def b():\n    return 20\n", C: "def c():\n    return 30\n"}

RUN9 = Path(__file__).parent / "fixtures" / "changeset" / "run9_s3_call28_response.txt"
M = "maven-resolver-impl/src/main/java/org/eclipse/aether/internal/impl/Maven2RepositoryLayoutFactory.java"
T = "maven-resolver-impl/src/main/java/org/eclipse/aether/internal/impl/resolution/TrustedChecksumsArtifactResolverPostProcessor.java"
H = "maven-resolver-util/src/main/java/org/eclipse/aether/util/connector/transport/http/HttpTransporterUtils.java"


def _edit(path, search, replace):
    return (f'<<<KRIYA:EDIT path="{path}">>>\n<<<KRIYA:SEARCH>>>\n{search}\n<<<KRIYA:REPLACE>>>\n{replace}\n'
            "<<<KRIYA:END_EDIT>>>\n")


def _file(path, text):
    return f'<<<KRIYA:FILE path="{path}">>>\n{text}<<<KRIYA:END_FILE>>>\n'


def _answer(*blocks):
    return "Change the three functions.\n" + "".join(blocks)


def _single(path, value):
    return _answer(_file(path, WANT[path]))


def _changed(workspace):
    return {rel: (workspace / rel).read_text() for rel in WANT}


def test_the_recorded_run9_answer_is_one_change_set_of_three_files():
    """The exact bytes Kriya refused in Run 9 (sha256 be2dc627...): with the unit's other files as the change set, every
    block is kept for its own file; without them it is the same typed refusal as before."""
    text = RUN9.read_text()
    assert hashlib.sha256(text.encode()).hexdigest().startswith("be2dc62797f0e761")
    refused = parse_structured(text, M)
    assert (refused.kind, refused.reason_code) == (INVALID, INVALID_EDIT_PROTOCOL)
    parsed = parse_structured(text, M, sibling_paths=[T, H])
    assert (parsed.kind, len(parsed.edits)) == (EDITS, 3)
    assert [(path, response.kind, len(response.edits)) for path, response in parsed.siblings] == [(T, EDITS, 2), (H, EDITS, 2)]
    assert all("ConfigUtilsParser" in replace for _p, response in parsed.siblings for _s, replace in response.edits)


def test_one_response_for_three_files_stages_all_three_and_sends_no_other_request(tmp_path):
    result, events, requests, workspace = _run(
        tmp_path, {A: [_answer(_file(A, WANT[A]), _edit(B, "    return 2", "    return 20"),
                               _edit(C, "    return 3", "    return 30"))],
                   B: [_single(B, 20)], C: [_single(C, 30)]},
        loop_turns=[[]], compiles=[GREEN], base=BASE3, goal=GOAL3, enforce=True)
    assert result.get("quality_gates_passed") is True, result.get("status")
    assert requests == [A]                                             # b.py and c.py were answered by a.py's response
    assert _changed(workspace) == WANT
    assert sum(e.kind == "attempt.started" for e in events) == 1


@pytest.mark.parametrize("bad_block, code", [
    (_edit("pkg/__init__.py", "", "X = 1"), INVALID_EDIT_PROTOCOL),                     # a path outside the change set
    (_edit(B, "    return 2", "    return 21") + '<<<KRIYA:FILE path="pkg/b.py">>>\nB = 1\n<<<KRIYA:END_FILE>>>\n',
     CONFLICTING_DEVELOPER_RESPONSE),                                                    # two outcomes for one sibling
], ids=["out_of_scope_path", "conflicting_sibling_outcomes"])
def test_a_response_with_one_unauthorized_or_conflicting_block_is_refused_whole(tmp_path, bad_block, code):
    """Atomic parsing: no block of a response that is malformed, out of scope or conflicting is adopted - not the
    requested file's own blocks, not a valid sibling's. Nothing of it reaches the workspace; the retry asks again."""
    first = _answer(_file(A, WANT[A]), _edit(C, "    return 3", "    return 30"), bad_block)
    parsed = parse_structured(first, A, sibling_paths=[B, C])
    assert (parsed.kind, parsed.reason_code, parsed.siblings) == (INVALID, code, ())
    result, _events, requests, workspace = _run(
        tmp_path, {A: [first, _single(A, 10)], B: [_single(B, 20)], C: [_single(C, 30)]},
        loop_turns=[[]], compiles=[GREEN], base=BASE3, goal=GOAL3, enforce=True)
    assert requests[:3] == [A, B, C]                                   # nothing adopted: every file asked on its own
    assert "pkg/__init__.py" not in str(_changed(workspace)) and (workspace / "pkg/__init__.py").read_text() == ""
    assert result.get("quality_gates_passed") is True and _changed(workspace) == WANT


def test_a_sibling_anchored_on_source_the_request_did_not_carry_keeps_its_own_request(tmp_path):
    """b.py's SEARCH text is not in what a.py's request carried: b.py's proposal is not adopted (typed, per file) and
    b.py is asked on its own; c.py's proposal, anchored on carried source, is adopted. The anchor guard is not waived."""
    result, _events, requests, workspace = _run(
        tmp_path, {A: [_answer(_file(A, WANT[A]), _edit(B, "    return 999", "    return 20"),
                               _edit(C, "    return 3", "    return 30"))],
                   B: [_single(B, 20)], C: [_single(C, 30)]},
        loop_turns=[[]], compiles=[GREEN], base=BASE3, goal=GOAL3, enforce=True)
    assert requests == [A, B]
    assert result.get("quality_gates_passed") is True and _changed(workspace) == WANT


def test_the_sealed_two_bracket_file_opening_is_one_file_block_and_a_pathless_opening_is_still_refused():
    """PROTOCOL-OPEN-SENTINEL-TOLERANCE-001: live run 20261211T125210-f2aa6195 s4 attempt 1 (sealed answer, sha256 df804cf0...) opened its
    complete test file with '">>' instead of '">>>' and was refused as INVALID_EDIT_PROTOCOL; it parses as that one file now. A malformed
    opening that does not carry path="..." is still refused."""
    import hashlib
    from pathlib import Path

    from kriya.agents.response_protocol import FILE, INVALID, parse_structured

    answer = (Path(__file__).parent / "fixtures" / "developer_answer_20261211_125210" / "s4_attempt1.txt").read_text(encoding="utf-8")
    path = "src/test/java/com/example/ProtocolParserTest.java"
    assert answer.startswith(f'<<<KRIYA:FILE path="{path}">>\n')
    assert hashlib.sha256(answer.encode()).hexdigest().startswith("df804cf069a76bdd")
    parsed = parse_structured(answer, path)
    assert parsed.kind == FILE and "public class ProtocolParserTest" in parsed.content
    assert parse_structured(answer.replace(f'path="{path}">>', f'{path}>>>', 1), path).kind == INVALID
