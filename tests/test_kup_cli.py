"""KUP CLI grammar (GUI M1 Phase C): byte-identical text mode, every error code, pagination with equal timestamps,
injection inputs, the response-size limit, prompt exclusion, pinned snapshots, no logging bootstrap. In-process
CliRunner against fixture stores in the test's own KRIYA_STATE_DIR (tests/conftest.py isolates it)."""
from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest
from _kup_fixtures import seed_store
from click.testing import CliRunner

from kriya.cli import main
from kriya.config import AppConfig
from kriya.control.history import RAW_CONNECT
from kriya.core.state_paths import trace_db_path
from kriya.kup import policy

GOLDEN = os.path.join(os.path.dirname(__file__), "golden", "kup")


def _invoke(args, color=False):
    runner = CliRunner()
    with patch("kriya.cli.load_config", return_value=AppConfig()), \
         patch("kriya.core.state_paths.historical_default_trace_db", return_value="/nonexistent/legacy/traces.db"):
        return runner.invoke(main, args, color=color)


def _json(args):
    res = _invoke(args)
    assert res.exit_code == 0, res.output
    env = json.loads(res.output)
    assert env["schema_version"] == 1 and set(env) == {"schema_version", "operation", "request_id", "observed_at", "source", "consistency", "data", "error"}
    return env


def _acquire():
    env = _json(["traces", "--json", "--snapshot"])
    assert env["error"] is None, env
    return env["data"]["snapshot_id"]


# ------------------------------------------------------------------ byte-identical text mode (06 Phase C test 1)

@pytest.mark.parametrize("name,args,count", [("traces_default", ["traces"], 25), ("traces_n3", ["traces", "-n", "3"], 25),
                                             ("traces_all", ["traces", "--all"], 25), ("traces_empty_state", ["traces"], 0)])
def test_text_mode_is_byte_identical_to_the_baseline_golden(name, args, count):
    if count:
        seed_store(trace_db_path(AppConfig()), count)
    res = _invoke(args, color=True)
    assert res.exit_code == 0
    with open(os.path.join(GOLDEN, f"{name}.golden"), encoding="utf-8") as f:
        assert res.output == f.read()


def test_text_mode_still_bootstraps_logging_and_json_mode_never_does():
    seed_store(trace_db_path(AppConfig()), 2)
    with patch("kriya.cli._bootstrap_logging") as boot:
        assert _invoke(["traces"]).exit_code == 0
    assert boot.call_count == 1
    with patch("kriya.cli._bootstrap_logging") as boot, patch("kriya.core.logging_setup.configure_logging") as cfg_log:
        assert _invoke(["traces", "--json", "--capabilities"]).exit_code == 0
    assert boot.call_count == 0 and cfg_log.call_count == 0


def test_kup_flags_without_json_are_a_usage_error():
    for args in (["traces", "--capabilities"], ["traces", "--snapshot"], ["traces", "--snapshot-id", "x"], ["traces", "--run-id", "r"],
                 ["traces", "--snapshot-verify", "20260101T000000000000Z-00000000"]):
        res = _invoke(args)
        assert res.exit_code == 2 and "require --json" in res.output, args
    res = _invoke(["traces", "--json", "--all"])
    assert res.exit_code == 2


# ------------------------------------------------------------------ operations

def test_capabilities_envelope():
    env = _json(["traces", "--json", "--capabilities"])
    assert env["operation"] == "capabilities" and env["consistency"] == {"kind": "not_applicable", "live_stream": False}
    assert env["data"]["kup_versions"] == [1] and env["data"]["features"]["snapshot"] is True
    assert set(env["data"]["operations"]) == set(policy.OPERATIONS)
    assert env["data"]["limits"]["max_snapshot_bytes"] == 512 * 1024 * 1024 and env["data"]["limits"]["retain_snapshots"] == 3
    assert env["source"]["trace_database"] == trace_db_path(AppConfig())


def test_history_requires_a_snapshot_id_and_never_reads_the_live_store():
    seed_store(trace_db_path(AppConfig()), 3)
    env = _json(["traces", "--json", "-n", "5"])
    assert env["error"]["code"] == policy.INVALID_REQUEST and "snapshot_id is required" in env["error"]["message"]
    env = _json(["traces", "--json", "--snapshot-id", "20260101T000000000000Z-00000000", "-n", "5"])
    assert env["error"]["code"] == policy.SNAPSHOT_MISSING


def test_acquire_list_detail_prompt_are_pinned_to_the_snapshot_id():
    seed_store(trace_db_path(AppConfig()), 6)
    snapshot_id = _acquire()
    env = _json(["traces", "--json", "--snapshot-id", snapshot_id, "-n", "4"])
    assert env["operation"] == "history.list" and env["consistency"]["kind"] == "snapshot_copy" and env["consistency"]["snapshot_id"] == snapshot_id
    assert env["source"]["snapshot_id"] == snapshot_id and env["consistency"]["acquisition_started_at"] <= env["consistency"]["acquisition_completed_at"]
    runs = env["data"]["runs"]
    assert len(runs) == 4 and env["data"]["next_cursor"]
    assert "prompt_rendered" not in runs[0] and runs[0]["files_modified"] == "a.py,b.py"
    detail = _json(["traces", "--json", "--snapshot-id", snapshot_id, "--run-id", runs[0]["run_id"]])
    assert detail["operation"] == "history.detail" and "prompt_rendered" not in json.dumps(detail["data"])
    assert detail["data"]["run_events"]["availability"] == "recorded" and detail["data"]["run_events"]["data"][0]["novel_field"] == "kept"
    assert detail["data"]["fields"]["run_events"]["data"].startswith("[{")  # verbatim stored text
    for absent in ("context", "attribution", "diagnostics", "comparisons", "output"):
        assert detail["data"][absent]["availability"] == "not_recorded"
    prompt = _json(["traces", "--json", "--snapshot-id", snapshot_id, "--run-id", runs[0]["run_id"], "--include-prompt"])
    assert prompt["operation"] == "history.prompt" and prompt["data"]["prompt_rendered"].startswith("PLANNING PROMPT")
    # a newer acquisition does not move the pinned session
    newer = _acquire()
    assert newer != snapshot_id
    again = _json(["traces", "--json", "--snapshot-id", snapshot_id, "-n", "4"])
    assert again["consistency"]["snapshot_id"] == snapshot_id


def test_pagination_with_equal_timestamps_is_complete_and_cursor_bound_to_snapshot():
    seed_store(trace_db_path(AppConfig()), 13, equal_timestamps=True)
    snapshot_id = _acquire()
    seen, cursor = [], None
    for _ in range(10):
        args = ["traces", "--json", "--snapshot-id", snapshot_id, "-n", "5"] + (["--cursor", cursor] if cursor else [])
        env = _json(args)
        assert env["error"] is None, env
        seen += [r["run_id"] for r in env["data"]["runs"]]
        cursor = env["data"]["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == 13 and len(set(seen)) == 13 and seen == sorted(seen, reverse=True)
    other = _acquire()
    env = _json(["traces", "--json", "--snapshot-id", snapshot_id, "-n", "5"])
    env2 = _json(["traces", "--json", "--snapshot-id", other, "-n", "5", "--cursor", env["data"]["next_cursor"]])
    assert env2["error"]["code"] == policy.INVALID_REQUEST and "another snapshot" in env2["error"]["message"]


@pytest.mark.parametrize("bad", ["; rm -rf /", "$(id)", "a\nb", "--all", "-n", "../../etc", "", "run id", "ré", "x" * 300])
def test_injection_inputs_to_run_id_and_cursor_are_refused_typed(bad):
    seed_store(trace_db_path(AppConfig()), 2)
    snapshot_id = _acquire()
    for args in (["traces", "--json", "--snapshot-id", snapshot_id, "--run-id", bad],
                 ["traces", "--json", "--snapshot-id", snapshot_id, "-n", "2", "--cursor", bad],
                 ["traces", "--json", "--snapshot-id", bad, "-n", "2"]):
        res = _invoke(args)
        if res.exit_code == 2:  # Click itself refused an option-shaped value
            continue
        env = json.loads(res.output)
        assert env["error"] is not None and env["error"]["code"] in (policy.INVALID_REQUEST, policy.SNAPSHOT_UNAVAILABLE), (args, env["error"])
        assert env["data"] is None


def test_limit_bounds():
    seed_store(trace_db_path(AppConfig()), 2)
    snapshot_id = _acquire()
    for n in ("0", "201", "-1"):
        env = _json(["traces", "--json", "--snapshot-id", snapshot_id, "-n", n])
        assert env["error"]["code"] == policy.INVALID_REQUEST
    env = _json(["traces", "--json", "--snapshot-id", snapshot_id])
    assert len(env["data"]["runs"]) == 2 and env["data"]["next_cursor"] is None


def test_response_too_large_is_typed_never_partial():
    db = seed_store(trace_db_path(AppConfig()), 1)
    conn = RAW_CONNECT(db)
    conn.execute("UPDATE runs SET run_events = ? WHERE run_id = 'run-0000'", (json.dumps([{"blob": "x" * (9 * 1024 * 1024)}]),))
    conn.commit()
    conn.close()
    snapshot_id = _acquire()
    res = _invoke(["traces", "--json", "--snapshot-id", snapshot_id, "--run-id", "run-0000"])
    assert res.exit_code == 0
    env = json.loads(res.output)
    assert env["error"]["code"] == policy.RESPONSE_TOO_LARGE and env["data"] is None
    assert len(res.output.encode()) < 4096


def test_every_error_code_is_producible():
    produced = set()
    seed_store(trace_db_path(AppConfig()), 2)
    produced.add(_json(["traces", "--json", "--snapshot-id", "20260101T000000000000Z-00000000", "-n", "2"])["error"]["code"])  # SNAPSHOT_MISSING
    snapshot_id = _acquire()
    produced.add(_json(["traces", "--json", "--snapshot-id", "20260101T000000000000Z-00000000", "-n", "2"])["error"]["code"])  # SNAPSHOT_UNAVAILABLE
    produced.add(_json(["traces", "--json", "-n", "2"])["error"]["code"])  # INVALID_REQUEST
    produced.add(_json(["runs", "status", "--workspace", os.getcwd(), "--json", "--kup-version", "2"])["error"]["code"])  # UNSUPPORTED_SCHEMA_VERSION
    with patch("kriya.control.history.acquire._free_bytes", return_value=0):
        produced.add(_json(["traces", "--json", "--snapshot"])["error"]["code"])  # SNAPSHOT_FAILED (insufficient space)
    with patch("kriya.control.history.acquire.acquire_snapshot", side_effect=lambda *a, **k: (_ for _ in ()).throw(__import__("kriya.control.history", fromlist=["SnapshotError"]).SnapshotError(policy.SNAPSHOT_TOO_LARGE, "too big"))):
        produced.add(_json(["traces", "--json", "--snapshot"])["error"]["code"])
    with patch("kriya.control.history.acquire.acquire_snapshot", side_effect=lambda *a, **k: (_ for _ in ()).throw(__import__("kriya.control.history", fromlist=["SnapshotError"]).SnapshotError(policy.ACQUISITION_IN_PROGRESS, "busy"))):
        produced.add(_json(["traces", "--json", "--snapshot"])["error"]["code"])
    with patch("kriya.control.history.acquire.acquire_snapshot", side_effect=lambda *a, **k: (_ for _ in ()).throw(__import__("kriya.control.history", fromlist=["SnapshotError"]).SnapshotError(policy.ACQUISITION_REFUSED_RUN_ACTIVE, "active"))):
        produced.add(_json(["traces", "--json", "--snapshot"])["error"]["code"])
    with patch("kriya.control.history.acquire.acquire_snapshot", side_effect=lambda *a, **k: (_ for _ in ()).throw(__import__("kriya.control.history", fromlist=["SnapshotError"]).SnapshotError(policy.STORE_BUSY, "hot", policy.DB_STATE_HOT_JOURNAL))):
        env = _json(["traces", "--json", "--snapshot"])
        produced.add(env["error"]["code"])
        assert env["error"]["database_state"] == "hot_journal"
    os.remove(trace_db_path(AppConfig()))
    produced.add(_json(["traces", "--json", "--snapshot"])["error"]["code"])  # READ_ONLY_UNAVAILABLE / missing
    # corrupt: tamper with the published snapshot
    from kriya.control.history import list_snapshots, snapshot_directory
    snap = list_snapshots(snapshot_directory(AppConfig()))[0]
    os.chmod(snap.db_path, 0o600)
    with open(snap.db_path, "ab") as f:
        f.write(b"!")
    produced.add(_json(["traces", "--json", "--snapshot-id", snap.snapshot_id, "-n", "1"])["error"]["code"])  # SNAPSHOT_CORRUPT
    # Run Cockpit v1.1 evidence codes: a store whose manifest is corrupt / of an unsupported schema (through the real CLI)
    from _kup_evidence_fixtures import write_store
    for run_id, content in (("cor", b"{nope"), ("sch", b'{"schema": "kriya.attempt_evidence/99"}')):
        with open(os.path.join(write_store(run_id), "manifest.json"), "wb") as f:
            f.write(content)
        produced.add(_json(["evidence", "manifest", run_id, "--json", "--kup-version", "1"])["error"]["code"])
    from _kup_evidence_fixtures import rewrite_record_line, rich_store
    produced.add(_json(["evidence", "records", "no-such-run", "--json", "--kup-version", "1"])["error"]["code"])  # EVIDENCE_STORE_NOT_FOUND
    directory, _ = rich_store("brk")
    rewrite_record_line(directory, 3, lambda r: json.dumps({**r, "payload": {"x": 1}}, sort_keys=True, separators=(",", ":")).encode())
    produced.add(_json(["evidence", "records", "brk", "--json", "--kup-version", "1"])["error"]["code"])  # EVIDENCE_VERIFY_FAILED
    _directory, writer = rich_store("grow", keep_open=True)
    cursor = _json(["evidence", "records", "grow", "--json", "--kup-version", "1", "-n", "3"])["data"]["next_cursor"]
    writer.append("model.request", {"n": 1}, identity={"role": "planner", "phase": "planning"})
    produced.add(_json(["evidence", "records", "grow", "--json", "--kup-version", "1", "-n", "3", "--cursor", cursor])["error"]["code"])  # EVIDENCE_HEAD_CHANGED
    # Run Cockpit M3 content codes (through the real CLI): policy off by default; with Kriya's content_visibility on, a digest-only part
    # is unavailable and an oversized part is over the cap.
    from _kup_evidence_fixtures import candidate_store

    from kriya.core.attempt_evidence import model as _model
    _d, cseqs = candidate_store("cc-policy")
    cc = ["evidence", "change-content", "cc-policy", "--json", "--kup-version", "1", f"--seq={cseqs['staged']}", "--part=diff"]
    produced.add(_json(cc)["error"]["code"])  # EVIDENCE_CONTENT_POLICY
    on = AppConfig()
    on.evidence.attempt_recorder.content_visibility = "on"
    _d2, dseqs = candidate_store("cc-dig", capture=_model.CAPTURE_DIGEST_ONLY)
    _d3, bseqs = candidate_store("cc-big", big=64)
    with patch("kriya.cli.load_config", return_value=on), patch.object(policy, "EVIDENCE_BLOB_MAX_BYTES", 40):
        for rid, seq in (("cc-dig", dseqs["staged"]), ("cc-big", bseqs["staged"])):
            res = CliRunner().invoke(main, ["evidence", "change-content", rid, "--json", "--kup-version", "1", f"--seq={seq}", "--part=diff"])
            produced.add(json.loads(res.output)["error"]["code"])  # EVIDENCE_CONTENT_UNAVAILABLE / EVIDENCE_BLOB_TOO_LARGE
    produced.add(_json(["traces", "--json", "--describe-workspace", os.path.join(os.path.dirname(os.path.abspath(__file__)), "no-such-folder")])["error"]["code"])  # WORKSPACE_UNAVAILABLE
    produced.add(_json(["traces", "--json", "--launch-status", "20261010T101010-00000000", "--workspace", os.path.dirname(os.path.abspath(__file__))])["error"]["code"])  # LAUNCH_NOT_FOUND
    # GUI configuration approval: a stale review and an approval that cannot be recorded, through the real operations in a scratch folder (own authority store)
    import tempfile

    from kriya.kup.cli_ops import run_kup_operation
    with tempfile.TemporaryDirectory() as scratch, patch.dict(os.environ, {"KRIYA_AUTHORITY_HOME": os.path.join(scratch, "authority")}):
        folder = os.path.join(scratch, "proj")
        os.mkdir(folder)
        with open(os.path.join(folder, "kriya.yaml"), "w") as f:
            f.write("mcp:\n  x:\n    command: /bin/true\n")
        produced.add(run_kup_operation(AppConfig(), {"operation": "configuration.approve", "workspace": folder, "fingerprint": "sha256:" + "0" * 64})["error"]["code"])  # APPROVAL_STALE
        with patch.dict(os.environ, {"KRIYA_TRUST_FILE": os.path.join(scratch, "trust.json")}):
            reviewed = run_kup_operation(AppConfig(), {"operation": "configuration.approval_status", "workspace": folder})["data"]["fingerprint"]
            produced.add(run_kup_operation(AppConfig(), {"operation": "configuration.approve", "workspace": folder, "fingerprint": reviewed})["error"]["code"])  # APPROVAL_UNAVAILABLE
        # configuration.update with a digest that is not the file's (DESKTOP-CONFIG-001): another editor's change is never overwritten
        produced.add(run_kup_operation(AppConfig(), {"operation": "configuration.update", "workspace": folder, "base_digest": "sha256:" + "0" * 64,
                                                     "changes_json": '[{"path": "llm.temperature", "value": 0.5}]'})["error"]["code"])  # CONFIGURATION_STALE
    # change_approval.review: a review that is not there, one whose diff was never stored, and one whose stored diff does not match its digests
    with tempfile.TemporaryDirectory() as scratch:
        from kriya.context.workspace_identity import canonical_workspace, workspace_identity
        from kriya.control.launch import LaunchSession
        from kriya.control.launch_approval import build_pending
        from kriya.control.persistence import load_launch_record, save_launch_record, save_launch_review_diff
        folder = os.path.join(scratch, "proj")
        os.mkdir(folder)
        canonical = canonical_workspace(folder)
        lid = "20261010T101010-abcdef01"
        session = LaunchSession(canonical, workspace_identity(canonical), lid, "goal", {}, {})
        session.open()
        files = [{"filepath": "a.py", "content": "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"}]
        pending = build_pending(lid, workspace_identity(canonical), 1, files, "why")
        record = load_launch_record(canonical, lid)
        record["pending_approval"] = pending
        save_launch_record(canonical, lid, record)
        ask = lambda rid: run_kup_operation(AppConfig(), {"operation": "change_approval.review", "workspace": folder, "launch_id": lid, "review_id": rid})["error"]["code"]  # noqa: E731
        produced.add(ask("ra-" + "0" * 24))  # REVIEW_NOT_FOUND
        produced.add(ask(pending["review_id"]))  # REVIEW_DIFF_UNAVAILABLE (nothing stored)
        save_launch_review_diff(canonical, lid, pending["review_id"], {"schema": 1, "launch_id": lid, "review_id": pending["review_id"], "workspace_identity": workspace_identity(canonical),
                                                                   "candidate_digest": pending["candidate_digest"], "files": [{"filepath": "a.py", "diff": "tampered"}]})
        produced.add(ask(pending["review_id"]))  # REVIEW_DIFF_UNVERIFIED
        # runtime_command.review: the recorded commands do not match the fingerprint the review is bound to
        from kriya.control.launch_approval import build_pending_runtime
        from kriya.workflow.runtime_command_approval import build_subject
        runtime = build_pending_runtime(lid, workspace_identity(canonical), 2, build_subject(unit_id="s4", criterion="c", working_directory="/w", commands=[["java", "A"]], input_channel="none",
                                                                                          stdin_payload=None, reason="r"))
        runtime["commands"] = [["java", "-jar", "evil.jar"]]
        record = load_launch_record(canonical, lid)
        record["pending_approval"] = runtime
        save_launch_record(canonical, lid, record)
        produced.add(run_kup_operation(AppConfig(), {"operation": "runtime_command.review", "workspace": folder, "launch_id": lid, "review_id": runtime["review_id"]})["error"]["code"])  # REVIEW_COMMAND_UNVERIFIED
        session.finish(0, None, None)
    produced.add("RESPONSE_TOO_LARGE")  # covered by test_response_too_large_is_typed_never_partial
    produced.update({"INVALID_RESPONSE", "CONFIG_AUTHORITY_REFUSED", "CONFIG_LOAD_FAILED"})  # host-side / config-load codes: tests below
    assert produced >= set(policy.ERROR_CODES), set(policy.ERROR_CODES) - produced
    assert snapshot_id


def test_config_authority_refusal_maps_to_the_typed_code():
    """D-7: a ConfigAuthorityError at load time is reported as CONFIG_AUTHORITY_REFUSED, with no retry or trust file."""
    from kriya.config.authority import ConfigAuthorityError, ConfigAuthorityViolation, ConfigSource, FieldClassification
    violation = ConfigAuthorityViolation(field_path="mcp.evil.command", source=ConfigSource.EXPLICIT_CONFIG_PATH_INSIDE_WORKSPACE,
                                         classification=FieldClassification.SECURITY_AUTHORITY, reason="repository-sourced security authority")
    runner = CliRunner()
    with patch("kriya.cli.load_config", side_effect=ConfigAuthorityError([violation])):
        res = runner.invoke(main, ["traces", "--json", "--capabilities"])
    assert res.exit_code == 0, res.output
    env = json.loads(res.output)
    assert env["error"]["code"] == policy.CONFIG_AUTHORITY_REFUSED and "SEC-009" in env["error"]["message"] and env["data"] is None
    # any other load failure is CONFIG_LOAD_FAILED; text mode keeps the historical message and exit code
    with patch("kriya.cli.load_config", side_effect=ValueError("paths.state must be absolute")):
        res = runner.invoke(main, ["traces", "--json", "--capabilities"])
        assert json.loads(res.output)["error"]["code"] == policy.CONFIG_LOAD_FAILED
        res = runner.invoke(main, ["traces"])
    assert res.exit_code == 1 and "Error loading configuration: paths.state must be absolute" in res.output


def test_runs_status_kup_envelope_preserves_status_and_exit_codes(tmp_path):
    res = _invoke(["runs", "status", "--workspace", str(tmp_path), "--json", "--kup-version", "1"])
    assert res.exit_code == 0, res.output
    env = json.loads(res.output)
    assert env["operation"] == "workspace.status" and env["source"] is None and env["consistency"]["kind"] == "live_observation"
    assert env["data"]["run_active"] is False and env["data"]["exit_code"] == 0 and env["data"]["workspace"]
    res = _invoke(["runs", "status", "--workspace", str(tmp_path), "--kup-version", "1"])
    assert res.exit_code == 2  # --kup-version requires --json


def test_snapshots_list_prune_and_verify():
    seed_store(trace_db_path(AppConfig()), 2)
    ids = [_acquire() for _ in range(2)]
    env = _json(["traces", "--json", "--snapshots", "--verify"])
    assert [s["snapshot_id"] for s in env["data"]["snapshots"]] == sorted(ids, reverse=True)
    assert all(s["digest_verified"] for s in env["data"]["snapshots"]) and env["consistency"]["kind"] == "live_observation"
    assert env["data"]["snapshots"][0]["source_metadata_changed"] is False
    env = _json(["traces", "--json", "--snapshot-prune", "--keep", "1"])
    assert env["data"]["kept"] == [ids[-1]] and env["data"]["removed"] == [ids[0]]
    env = _json(["traces", "--json", "--snapshot-prune", "--keep", "0"])
    assert env["data"]["kept"] == []


# ------------------------------------------------------------------ digest verified at pin (08 review F-4)

def test_snapshot_verify_is_bound_to_the_exact_id_and_catches_a_same_size_same_mtime_tamper():
    """The host verifies the SHA-256 of exactly the snapshot it pins. The per-query check is size/mtime only, so a
    tamper that preserves both is invisible to it (MEASURED below) and must be caught by the explicit verification."""
    from kriya.control.history import cheap_integrity, list_snapshots, snapshot_directory

    seed_store(trace_db_path(AppConfig()), 6)
    snapshot_id = _acquire()
    other = _acquire()
    env = _json(["traces", "--json", "--snapshot-verify", snapshot_id])
    assert env["operation"] == "snapshot.verify" and env["error"] is None, env
    assert env["data"]["snapshot_id"] == snapshot_id and env["data"]["digest_verified"] is True and len(env["data"]["sha256"]) == 64
    assert env["consistency"]["kind"] == "live_observation" and env["source"]["snapshot_id"] == snapshot_id
    assert "digest verified at this request" in env["data"]["guarantee"]
    # exact binding: an unpublished id is UNAVAILABLE, a malformed id INVALID_REQUEST, never a substitute
    assert _json(["traces", "--json", "--snapshot-verify", "20260101T000000000000Z-00000000"])["error"]["code"] == policy.SNAPSHOT_UNAVAILABLE
    assert _json(["traces", "--json", "--snapshot-verify", "latest"])["error"]["code"] == policy.INVALID_REQUEST
    assert _json(["traces", "--json", "--snapshot-verify", snapshot_id, "--capabilities"])["error"]["code"] == policy.INVALID_REQUEST
    # tamper preserving size and mtime
    snap = next(s for s in list_snapshots(snapshot_directory(AppConfig())) if s.snapshot_id == snapshot_id)
    st = os.stat(snap.db_path)
    os.chmod(snap.db_path, 0o600)
    with open(snap.db_path, "r+b") as f:
        f.seek(st.st_size - 1)
        last = f.read(1)
        f.seek(st.st_size - 1)
        f.write(bytes([last[0] ^ 0xFF]))
    os.utime(snap.db_path, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.chmod(snap.db_path, 0o400)
    assert cheap_integrity(snap) is None, "the per-query metadata check cannot see a same-size same-mtime tamper (by design)"
    env = _json(["traces", "--json", "--snapshot-verify", snapshot_id])
    assert env["error"]["code"] == policy.SNAPSHOT_CORRUPT and env["error"]["snapshot_id"] == snapshot_id, env
    # verification is per id: the other snapshot still verifies
    assert _json(["traces", "--json", "--snapshot-verify", other])["data"]["digest_verified"] is True


# ------------------------------------------------------------------ event contract: the adapter returns Kriya's serializer shape (08 review F-3)

def test_history_detail_returns_run_events_exactly_as_kriya_serializes_them():
    """Real RunEvent objects (kriya/workflow/run_events.py) written through TraceLogger.log_run, read back through
    acquisition + history.detail: the adapter must hand the UI the serializer's own keys (kind, attempt, source,
    authority, message, failure_type, operation, details, created_at) - not an invented event/at/payload shape."""
    from kriya.core.role_metrics import RoleRuntimeMetrics
    from kriya.core.trace import TraceLogger
    from kriya.workflow.prompt_composition import prompt_composition
    from kriya.workflow.run_events import EventAuthority, RunEvent

    events = [
        RunEvent(kind="context.known_target_package", attempt=1, source="attempt.run_attempt", authority=EventAuthority.ADVISORY,
                 message="Known-target context package built for the attempt-1 owner-contract replacement.",
                 details={"known_target_files": ["src/a.py"], "unit_count": 1, "tiers": [{"path": "src/a.py", "member_id": "A.run", "tier": "member_exact"}],
                          "omitted": [], "package_hash": "sha256:" + "ab" * 32, "member_hint_paths": ["src/a.py"]}, created_at=1759561200.25),
        RunEvent(kind="developer.prompt_composition", attempt=1, source="developer", authority=EventAuthority.ADVISORY,
                 message="Developer prompt composition (estimated per section; provider-reported total).",
                 details=prompt_composition("def run():\n    return 1\n", "skills", prompt_tokens_reported=4190,
                                            provider_metadata={"prompt_eval_ms": 1830, "load_ms": 12}, prefix_reuse={"prefix_shared_chars": 400, "prefix_break": "goal"}),
                 created_at=1759561201.5),
        RunEvent(kind="model.role_metrics", attempt=2, source="workflow", authority=EventAuthority.AUXILIARY,
                 message="per-role model metrics of this run (observations, not verification evidence)",
                 details={"rows": [RoleRuntimeMetrics("developer", "qwen2.5-coder:7b", "sha256:" + "cd" * 32, True, calls=3, latency_seconds=1.2345).to_dict()]},
                 created_at=1759561202.0),
    ]
    serialized = [e.to_dict() for e in events]
    TraceLogger(trace_db_path(AppConfig())).log_run(run_id="run-serializer", goal="serializer shape", duration_sec=1.0, attempts=2, status="SUCCESS",
                                                    files_modified=["src/a.py"], run_events=serialized)
    snapshot_id = _acquire()
    detail = _json(["traces", "--json", "--snapshot-id", snapshot_id, "--run-id", "run-serializer"])
    assert detail["error"] is None, detail
    got = detail["data"]["run_events"]
    assert got["availability"] == "recorded" and got["provenance"] == "runs.run_events"
    assert got["data"] == json.loads(json.dumps(serialized)), "the adapter must return the stored events verbatim"
    for event in got["data"]:
        assert set(event) == {"kind", "attempt", "source", "authority", "message", "failure_type", "operation", "details", "created_at"}
        assert isinstance(event["created_at"], float) and isinstance(event["kind"], str) and isinstance(event["details"], dict)
        assert event["authority"] in {"authoritative", "advisory", "auxiliary"}
    assert [e["kind"] for e in got["data"]] == ["context.known_target_package", "developer.prompt_composition", "model.role_metrics"]
    assert got["data"][2]["details"]["rows"][0]["model"] == "qwen2.5-coder:7b" and got["data"][1]["details"]["prompt_tokens_reported"] == 4190
