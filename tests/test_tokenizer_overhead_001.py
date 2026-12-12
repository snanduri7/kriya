"""TOKENIZER-OVERHEAD-001 (owner GO 0.0.34, 2026-12-12). Model-free replay of the sealed live runs on ~/delete/5/test (qwen4:latest, window 65536):

- 20261212T111451-e3d1573a: the Planner request (104,711 bytes of messages) was refused before dispatch - counted at qwen4's qualified floor
  1.5694 B/token (the JSON probe 1.74 x 0.9, measured on single small probes, i.e. with the chat template counted as content) as 65,542
  prompt tokens; the run then ended with no failure category (a raw exception), and the desktop said only "could not complete the change".
- 20261212T111718-28348215: the same request was dispatched (Ollama 0.40.22 changed the runtime identity, so the old record no longer applied
  and the default bound counted 41,156) and Ollama REPORTED 24,338 prompt tokens; its 29 requests ran at 3.85-4.31 B/token.

Decisions: a tokenizer floor measured with the template counted as content never sizes a request; the bound used is never below what the
model really consumed on these 29 requests; a pre-dispatch refusal is a typed failed result with its category.
"""
import gzip
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from kriya.core.provider_contract import DEFAULT_BYTES_PER_TOKEN_CEILING
from kriya.core.token_budget import (
    DEFAULT_BYTES_PER_TOKEN,
    OUTPUT_BUDGET_UNSATISFIABLE,
    ContextBudgetUnsatisfiableError,
    dispatch_text,
    plan_dispatch,
)

FIXTURE = Path(__file__).parent / "fixtures" / "tokenizer_overhead_20261212" / "planner_messages.json.gz"
QWEN4_OLD_FLOOR = 1.5694          # the qualification record eb5d57c3..., measured_limits.bytes_per_token_floor
REPORTED_PLANNER_TOKENS = 24338   # Ollama's prompt_eval_count for this exact request (run 20261212T111718-28348215, call 1)
# (dispatched bytes, Ollama-reported prompt tokens) of every request of run 20261212T111718-28348215, in call order - extracted from the
# sealed model.request blobs (dispatch_text bytes) and model.response payload.prompt_tokens; min 3.849, max 4.309 B/token.
LIVE_PAIRS = [(102810, 24338), (23024, 5486), (22289, 5284), (30673, 7241), (93770, 22715), (94503, 22905), (23842, 5622), (21257, 5405),
              (99460, 23949), (24227, 5662), (17118, 4163), (103160, 24770), (24527, 5731), (26721, 6942), (107867, 25956), (24231, 5678),
              (23219, 5865), (100754, 24257), (24303, 5681), (16405, 3994), (100615, 24221), (24287, 5675), (18565, 4479), (100856, 24222),
              (24636, 5746), (11616, 2867), (117737, 28198), (25426, 5900), (68893, 16301)]


def _planner_messages():
    return json.loads(gzip.decompress(FIXTURE.read_bytes()))


def _plan(**kwargs):
    return plan_dispatch(messages=_planner_messages(), requested_max_tokens=8192, context_window=65536,
                         window_source="requested_per_request", **kwargs)


def test_the_sealed_planner_request_was_refused_at_the_template_biased_floor():
    """The pre-fix measurement, reproduced: the same bytes at 1.5694 B/token do not fit 65,536."""
    with pytest.raises(ContextBudgetUnsatisfiableError) as refused:
        _plan(qualified_bytes_per_token=QWEN4_OLD_FLOOR)
    assert refused.value.decision.prompt_tokens == 65542


def test_without_that_floor_it_fits_and_the_count_still_bounds_what_the_model_consumed():
    budget = _plan()
    assert budget.counting_method == "default_byte_bound" and budget.prompt_tokens >= REPORTED_PLANNER_TOKENS
    assert len(dispatch_text(_planner_messages()).encode()) == LIVE_PAIRS[0][0]


@pytest.mark.parametrize(("dispatched", "reported"), LIVE_PAIRS)
def test_the_default_bound_is_never_below_what_qwen4_really_consumed(dispatched, reported):
    """The acceptance set for the bound that now applies to qwen4 until it is qualified again: every one of its 29 real requests."""
    assert dispatched / DEFAULT_BYTES_PER_TOKEN >= reported
    # The old record's ceiling is ignored too; the default never calls these honest requests truncated (consumption bytes <= raw bytes).
    assert dispatched / reported < DEFAULT_BYTES_PER_TOKEN_CEILING


def _refusal(code=None):
    with pytest.raises(ContextBudgetUnsatisfiableError) as raised:
        _plan(qualified_bytes_per_token=QWEN4_OLD_FLOOR)
    if code:
        raised.value.reason_code = code
    return raised.value


@pytest.mark.parametrize(("code", "category"), [(None, "context_budget_unsatisfiable"),
                                                 (OUTPUT_BUDGET_UNSATISFIABLE, "output_budget_unsatisfiable")])
def test_the_refusal_result_carries_its_category_and_reason(code, category):
    from kriya.workflow.outcome import budget_refusal_result

    result = budget_refusal_result(_refusal(code), goal="g", workspace_path="/w", run_id="r")
    assert (result["status"], result["quality_gates_passed"], result["files"], result["failure_category"]) == ("failure", False, [], category)
    assert result["reason_codes"] == [code or "CONTEXT_BUDGET_UNSATISFIABLE"] and "65542" in result["error"] and result["run_id"] == "r"


@pytest.mark.usefixtures("bound_workspace")
@pytest.mark.asyncio
async def test_a_planner_request_refused_before_dispatch_is_a_typed_failed_run(tmp_path):
    """The live shape through WorkflowController.execute: no raw exception, the category and reason code on the result, one terminal
    RunRecord, no generation."""
    from test_w35_typed_boundaries import _planner_enforce_engine, _planner_text, _trace_rows

    from kriya.control.persistence import list_run_records
    from kriya.workflow.workflow_controller import WorkflowController

    we, cfg = _planner_enforce_engine(tmp_path, _planner_text("unique_ids"))
    we.planner.run = AsyncMock(side_effect=_refusal())
    result = await WorkflowController(we).execute("Create a.py", str(tmp_path), migration_mode="enforce")
    legacy = result.legacy_result
    assert legacy["status"] == "failure" and legacy["failure_category"] == "context_budget_unsatisfiable"
    assert legacy["reason_codes"] == ["CONTEXT_BUDGET_UNSATISFIABLE"] and legacy["error"].startswith("CONTEXT_BUDGET_UNSATISFIABLE")
    assert we.run_generation_workflow.await_count == 0
    assert [(r.lifecycle_state.value, r.terminal_status) for r in list_run_records(str(tmp_path))] == [("FAILURE", "FAILURE")]
    assert [row[1] for row in _trace_rows(cfg)] != ["error"]
