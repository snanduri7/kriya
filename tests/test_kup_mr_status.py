"""KUP ``mr.list`` / ``mr.status`` (MR cockpit, sprint workstream A 2026-11-26): the GUI's read-only view of a multi-repository change.

What must hold: the answer is the coordinator's durable record and the approval store's own verdict, projected - never a decision of the
projection: the global state is copied, the next actions come from the ONE table keyed on it (an unknown state has none), the approval
status is the store's verification (a forged or missing approval is never APPROVED), repositories keep the coordinator's processing order,
recorded model prompts never leave the backend, and a malformed id is refused typed.
"""
from __future__ import annotations

import json

import pytest

from kriya.application import mr_status
from kriya.config import mr_approval
from kriya.kup.cli_ops import run_kup_operation

MR_ID = "a" * 64


def _record(global_state="READY_FOR_APPROVAL", set_digest=None):
    return {
        "schema": "kriya.mr.coordination/1", "mr_id": MR_ID, "global_state": global_state, "set_digest": set_digest,
        "repositories": {
            "text": {"state": "READY_TO_APPLY", "member": {"root": "/w/text", "base_commit": "b" * 40, "subject_digest": "s" * 64},
                     "prepare_run_id": "run-t", "prepare_result": {"status": "ready_to_apply", "quality_gates_passed": True,
                                                                     "delivered_files": ["src/B.java", "src/A.java"],
                                                                     "refused_model_calls": ["SECRET PROMPT TEXT"]}},
            "lang": {"state": "READY_TO_APPLY", "member": {"root": "/w/lang"}, "prepare_result": {"status": "ready_to_apply", "files": ["L.java"]},
                     "apply_result": {"status": "failed", "mr_apply": {"reason_code": "MR_APPLY_OUT_OF_ORDER", "refused_model_calls": ["P"]}}},
        },
        "promotion": {"artifact": {"group_id": "g", "artifact_id": "a", "version": "1-SNAPSHOT", "files": {"a.jar": "1" * 64}}},
        "events": [{"at": "t1", "event": "prepare_started", "goal_digest": "x"}, {"at": "t2", "event": "prepare_started", "repository": "lang"},
                   {"at": "t3", "event": "prepare_started", "repository": "text"}, {"at": "t4", "event": "refused", "repository": "text",
                                                                                    "reason_code": "R", "detail": {"nested": "dropped"}}],
    }


@pytest.fixture
def authority(tmp_path, monkeypatch):
    monkeypatch.setenv("KRIYA_AUTHORITY_HOME", str(tmp_path / "authority"))
    return tmp_path


def _call(operation, **arguments):
    return run_kup_operation(None, {"operation": operation, **arguments}, "t")


def test_a_recorded_change_is_projected_from_the_coordinator_record_without_a_decision_of_its_own(authority):
    mr_approval.save_coordination_state(MR_ID, _record())
    listed = _call("mr.list")["data"]
    assert listed["available"] and listed["total"] == 1 and listed["items"][0]["repositories"] == ["lang", "text"], listed
    change = _call("mr.status", mr_id=MR_ID)["data"]["change"]
    assert change["global_state"] == "READY_FOR_APPROVAL" and not change["terminal"] and change["known_state"]
    assert [r["name"] for r in change["repositories"]] == ["lang", "text"], "the coordinator's processing order (its events), upstream first"
    text = change["repositories"][1]
    assert text["prepare"] == {"run_id": "run-t", "status": "ready_to_apply", "failure_category": None, "reason_codes": [], "quality_gates_passed": True}
    assert text["changed_files"] == ["src/A.java", "src/B.java"] and text["latest_event"]["detail"] == {"reason_code": "R"}
    assert change["repositories"][0]["apply"]["reason_codes"] == ["MR_APPLY_OUT_OF_ORDER"]
    assert [a["id"] for a in change["actions"]] == ["approve", "apply"] and all(a["requires_approval"] for a in change["actions"])
    assert change["set_approval"]["status"] == mr_status.APPROVAL_NOT_REQUESTED
    assert change["promotion"] == {"gav": "g:a:1-SNAPSHOT", "files": [{"name": "a.jar", "sha256": "1" * 64}]}
    assert "SECRET PROMPT TEXT" not in json.dumps(change) and '"P"' not in json.dumps(change), "recorded model prompts never leave the backend"


@pytest.mark.parametrize("state, actions, terminal", [
    ("PREPARING", ["wait"], False), ("APPLYING", ["wait"], False), ("APPLIED", [], True), ("FAILED", ["prepare_again"], True),
    ("RECOVERY_REQUIRED", ["inspect"], True), ("SOMETHING_NEW", [], False),
])
def test_the_next_actions_are_the_backend_table_for_the_recorded_state_and_an_unknown_state_has_none(authority, state, actions, terminal):
    mr_approval.save_coordination_state(MR_ID, _record(state))
    change = _call("mr.status", mr_id=MR_ID)["data"]["change"]
    assert [a["id"] for a in change["actions"]] == actions and change["terminal"] is terminal
    assert change["known_state"] is (state != "SOMETHING_NEW")


def test_the_approval_status_is_the_approval_stores_own_verification(authority):
    member = {field: ("/w/lang" if field == "root" else "f" * 64) for field in mr_approval.MEMBER_FIELDS}
    digest = mr_approval.grant_set_approval([member])   # the store's one writer (here outside any workspace: the authority home is tmp)
    mr_approval.save_coordination_state(MR_ID, _record("READY_FOR_APPROVAL", set_digest=digest))
    assert _call("mr.status", mr_id=MR_ID)["data"]["change"]["set_approval"]["status"] == mr_status.APPROVAL_APPROVED
    mr_approval.save_coordination_state(MR_ID, _record("READY_FOR_APPROVAL", set_digest="c" * 64))
    approval = _call("mr.status", mr_id=MR_ID)["data"]["change"]["set_approval"]
    assert approval["status"] == mr_status.APPROVAL_MISSING and approval["reason_code"] == mr_approval.MR_APPROVAL_MISSING


def test_an_unknown_or_malformed_id_and_an_empty_store_are_answers_not_crashes(authority):
    assert _call("mr.list")["data"] == {"available": True, "unavailable_reason": None, "items": [], "total": 0, "truncated": False}
    assert _call("mr.status", mr_id="b" * 64)["data"] == {"found": False, "mr_id": "b" * 64, "change": None}
    for bad in ("../" + "a" * 61, "A" * 64, "", 7):
        refused = _call("mr.status", mr_id=bad)
        assert refused["error"]["code"] == "INVALID_REQUEST" and refused["data"] is None, refused


def test_real_mr_envelopes_validate_against_the_json_schema_the_ui_is_generated_from(authority):
    """The lock-step proof for the cockpit: what the backend really answers satisfies ui/kup/schema (envelope + mr payloads)."""
    import os

    import jsonschema

    root = os.path.join(os.path.dirname(__file__), "..", "ui", "kup", "schema")
    load = lambda name: json.load(open(os.path.join(root, name), encoding="utf-8"))  # noqa: E731 - two schema files, read once each
    common, mr = load("common.schema.json"), load("mr.schema.json")

    def check(envelope, definition):
        jsonschema.validate(envelope, {"$ref": "#/$defs/Envelope", "$defs": common["$defs"]})
        jsonschema.validate(envelope["data"], {"$ref": f"#/$defs/{definition}", "$defs": mr["$defs"]})

    for state in ("READY_FOR_APPROVAL", "APPLIED", "RECOVERY_REQUIRED", "SOMETHING_NEW"):
        mr_approval.save_coordination_state(MR_ID, _record(state, set_digest="c" * 64))
        check(_call("mr.status", mr_id=MR_ID), "MrStatus")
    check(_call("mr.list"), "MrList")
    check(_call("mr.status", mr_id="d" * 64), "MrStatus")


def test_the_cli_status_command_prints_the_same_projection_and_refuses_a_malformed_id(authority):
    from click.testing import CliRunner

    from kriya.cli import main

    runner = CliRunner()
    empty = runner.invoke(main, ["mr", "status"])
    assert empty.exit_code == 0 and "No multi-repository change is recorded" in empty.output, empty.output
    mr_approval.save_coordination_state(MR_ID, _record())
    listed = runner.invoke(main, ["mr", "status"])
    assert listed.exit_code == 0 and MR_ID in listed.output and "lang -> text" in listed.output, listed.output
    shown = runner.invoke(main, ["mr", "status", MR_ID])
    assert shown.exit_code == 0, shown.output
    assert "READY_FOR_APPROVAL" in shown.output and "Approve the complete repository set [needs a person's approval]" in shown.output
    assert shown.output.index("1. lang") < shown.output.index("2. text") and "SECRET PROMPT TEXT" not in shown.output
    as_json = runner.invoke(main, ["mr", "status", MR_ID, "--json"])
    assert json.loads(as_json.output) == mr_status.status(MR_ID), "the CLI prints exactly the backend projection"
    assert runner.invoke(main, ["mr", "status", "b" * 64]).exit_code == 1
    refused = runner.invoke(main, ["mr", "status", "../etc"])
    assert refused.exit_code == 2 and "MR_APPROVAL_INVALID" in refused.output
