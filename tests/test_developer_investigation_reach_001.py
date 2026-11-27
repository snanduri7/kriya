"""DEVELOPER-INVESTIGATION-REACH-001 (live run 20261127T152011-6e966c75).

MEASURED: Developer investigation was enabled but skipped on all 13 attempts (TARGETS_SHOWN_WHOLE / TARGET_MEMBERS_SHOWN_EXACT) while the
change depended on a generated interface outside the target (VetsApi: listVets() default carrying the route and answering 501, getRequest()
default returning Optional.empty()). TRACED: the loop also stopped as MUTATION_READY the moment exact target evidence was fetched, and
neither inspect_member nor find_symbol could reach generated sources (they exist only in the run's captured gate-view snapshot).
"""

import asyncio
import dataclasses
import types
from unittest.mock import AsyncMock, MagicMock

from test_dev_inv_001_investigation import _deps, _native_result, _propose_result, _write

from kriya.config.config import ModelCapabilities
from kriya.core.attempt_evidence.generated_sources import GeneratedSourceSnapshot, capture_scope
from kriya.workflow.investigation import InvestigationRequest, dispatch_investigation_request, run_investigation_loop
from kriya.workflow.state import GenerationState

TARGET = "src/main/java/com/acme/web/ItemController.java"
GENERATED = "target/generated-sources/openapi/src/main/java/com/acme/api/ItemsApi.java"
CONTROLLER = """package com.acme.web;

import com.acme.api.ItemsApi;

public class ItemController implements ItemsApi {
    @Override
    public ResponseEntity<List<ItemDto>> listItems() {
        return new ResponseEntity<>(List.of(), HttpStatus.OK);
    }
}
"""
GENERATED_SOURCE = """package com.acme.api;

public interface ItemsApi {

    default Optional<NativeWebRequest> getRequest() {
        return Optional.empty();
    }

    @RequestMapping(method = RequestMethod.GET, value = "/items")
    default ResponseEntity<List<ItemDto>> listItems() {
        return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);
    }
}
"""


def _reach_deps(tmp_path, *, shown_whole=(), files=None):
    _write(tmp_path, TARGET, CONTROLLER)
    snapshot = GeneratedSourceSnapshot(files=files if files is not None else {GENERATED: GENERATED_SOURCE}, gate="tests", digest="d" * 64)
    return dataclasses.replace(_deps(tmp_path), generated_sources=snapshot, shown_whole=tuple(shown_whole))


def _ask(deps, verb, **arguments):
    return asyncio.run(dispatch_investigation_request(deps, InvestigationRequest(verb=verb, arguments=arguments)))


def test_find_symbol_and_inspect_member_reach_the_captured_generated_source_labelled_read_only(tmp_path):
    deps = _reach_deps(tmp_path)
    text, items = _ask(deps, "find_symbol", symbol="ItemsApi")            # no dependency-graph index exists here at all
    assert f"{GENERATED}: com.acme.api.ItemsApi [interface, generated build output, read-only - you cannot edit it]" in text
    text, items = _ask(deps, "inspect_member", path=GENERATED, member_id="ItemsApi.getRequest")
    assert "return Optional.empty();" in text and "[generated build output, read-only - you cannot edit it]" in text
    [item] = items
    assert item.path == GENERATED and item.tier == "member_exact" and item.source_type == "contract_provider"
    assert item.reason.endswith(":generated") and item.revision.startswith("generated:")


def test_a_lookup_of_a_target_already_shown_whole_is_a_one_line_note_with_no_evidence(tmp_path):
    deps = _reach_deps(tmp_path, shown_whole=(TARGET,))
    text, items = _ask(deps, "inspect_member", path=TARGET, member_id="ItemController.listItems")
    assert items == [] and "already in your request in full" in text


def test_read_authority_still_refuses_a_denied_path_even_when_the_snapshot_holds_it(tmp_path):
    deps = _reach_deps(tmp_path, files={".env": "SECRET=1\n", GENERATED: GENERATED_SOURCE})
    text, items = _ask(deps, "inspect_member", path=".env")
    assert items == [] and text.startswith("ERROR") and "SECRET" not in text
    text, items = _ask(deps, "inspect_member", path="target/generated-sources/Missing.java")
    assert items == [] and "does not exist" in text                       # only exact captured paths resolve


def test_the_loop_reaches_the_dependency_after_exact_target_evidence_and_stops_only_on_the_models_propose(tmp_path):
    """The live sequence: the model looks at the target's grounded member first (formerly the MUTATION_READY stop), then finds and reads the
    generated interface's getRequest() - the evidence handed to the Developer carries its real body."""
    deps = _reach_deps(tmp_path)
    llm = MagicMock()
    llm.complete_with_tools = AsyncMock(side_effect=[
        _native_result("inspect_member", {"path": TARGET, "member_id": "ItemController.listItems"}),
        _native_result("find_symbol", {"symbol": "ItemsApi"}),
        _native_result("inspect_member", {"path": GENERATED, "member_id": "ItemsApi.getRequest"}),
        _propose_result(),
    ])
    result = asyncio.run(run_investigation_loop(
        llm=llm, capabilities=ModelCapabilities(native_tool_calls=True), deps=deps, task_description="t", design_context="d",
        existing_code_context="", max_turns=4, known_target_files=[TARGET], known_target_member_hints={TARGET: ["ItemController.listItems"]},
    ))
    assert result.terminal_reason == "PROPOSE" and result.turns_used == 4
    assert any(item.path == GENERATED and "return Optional.empty();" in item.content for item in result.evidence)
    assert [e.details["turn"] for e in result.events if e.kind == "investigation.target_evidence_exact"] == [1]
    first_request = llm.complete_with_tools.await_args_list[0].args[0][1]["content"]
    assert "Build-generated sources (for example under target/generated-sources) can be found with find_symbol" in first_request


def test_the_production_wiring_runs_the_pre_pass_for_a_target_shown_whole_with_the_runs_generated_snapshot(tmp_path, monkeypatch):
    from test_generation_service import _investigating_ctx

    from kriya.config.resolution import bind_project_identity
    from kriya.workflow import attempt, investigation

    (tmp_path / "A.java").write_text("class A {\n    void a() {}\n}\n")
    seen = []

    async def loop(**kwargs):
        seen.append(kwargs["deps"])
        return types.SimpleNamespace(turns_used=1, events=[], evidence=[])
    monkeypatch.setattr(investigation, "run_investigation_loop", loop)
    state = GenerationState()
    kwargs = {"existing_code_context": "=== File: A.java ===\nclass A {\n    void a() {}\n}\n", "task_description": "t",
              "design_context": "d", "known_target_files": ["A.java"], "optional_sections": ()}
    snapshot = GeneratedSourceSnapshot(files={GENERATED: GENERATED_SOURCE}, gate="tests", digest="e" * 64)
    with capture_scope() as sink:
        sink.offer(snapshot)
        ctx = _investigating_ctx(tmp_path)
        bind_project_identity(ctx.kernel.config, str(tmp_path))
        asyncio.run(attempt._maybe_run_developer_investigation(state, ctx, kwargs, "some-model"))
    [deps] = seen
    assert deps.shown_whole == ("A.java",) and deps.generated_sources is snapshot
    assert not [e for e in state.run_events if e.kind == "investigation.skipped"]
