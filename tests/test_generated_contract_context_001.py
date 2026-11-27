"""GENERATED-CONTRACT-CONTEXT-001 and REGRESSION-DIFFERENTIAL-ATTRIBUTION-001 (release run 20261127T112356-84aecb02).

MEASURED there: the planned controller implements an interface the OpenAPI generator writes into ``target/generated-sources``; its
listing method is a ``default`` method carrying the GET mapping and answering 501. No Developer request contained it, and the models
oscillated between a non-overriding signature (compile error) and dropping ``@Override`` (the default answered 501). The 501
regression in the controller's own existing tests was then labelled TEST_DEFECT/full_set with no file.

The fixture below is a synthetic equivalent written for this test (the same shapes: an implementing controller with a type-level
mapping, a generated interface with constants, ``@Operation``/``@RequestMapping`` annotations and default bodies, an
``openapi-generator-maven-plugin`` execution and its YAML specification), not the upstream project's files.
"""
import asyncio
import os
import types

import pytest

from kriya.core.attempt_evidence import generated_sources
from kriya.core.attempt_evidence.generated_sources import (
    GeneratedSourceSnapshot,
    capture_scope,
    collect_generated_sources,
)
from kriya.workflow.attribution import attribute_failure
from kriya.workflow.failure import Failure
from kriya.workflow.generated_contracts import (
    GENERATED_CONTRACTS_HEADER,
    REASON_AMBIGUOUS,
    render_generated_contracts,
)

CONTROLLER = "src/main/java/com/acme/shop/web/ItemController.java"
GENERATED = "target/generated-sources/openapi/src/main/java/com/acme/shop/api/ItemsApi.java"
CONTROLLER_TEST = "src/test/java/com/acme/shop/web/ItemControllerTests.java"
TASK = "Add optional filtering by category to the listItems method of ItemController (GET /api/items?category=)."

CONTROLLER_SOURCE = """package com.acme.shop.web;

import com.acme.shop.api.ItemsApi;
import com.acme.shop.dto.ItemDto;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;
import java.util.List;

@RestController
@RequestMapping("api")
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

GENERATED_SOURCE = """/*
 * NOTE: generated. Do not edit the class manually.
 */
package com.acme.shop.api;

import com.acme.shop.dto.ItemDto;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;
import java.util.List;

@Generated(value = "org.openapitools.codegen.languages.SpringCodegen")
public interface ItemsApi {

    String PATH_GET_ITEM = "/items/{itemId}";
    @Operation(operationId = "getItem", summary = "Get an item")
    @RequestMapping(method = RequestMethod.GET, value = ItemsApi.PATH_GET_ITEM, produces = { "application/json" })
    default ResponseEntity<ItemDto> getItem(@PathVariable("itemId") Integer itemId) {
        String GET_ITEM_EXAMPLE_BODY_MARKER = "{ }";
        return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);
    }

    String PATH_LIST_ITEMS = "/items";
    @Operation(operationId = "listItems", summary = "Lists items")
    @RequestMapping(method = RequestMethod.GET, value = ItemsApi.PATH_LIST_ITEMS, produces = { "application/json" })
    default ResponseEntity<List<ItemDto>> listItems() {
        String LIST_ITEMS_EXAMPLE_BODY_MARKER = "[ ]";
        return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);
    }
}
"""

POM = """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <build><plugins><plugin>
    <groupId>org.openapitools</groupId>
    <artifactId>openapi-generator-maven-plugin</artifactId>
    <executions><execution><configuration>
      <inputSpec>${project.basedir}/src/main/resources/openapi.yml</inputSpec>
      <generatorName>spring</generatorName>
      <apiPackage>com.acme.shop.api</apiPackage>
      <modelPackage>com.acme.shop.dto</modelPackage>
    </configuration></execution></executions>
  </plugin></plugins></build>
</project>
"""

SPEC = """openapi: 3.0.1
info:
  title: Shop
paths:
  /items:
    get:
      operationId: listItems
      summary: Lists items
      responses:
        200:
          description: Items found.
  /items/{itemId}:
    get:
      operationId: getItem
      responses:
        200:
          description: Item found.
"""

CONTROLLER_TEST_SOURCE = """package com.acme.shop.web;

import org.junit.jupiter.api.Test;

class ItemControllerTests {
    private ItemController controller;

    @Test
    void testListItemsSuccess() {
    }
}
"""


def _write(root, relative, text):
    path = os.path.join(root, relative)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def _workspace(tmp_path):
    root = str(tmp_path / "ws")
    _write(root, CONTROLLER, CONTROLLER_SOURCE)
    _write(root, "pom.xml", POM)
    _write(root, "src/main/resources/openapi.yml", SPEC)
    return root


def _view(tmp_path):
    """A gate view after the build: the repository plus the generator's output below the registered ``target`` root."""
    root = str(tmp_path / "view")
    _write(root, CONTROLLER, CONTROLLER_SOURCE)
    _write(root, GENERATED, GENERATED_SOURCE)
    _write(root, "target/classes/com/acme/shop/api/ItemsApi.class", "binary")
    _write(root, "target/generated-sources/openapi/README.md", "not java")
    return root


def _snapshot(tmp_path):
    return collect_generated_sources(_view(tmp_path), ["target"], "tests")


# ----------------------------------------------------------------------------- capture (kriya/core/attempt_evidence/generated_sources.py)

def test_the_capture_keeps_only_generated_java_below_the_registered_output_roots(tmp_path):
    snapshot = _snapshot(tmp_path)
    assert list(snapshot.files) == [GENERATED]
    assert snapshot.files[GENERATED] == GENERATED_SOURCE
    assert (snapshot.gate, snapshot.truncated) == ("tests", False) and len(snapshot.digest) == 64
    # an unregistered root is never read
    assert collect_generated_sources(str(tmp_path / "view"), ["build"], "tests").files == {}


def test_the_capture_never_follows_a_link_out_of_the_view_and_reports_a_bound_as_truncated(tmp_path, monkeypatch):
    view = _view(tmp_path)
    outside = _write(str(tmp_path / "host"), "Secret.java", "class Secret {}")
    os.symlink(outside, os.path.join(view, "target/generated-sources/openapi/src/main/java/com/acme/shop/api/Secret.java"))
    os.symlink(os.path.dirname(outside), os.path.join(view, "target/generated-sources/linked"))
    snapshot = collect_generated_sources(view, ["target"], "compile")
    assert list(snapshot.files) == [GENERATED]
    _write(view, "target/generated-sources/openapi/src/main/java/com/acme/shop/api/Other.java", "interface Other {}")
    monkeypatch.setattr(generated_sources, "MAX_FILES", 1)
    bounded = collect_generated_sources(view, ["target"], "compile")
    assert len(bounded.files) == 1 and bounded.truncated is True


def test_a_build_that_generated_nothing_never_erases_the_previous_capture(tmp_path):
    with capture_scope() as sink:
        sink.offer(_snapshot(tmp_path))
        sink.offer(GeneratedSourceSnapshot(files={}, gate="compile"))
        assert generated_sources.current_snapshot().gate == "tests"
        assert sink.captures == 1
    assert generated_sources.current_snapshot() is None  # the scope is the run: nothing outlives it


def test_the_validator_offers_the_views_generated_sources_when_it_closes_the_view(tmp_path):
    """The one capture point: PolymorphicValidator._close_gate_scope, just before the view is removed (its normal output, so a
    coding error inside its observational except cannot hide as a warning)."""
    from kriya.tools.validate import PolymorphicValidator

    view_root = _view(tmp_path)
    closed = []
    view = types.SimpleNamespace(root=view_root, output_roots={"target"}, workspace_path=str(tmp_path / "ws"),
                                 close=lambda: closed.append(True))
    validator = types.SimpleNamespace(workspace_path=view_root, _gate_view=view, _gate_view_binding=None,
                                      _owned_trees={os.path.realpath(view_root)})
    with capture_scope() as sink:
        PolymorphicValidator._close_gate_scope(validator, view, "tests")  # pylint: disable=protected-access
        snapshot = sink.snapshot()
    assert closed == [True] and validator.workspace_path == str(tmp_path / "ws")
    assert snapshot is not None and list(snapshot.files) == [GENERATED] and snapshot.gate == "tests"


# ----------------------------------------------------------------------------- rendering (kriya/workflow/generated_contracts.py)

def test_the_section_shows_the_complete_contract_of_the_named_method_and_its_specification_operation(tmp_path):
    section = render_generated_contracts(_workspace(tmp_path), [CONTROLLER], _snapshot(tmp_path), TASK)
    text = section.text
    assert text.startswith(f"\n\n{GENERATED_CONTRACTS_HEADER}\n")
    # the type, its constants and the implementing relation
    assert "--- Generated type com.acme.shop.api.ItemsApi ---" in text
    assert f"Generated file (build output, not a repository file; you cannot edit it): {GENERATED}" in text
    assert f"Your file {CONTROLLER} implements it." in text
    assert 'String PATH_LIST_ITEMS = "/items";' in text and 'String PATH_GET_ITEM = "/items/{itemId}";' in text
    # the named method: complete (annotations, routing, signature, the default body that answers 501) and the override note
    assert '@RequestMapping(method = RequestMethod.GET, value = ItemsApi.PATH_LIST_ITEMS, produces = { "application/json" })' in text
    assert "default ResponseEntity<List<ItemDto>> listItems() {" in text and "LIST_ITEMS_EXAMPLE_BODY_MARKER" in text
    assert "return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);" in text
    assert "Unless ItemController.java declares listItems with exactly this parameter list" in text
    # the method the task does not name and nothing shown calls: its exact signature, marked as carrying a body (never as abstract)
    assert ('default ResponseEntity<ItemDto> getItem(@PathVariable("itemId") Integer itemId) { ... }  // has a generated body, '
            'not shown') in text
    assert 'Integer itemId);' not in text
    assert "GET_ITEM_EXAMPLE_BODY_MARKER" not in text
    # the grounded specification operation, verbatim, and only that one
    assert "Originating specification src/main/resources/openapi.yml (input of openapi-generator-maven-plugin in pom.xml)" in text
    assert "  /items:\n    get:\n      operationId: listItems\n      summary: Lists items\n      responses:\n        200:\n" \
           "          description: Items found." in text
    assert "operationId: getItem" not in text and "/items/{itemId}:" not in text
    assert section.shown == [{"target": CONTROLLER, "generated": GENERATED, "type": "com.acme.shop.api.ItemsApi",
                              "methods": ["listItems"], "complete": ["listItems"], "omitted": [],
                              "spec": "src/main/resources/openapi.yml", "operations": ["listItems"]}]
    assert section.notes == []


def test_a_task_naming_no_generated_method_gets_every_implemented_method_complete(tmp_path):
    section = render_generated_contracts(_workspace(tmp_path), [CONTROLLER], _snapshot(tmp_path), "Improve the controller.")
    assert section.shown[0]["methods"] == ["getItem", "listItems"]
    assert "GET_ITEM_EXAMPLE_BODY_MARKER" in section.text and "LIST_ITEMS_EXAMPLE_BODY_MARKER" in section.text


def test_an_ungrounded_generator_input_shows_no_specification_and_says_so(tmp_path):
    workspace = _workspace(tmp_path)
    _write(workspace, "pom.xml", POM.replace("<apiPackage>com.acme.shop.api</apiPackage>", "<apiPackage>com.other</apiPackage>"))
    section = render_generated_contracts(workspace, [CONTROLLER], _snapshot(tmp_path), TASK)
    assert "default ResponseEntity<List<ItemDto>> listItems() {" in section.text
    assert "Originating specification" not in section.text
    assert "(No originating specification is shown: the generator's input could not be grounded to a repository file.)" in section.text
    assert section.shown[0]["spec"] is None


def test_an_ambiguous_generated_type_is_reported_never_guessed(tmp_path):
    snapshot = _snapshot(tmp_path)
    twin = "module-b/target/generated-sources/openapi/src/main/java/com/acme/shop/api/ItemsApi.java"
    ambiguous = GeneratedSourceSnapshot(files={**snapshot.files, twin: GENERATED_SOURCE}, gate="tests")
    section = render_generated_contracts(_workspace(tmp_path), [CONTROLLER], ambiguous, TASK)
    assert section.shown == [] and [n["reason_code"] for n in section.notes] == [REASON_AMBIGUOUS]
    assert "--- Generated type" not in section.text and REASON_AMBIGUOUS in section.text


def test_a_target_implementing_only_repository_or_library_types_gets_no_section(tmp_path):
    workspace = _workspace(tmp_path)
    _write(workspace, CONTROLLER, CONTROLLER_SOURCE.replace("implements ItemsApi", "implements java.io.Serializable"))
    assert render_generated_contracts(workspace, [CONTROLLER], _snapshot(tmp_path), TASK).text == ""
    assert render_generated_contracts(workspace, [CONTROLLER], None, TASK).text == ""


# ----------------------------------------------------------------------------- the production Developer request

def _developer_request(tmp_path, monkeypatch, *, captured):
    """One primary Developer generation through the attempt's entry point (the path every attempt, retry, fallback and repair
    request takes), the generated build output captured by the run's sink or not."""
    from unittest.mock import AsyncMock

    from test_prd017_fallback_transition import _cfg, _ctx, _exact_ollama

    from kriya.agents.agent import DeveloperAgent
    from kriya.core.llm import LLMClient
    from kriya.workflow import attempt
    from kriya.workflow.state import GenerationState

    _exact_ollama(monkeypatch)
    cfg = _cfg()
    developer = DeveloperAgent("developer", LLMClient(cfg))
    developer.run_generation = AsyncMock(return_value=[])
    workspace = _workspace(tmp_path)
    snapshot = _snapshot(tmp_path)
    state = GenerationState()
    state.attempt_number = 2
    ctx = _ctx(workspace, cfg, developer)
    ctx.allowed_write_relpaths = [CONTROLLER]
    with capture_scope() as sink:
        if captured:
            sink.offer(snapshot)
        asyncio.run(attempt._run_developer_generation(state, ctx, task_description=TASK, design_context="d",  # pylint: disable=protected-access
                                                      existing_code_context=f"=== File: {CONTROLLER} ===\n{CONTROLLER_SOURCE}",
                                                      known_target_files=[CONTROLLER]))
    return state, ctx, developer.run_generation.await_args.kwargs


def test_every_developer_request_carries_the_generated_contract_as_mandatory_reference_never_as_a_target(tmp_path, monkeypatch):
    state, ctx, sent = _developer_request(tmp_path, monkeypatch, captured=True)
    shown = sent["existing_code_context"]
    assert shown.count(GENERATED_CONTRACTS_HEADER) == 1
    assert "default ResponseEntity<List<ItemDto>> listItems() {" in shown and "operationId: listItems" in shown
    # mandatory text: not an optional section the fitter may trim
    assert all(GENERATED_CONTRACTS_HEADER not in (section.text or "") for section in sent["request_fit"].sections)
    # reference only: the generated file never becomes a target, a write scope or an edit capability
    assert sent["known_target_files"] == [CONTROLLER] and ctx.allowed_write_relpaths == [CONTROLLER]
    assert GENERATED not in (sent.get("operation_by_file") or {}) and GENERATED not in (sent.get("expected_output_by_file") or {})
    (event,) = [e for e in state.run_events if e.kind == "context.generated_contracts"]
    assert event.details["shown"][0]["type"] == "com.acme.shop.api.ItemsApi" and event.details["snapshot_gate"] == "tests"


def test_negative_control_without_a_captured_build_the_request_has_no_generated_contract(tmp_path, monkeypatch):
    state, _ctx, sent = _developer_request(tmp_path, monkeypatch, captured=False)
    assert GENERATED_CONTRACTS_HEADER not in sent["existing_code_context"]
    assert "listItems() {\n        String LIST_ITEMS" not in sent["existing_code_context"]
    assert not [e for e in state.run_events if e.kind == "context.generated_contracts"]


def test_the_generated_path_is_outside_every_write_scope_the_run_grants(tmp_path):
    from kriya.policy.filesystem import AuthorizedFileWriter, PolicyDecision

    workspace = _workspace(tmp_path)
    writer = AuthorizedFileWriter(workspace, allowed_relpaths=[CONTROLLER])
    assert writer.authorize(os.path.join(workspace, GENERATED)).decision is PolicyDecision.DENY
    assert writer.authorize(os.path.join(workspace, CONTROLLER)).decision is not PolicyDecision.DENY


# ----------------------------------------------------------------------------- REGRESSION-DIFFERENTIAL-ATTRIBUTION-001

def _regression(tmp_path, *, tests=("ItemControllerTests.testListItemsSuccess",), changed=True, test_changed=False,
                test_source=CONTROLLER_TEST_SOURCE):
    workspace = _workspace(tmp_path)
    _write(workspace, CONTROLLER_TEST, test_source)
    original = {CONTROLLER: CONTROLLER_SOURCE}
    if changed:
        _write(workspace, CONTROLLER, CONTROLLER_SOURCE.replace("public ResponseEntity<List<ItemDto>> listItems() {",
                                                                "public ResponseEntity<List<ItemDto>> listItems(String category) {"))
    known = [CONTROLLER]
    if test_changed:
        original[CONTROLLER_TEST] = test_source
        _write(workspace, CONTROLLER_TEST, test_source + "\n// edited\n")
        known.append(CONTROLLER_TEST)
    failure = Failure(type="regression_test", message="REGRESSION TEST SUITE FAILURE:\nFAILED ItemControllerTests.testListItemsSuccess: "
                      "java.lang.AssertionError: Status expected:<200> but was:<501>",
                      raw_output="FAILED ItemControllerTests.testListItemsSuccess: java.lang.AssertionError: Status expected:<200> but was:<501>",
                      diagnostics={"new_failing_tests": list(tests)})

    def provider(path):
        try:
            with open(os.path.join(workspace, path), encoding="utf-8") as handle:
                return handle.read()
        except OSError:
            return None
    return asyncio.run(attribute_failure(failure, known, 2, [], None, provider, original_contents=original, workspace_root=workspace))


def test_a_501_regression_in_unchanged_tests_of_the_changed_controller_is_a_likely_candidate_regression(tmp_path):
    result = _regression(tmp_path)
    assert (result.tier, result.files, result.confidence) == ("regression_differential", [CONTROLLER], "high")
    assert result.reasoning.startswith("Likely candidate regression: ItemControllerTests.testListItemsSuccess passed on the untouched "
                                       "baseline and fail on this candidate")


@pytest.mark.parametrize("case", ["no_per_test_evidence", "candidate_changed_nothing", "test_edited_by_candidate",
                                  "test_does_not_reference_the_change", "unplaceable_test"])
def test_without_the_differential_evidence_the_attribution_stays_honestly_unlocalized(tmp_path, case):
    kwargs = {
        "no_per_test_evidence": {"tests": ()},
        "candidate_changed_nothing": {"changed": False},
        "test_edited_by_candidate": {"test_changed": True},
        "test_does_not_reference_the_change": {"test_source": CONTROLLER_TEST_SOURCE.replace("private ItemController controller;", "")},
        "unplaceable_test": {"tests": ("NoSuchTests.testX",)},
    }[case]
    result = _regression(tmp_path, **kwargs)
    assert result.tier != "regression_differential"
    assert CONTROLLER not in result.files or result.tier in ("judge", "locator")


def test_the_retry_strategy_reports_the_differential_localization_as_a_source_defect():
    """The existing owner (retry_strategy) turns a test-process symptom localized to production into SOURCE_DEFECT; the
    differential tier is what now feeds it (proved above), and it is not a plan-scope (deterministic) tier."""
    from kriya.workflow.attribution import DETERMINISTIC_ATTRIBUTION_TIERS
    from kriya.workflow.failure import FailureAttributionKind, classify_failure_attribution
    from kriya.workflow.generation_manifest import FileRole, classify_file_role

    assert classify_failure_attribution("regression_test") is FailureAttributionKind.TEST_DEFECT
    assert classify_file_role(CONTROLLER) is not FileRole.TEST
    assert "regression_differential" not in DETERMINISTIC_ATTRIBUTION_TIERS


# ----------------------------------------------------------------------------- GENERATED-CONTRACT-SEMANTICS-001 (live run 20261127T152011-6e966c75)
# The live candidate read its new parameter through the generated getRequest(), whose default body returns Optional.empty(); the
# section had shown it as ``default Optional<NativeWebRequest> getRequest();`` - a method with a body rendered as if abstract.

SEMANTIC_GENERATED = """package com.acme.shop.api;

import com.acme.shop.dto.ItemDto;
import java.util.List;
import java.util.Optional;

public interface ItemsApi {

    default Optional<NativeWebRequest> getRequest() {
        return Optional.empty();
    }

    default String exampleOf(String kind) {
        return describe(kind);
    }

    default String describe(String kind) {
        return exampleOf(kind) + "/" + kind;
    }

    @Operation(operationId = "listItems", summary = "Lists items")
    @RequestMapping(method = RequestMethod.GET, value = "/items", produces = { "application/json" })
    default ResponseEntity<List<ItemDto>> listItems() {
        getRequest().ifPresent(request -> { /* example response */ });
        return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);
    }

    default ResponseEntity<ItemDto> getItem(Integer itemId) {
        return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);
    }

    ResponseEntity<Void> deleteItem(Integer itemId);
}
"""


def _semantic_render(tmp_path, controller_source=CONTROLLER_SOURCE, generated=SEMANTIC_GENERATED, task=TASK):
    root = str(tmp_path / "ws")
    _write(root, CONTROLLER, controller_source)
    snapshot = GeneratedSourceSnapshot(files={GENERATED: generated}, gate="tests")
    return render_generated_contracts(root, [CONTROLLER], snapshot, task)


def test_a_body_the_section_shows_pulls_in_the_complete_body_of_every_same_type_method_it_calls(tmp_path):
    section = _semantic_render(tmp_path)
    text = section.text
    assert "  // getRequest: complete generated declaration (called by listItems)" in text
    assert "default Optional<NativeWebRequest> getRequest() {\n        return Optional.empty();\n    }" in text
    assert "getRequest();" not in text                     # never a method with a body shown as a bare declaration
    # nothing shown calls these: exact signatures, marked as carrying a body; the abstract one keeps its ';'
    assert "default ResponseEntity<ItemDto> getItem(Integer itemId) { ... }  // has a generated body, not shown" in text
    assert "  ResponseEntity<Void> deleteItem(Integer itemId);" in text
    assert section.shown[0]["complete"] == ["listItems", "getRequest"] and section.shown[0]["omitted"] == []


def test_a_generated_method_the_candidate_calls_is_shown_complete_and_mutual_calls_terminate(tmp_path):
    candidate = CONTROLLER_SOURCE.replace("return new ResponseEntity<>(List.of(), HttpStatus.OK);",
                                          'String hint = exampleOf("list"); // deleteItem( in a comment is not a call\n'
                                          '        return new ResponseEntity<>(List.of(), HttpStatus.OK);')
    section = _semantic_render(tmp_path, controller_source=candidate)
    text = section.text
    assert "  // exampleOf: complete generated declaration (called by your file's current code)" in text
    assert "  // describe: complete generated declaration (called by exampleOf)" in text    # exampleOf <-> describe: one each
    assert text.count("complete generated declaration") == 4
    assert section.shown[0]["complete"] == ["listItems", "exampleOf", "getRequest", "describe"]
    # the commented "deleteItem(" is not a call (it stays an abstract signature); the target's own getItem override is a declaration
    assert "  ResponseEntity<Void> deleteItem(Integer itemId);" in text
    assert "GET_ITEM" not in text and "default ResponseEntity<ItemDto> getItem(Integer itemId) { ... }" in text


def test_a_called_contract_beyond_the_bound_is_reported_never_dropped_silently(tmp_path, monkeypatch):
    from kriya.workflow import generated_contracts

    monkeypatch.setattr(generated_contracts, "_MAX_COMPLETE_MEMBERS", 1)
    section = _semantic_render(tmp_path)
    assert section.shown[0]["complete"] == ["listItems"] and section.shown[0]["omitted"] == ["getRequest"]
    assert [n["reason_code"] for n in section.notes] == [generated_contracts.REASON_INCOMPLETE]
    assert ("(Not shown: " + GENERATED + ": the complete declarations of getRequest are called by the code shown but exceed the "
            "bound of 1 members") in section.text
