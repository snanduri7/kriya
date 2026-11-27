"""QWEN-TOOL-ARGUMENTS-001: the real tool calls the pinned Qwen made in the 2026-11-27 owner probes, replayed through production dispatch.

MEASURED (self-correction-6turn-live-20261127T131509Z): both apply_patch calls sent 'edits' as a STRING holding one JSON array whose string
values carry raw line feeds; Kriya answered "requires a non-empty 'edits' list" and no patch ever reached validation. read_file was sent an
unsupported 'lines' argument twice and silently returned the whole file. Fixture: tests/fixtures/qwen_tool_arguments_001/recorded_calls.json
(14 recorded calls - 10 self-correction, 4 investigation - and the exact model-produced candidate they acted on).
"""

import json
import os
from unittest.mock import MagicMock

import pytest

from kriya.tools.validate import PolymorphicValidator
from kriya.workflow.investigation import InvestigationRequest, normalize_native_tool_call
from kriya.workflow.self_correction import _dispatch_tool_call

FIXTURE = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "qwen_tool_arguments_001", "recorded_calls.json")))
TARGET = FIXTURE["target"]
SELF_CORRECTION = [c for c in FIXTURE["calls"] if c["loop"] == "self_correction"]
INVESTIGATION = [c for c in FIXTURE["calls"] if c["loop"] == "investigation"]
STRINGIFIED = [c for c in SELF_CORRECTION if c["name"] == "apply_patch"]


def _dispatch(tmp_path, name, arguments, *, writable=(TARGET,)):
    root = tmp_path / "ws"
    if not (root / TARGET).exists():
        (root / os.path.dirname(TARGET)).mkdir(parents=True, exist_ok=True)
        (root / TARGET).write_text(FIXTURE["candidate"])
    validator = MagicMock(spec=PolymorphicValidator)
    validator.inspect_external_class.return_value = None
    modified = {}
    text = _dispatch_tool_call({"name": name, "arguments": arguments}, str(root), validator, [TARGET], set(writable), "",
                               modified, set(), {}, set(), baseline_contents={TARGET: FIXTURE["candidate"]})
    return text, modified, (root / TARGET).read_text()


def test_the_corpus_is_the_recorded_one():
    assert len(FIXTURE["calls"]) == 14 and len(SELF_CORRECTION) == 10 and len(INVESTIGATION) == 4
    assert len(STRINGIFIED) == 2 and all(isinstance(c["arguments"]["edits"], str) for c in STRINGIFIED)
    assert all("\n" in c["arguments"]["edits"] for c in STRINGIFIED)                 # the raw line feeds strict JSON refuses


def test_the_first_recorded_patch_now_reaches_the_unchanged_edit_engine_which_refuses_its_anchor(tmp_path):
    """Recorded patch 1 (imports + the whole listVets method): decoded, it reaches FILE-INTEGRITY validation - and edit #2's SEARCH block
    starts '@PreAuthorize...' without the line's 4-space indentation, so no single indentation shift maps it onto the file. The unchanged
    exact-anchor rule refuses it (this is what the model would have been told live), nothing is written."""
    text, modified, content = _dispatch(tmp_path, "apply_patch", STRINGIFIED[0]["arguments"])
    assert "requires a non-empty 'edits' list" not in text
    assert text.startswith(f"ERROR: patch did not apply to '{TARGET}': INDENTATION_STYLE_MISMATCH: edit #2"), text[:300]
    assert modified == {} and content == FIXTURE["candidate"]
    native_text, _modified, _ = _dispatch(tmp_path / "native", "apply_patch",
                                          {**STRINGIFIED[0]["arguments"], "edits": json.loads(STRINGIFIED[0]["arguments"]["edits"], strict=False)})
    assert native_text == text                                       # exactly what the same edits as a native array get


def test_the_second_recorded_patch_now_applies_exactly_as_its_native_array_would(tmp_path):
    call = STRINGIFIED[1]
    text, modified, content = _dispatch(tmp_path, "apply_patch", call["arguments"])
    assert not text.startswith("ERROR"), text[:300]
    assert TARGET in modified and "import java.util.Set;" in content and "import java.util.Collection;" in content
    native_text, _native_modified, native_content = _dispatch(tmp_path / "native", "apply_patch",
                                                              {**call["arguments"], "edits": json.loads(call["arguments"]["edits"], strict=False)})
    assert native_content == content and native_text == text


@pytest.mark.parametrize("value, fragment", [
    ('[{"search": "a", "replace": "b"', "is not one JSON array"),                                       # malformed JSON
    ('[{"search": "a\x00", "replace": "b"}]', "control characters other than"),                       # forbidden control character
    ('{"search": "a", "replace": "b"}', "whose JSON is a dict"),                                        # not a list
    ("[]", "whose JSON is a list, not a non-empty list"),                                                # empty
    ('[{"search": "a"}]', "holding exactly string 'search' and 'replace'"),                             # missing field
    ('[{"search": "a", "replace": 1}]', "holding exactly string 'search' and 'replace'"),               # wrong type
    ('[{"search": "a", "replace": "b", "path": "pom.xml"}]', "holding exactly string 'search' and 'replace'"),   # extra field
    ('"[{\\"search\\": \\"a\\", \\"replace\\": \\"b\\"}]"', "whose JSON is a str"),                     # double-encoded: decoded ONCE only
])
def test_every_other_string_shape_is_refused_without_echoing_the_payload(tmp_path, value, fragment):
    text, modified, content = _dispatch(tmp_path, "apply_patch", {"filepath": TARGET, "edits": value})
    assert text.startswith("ERROR") and fragment in text and modified == {} and content == FIXTURE["candidate"]
    assert "replace\": 1" not in text and "a\x00" not in text


def test_the_native_array_behaviour_is_unchanged_and_write_scope_still_refuses(tmp_path):
    edits = json.loads(STRINGIFIED[1]["arguments"]["edits"], strict=False)
    text, modified, _ = _dispatch(tmp_path, "apply_patch", {"filepath": TARGET, "edits": edits})
    assert not text.startswith("ERROR") and TARGET in modified
    text, modified, content = _dispatch(tmp_path / "ro", "apply_patch", STRINGIFIED[1]["arguments"], writable=())
    assert text.startswith("PLAN_SCOPE_INSUFFICIENT") and modified == {} and content == FIXTURE["candidate"]   # decoding grants nothing
    text, _modified, _ = _dispatch(tmp_path / "other", "apply_patch", {"filepath": "pom.xml", "edits": STRINGIFIED[1]["arguments"]["edits"]})
    assert "is not a file in this attempt's sandbox" in text


def test_every_recorded_read_file_call_is_answered_and_unsupported_lines_is_reported(tmp_path):
    for call in [c for c in SELF_CORRECTION if c["name"] == "read_file"]:
        text, _modified, _ = _dispatch(tmp_path, "read_file", call["arguments"])
        if "lines" in call["arguments"]:
            assert text.startswith("NOTE: read_file does not support 'lines'; that argument was not honored - the whole file follows.\n")
        else:
            assert not text.startswith("NOTE")
        assert "package org.springframework.samples.petclinic.rest.controller.v1;" in text


def test_the_other_recorded_self_correction_calls_dispatch_without_a_protocol_error(tmp_path):
    for call in [c for c in SELF_CORRECTION if c["name"] in ("inspect_class", "list_files", "list_dependencies")]:
        text, _modified, _ = _dispatch(tmp_path, call["name"], call["arguments"])
        assert "requires" not in text and "unknown tool" not in text.lower(), (call["name"], text[:200])


def test_every_recorded_investigation_call_normalizes_to_a_well_formed_request():
    for index, call in enumerate(INVESTIGATION):
        request = normalize_native_tool_call({"id": str(index), "name": call["name"], "arguments": call["arguments"]})
        assert isinstance(request, InvestigationRequest) and request.verb == "inspect_member", (call, request)


# ----------------------------------------------------------------------------- QWEN-TOOL-ARGUMENTS-002 (adopted from the Cline v4.1.28 study)

def test_malformed_or_truncated_tool_arguments_reach_each_loop_as_the_truth_not_a_missing_field(tmp_path):
    from kriya.workflow.investigation import MalformedInvestigationRequest

    error = ("the tool call's arguments were not valid JSON (possibly cut off before the end); nothing was executed. Send the call again "
             "with one complete JSON object, escaping quotes and line breaks inside string values.")
    root = tmp_path / "ws"
    (root / os.path.dirname(TARGET)).mkdir(parents=True, exist_ok=True)
    (root / TARGET).write_text(FIXTURE["candidate"])
    text = _dispatch_tool_call({"name": "apply_patch", "arguments": {}, "argument_error": error}, str(root),
                               MagicMock(spec=PolymorphicValidator), [TARGET], {TARGET}, "", {}, set(), {}, set())
    assert text == f"ERROR: incompatible tool arguments: {error}" and (root / TARGET).read_text() == FIXTURE["candidate"]
    request = normalize_native_tool_call({"id": "1", "name": "inspect_member", "arguments": {}, "argument_error": error})
    assert isinstance(request, MalformedInvestigationRequest) and error in request.detail


def test_a_refused_patch_says_how_to_recover_and_the_anchor_rule_is_unchanged(tmp_path):
    text, modified, content = _dispatch(tmp_path, "apply_patch", STRINGIFIED[0]["arguments"])
    assert "INDENTATION_STYLE_MISMATCH: edit #2" in text and modified == {} and content == FIXTURE["candidate"]
    assert text.endswith("Nothing was changed. Call read_file, then copy each SEARCH line exactly as the file has it - including every "
                         "line's leading indentation - and do not re-send this patch unchanged.")
