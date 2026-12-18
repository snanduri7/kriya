"""VERIFICATION-CONTRACT-003 slice 3: the operator's sealed external verification authority (owner decision D2,
containment-first only): manifest binding and refusals, the contained two-phase execution adapter (verdict protocol,
integrity, typed unavailability), closure as operator sufficiency (HUMAN_ACCEPTED, never 'verified'), VIOLATED on
FAIL, nothing on INDETERMINATE, and the negative controls the owner required (oracle changes after seal, authority
bound to another workspace/revision, acceptance command exits non-zero, external oracle unavailable).

The execution adapter is exercised with a scripted validator double: it records exactly which argv, network authority,
acquisition flag and cache the adapter asked the production containment boundary to run, and returns scripted results.
No container is started here; the real-container path is the live cohort's.
"""
import hashlib
import json
import os
import subprocess

import pytest
from _dependency_scope import null_dependency_scope

from kriya.config.config import AutonomyConfig
from kriya.tools.containment import ContainmentSetupError, NetworkAuthority
from kriya.workflow import authority_bundle as ab
from kriya.workflow.contract_compilation import CLOSER_EXTERNAL_ACCEPTANCE, compile_verification_contract
from kriya.workflow.obligations import ObligationLedger
from kriya.workflow.requirements import (
    API_PRESERVATION,
    BEHAVIOR,
    RequirementOutcome,
    derive_requirements,
    record_requirement_verdicts,
    requirement_evidence,
    requirement_outcomes,
    seed_requirement_obligations,
    statement_origins,
)

GOAL = "TTLCache keeps entries alive one tick too long at the expiry boundary.\nDo not change the public API.\n"


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def _workspace(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "cache.py").write_text("def expire():\n    return []\n")
    (root / "pyproject.toml").write_text("[project]\nname='cache'\nversion='0'\n")
    _git(root, "init", "-q")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "base")
    return root, _git(root, "rev-parse", "HEAD")


def _bundle_dir(tmp_path, reqs, base, goal=GOAL, **overrides):
    bundle = tmp_path / "authority"
    (bundle / "oracle").mkdir(parents=True)
    (bundle / "oracle" / "verify.sh").write_text("#!/bin/sh\nexit 0\n")
    (bundle / "hidden").mkdir()
    (bundle / "hidden" / "test_hidden.py").write_text("def test_x():\n    assert True\n")
    manifest = ab.authority_template(
        str(bundle), reqs, goal, base_revision=base, language="python", build_tool="pip",
        verify=["sh", "oracle/verify.sh"], prepare=["sh", "oracle/verify.sh"],
        covers=[("REQ-1", BEHAVIOR, "GENERAL", "the hidden test asserts the expiry boundary")],
        authority_id="t1-oracle", original_oracle={"digest": "orig" * 16, "files": ["accept.sh"]})
    manifest.update(overrides)
    (bundle / "manifest.json").write_text(json.dumps(manifest, indent=1))
    return bundle


def _load(tmp_path, bundle, reqs, base, workspace, language="python", goal=GOAL):
    return ab.load_authority_bundle(str(bundle / "manifest.json"), reqs, goal, state_root=str(tmp_path / "state"),
                                    workspace=str(workspace), base_revision=base, project_language=language)


# ---------------------------------------------------------------- binding
def test_01_a_valid_bundle_binds_and_is_stored_content_addressed_outside_the_workspace(tmp_path):
    ws, base = _workspace(tmp_path)
    reqs = derive_requirements(GOAL)
    bundle = _load(tmp_path, _bundle_dir(tmp_path, reqs, base), reqs, base, ws)
    assert bundle.authority_id == "t1-oracle" and bundle.covers["REQ-1"][0].accepted_strength == "GENERAL"
    assert bundle.coverage_entry("REQ-1", BEHAVIOR).claim == BEHAVIOR and bundle.coverage_entry("REQ-1", API_PRESERVATION) is None
    assert os.path.isfile(os.path.join(bundle.stored_dir, "manifest.json"))
    assert os.path.isfile(os.path.join(bundle.stored_dir, "assets", "hidden", "test_hidden.py"))
    assert bundle.stored_dir.startswith(str(tmp_path / "state")) and bundle.digest == hashlib.sha256(
        (tmp_path / "authority" / "manifest.json").read_bytes()).hexdigest()
    authority = bundle.authority()
    assert authority.kind == "external_acceptance_command" and authority.visibility == "hidden"
    assert authority.covers("REQ-1", BEHAVIOR, "GENERAL") and not authority.covers("REQ-2", API_PRESERVATION, None)
    assert authority.provenance["original_oracle"]["digest"] == "orig" * 16
    # the contract binds the covered requirement to the external closer; the API constraint has its own predicate
    contract = compile_verification_contract(reqs, origins=statement_origins(GOAL), test_files=[],
                                             external_authorities=[authority], project_language="python")
    assert contract.entry("REQ-1").closers == [CLOSER_EXTERNAL_ACCEPTANCE] and contract.refusal() is None
    assert contract.digest != compile_verification_contract(reqs, origins=statement_origins(GOAL), test_files=[],
                                                            project_language="python").digest


@pytest.mark.parametrize("mutate, code", [
    ("inside_workspace", ab.AUTHORITY_INVALID),
    ({"goal_sha256": "0" * 64}, ab.AUTHORITY_GOAL_MISMATCH),
    ({"requirement_set_sha256": "0" * 64}, ab.AUTHORITY_REQUIREMENT_SET_MISMATCH),
    ({"base_revision": "0" * 40}, ab.AUTHORITY_BASE_MISMATCH),
    ("other_language", ab.AUTHORITY_TOOLCHAIN_MISMATCH),
    ("tampered_asset", ab.AUTHORITY_INVALID),
    ({"timeout_seconds": 0}, ab.AUTHORITY_INVALID),
    ({"timeout_seconds": 99999}, ab.AUTHORITY_INVALID),
    ({"verify": ["/bin/sh", "oracle/verify.sh"]}, ab.AUTHORITY_INVALID),
    ({"verify": ["sh", "../escape.sh"]}, ab.AUTHORITY_INVALID),
    ({"visibility": "developer"}, ab.AUTHORITY_INVALID),
    ("cover_wrong_text", ab.AUTHORITY_INVALID),
    ("cover_unknown_requirement", ab.AUTHORITY_INVALID),
    ("cover_not_sufficient", ab.AUTHORITY_INVALID),
    ("cover_bad_strength", ab.AUTHORITY_INVALID),
    ("extra_field", ab.AUTHORITY_INVALID),
])
def test_02_every_binding_mismatch_is_a_typed_refusal(tmp_path, mutate, code):
    ws, base = _workspace(tmp_path)
    reqs = derive_requirements(GOAL)
    overrides = mutate if isinstance(mutate, dict) else {}
    bundle_dir = _bundle_dir(tmp_path, reqs, base, **overrides)
    manifest = json.loads((bundle_dir / "manifest.json").read_text())
    language = "python"
    workspace = ws
    if mutate == "inside_workspace":
        inside = ws / "authority"
        inside.mkdir()
        (inside / "manifest.json").write_text(json.dumps(manifest))
        bundle_dir = inside
    elif mutate == "other_language":
        language = "java"
    elif mutate == "tampered_asset":
        (bundle_dir / "oracle" / "verify.sh").write_text("#!/bin/sh\nexit 1\n")
    elif mutate == "cover_wrong_text":
        manifest["covers"][0]["requirement_text_sha256"] = "1" * 64
    elif mutate == "cover_unknown_requirement":
        manifest["covers"][0]["requirement_id"] = "REQ-9"
    elif mutate == "cover_not_sufficient":
        manifest["covers"][0]["accept_as_sufficient"] = False
    elif mutate == "cover_bad_strength":
        manifest["covers"][0]["accepted_strength"] = "ALL"
    elif mutate == "extra_field":
        manifest["extra"] = 1
    if mutate != "inside_workspace":
        (bundle_dir / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ab.AuthorityBundleError) as refused:
        _load(tmp_path, bundle_dir, reqs, base, workspace, language=language)
    assert refused.value.reason_code == code


def test_03_a_bundle_bound_to_another_workspace_revision_is_refused(tmp_path):
    """Owner negative test: operator authority bound to another workspace/revision -> refused."""
    ws, base = _workspace(tmp_path)
    reqs = derive_requirements(GOAL)
    bundle_dir = _bundle_dir(tmp_path, reqs, base)
    (ws / "cache.py").write_text("def expire():\n    return [1]\n")
    _git(ws, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-am", "moved")
    moved = _git(ws, "rev-parse", "HEAD")
    with pytest.raises(ab.AuthorityBundleError) as refused:
        _load(tmp_path, bundle_dir, reqs, moved, ws)
    assert refused.value.reason_code == ab.AUTHORITY_BASE_MISMATCH


# ---------------------------------------------------------------- execution adapter (scripted containment boundary)
class _Validator:
    """Records what the adapter asks the production boundary to run; answers from a script."""

    def __init__(self, root, script, raise_setup=False):
        self.workspace_path = root
        self.autonomy_cfg = AutonomyConfig()      # S7: the packaged defaults ARE the mandate; there is no host variant to construct
        self.calls = []
        self.script = list(script)
        self.raise_setup = raise_setup
        self.tree_binding = None

    dependency_cache_scope = null_dependency_scope

    def _dependency_cache_dir(self, tool):
        return f"/cache/{tool}"

    def _run_cmd_with_timeout(self, cmd, cwd, timeout=300, stdin_payload=None, network=NetworkAuthority.DENIED,
                              dependency_cache_path=None, dependency_cache_writable=False, acquisition=False,
                              workspace_path=None):
        if self.raise_setup:
            raise ContainmentSetupError("no backend")
        self.calls.append({"cmd": list(cmd), "cwd": cwd, "timeout": timeout, "network": network,
                           "cache": dependency_cache_path, "writable": dependency_cache_writable,
                           "acquisition": acquisition, "workspace": workspace_path})
        action = self.script.pop(0)
        if callable(action):
            return action(cwd)
        return action


def _ok(cwd):
    return {"returncode": 0, "stdout": "ok", "stderr": "", "timeout": False}


def _fail(cwd):
    return {"returncode": 1, "stdout": "ACCEPT_EXIT=1", "stderr": "", "timeout": False}


def _loaded(tmp_path, **overrides):
    ws, base = _workspace(tmp_path)
    reqs = derive_requirements(GOAL)
    bundle = _load(tmp_path, _bundle_dir(tmp_path, reqs, base, **overrides), reqs, base, ws)
    return ws, reqs, bundle


def test_04_two_phase_execution_goes_through_the_containment_boundary_with_the_right_authority(tmp_path):
    ws, reqs, bundle = _loaded(tmp_path)
    recorder = {}

    def factory(root):
        recorder["validator"] = _Validator(root, [_ok, _ok])
        return recorder["validator"]

    run = ab.run_authority_bundle(bundle, str(ws), state_root=str(tmp_path / "state"), validator_factory=factory)
    assert run.verdict == ab.VERDICT_PASS and run.reason_code == ab.AUTHORITY_PASSED
    prepare, verify = recorder["validator"].calls
    assert prepare["network"] is NetworkAuthority.DEPENDENCY_REGISTRY_ONLY and prepare["acquisition"] is True
    assert verify["network"] is NetworkAuthority.DENIED and verify["acquisition"] is False
    assert verify["cmd"] == ["sh", os.path.join(".kriya", "authority", "oracle", "verify.sh")]
    assert prepare["cache"] is None and verify["cache"] is None  # pip: no managed cache mount
    assert verify["timeout"] == 900 and verify["workspace"] == verify["cwd"]
    # the run happened on a Kriya-owned copy under the state root, never in the workspace, and was cleaned up
    assert verify["cwd"].startswith(str(tmp_path / "state")) and not os.path.exists(verify["cwd"])
    assert not (ws / ".kriya").exists()
    assert run.evidence()["verify"]["returncode"] == 0


def test_05_verdict_protocol_and_integrity(tmp_path):
    ws, reqs, bundle = _loaded(tmp_path)
    state = str(tmp_path / "state")
    # FAIL: exit 1
    run = ab.run_authority_bundle(bundle, str(ws), state_root=state, validator_factory=lambda r: _Validator(r, [_ok, _fail]))
    assert run.verdict == ab.VERDICT_FAIL and run.reason_code == ab.AUTHORITY_FAILED
    # any other exit: INDETERMINATE, never PASS
    run = ab.run_authority_bundle(bundle, str(ws), state_root=state, validator_factory=lambda r: _Validator(
        r, [_ok, lambda c: {"returncode": 2, "stdout": "INSTALL_FAILED", "stderr": "", "timeout": False}]))
    assert run.verdict == ab.VERDICT_INDETERMINATE and run.reason_code == ab.AUTHORITY_INDETERMINATE
    # timeout
    run = ab.run_authority_bundle(bundle, str(ws), state_root=state, validator_factory=lambda r: _Validator(
        r, [_ok, lambda c: {"returncode": 0, "stdout": "", "stderr": "", "timeout": True}]))
    assert run.verdict == ab.VERDICT_INDETERMINATE and run.reason_code == ab.AUTHORITY_TIMEOUT
    # a failed prepare is an environment outcome, verify never runs
    recorder = {}

    def factory(root):
        recorder["v"] = _Validator(root, [_fail, _ok])
        return recorder["v"]
    run = ab.run_authority_bundle(bundle, str(ws), state_root=state, validator_factory=factory)
    assert run.reason_code == ab.AUTHORITY_PREPARE_FAILED and len(recorder["v"].calls) == 1

    # verdict.json must agree with the exit code
    def writes_verdict(verdict):
        def action(cwd):
            with open(os.path.join(cwd, ".kriya", "authority", ab.VERDICT_FILE), "w") as handle:
                json.dump({"verdict": verdict}, handle)
            return _ok(cwd)
        return action
    run = ab.run_authority_bundle(bundle, str(ws), state_root=state, validator_factory=lambda r: _Validator(r, [_ok, writes_verdict("PASS")]))
    assert run.verdict == ab.VERDICT_PASS and run.verdict_file == {"verdict": "PASS"}
    run = ab.run_authority_bundle(bundle, str(ws), state_root=state, validator_factory=lambda r: _Validator(r, [_ok, writes_verdict("FAIL")]))
    assert run.verdict == ab.VERDICT_INDETERMINATE and run.reason_code == ab.AUTHORITY_VERDICT_INCONSISTENT

    # an asset changed during the run (the oracle changed after seal): INDETERMINATE, never PASS
    def tampers(cwd):
        target = os.path.join(cwd, ".kriya", "authority", "oracle", "verify.sh")
        os.chmod(target, 0o644)
        with open(target, "w") as handle:
            handle.write("#!/bin/sh\nexit 0\n# changed\n")
        return _ok(cwd)
    run = ab.run_authority_bundle(bundle, str(ws), state_root=state, validator_factory=lambda r: _Validator(r, [_ok, tampers]))
    assert run.verdict == ab.VERDICT_INDETERMINATE and run.reason_code == ab.AUTHORITY_ASSETS_CHANGED

    # the candidate changed while the authority ran
    def mutates(cwd):
        with open(os.path.join(cwd, "cache.py"), "a") as handle:
            handle.write("# mutated\n")
        return _ok(cwd)
    run = ab.run_authority_bundle(bundle, str(ws), state_root=state, validator_factory=lambda r: _Validator(r, [_ok, mutates]))
    assert run.reason_code == ab.AUTHORITY_CANDIDATE_CHANGED_DURING_RUN and run.verdict == ab.VERDICT_INDETERMINATE


def test_06_typed_when_containment_is_unavailable(tmp_path):
    """S7: the 'validator is not contained' half is gone with the host opt-out (a host validator cannot be constructed: explicit false is a config refusal, and the owner is
    unconditional - tests/test_s7_secure_default_contract.py). What remains is the typed 'unavailable' outcome: a validator that cannot establish containment runs nothing."""
    ws, reqs, bundle = _loaded(tmp_path)
    state = str(tmp_path / "state")
    run = ab.run_authority_bundle(bundle, str(ws), state_root=state,
                                  validator_factory=lambda r: _Validator(r, [_ok, _ok], raise_setup=True))
    assert run.reason_code == ab.AUTHORITY_EXECUTION_UNAVAILABLE and run.verdict == ab.VERDICT_INDETERMINATE

    def refuses(root):
        raise ContainmentSetupError("toolchain mismatch")
    assert ab.run_authority_bundle(bundle, str(ws), state_root=state, validator_factory=refuses).reason_code == ab.AUTHORITY_EXECUTION_UNAVAILABLE


def test_07_maven_and_gradle_bundles_mount_the_managed_cache(tmp_path):
    ws, base = _workspace(tmp_path)
    (ws / "pom.xml").write_text("<project/>")
    _git(ws, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    _git(ws, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "pom")
    base = _git(ws, "rev-parse", "HEAD")
    reqs = derive_requirements(GOAL)
    bundle_dir = _bundle_dir(tmp_path, reqs, base, toolchain={"language": "java", "build_tool": "maven"})
    bundle = _load(tmp_path, bundle_dir, reqs, base, ws, language="java")
    recorder = {}

    def factory(root):
        recorder["v"] = _Validator(root, [_ok, _ok])
        return recorder["v"]
    assert ab.run_authority_bundle(bundle, str(ws), state_root=str(tmp_path / "state"), validator_factory=factory).verdict == "PASS"
    prepare, verify = recorder["v"].calls
    assert prepare["cache"] == "/cache/maven" and prepare["writable"] is True
    # GRADLE-VERIFY-PHASE-CACHE-READONLY-001 (BACKEND-FINAL-CLOSURE-005): the verify phase mounts the managed cache
    # exactly as the gates' own offline runs do - writable, network denied - because the Gradle wrapper writes its
    # distribution lock file into the Gradle user home before any task runs (measured on the T3 baseline: every
    # ./gradlew died with "gradle-8.10.1-bin.zip.lck (Read-only file system)" and no verdict was produced).
    assert verify["cache"] == "/cache/maven" and verify["writable"] is True
    assert verify["network"] is NetworkAuthority.DENIED and verify["acquisition"] is False
    # a bundle without a managed cache (pip) mounts none and asks for nothing writable
    pip_dir = _bundle_dir(tmp_path / "pip", reqs, base, toolchain={"language": "java", "build_tool": "none"})
    pip_bundle = _load(tmp_path / "pip", pip_dir, reqs, base, ws, language="java")
    assert ab.run_authority_bundle(pip_bundle, str(ws), state_root=str(tmp_path / "state2"), validator_factory=factory).verdict == "PASS"
    _prepare2, verify2 = recorder["v"].calls
    assert verify2["cache"] is None and verify2["writable"] is False


# ---------------------------------------------------------------- closure: operator sufficiency, never a proof
def _ledger(reqs, candidate="cand"):
    ledger = ObligationLedger()
    seed_requirement_obligations(ledger, reqs)
    record_requirement_verdicts(ledger, reqs, {r.id: (RequirementOutcome.UNVERIFIED, "x") for r in reqs.requirements},
                                revision=1, evidence_fingerprint=candidate, source="test")
    return ledger


def _contract(reqs, bundle):
    return compile_verification_contract(reqs, origins=statement_origins(GOAL), test_files=[],
                                         external_authorities=[bundle.authority()], project_language="python")


@pytest.mark.parametrize("verdict, outcome", [(ab.VERDICT_PASS, RequirementOutcome.HUMAN_ACCEPTED),
                                              (ab.VERDICT_FAIL, RequirementOutcome.VIOLATED),
                                              (ab.VERDICT_INDETERMINATE, RequirementOutcome.UNVERIFIED)])
def test_08_closure_outcomes(tmp_path, verdict, outcome):
    ws, reqs, bundle = _loaded(tmp_path)
    contract = _contract(reqs, bundle)
    ledger = _ledger(reqs)
    run = ab.AuthorityRun(verdict=verdict, reason_code="x", reason="scripted")
    [entry] = ab.close_requirements_with_authority_bundle(ledger, reqs, bundle, contract, execute=lambda: run,
                                                          source="t", revision=1)
    assert entry["requirement"] == "REQ-1" and entry["authority_digest"] == bundle.digest
    assert requirement_outcomes(ledger, reqs)["REQ-1"] is outcome
    assert entry["closed"] is (outcome is RequirementOutcome.HUMAN_ACCEPTED)
    if outcome is RequirementOutcome.HUMAN_ACCEPTED:
        evidence = requirement_evidence(ledger, reqs)["REQ-1"]
        assert evidence["claims"][BEHAVIOR]["method"] == "external_acceptance_command"
        assert evidence["claims"][BEHAVIOR]["approval"]["requirement_id"] == "REQ-1"
    # REQ-2 (the API constraint) is never touched by the bundle
    assert requirement_outcomes(ledger, reqs)["REQ-2"] is RequirementOutcome.UNVERIFIED


def test_09_the_run_executes_once_and_only_when_a_bound_requirement_is_open(tmp_path):
    ws, reqs, bundle = _loaded(tmp_path)
    contract = _contract(reqs, bundle)
    ledger = _ledger(reqs)
    calls = []

    def execute():
        calls.append(1)
        return ab.AuthorityRun(verdict=ab.VERDICT_PASS, reason_code="x")
    ab.close_requirements_with_authority_bundle(ledger, reqs, bundle, contract, execute=execute, source="t", revision=1)
    ab.close_requirements_with_authority_bundle(ledger, reqs, bundle, contract, execute=execute, source="t", revision=1)
    assert calls == [1]  # closed: no second run
    # a contract that binds another bundle digest never consumes this one's run
    other = compile_verification_contract(reqs, origins=statement_origins(GOAL), test_files=[], project_language="python")
    assert ab.close_requirements_with_authority_bundle(_ledger(reqs), reqs, bundle, other, execute=execute, source="t", revision=1) == []
    assert calls == [1]


def test_10_a_pass_recorded_for_other_words_never_closes(tmp_path):
    """Read-time binding (like B3): a record whose coverage text differs from the requirement's words is ignored."""
    ws, reqs, bundle = _loaded(tmp_path)
    contract = _contract(reqs, bundle)
    ledger = _ledger(reqs)
    ab.close_requirements_with_authority_bundle(ledger, reqs, bundle, contract,
                                                execute=lambda: ab.AuthorityRun(verdict=ab.VERDICT_PASS, reason_code="x"),
                                                source="t", revision=1)
    assert requirement_outcomes(ledger, reqs)["REQ-1"] is RequirementOutcome.HUMAN_ACCEPTED
    altered = derive_requirements(GOAL.replace("one tick", "two ticks"))
    assert requirement_outcomes(ledger, altered)["REQ-1"] is RequirementOutcome.UNVERIFIED


# ---------------------------------------------------------------- mutation survivors of the first campaign (killed here)
def test_11_a_contract_bound_to_another_bundle_never_consumes_this_bundles_run(tmp_path):
    """m10: the closure keys on the contract's own bundle digest; another bundle's binding is never served."""
    ws, reqs, bundle = _loaded(tmp_path)
    other = ab.ExternalAuthority("external_acceptance_command", "f" * 64,
                                 {"REQ-1": {BEHAVIOR: {"accepted_strength": "GENERAL"}}})
    contract = compile_verification_contract(reqs, origins=statement_origins(GOAL), test_files=[],
                                             external_authorities=[other], project_language="python")
    assert contract.entry("REQ-1").closers == [CLOSER_EXTERNAL_ACCEPTANCE]
    ledger = _ledger(reqs)
    calls = []

    def execute():
        calls.append(1)
        return ab.AuthorityRun(verdict=ab.VERDICT_PASS, reason_code="x")
    assert ab.close_requirements_with_authority_bundle(ledger, reqs, bundle, contract, execute=execute, source="t", revision=1) == []
    assert calls == [] and requirement_outcomes(ledger, reqs)["REQ-1"] is RequirementOutcome.UNVERIFIED


def test_12_an_external_pass_on_one_claim_never_closes_a_compound_statement(tmp_path):
    """m14: the record carries the contract's required claims; the API claim must close on its own."""
    goal = "Do not change the public API; keep the behaviour of all other cache classes unchanged.\n"
    ws, base = _workspace(tmp_path)
    reqs = derive_requirements(goal)
    bundle_dir = _bundle_dir(tmp_path, reqs, base, goal=goal)
    manifest = json.loads((bundle_dir / "manifest.json").read_text())
    manifest["covers"][0]["requirement_text_sha256"] = hashlib.sha256(reqs.get("REQ-1").text.encode()).hexdigest()
    (bundle_dir / "manifest.json").write_text(json.dumps(manifest))
    bundle = _load(tmp_path, bundle_dir, reqs, base, ws, goal=goal)
    contract = compile_verification_contract(reqs, origins=statement_origins(goal), test_files=[],
                                             external_authorities=[bundle.authority()], project_language="python")
    entry = contract.entry("REQ-1")
    assert set(entry.required_claims) == {API_PRESERVATION, BEHAVIOR} and contract.refusal() is None
    ledger = _ledger(reqs)
    ab.close_requirements_with_authority_bundle(ledger, reqs, bundle, contract,
                                                execute=lambda: ab.AuthorityRun(verdict=ab.VERDICT_PASS, reason_code="x"),
                                                source="t", revision=1)
    assert requirement_outcomes(ledger, reqs)["REQ-1"] is RequirementOutcome.UNVERIFIED  # the API claim is still open
    from kriya.workflow import api_preservation as api
    api.close_api_preservation_requirements(ledger, reqs, contract_claims=contract.required_claims_by_requirement(),
                                            comparison=api.ApiComparison(True, None, (), (), ()), source="t", revision=1)
    assert requirement_outcomes(ledger, reqs)["REQ-1"] is RequirementOutcome.HUMAN_ACCEPTED


def test_a_verify_that_never_started_is_never_a_verdict_whatever_status_it_answered(tmp_path):
    """FINITE-START-FACT-UNCONSUMED-001: status 1 means FAIL only from a verifier that ran. The same status from a verify the backend reports as never started
    (exit status 1 and 0 here, deliberately the two statuses the protocol reads as a verdict) is an environment outcome and closes nothing."""
    ws, reqs, bundle = _loaded(tmp_path)
    state = str(tmp_path / "state")
    for status in (1, 0):
        run = ab.run_authority_bundle(bundle, str(ws), state_root=state, validator_factory=lambda r, s=status: _Validator(
            r, [_ok, lambda c, s=s: {"returncode": s, "stdout": "", "stderr": "never started", "timeout": False, "target_started": False}]))
        assert run.verdict != ab.VERDICT_FAIL and run.verdict != ab.VERDICT_PASS, status
        assert run.reason_code == ab.AUTHORITY_EXECUTION_UNAVAILABLE, status
    # the control: the same status from a verifier that DID start keeps its protocol meaning
    run = ab.run_authority_bundle(bundle, str(ws), state_root=state, validator_factory=lambda r: _Validator(r, [_ok, _fail]))
    assert run.verdict == ab.VERDICT_FAIL


# ---------------------------------------------------------------- SEC-009 selection: the approved configuration section
def _load_expecting(tmp_path, manifest, reqs, base, workspace, expected):
    return ab.load_authority_bundle(str(manifest), reqs, GOAL, state_root=str(tmp_path / "state"), workspace=str(workspace),
                                    base_revision=base, project_language="python", expected_sha256=expected)


def test_13_an_expected_manifest_digest_must_be_the_digest_of_the_exact_bytes(tmp_path):
    ws, base = _workspace(tmp_path)
    reqs = derive_requirements(GOAL)
    manifest = _bundle_dir(tmp_path, reqs, base) / "manifest.json"
    approved = hashlib.sha256(manifest.read_bytes()).hexdigest()
    assert _load_expecting(tmp_path, manifest, reqs, base, ws, approved).digest == approved
    with pytest.raises(ab.AuthorityBundleError) as refused:
        _load_expecting(tmp_path, manifest, reqs, base, ws, "0" * 64)
    assert refused.value.reason_code == ab.AUTHORITY_DIGEST_MISMATCH, refused.value
    # the same manifest with one byte more is still valid JSON for the same goal - and no longer what was approved
    manifest.write_bytes(manifest.read_bytes() + b"\n")
    changed = hashlib.sha256(manifest.read_bytes()).hexdigest()
    assert changed != approved
    with pytest.raises(ab.AuthorityBundleError) as refused:
        _load_expecting(tmp_path, manifest, reqs, base, ws, approved)
    assert refused.value.reason_code == ab.AUTHORITY_DIGEST_MISMATCH, refused.value
    assert not os.path.exists(tmp_path / "state" / ab.AUTHORITY_STORE_DIR / changed)  # a refused manifest is never stored
    # the digest is checked before the bytes are interpreted
    manifest.write_bytes(b"not json")
    with pytest.raises(ab.AuthorityBundleError) as refused:
        _load_expecting(tmp_path, manifest, reqs, base, ws, approved)
    assert refused.value.reason_code == ab.AUTHORITY_DIGEST_MISMATCH, refused.value
    with pytest.raises(ab.AuthorityBundleError) as refused:
        _load_expecting(tmp_path, manifest, reqs, base, ws, None)  # no expected digest (the command-line source): the old typed refusal
    assert refused.value.reason_code == ab.AUTHORITY_INVALID, refused.value


def test_14_the_authority_has_one_source_the_configuration_or_the_command_line_never_both():
    from kriya.cli import VERIFICATION_AUTHORITY_SOURCE_CONFLICT, _verification_authority_selection
    from kriya.config.config import AppConfig

    plain = AppConfig()
    assert plain.verification_authority is None
    assert _verification_authority_selection(plain, None) is None
    assert _verification_authority_selection(plain, "/cli/manifest.json") == ("/cli/manifest.json", None)
    configured = AppConfig(verification_authority={"manifest": "/operator/manifest.json", "sha256": "a" * 64})
    assert _verification_authority_selection(configured, None) == ("/operator/manifest.json", "a" * 64)
    for cli_path in ("/cli/manifest.json", "/operator/manifest.json"):  # the same file named twice is still two sources
        with pytest.raises(ab.AuthorityBundleError) as refused:
            _verification_authority_selection(configured, cli_path)
        assert refused.value.reason_code == VERIFICATION_AUTHORITY_SOURCE_CONFLICT, refused.value


def _generate(args):
    from click.testing import CliRunner

    from kriya.cli import main

    result = CliRunner().invoke(main, ["generate", GOAL, "--json", *args])
    return result.exit_code, result.output + (getattr(result, "stderr", "") if getattr(result, "stderr_bytes", None) else "")


def test_15_generate_binds_the_approved_configuration_authority_and_refuses_before_any_run(tmp_path, monkeypatch):
    """The command path: unapproved -> SEC-009 refuses the load; approved with a digest that is not the manifest's -> typed refusal at the
    binding; approved and matching -> the ONE binder is called with the configured path and digest; with --verification-authority too ->
    the source conflict. Every case ends before a run exists (the binder is stopped where it would bind)."""
    import yaml

    import kriya.cli as cli
    from kriya.config.authority_approval import grant_local_approval
    from kriya.config.config import resolve_config_state

    ws, base = _workspace(tmp_path)
    reqs = derive_requirements(GOAL)
    manifest = _bundle_dir(tmp_path, reqs, base) / "manifest.json"
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    monkeypatch.delenv("KRIYA_TRUST_FILE", raising=False)
    monkeypatch.chdir(ws)

    def select(sha256):
        (ws / "kriya.yaml").write_text(yaml.safe_dump({"verification_authority": {"manifest": str(manifest), "sha256": sha256}}))
        return resolve_config_state(None)

    def approve(state):
        grant_local_approval(state.violations, state.config_dict, state.workspace_root)

    state = select("0" * 64)
    assert [v.field_path for v in state.violations] == ["verification_authority.manifest", "verification_authority.sha256"]
    code, out = _generate([])
    assert code == 1 and "verification_authority.manifest" in out and "AUTHORITY_DIGEST_MISMATCH" not in out, out  # unapproved: the load refuses

    approve(state)
    code, out = _generate([])
    assert code == 1 and "AUTHORITY_DIGEST_MISMATCH" in out, out  # approved, but the approved digest is not the manifest's

    state = select(digest)
    code, out = _generate([])
    assert code == 1 and "verification_authority.sha256" in out and "AUTHORITY_DIGEST_MISMATCH" not in out, out  # a changed value is unapproved again
    approve(state)

    bound = []

    def stop_at_the_binder(cfg, authority_path, requirement_goal, workspace, contract=None, *, expected_sha256=None, clarifications=()):
        assert tuple(clarifications) == ()   # no goal-clarification answers on this run (GOAL-CLARIFICATION-001)
        bound.append((authority_path, expected_sha256, requirement_goal.strip(), os.path.realpath(workspace)))
        raise ab.AuthorityBundleError("TEST_STOP_AT_BINDER", "stopped where the bundle would bind")

    monkeypatch.setattr(cli, "_bind_verification_authority", stop_at_the_binder)
    code, out = _generate([])
    assert code == 1 and "TEST_STOP_AT_BINDER" in out, out
    assert bound == [(str(manifest), digest, GOAL.strip(), os.path.realpath(ws))], bound

    code, out = _generate(["--verification-authority", str(manifest)])
    assert code == 1 and "VERIFICATION_AUTHORITY_SOURCE_CONFLICT" in out, out
    assert len(bound) == 1, bound  # the conflict is refused before anything binds


def test_15b_the_desktop_approval_of_the_section_is_what_generate_binds(tmp_path, monkeypatch):
    """Priority 2 (decision 12.13): the desktop's in-app approval (KUP configuration.approval_status -> configuration.approve by the reviewed
    fingerprint, the path approveConfiguration takes) of a kriya.yaml carrying verification_authority is the approval generate needs: before it
    the load refuses on the section's two fields; after it the ONE binder receives the configured manifest and digest. A changed digest is a
    stale review (nothing written) and an unapproved load again."""
    import yaml

    import kriya.cli as cli
    from kriya.config import AppConfig
    from kriya.kup import policy
    from kriya.kup.cli_ops import run_kup_operation

    ws, base = _workspace(tmp_path)
    reqs = derive_requirements(GOAL)
    manifest = _bundle_dir(tmp_path, reqs, base) / "manifest.json"
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    monkeypatch.setenv("KRIYA_AUTHORITY_HOME", str(tmp_path / "_authority_home"))
    monkeypatch.delenv("KRIYA_TRUST_FILE", raising=False)
    monkeypatch.chdir(ws)
    (ws / "kriya.yaml").write_text(yaml.safe_dump({"verification_authority": {"manifest": str(manifest), "sha256": digest}}))

    def kup(operation, **fields):
        return run_kup_operation(AppConfig(), {"operation": operation, "workspace": str(ws), **fields})

    code, out = _generate([])
    assert code == 1 and "verification_authority.manifest" in out and "verification_authority.sha256" in out, out   # unapproved: refused
    status = kup("configuration.approval_status")["data"]
    assert status["status"] == "required" and status["can_approve"] is True, status
    assert {f["field"] if isinstance(f, dict) else f for f in status["protected_fields"]} >= {
        "verification_authority.manifest", "verification_authority.sha256"}, status
    approved = kup("configuration.approve", fingerprint=status["fingerprint"])
    assert approved.get("error") is None, approved
    assert kup("configuration.approval_status")["data"]["status"] == "approved"

    bound = []

    def stop_at_the_binder(cfg, authority_path, requirement_goal, workspace, contract=None, *, expected_sha256=None, clarifications=()):
        bound.append((authority_path, expected_sha256, os.path.realpath(workspace)))
        raise ab.AuthorityBundleError("TEST_STOP_AT_BINDER", "stopped where the bundle would bind")

    monkeypatch.setattr(cli, "_bind_verification_authority", stop_at_the_binder)
    code, out = _generate([])
    assert code == 1 and "TEST_STOP_AT_BINDER" in out, out
    assert bound == [(str(manifest), digest, os.path.realpath(ws))], bound

    # negative control: the reviewed fingerprint no longer names the configuration once the digest changes - nothing is approved, and the load refuses
    (ws / "kriya.yaml").write_text(yaml.safe_dump({"verification_authority": {"manifest": str(manifest), "sha256": "0" * 64}}))
    stale = kup("configuration.approve", fingerprint=status["fingerprint"])
    assert stale["error"]["code"] == policy.APPROVAL_STALE, stale
    code, out = _generate([])
    assert code == 1 and "verification_authority.sha256" in out and len(bound) == 1, out


# ---------------------------------------------------------------- TERMINAL-UNKNOWN-ORACLE-DISPATCH-001 (owner mandate 2026-11-25)
# B1 replay11 (2026-11-25, MEASURED): the terminal judge's answer carried no requirement_verdicts, every requirement was recorded
# UNKNOWN / MODEL_RETURNED_NO_VERDICT, the sealed-oracle closer dispatched only UNVERIFIED/PENDING, and the run stopped
# REQUIREMENTS_UNRESOLVED without running the oracle. REPLAY11_TERMINAL_ANSWER is that answer's shape (call 12, likely_files cut).
REPLAY11_TERMINAL_ANSWER = {"compliant": True, "reasoning": "SYNTHETIC replay judge (judgment not tested).",
                            "missing_requirements": [], "likely_files": ["cache.py"]}


def _terminal_ledger(reqs, answer=REPLAY11_TERMINAL_ANSWER, candidate="cand"):
    from kriya.workflow.requirements import verifier_result_verdicts

    ledger = ObligationLedger()
    seed_requirement_obligations(ledger, reqs)
    verdicts, _findings, missing_reason, missing_detail = verifier_result_verdicts(answer, reqs)
    record_requirement_verdicts(ledger, reqs, verdicts, revision="terminal", evidence_fingerprint=candidate,
                                source="workflow_controller.terminal_requirements",
                                missing_reason=missing_reason, missing_detail=missing_detail)
    return ledger


def _counting(verdict):
    calls = []

    def execute():
        calls.append(1)
        return ab.AuthorityRun(verdict=verdict, reason_code="x", reason="scripted")
    return calls, execute


@pytest.mark.parametrize("verdict, outcome, blocks", [
    (ab.VERDICT_PASS, RequirementOutcome.HUMAN_ACCEPTED, False),
    (ab.VERDICT_FAIL, RequirementOutcome.VIOLATED, True),
    (ab.VERDICT_INDETERMINATE, RequirementOutcome.UNKNOWN, True),     # the oracle gave no verdict either: still blocking
])
def test_replay11_a_judge_no_verdict_never_suppresses_the_bound_oracle(tmp_path, verdict, outcome, blocks):
    from kriya.workflow.requirements import blocking_requirements

    _ws, reqs, bundle = _loaded(tmp_path)
    contract = _contract(reqs, bundle)
    ledger = _terminal_ledger(reqs)
    assert requirement_outcomes(ledger, reqs) == {"REQ-1": RequirementOutcome.UNKNOWN, "REQ-2": RequirementOutcome.UNKNOWN}
    calls, execute = _counting(verdict)
    [entry] = ab.close_requirements_with_authority_bundle(ledger, reqs, bundle, contract, execute=execute, source="t", revision=1)
    assert calls == [1] and entry["requirement"] == "REQ-1"
    after = requirement_outcomes(ledger, reqs)
    assert after["REQ-1"] is outcome and entry["closed"] is (outcome is RequirementOutcome.HUMAN_ACCEPTED)
    assert after["REQ-2"] is RequirementOutcome.UNKNOWN                # not bound to the oracle: untouched, still blocking
    blocking = {r.id for r, _ in blocking_requirements(ledger, reqs, unknown_policy="block", contract=contract)}
    assert ("REQ-1" in blocking) is blocks and "REQ-2" in blocking


@pytest.mark.parametrize("answer", [
    {"status": "unknown", "failure_reason_code": "VERIFIER_CALL_FAILED", "reasoning": "timeout"},
    {"status": "unknown", "failure_reason_code": "VERIFIER_REQUEST_REFUSED", "reasoning": "over budget"},
    {"status": "unknown", "failure_reason_code": "MALFORMED_VERIFIER_RESULT", "reasoning": "unreadable"},
    {"compliant": True, "requirement_verdicts": {"REQ-1": "satisfied"}},                      # not a list: malformed
    {"compliant": True, "requirement_verdicts": [{"id": "REQ-2", "verdict": "unverifiable"}]},   # REQ-1 omitted
], ids=["call_failed", "request_refused", "malformed_status", "malformed_list", "id_omitted"])
def test_every_typed_judge_no_verdict_dispatches_the_oracle(tmp_path, answer):
    _ws, reqs, bundle = _loaded(tmp_path)
    ledger = _terminal_ledger(reqs, answer)
    calls, execute = _counting(ab.VERDICT_PASS)
    ab.close_requirements_with_authority_bundle(ledger, reqs, bundle, _contract(reqs, bundle), execute=execute, source="t", revision=1)
    assert calls == [1] and requirement_outcomes(ledger, reqs)["REQ-1"] is RequirementOutcome.HUMAN_ACCEPTED


def test_an_unknown_that_is_not_a_typed_judge_no_verdict_is_never_dispatched(tmp_path):
    """Negative controls: an UNKNOWN with another reason, an UNKNOWN that is not the judge's model claim, and an UNKNOWN derived
    from a record naming a derived outcome never run the oracle and stay blocking."""
    from kriya.workflow.obligations import ObligationAuthority, ObligationKind, ObligationRecord, ObligationStatus
    from kriya.workflow.requirements import requirement_obligation_id

    _ws, reqs, bundle = _loaded(tmp_path)
    contract = _contract(reqs, bundle)
    other_reason = _terminal_ledger(reqs)
    record_requirement_verdicts(other_reason, reqs, {}, revision="terminal", evidence_fingerprint="cand", source="t",
                                missing_reason="OPERATOR_HOLD", only=["REQ-1"])
    ledgers = [other_reason]
    for evidence in ({"outcome": "unknown", "reason_code": "MODEL_RETURNED_NO_VERDICT", "evidence_class": "DETERMINISTIC"},
                     {"outcome": "closed_by_evidence", "reason_code": "MODEL_RETURNED_NO_VERDICT", "evidence_class": "MODEL_CLAIMED"}):
        ledger = _terminal_ledger(reqs)
        ledger.record(ObligationRecord(
            id=requirement_obligation_id("REQ-1"), kind=ObligationKind.ORIGINAL_REQUIREMENT, status=ObligationStatus.PENDING,
            authority=ObligationAuthority.JUDGMENT, description=reqs.get("REQ-1").text, source="t", revision="terminal",
            evidence={"requirement_set_digest": reqs.digest, "evidence_id": "cand", **evidence}, terminal_required=True))
        ledgers.append(ledger)
    for ledger in ledgers:
        assert requirement_outcomes(ledger, reqs)["REQ-1"] is RequirementOutcome.UNKNOWN
        calls, execute = _counting(ab.VERDICT_PASS)
        assert ab.close_requirements_with_authority_bundle(ledger, reqs, bundle, contract, execute=execute,
                                                           source="t", revision=1) == []
        assert calls == [] and requirement_outcomes(ledger, reqs)["REQ-1"] is RequirementOutcome.UNKNOWN


def test_a_judge_no_verdict_is_closed_only_by_the_oracle_and_only_within_its_coverage_and_holds(tmp_path):
    """No other closer closes a typed no-verdict UNKNOWN (REQ-2's API claim closed by the API predicate stays UNKNOWN); the run
    executes once; a contract hold still keeps the oracle-accepted requirement unresolved."""
    from types import SimpleNamespace

    from kriya.workflow import api_preservation as api

    _ws, reqs, bundle = _loaded(tmp_path)
    contract = _contract(reqs, bundle)
    ledger = _terminal_ledger(reqs)
    api.close_api_preservation_requirements(ledger, reqs, contract_claims={"REQ-2": [API_PRESERVATION]},
                                            comparison=api.ApiComparison(True, None, (), (), ()), source="t", revision=1)
    assert requirement_outcomes(ledger, reqs)["REQ-2"] is RequirementOutcome.UNKNOWN
    calls, execute = _counting(ab.VERDICT_PASS)
    ab.close_requirements_with_authority_bundle(ledger, reqs, bundle, contract, execute=execute, source="t", revision=1)
    ab.close_requirements_with_authority_bundle(ledger, reqs, bundle, contract, execute=execute, source="t", revision=1)
    assert calls == [1] and requirement_outcomes(ledger, reqs)["REQ-1"] is RequirementOutcome.HUMAN_ACCEPTED
    held = SimpleNamespace(semantic_holds=lambda: {"REQ-1": "AMBIGUOUS"})
    assert requirement_outcomes(ledger, reqs, contract=held)["REQ-1"] is RequirementOutcome.UNVERIFIED
