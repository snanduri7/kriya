"""SELF-CORRECTION-GENERATED-REACH-001 (owner self-correction probe 2026-11-27, self-correction-live-20261127T125322Z).

MEASURED: the pinned Qwen read the three compiler errors correctly and asked inspect_class for the generated interface its candidate
implements (VetsApi); Kriya answered "not a file in this sandbox, and its real shape could not be resolved from the project's
dependencies" - the type exists only in the run's captured build output - and the model spent its remaining turns hunting.
"""

import os
from unittest.mock import MagicMock

from kriya.core.attempt_evidence.generated_sources import GeneratedSourceSnapshot, capture_scope
from kriya.tools.validate import PolymorphicValidator
from kriya.workflow.self_correction import _dispatch_tool_call

TARGET = "src/main/java/com/acme/web/ItemController.java"
GENERATED = "target/generated-sources/openapi/src/main/java/com/acme/api/ItemsApi.java"
BASE = """package com.acme.web;

import com.acme.api.ItemsApi;

public class ItemController implements ItemsApi {
    @Override
    public ResponseEntity<List<ItemDto>> listItems() {
        return new ResponseEntity<>(List.of(), HttpStatus.OK);
    }

    @Override
    public ResponseEntity<ItemDto> getItem(Integer itemId) {
        return new ResponseEntity<>(HttpStatus.NOT_FOUND);
    }
}
"""
CANDIDATE = BASE.replace("    public ResponseEntity<List<ItemDto>> listItems() {\n        return new ResponseEntity<>(List.of(), HttpStatus.OK);",
                         "    public ResponseEntity<List<ItemDto>> listItems(@RequestParam String category) {\n"
                         "        return new ResponseEntity<>(List.of(), HttpStatus.OK);")
GENERATED_SOURCE = """package com.acme.api;

public interface ItemsApi {

    default Optional<NativeWebRequest> getRequest() {
        return Optional.empty();
    }

    @RequestMapping(method = RequestMethod.GET, value = "/items")
    default ResponseEntity<List<ItemDto>> listItems() {
        getRequest().ifPresent(request -> { });
        return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);
    }

    @RequestMapping(method = RequestMethod.GET, value = "/items/{itemId}")
    default ResponseEntity<ItemDto> getItem(@PathVariable("itemId") Integer itemId) {
        String GET_ITEM_EXAMPLE_MARKER = "{ }";
        return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);
    }
}
"""


def _inspect(tmp_path, fqcn, *, files=None, truncated=False, external=None, baseline=True):
    root = tmp_path / "ws"
    (root / os.path.dirname(TARGET)).mkdir(parents=True, exist_ok=True)
    (root / TARGET).write_text(CANDIDATE)
    validator = MagicMock(spec=PolymorphicValidator)
    validator.inspect_external_class.return_value = external
    snapshot = GeneratedSourceSnapshot(files=files if files is not None else {GENERATED: GENERATED_SOURCE}, gate="compile",
                                       truncated=truncated, digest="f" * 64)
    with capture_scope() as sink:
        sink.offer(snapshot) if snapshot.files else None
        if truncated and not snapshot.files:
            sink._snapshot = snapshot   # pylint: disable=protected-access  # an empty-but-truncated capture (offer() keeps only non-empty)
        text = _dispatch_tool_call(
            {"name": "inspect_class", "arguments": {"fully_qualified_name": fqcn}}, str(root), validator, [TARGET], {TARGET}, "",
            {}, set(), {}, set(), baseline_contents={TARGET: BASE} if baseline else None)
    return text, validator


def test_a_generated_type_resolves_from_the_captured_snapshot_with_the_changed_methods_contract_complete(tmp_path):
    text, validator = _inspect(tmp_path, "com.acme.api.ItemsApi")
    assert text.startswith("'com.acme.api.ItemsApi' is BUILD-GENERATED (read-only build output, not a sandbox file - you cannot edit it;")
    assert GENERATED in text
    # the method the candidate CHANGED (listItems) is complete: route and the default body that answers 501 ...
    assert '@RequestMapping(method = RequestMethod.GET, value = "/items")' in text and "default ResponseEntity<List<ItemDto>> listItems() {" in text
    assert "return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);" in text
    # ... and what its body calls, transitively, with its real body
    assert "// getRequest: complete generated declaration (called by listItems)" in text and "return Optional.empty();" in text
    # an unchanged implemented method: exact signature, marked as carrying a body, never its example body
    assert "GET_ITEM_EXAMPLE_MARKER" not in text and "getItem(@PathVariable(\"itemId\") Integer itemId) { ... }" in text
    validator.inspect_external_class.assert_not_called()          # resolved before the dependency path


def test_a_library_class_still_resolves_through_the_dependency_path(tmp_path):
    text, validator = _inspect(tmp_path, "org.springframework.http.ResponseEntity", external="public class ResponseEntity<T> ...")
    assert text == "public class ResponseEntity<T> ..."
    validator.inspect_external_class.assert_called_once_with("org.springframework.http.ResponseEntity")


def test_a_missing_type_is_reported_truthfully_and_an_incomplete_capture_is_never_reported_as_absence(tmp_path):
    text, _ = _inspect(tmp_path, "com.acme.api.NoSuchApi")
    assert "not a file in this sandbox, not a build-generated source of this run" in text
    text, _ = _inspect(tmp_path, "com.acme.api.NoSuchApi", files={}, truncated=True)
    assert "INCOMPLETE" in text and "may still exist" in text


def test_read_authority_still_refuses_a_generated_type_at_a_denied_path(tmp_path):
    denied = "target/generated-sources/secrets/com/acme/api/ItemsApi.java"   # a sensitive-path match (".*secrets.*")
    text, validator = _inspect(tmp_path, "com.acme.api.ItemsApi", files={denied: GENERATED_SOURCE})
    assert text.startswith("ERROR") and "Optional.empty" not in text
    validator.inspect_external_class.assert_not_called()
