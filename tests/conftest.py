"""Suite-wide isolation, inherited by CLI subprocesses through the environment:
- every Kriya log (application and per-run) goes to one session temp dir,
  never the real ~/.kriya/logs;
- every test gets its own fresh state directory (traces.db), never the real
  ~/.kriya/state: tests read trace rows back, so one shared database would leak
  rows between tests. Locate it with kriya.core.state_paths.trace_db_path();
- the historical pre-move trace database location points at a path that does
  not exist, so a developer's real <install>/logs/traces.db never changes a
  test's outcome (tests that need one patch it explicitly).
- PRD-013: the model runtime fingerprint probe (Ollama /api/version,
  /api/tags, /api/show) is disabled, so a mocked test can never reach a real
  local model endpoint running on the developer's machine. Tests marked
  live_model keep it enabled; probe tests inject their own transport. The
  PRD-014 qualification store is a per-test temp dir for the same reason.
- D2: the Kriya-owned authority home (KRIYA_AUTHORITY_HOME) is a per-test temp dir, never the real ~/.kriya/authority.
Tests of the precedence rules unset KRIYA_LOG_DIR / KRIYA_STATE_DIR themselves."""
import functools
import os
import shutil
import sys
import tempfile

import _git_quiescence  # CERT-GIT-MAINTENANCE-CLASS-001: installs the audit hooks the tripwire fixture below reads
import pytest
from _authority_isolation import (
    _authority_home_isolation as _authority_home_isolation,  # session fixture, registered here
)

from kriya.core.logging_setup import ENV_LOG_DIR
from kriya.core.state_paths import ENV_STATE_DIR
from kriya.repository.git import _REPOSITORY_SELECTING_ENV

_git_quiescence.install()

# TEST-HARNESS-GIT-SELECTOR-ISOLATION-001: a test's git always means the repository the test itself made or names. Inherited repository-selecting
# variables are removed from this process (and so from every subprocess and xdist worker it starts) before any test module is imported.
# MEASURED 2026-12-02: `git bisect run` in a linked worktree hands its script GIT_DIR=<main>/.git/worktrees/<wt>; under it the chaos
# harness's `git init` / `git config user.*` / `git commit "seed"` (tests/_chaos_harness.git_workspace) committed into the caller's worktree
# and rewrote the shared <main>/.git/config (core.bare=true, user.name=Chaos), breaking the main checkout. The names are the product's own
# list (kriya/repository/git.py, S19), so the two never drift; the product's semantics are unchanged - a test that exercises them sets
# these variables explicitly (monkeypatch.setenv / an explicit env), which this removal does not touch.
INHERITED_GIT_SELECTORS_REMOVED = tuple(name for name in _REPOSITORY_SELECTING_ENV if os.environ.pop(name, None) is not None)

# CERT-TMP-GROWTH-001: pytest's basetemp is a numbered directory every per-test directory is created in. Left in place, a full run piles up ~5 entries per
# test (47,724 after ~9,700 tests) and kriya.platform.filesystem_semantics.canonical_spelling lists every ancestor of a workspace path in full, so each
# path-identity call costs O(entries): MEASURED, the same 47 tests took 82 s with an empty basetemp and 269 s with 20,000 entries in it (kernel time 32 s -> 187 s;
# the 5-hour canonical run's crawl). A test that PASSED therefore leaves nothing behind; a failed one keeps every directory for diagnosis (tmp_path itself
# follows ``tmp_path_retention_policy = "failed"`` in pyproject.toml).
_TEST_FAILED = pytest.StashKey[bool]()
_release_tree = shutil.rmtree  # captured at import: a test that patches ``shutil.rmtree`` (tests/test_oi142_gate_view.py) must not break the release of its directories


# TEST-HARNESS-STATE-PATHNAME-REUSE-001: the next free number of each per-test directory prefix in THIS pytest session (one process: an xdist worker has its own base temp).
_PER_TEST_DIR_SERIALS = {}


def _session_unique_dir(basetemp, name):
    """A new directory ``<basetemp>/<name><N>`` whose pathname was never handed out before in this session - also not after the earlier one was removed.

    ``tmp_path_factory.mktemp(name)`` numbers by "highest existing + 1", so once a passed test's directory is released its NUMBER is handed out again: the same pathname is
    deleted and recreated test after test. MEASURED 2026-11-11 (real Docker, serial): a state tree deleted right after a contained gate and recreated under the SAME pathname is
    refused by the container backend as a bind source (`bind source path does not exist`: 29 of 30, 9 of 10, 8 of 10), a never-reused pathname is not (0 of 50). The product
    itself never reuses a gate-view or venv-source pathname; the harness now follows the same rule. The name keeps the ``<name><N>`` form; N only ever grows."""
    serial = _PER_TEST_DIR_SERIALS.get(name, 0)
    while True:
        path = basetemp / f"{name}{serial}"
        serial += 1
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:      # a directory someone else made under this name (a kept failed test's, a direct mktemp): never shared, never reused
            continue
        _PER_TEST_DIR_SERIALS[name] = serial
        return path


def _per_test_dir(request, tmp_path_factory, name):
    """A session-unique ``<name><N>`` directory under the base temp, removed again when the test passed (its pathname is never handed out again)."""
    path = _session_unique_dir(tmp_path_factory.getbasetemp(), name)

    def _discard():
        if not request.node.stash.get(_TEST_FAILED, False):
            _release_tree(path, ignore_errors=True)

    request.addfinalizer(_discard)
    return path


@pytest.fixture
def scratch_dir(request, tmp_path_factory):
    """``scratch_dir("name")``: a fresh directory under the basetemp that is removed again when the test PASSED - for a test that needs a second directory next to
    ``tmp_path`` (a fake HOME, an outside directory, another workspace). ``tmp_path_factory.mktemp`` directly is for module/session-scoped fixtures only
    (tests/test_cert_tmp_growth_001.py pins the allowlist): a function-scoped one is never released, and 1,000+ of them were the residual growth of c3-run3."""
    return lambda name: _per_test_dir(request, tmp_path_factory, name)


def _release_dead_symlinks(directory):
    """pytest's ``make_numbered_dir`` leaves a ``<name>current`` symlink per tmp directory and only removes the dangling ones at SESSION end (_pytest.pathlib.cleanup_dead_symlinks),
    so a released directory's link stays in the basetemp for the whole run: 1,549 of them after 4,047 tests in c3-run3 (MEASURED)."""
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return
    for entry in entries:
        if entry.is_symlink() and not os.path.exists(entry.path):
            try:
                os.unlink(entry.path)
            except OSError:
                pass


_RELEASE_AFTER_PASS: list = []  # directories a fixture created WITHOUT a request of its own (tests/test_checkout_memory_isolation.py drives one with a bare namespace)


@pytest.fixture
def acl_protected(tmp_path):
    """``acl_protected(path)`` registers a directory the test makes Docker Desktop ACL-protect (see tests/_acl_release.py); each is released at teardown, pass or fail."""
    from _acl_release import release_acl_protected_tree

    registered = []
    yield registered.append
    for path in registered:
        release_acl_protected_tree(path, tmp_path)


@pytest.fixture(autouse=True)
def _release_tmp_path_siblings(request, tmp_path_factory):
    """A test that writes files NEXT TO its ``tmp_path`` under ``tmp_path.name + '-...'`` (tests/test_d1_tool_crash.py's effects log, test_prd005's outside files, the kernel golden's cwd)
    must not leave them behind once its tmp_path is released: pytest reuses a released number, so the NEXT parametrization of the same test would be handed the stale sibling
    (MEASURED: test_d1_tool_crash's append-mode log then read EFFECT_BEGIN twice). A failed test keeps them for diagnosis."""
    yield
    registered, _RELEASE_AFTER_PASS[:] = list(_RELEASE_AFTER_PASS), []
    tmp_path = request.node.funcargs.get("tmp_path") if hasattr(request.node, "funcargs") else None
    if request.node.stash.get(_TEST_FAILED, False):
        return                                                   # a failed test keeps every directory for diagnosis
    for path in registered:
        _release_tree(path, ignore_errors=True)
    _release_dead_symlinks(str(tmp_path_factory.getbasetemp()))
    if tmp_path is None:
        return
    parent, prefix = os.path.dirname(str(tmp_path)), os.path.basename(str(tmp_path)) + "-"
    try:
        names = [name for name in os.listdir(parent) if name.startswith(prefix)]
    except OSError:
        return
    for name in names:
        target = os.path.join(parent, name)
        if os.path.isdir(target) and not os.path.islink(target):
            _release_tree(target, ignore_errors=True)
        else:
            try:
                os.unlink(target)
            except OSError:
                pass


@pytest.fixture(scope="session", autouse=True)
def _isolated_kriya_log_dir(tmp_path_factory):
    previous = os.environ.get(ENV_LOG_DIR)
    os.environ[ENV_LOG_DIR] = str(tmp_path_factory.mktemp("kriya-logs"))
    yield
    if previous is None:
        os.environ.pop(ENV_LOG_DIR, None)
    else:
        os.environ[ENV_LOG_DIR] = previous


@pytest.fixture(autouse=True)
def _isolated_kriya_state_dir(request, tmp_path_factory, monkeypatch):
    from kriya.core import state_paths

    state_dir = _per_test_dir(request, tmp_path_factory, "kriya-state")
    monkeypatch.setenv(ENV_STATE_DIR, str(state_dir))
    monkeypatch.setattr(state_paths, "historical_default_trace_db",
                        lambda: str(state_dir / "no-historical-install" / "logs" / "traces.db"))


@pytest.fixture(scope="session", autouse=True)
def _docker_worker_contract_shim(tmp_path_factory):
    """TEST-DOCKER-WORKER-CONTRACT-001 (tests/_docker_worker_contract.py): only when KRIYA_DOCKER_WORKER_CONTRACT is set, a recording
    ``docker`` shim is first on PATH for this worker and every process it starts. Unset (the default): nothing happens."""
    import _docker_worker_contract as contract

    if not os.environ.get(contract.ENV_MODE):
        yield None
        return
    saved = {name: os.environ.get(name) for name in ("PATH", contract.ENV_LOG)}
    log = contract.install(str(tmp_path_factory.mktemp("docker-worker-contract")))
    yield log
    contract.keep(log)
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


@pytest.fixture(autouse=True)
def _docker_starts_stay_on_the_docker_worker(request, _docker_worker_contract_shim):
    """A test that started a real container - itself or through any subprocess - must be in the docker xdist group (``enforce`` fails it;
    ``report:FILE`` only counts). Inactive unless the session installed the shim."""
    yield
    if _docker_worker_contract_shim is None:
        return
    import _docker_worker_contract as contract

    mode = os.environ.get(contract.ENV_MODE, "")
    starts = contract.starts_of(_docker_worker_contract_shim, request.node.nodeid)
    grouped = _needs_real_docker(request.node)
    contract.report(mode, request.node.nodeid, starts, grouped)
    message = contract.violation(request.node.nodeid, starts, grouped)
    if message and mode == "enforce":
        pytest.fail(message)


@pytest.fixture(autouse=True)
def _pinned_run_source_identity(monkeypatch):
    """RUN-SOURCE-IDENTITY-001 (owner ruling 2026-11-11, items 34-44): an ordinary test's run never inspects the live Kriya
    checkout (MEASURED: 6 git spawns, about 0.15 s per top-level run, and a HEAD / dirty value that changes with every commit and
    every tracked artifact a test run rewrites, which would move each run.opened digest the kernel goldens pin). The run-side
    reader ``begin_mutating_run`` calls is replaced by the fixed "no source identity" value. TEST HARNESS ONLY: production has no
    switch for this (pinned by tests/test_run_source_identity_001.py), and this pin is NOT evidence that the identity works -
    that file's ``real_run_source_identity`` fixture undoes it and exercises the real reader on the real checkout."""
    from kriya.control import run_coordinator, source_identity

    unavailable = source_identity.SourceIdentity(None, None, source_identity.UNAVAILABLE)
    monkeypatch.setattr(run_coordinator, "run_source_identity", lambda: unavailable)


@pytest.fixture(autouse=True)
def _isolated_kriya_authority_home(request, tmp_path_factory, monkeypatch):
    """D2: the Kriya-owned authority home (SEC-009 approvals; the human-decision records) is a per-test temp dir, never the
    real ~/.kriya/authority. Exported through the environment, so CLI/waiter subprocesses a test starts inherit it. A test that
    sets KRIYA_AUTHORITY_HOME itself (or unsets it to test the default) overrides this the ordinary monkeypatch way. The value this
    setenv saves - and a ``monkeypatch.undo()`` restores - is the SESSION sandbox (tests/_authority_isolation.py), never the operator's
    real home, which the session fixture also watches (read-only) and fails the session over if it changes."""
    from kriya.config.environment import AUTHORITY_HOME

    monkeypatch.setenv(AUTHORITY_HOME, str(_per_test_dir(request, tmp_path_factory, "kriya-authority")))


@pytest.fixture(autouse=True)
def _no_repository_root_package_pollution(request):
    """TEST-WORKTREE-POLLUTION-001: no test may create package.json,
    package-lock.json or node_modules in the repository root. Four
    ShellTool profile tests used to run the real `npm install left-pad` in
    the pytest cwd through a backend that contained nothing. The check
    names the test that did it (nothing is deleted: the artifacts are the
    evidence); under xdist a concurrent worker's test can be the real
    writer, which the message says."""
    from _worktree_pollution import new_package_artifacts, present_package_artifacts

    root = str(request.config.rootpath)
    before = present_package_artifacts(root)
    yield
    created = new_package_artifacts(root, before)
    if created:
        pytest.fail(
            f"TEST-WORKTREE-POLLUTION-001: {', '.join(created)} appeared in the repository root {root} "
            "during this test (or a test running concurrently on another xdist worker): a package-manager "
            "command ran in the process cwd; use tmp_path or tests/_strict_doubles.py::ProfileCapturingBackend"
        )


# OI-45 (E14 preflight): the test files MEASURED to open or create the relative default ./memory (AppConfig paths.memory)
# in the process working directory - the checkout - through AppConfig-default configs (audit probe over the files and the
# `-m "kernel and state_machine"` gate in a git-archive sandbox; handover/MODULARIZATION/E14-CHARACTERIZATION.md). Each of
# their tests runs from a fresh working directory holding an EMPTY ./memory, the HX1 way: the relative config value (and so
# every config fingerprint) is unchanged and nothing resolves in the checkout. Listed by file name, like the tiers above. OI-71: 49 more files of the E13
# adjacent set still open the checkout's ./memory (measured, not isolated here).
CHECKOUT_MEMORY_RESOLVING_FILES = frozenset({
    "test_sm_reserved_fallback.py", "test_sm_attempt_metrics.py", "test_sm_best_of_n.py", "test_sm_failure_families.py",
    "test_sm_budget_transitions.py", "test_prd032_chaos_static_analysis.py", "test_prd032_chaos_runtime.py",
    "test_prd032_chaos_commit.py", "test_prd032_terminal_commit_stop.py", "test_prd008_resume_fingerprints.py",
    "test_prd008a_resume_convergence.py", "test_candidate_verification_binding.py", "test_workflow_recovery_handback.py",
    "test_provider_contract_001a.py", "test_failure_signature_run_noise.py", "test_prd026_retry_progress.py",
    "test_prd017_fallback_transition.py", "test_generation_service.py", "test_repair_orchestrator.py",
})


# PRD-034 (MAVEN-CENTRAL-CERTIFICATION-NONDETERMINISM-001, PRD034-EXTERNAL-ACQUISITION-PYPI-GRADLE-APT-001): under certification every CONTAINED package-manager acquisition goes
# through the certification-owned frozen content, never live Maven Central / PyPI / the Gradle hosts.
#   * Maven (and Gradle's Maven-layout repositories): the product's operator-owned registry mirror (autonomy.acquisition_registry_mirror -> the repository served by
#     scripts/certification_maven_repo.py).
#   * pip: the standard PIP_INDEX_URL / PIP_TRUSTED_HOST environment, carried into the acquisition container by the product's own env-allowlist mechanism
#     (ContainmentProfile.env_allowlist -> build_restricted_env), pointing at the frozen wheelhouse index (scripts/certification_python_wheels.py serve).
# Both URLs are TEST-HARNESS inputs read only here (exported visibly by scripts/certify.sh and recorded in its evidence - not a product configuration path). The seam is the OCI
# backend's registry-scoped preparation: every acquisition profile (validator, standalone helpers, shell) reaches it. For a package-manager command the proxy ACL is REDUCED to
# the certification host, so a fallback to any public registry is DENIED (and logged by the product), not silently carried. Direct `CONNECT` proxy probes (the tests that prove the
# exact-host ACL against the real registry host) address the real host on purpose and are left untouched.
CERT_MAVEN_MIRROR_ENV = "KRIYA_CERT_MAVEN_MIRROR"
CERT_PIP_INDEX_ENV = "KRIYA_CERT_PIP_INDEX"


@pytest.fixture(autouse=True)
def _certification_maven_mirror(monkeypatch):
    mirror = os.environ.get(CERT_MAVEN_MIRROR_ENV)
    pip_index = os.environ.get(CERT_PIP_INDEX_ENV)
    if not mirror:
        yield
        return
    from _certification_mirror import rewrite_profile

    from kriya.config.config import AutonomyConfig
    from kriya.tools.containment_oci import OCIContainmentBackend

    # the mirror value is validated by the product's own grammar and rule (normalised form, host); a malformed value fails the run loudly here
    validated = AutonomyConfig(acquisition_registry_hosts=[mirror.split("://", 1)[1].split("/", 1)[0].split(":", 1)[0]], acquisition_registry_mirror=mirror)
    url, mirror_host = validated.acquisition_registry_mirror, validated.acquisition_registry_hosts[0]
    if pip_index:
        monkeypatch.setenv("PIP_INDEX_URL", pip_index)
        monkeypatch.setenv("PIP_TRUSTED_HOST", mirror_host)
        monkeypatch.setenv("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    original = OCIContainmentBackend._prepare_registry_scoped  # pylint: disable=protected-access

    def with_mirror(self, docker_path, profile, command):
        return original(self, docker_path, rewrite_profile(profile, command, mirror_url=url, mirror_host=mirror_host, pip_index=pip_index), command)

    monkeypatch.setattr(OCIContainmentBackend, "_prepare_registry_scoped", with_mirror)
    yield


@pytest.fixture(autouse=True)
def _checkout_memory_isolated(request, tmp_path_factory, monkeypatch):
    if request.path.name in CHECKOUT_MEMORY_RESOLVING_FILES:
        cwd = tmp_path_factory.mktemp("cwd")
        _RELEASE_AFTER_PASS.append(cwd)  # released by _release_tmp_path_siblings: tests/test_checkout_memory_isolation.py drives this fixture with a bare namespace request, so no addfinalizer
        (cwd / "memory").mkdir()
        monkeypatch.chdir(cwd)
    yield


# C-05 (S3): tests that reach product code BELOW the two places a configuration gets its project. The product binds a configuration exactly
# twice: `load_config` (for the directory it resolves in) and the run entry (`coordinated_mutation`, for the workspace the run holds its lease
# for); below them the store API refuses a configuration with no identity (PROJECT_IDENTITY_MISSING), by design. The product never builds a
# bare `AppConfig()` (TRACED: one construction site, `load_config`), but these files do, and then call below those two places: they hand-build
# an `AttemptContext`, call `RepositoryAnalyzer.index_repository` directly, or replace `kriya.cli.load_config` with a bare configuration.
# MEASURED (owner gate 2026-11-16): 335 failures in these files, one family. Rather than ~100 per-fixture edits, the harness stands in for the
# missing binding at the three points where the test's project is KNOWN, and only for a configuration that carries no identity (a bound one is
# never touched, so a real run's own binding and its refusals are unaffected):
#   - an `AttemptContext` built by hand   -> its `workspace_path` (what the run entry binds: the run's workspace);
#   - `index_repository(cfg)` called bare -> the analyzer's root (what `kriya analyze` run in that project has from `load_config`);
#   - a CLI command given a bare config   -> the working directory (what `load_config` binds).
# A file not listed here gets no stand-in. The S3 suites are deliberately NOT listed: they assert the refusal itself.
BELOW_PROJECT_BINDING_FILES = frozenset({
    "test_scenario04_replay.py", "test_analyze_command.py", "test_b2a_acceptance_oracle.py", "test_b4_policy_denial_terminal.py",
    "test_backend_readiness_004_rows.py", "test_backend_readiness_v2_developer_context.py", "test_backend_readiness_v2_goal_facts.py",
    "test_backend_readiness_v2_localization.py", "test_candidate_transaction.py", "test_candidate_verification_binding.py",
    "test_code_intel_developer_t0.py", "test_code_intel_index_correctness.py", "test_code_intel_planner_grounding.py",
    "test_code_intel_retrieval.py", "test_code_intel_retry_t0.py", "test_d1_operation_mode_authority.py",
    "test_d2_validator_attribution_authority.py", "test_d3_diagnosis_mismatch_scope.py", "test_d3_runtime_prerequisite.py",
    "test_d4_runtime_entrypoint_ownership.py", "test_d5_runtime_resource_grounding.py", "test_d5b_recovery_evidence.py",
    "test_d6_runtime_artifacts.py", "test_dev_inv_001_investigation.py", "test_developer_prompt_fit_001.py", "test_e14_characterization.py",
    "test_embedding_contract_001.py", "test_full_file_final_newline.py", "test_gate_orchestrator.py", "test_generate_json_contract.py",
    "test_generation_service.py", "test_indexing.py", "test_learn_egress_policy.py", "test_logging_location.py",
    "test_managed_service_hitl_fail_closed.py", "test_planner_target_consistency.py", "test_prd019_milestone_route_resume.py",
    "test_prd020_milestone_requirements.py", "test_prd020_mutation_scope.py", "test_prd023_contract_classification.py",
    "test_prd024_baseline_auto_policy.py", "test_prd027_retrieval_defects.py", "test_prd027_score_normalization_001.py",
    "test_prd028_authority_escalation.py", "test_prd033_current_lineage.py", "test_prompt_budget_fit_001ab.py",
    "test_prompt_budget_fit_001c.py", "test_prompt_fit_role_chain_001.py", "test_proposal_promotion.py", "test_prv17_preflight.py",
    "test_production_doctor.py",
    "test_prv17_stage_contract_architecture.py", "test_repair_003_f1_residual_self_correction_rerun_environment_stop.py",
    "test_repair_orchestrator.py", "test_runtime_stdin_rerun_binding.py", "test_runtime_verification.py",
    "test_s19q1_content_filter_refusal.py", "test_toolchain_host_probe_authority_001.py", "test_wave8_analyzer_skill_owner.py",
    # MEASURED 2026-11-18 (final certification run of 62b4621): the same S3 root in three files the S3 selection never ran
    "test_oi55_managed_service_continues.py", "test_prompt_fit_closure_001.py", "test_s19p1e_dormant_repository.py",
})


def _bind_if_unbound(config, project):
    """Bind ``config`` to ``project`` only when it is a real configuration that carries no project identity yet."""
    from kriya.config.config import AppConfig
    from kriya.config.resolution import bind_project_identity

    if isinstance(config, AppConfig) and not getattr(config, "_project_identity", None) and isinstance(project, (str, os.PathLike)):
        bind_project_identity(config, os.fspath(project))


@pytest.fixture(autouse=True)
def _stand_in_for_the_project_binding(request, monkeypatch):
    if request.path.name not in BELOW_PROJECT_BINDING_FILES:
        yield
        return
    import click

    import kriya.cli as cli
    from kriya.analyzer.analyzer import RepositoryAnalyzer
    from kriya.workflow import attempt

    built = attempt.AttemptContext.__init__

    def context_of_a_run(self, *args, **kwargs):
        built(self, *args, **kwargs)
        _bind_if_unbound(getattr(getattr(self, "kernel", None), "config", None), getattr(self, "workspace_path", None))

    index = RepositoryAnalyzer.index_repository

    async def index_of_this_project(self, cfg, *args, **kwargs):
        _bind_if_unbound(cfg, self.root_path)
        return await index(self, cfg, *args, **kwargs)

    command = cli.main.callback

    def command_in_this_directory(*args, **kwargs):
        result = command(*args, **kwargs)
        context = click.get_current_context(silent=True)
        if context is not None and isinstance(context.obj, dict):
            _bind_if_unbound(context.obj.get("config"), os.getcwd())
        return result

    monkeypatch.setattr(attempt.AttemptContext, "__init__", context_of_a_run)
    monkeypatch.setattr(RepositoryAnalyzer, "index_repository", index_of_this_project)
    monkeypatch.setattr(cli.main, "callback", command_in_this_directory)
    yield


# S6 (C-02) / S7 (C-03): test files written BEFORE those slices whose scripted runs must END SUCCESS although the test is about something
# else (recovery routing, gate order, resume, prompt fitting, telemetry). MEASURED (pre-certification boundary run of 89db06e, 2026-11-17):
# 242 reds in 65 such files, two roots, both the tests' side of a contract the product changed on purpose:
#   - S6: a scripted goal carries a general requirement nothing in the script can close, so the run ends `applied_requirements_open`;
#   - S7: an enforce run under the default human-in-the-loop mode puts the complete change to a person, and the test gave it no channel,
#     so the run ends `approval_required / APPROVAL_REQUIRED_NOT_GRANTED`.
# Rather than a per-test edit, the harness gives exactly these files what such a test must now state: the run's requirements are closed
# at the one outcome owner (`requirements_closed`), and a person approves the complete change through the product's own approval channel
# (`complete_change_approved`: the real `approval_callback`, asked and resolved by the real commit service; nothing of the approval
# decision is replaced). A file not listed gets neither. NOT listed, deliberately: every S6/S7 suite and every file whose subject IS the
# requirement outcome or the approval (they assert `applied_requirements_open` / `approval_required` themselves or opt in per test).
PRE_S6_S7_SCRIPTED_RUN_FILES = frozenset({
    "test_artifact_registry_strict_read.py", "test_backend_final_closure_005_verification_owner_reopen.py", "test_backend_readiness_004_rows.py",
    "test_backend_readiness_v2_contract_feedback.py", "test_d001_workspace_authority.py", "test_d4_runtime_entrypoint_ownership.py", "test_d5_runtime_resource_grounding.py",
    "test_declared_test_verification_runs.py", "test_deterministic_failure_diagnostic.py", "test_development_loop.py",
    "test_e12_enforce_characterization.py", "test_e14_pre_characterization.py", "test_enforce_owner_recovery_verifier_replay_001.py",
    "test_enforce_recovery_convergence_001.py", "test_enforce_unit_advisory_review_acceptance_001.py",
    "test_enforce_verified_no_change.py", "test_failure_signature_run_noise.py",
    "test_gate_f_milestone_artifact_registry.py", "test_gate_orchestrator.py", "test_generation_service.py",
    "test_goal_design_dedup_001.py", "test_live_lookup_review_outcomes.py", "test_performance_telemetry.py",
    "test_plan_executability.py", "test_plan_verification_scope.py", "test_planner_test_stage_no_change.py",
    "test_prd006_candidate_workspace.py", "test_prd008_resume_fingerprints.py", "test_prd011_toolchain_evidence.py",
    "test_prd017_fallback_transition.py", "test_prd021_grounded_ownership.py", "test_prd022_ownership_recovery.py",
    "test_prd024_baseline_auto_policy.py", "test_prd026_retry_progress.py", "test_prd027_precision_expansion_seeds.py",
    "test_prd032_chaos_milestone.py", "test_prd032_chaos_recovery.py", "test_prd033_events_and_cli.py",
    "test_prompt_budget_fit_001ab.py", "test_prompt_budget_fit_001c.py", "test_prompt_fit_role_chain_001.py",
    "test_proposal_promotion.py", "test_provider_contract_001a.py", "test_recovery_may_change_001.py",
    "test_recovery_may_change_characterization.py", "test_repair_002_d1_candidate_gate_baseline.py",
    "test_repair_002_d4_identical_write.py", "test_repair_orchestrator.py", "test_s18b_planned_tool_contracts.py",
    "test_s19e_honest_refusal.py", "test_s2_prompt_trust_boundary.py", "test_skill_verification_deferral.py",
    "test_validation_baseline.py", "test_verification_owner_reopen_review_and_owner_search_001.py",
    "test_w36_terminal_result_truth.py", "test_workflow_recovery_handback.py", "test_worktree_canonical_root.py",
    # tests/state_machine (MEASURED 2026-11-17 by the focused gate of the advisory-review fix: 6 reds, the S6 root, direct path)
    "test_sm_attempt_metrics.py", "test_sm_best_of_n.py", "test_sm_reserved_fallback.py",
    # MEASURED 2026-11-18 (final certification run of 62b4621: 377 reds, none in a file the boundary run above had selected; a partition
    # run of the 367 non-container reds with these two fixtures given turned 294 green). Files that drive a scripted run to success and
    # never state a requirement outcome or an approval of their own. The two large mixed files are listed too: their own S6 tests assert
    # `applied_requirements_open` through a contract the fixture does not close, and stay green with it.
    "test_attempt_lifecycle.py", "test_authority_invariants.py", "test_backend_readiness_v2_exception_masking.py",
    "test_backend_readiness_v2_terminal_masking_gate.py", "test_context_edit_protocol_001.py",
    "test_e11_milestones_real_engine.py", "test_enforce_exception_finalization.py", "test_enforce_terminal_nested_recovery_stop_001.py",
    "test_greenfield_direct_plan_runtime.py", "test_greenfield_runtime_end_to_end.py", "test_greenfield_runtime_verification_dropped.py",
    "test_kernel_seams.py", "test_lr_r1_m1_t6_fixes.py", "test_lr_r1_m1_t6_paths.py", "test_midrun_workspace_mutations.py",
    "test_oi93_runtime_truth.py", "test_owner_recovery_implicated_scope_001.py", "test_p2_artifact_derivation_indeterminate.py",
    "test_p2_candidate_retention.py", "test_p2_plan_write_interrupt.py", "test_p3_developer_protocol_reproducers.py",
    "test_p3d_structural_insertion.py", "test_prd032_chaos_commit.py", "test_prd032_chaos_static_analysis.py",
    "test_prd032_planner_workspace_path.py", "test_prd032_terminal_commit_stop.py", "test_project_continuity_two_run.py",
    "test_provider_malformed_reply.py", "test_recovery_learning_lifecycle_001.py", "test_reg_r1_workflow_reproducer.py",
    "test_reg_r2_workflow_reproducer.py", "test_s18c_read_root_identity.py", "test_s18d_p2b_written_files_record.py",
    "test_s18d_read_view_and_enforce_prompt.py", "test_skill_commit_failure_truth.py", "test_slice_a_terminal_failure.py",
    "test_slice_f_gate_path.py", "test_verifier_repair_authorization_001.py", "test_w216a_compile_text_guard.py",
    "test_w32_e2e_host_autocrlf.py", "test_workflow.py", "test_workflow_controller_enforce.py",
})
COMPLETE_CHANGE_QUESTION = "This is the complete change this run will apply to your project"


@pytest.fixture
def complete_change_approved(monkeypatch):
    """S7 (C-03): a person approves the complete change of an enforce run that names no approval channel of its own. The answer travels
    the product's channel (``approval_callback`` -> ``resolve_approval`` in the commit service); it answers ONLY the complete-change
    question, so no other question (a runtime command, a sensitive file of a unit) is approved by it. A run that passes its own callback
    is not touched. Opt in by naming the fixture; listed files get it from ``PRE_S6_S7_SCRIPTED_RUN_FILES``."""
    from kriya.workflow.workflow_controller import WorkflowController

    original = WorkflowController.execute

    def the_person(files, reason):
        del files
        return COMPLETE_CHANGE_QUESTION in str(reason)

    async def execute(self, *args, **kwargs):
        if kwargs.get("migration_mode") == "enforce" and kwargs.get("approval_callback") is None:
            kwargs = {**kwargs, "approval_callback": the_person}
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(WorkflowController, "execute", execute)
    yield


# A test of a listed file whose subject IS the requirement outcome of its run (it scripts or asserts that outcome itself): its requirements
# are NOT closed for it, and it asserts the product's own answer. It still gets the approval stand-in, which decides nothing about requirements.
STATES_ITS_OWN_OUTCOME = frozenset({
    ("test_greenfield_runtime_end_to_end.py", "test_CHARACTERISATION_gap_c_the_structured_plan_leaves_the_same_requirement_ledger_pending"),
    # scripts REQ-1 as "missing" and compares an interrupted run with that ordinary requirements-gap failure
    ("test_enforce_exception_finalization.py", "test_an_interrupt_during_the_commit_that_the_journal_proves_rolled_back_is_a_failed_plan"),
    # the same "missing" reference run (_ordinary_failed_run), compared with an unexpected terminal error / a BaseException before the commit
    ("test_enforce_exception_finalization.py", "test_an_unexpected_terminal_error_persists_exactly_what_the_ordinary_failed_path_persists"),
    ("test_enforce_exception_finalization.py", "test_a_base_exception_that_is_not_an_exception_before_the_commit_is_finalized_like_the_failed_path"),
    # its named-test requirement is closed by the REAL terminal gate through the contained command flow, which is what it measures
    ("test_midrun_workspace_mutations.py", "test_a_contained_terminal_gate_verifies_the_identity_the_run_first_bound_while_the_learning_stays_visible"),
})


@pytest.fixture(autouse=True)
def _pre_s6_s7_scripted_runs(request):
    name = getattr(getattr(request, "path", None), "name", None)
    if name in PRE_S6_S7_SCRIPTED_RUN_FILES:
        if (name, request.node.originalname) not in STATES_ITS_OWN_OUTCOME:
            request.getfixturevalue("requirements_closed")
        request.getfixturevalue("complete_change_approved")
    yield


_TEST_HOST = {"os": "linux", "architecture": "x86_64", "memory_bytes": 64 * (1 << 30), "cpu_model": None,
              "gpus": [], "gpu_backend": None}


@pytest.fixture(autouse=True)
def _no_model_runtime_probe(request, monkeypatch, tmp_path_factory):
    from kriya.core import execution_environment, model_certification, model_qualification, model_runtime

    if request.node.get_closest_marker("live_model") is None:
        monkeypatch.setenv(model_runtime.PROBE_ENV_VAR, "0")
        # Qualification environment identity: a fixed, exact fake host, so a
        # mocked test never depends on the machine (sysctl/nvidia-smi/PATH)
        # it runs on. Environment tests override this themselves.
        monkeypatch.setattr(execution_environment, "_cached_host_properties", lambda: dict(_TEST_HOST))
        # PRD-014: never read or write the developer's real qualification store.
        monkeypatch.setenv(model_qualification.QUALIFICATION_HOME_ENV,
                           str(_per_test_dir(request, tmp_path_factory, "kriya-qualifications")))
        # PRD-035/036: never read or write the real certification records or release streaks.
        monkeypatch.setenv(model_certification.CERTIFICATION_HOME_ENV,
                           str(_per_test_dir(request, tmp_path_factory, "kriya-certifications")))
    model_runtime.clear_model_runtime_cache()
    yield
    model_runtime.clear_model_runtime_cache()


@pytest.fixture(autouse=True)
def _no_embedding_identity_probe(request, monkeypatch):
    """EMBEDDING-CONTRACT-001: OllamaEmbeddingClient.fingerprint() asks the
    real endpoint for the model's digest and served context; a mocked test
    must never reach a developer's live Ollama. The identity is a fixed fake
    whose dimension comes from the instance's own (usually patched)
    get_embedding. A test of the real probe marks itself
    real_embedding_identity and injects its own transport."""
    if request.node.get_closest_marker("real_embedding_identity") or request.node.get_closest_marker("live_model"):
        yield
        return
    from _fake_embedding import fake_fingerprint

    from kriya.memory.embedding import OllamaEmbeddingClient

    async def fingerprint(client):
        if client._fingerprint is None:
            client._fingerprint = fake_fingerprint(len(await client.get_embedding("kriya embedding identity probe")),
                                                   client.model)
        return client._fingerprint

    monkeypatch.setattr(OllamaEmbeddingClient, "fingerprint", fingerprint)
    yield


@pytest.fixture(autouse=True)
def _scripted_developer_answers_speak_the_requested_protocol(request, monkeypatch):
    """FILE-INTEGRITY-CONTRACT-001: the production Developer protocol is the
    structured sentinel protocol, while most scripted model answers in this
    suite predate it (raw file content or the legacy markers). At the one
    per-file completion seam (DeveloperAgent._complete_file) such an answer
    is rendered into the protocol the prompt asks for - the same intent,
    read by the real legacy parser (tests/_protocol_responses.py). The
    production parser is untouched, a malformed answer stays malformed, and
    an answer already containing a sentinel line is never rewritten. A test
    that asserts how the production parser treats a non-sentinel answer opts
    out with @pytest.mark.developer_answers_verbatim; live tests never
    translate."""
    if request.node.get_closest_marker("developer_answers_verbatim") or request.node.get_closest_marker("live_model"):
        yield
        return
    from _protocol_responses import as_requested

    from kriya.agents.agent import DeveloperAgent

    real = DeveloperAgent._complete_file

    async def speaking_the_requested_protocol(self, system_prompt, prompt, **options):
        answer = await real(self, system_prompt, prompt, **options)
        return as_requested(answer, system_prompt, prompt=prompt) if isinstance(answer, str) else answer

    monkeypatch.setattr(DeveloperAgent, "_complete_file", speaking_the_requested_protocol)
    yield


# --- PRD-032 chaos report ----------------------------------------------------------
# Every @chaos test's verdict and observation is collected; with
# `--chaos-report DIR` the session writes chaos-report.json/.md there
# (tests/_chaos_report.py). Collection never changes a test's outcome.

def pytest_addoption(parser):
    parser.addoption("--chaos-report", default=None, metavar="DIR",
                     help="PRD-032: write the chaos report (JSON + Markdown) to DIR")
    parser.addoption("--certification", action="store_true", default=False,
                     help="PRD-034: an unexpected skip or xfail fails (tests/certification/skip_allowlist.yaml)")
    parser.addoption("--certification-report", default=None, metavar="DIR",
                     help="PRD-034: write skips.json (every skip, allowlisted or not) to DIR")
    parser.addoption("--collection-census", default=None, metavar="FILE",
                     help="PRD-034: write the census of the collected (post-selection) tests - node id, markers, tier facts - to FILE (tests/_certification_collection.py audits it)")
    parser.addoption("--model-certification", default=None, metavar="DIR",
                     help="PRD-035: write model-certification.json/.md (the live matrix report) to DIR")
    parser.addoption("--census-ids", default=None, metavar="FILE",
                     help="S7: run exactly the node ids in this JSON list (tests/_census_selection.py); an id that is not collected is a usage error")


# --- state-machine tier ------------------------------------------------------------
# `pytest -m state_machine` (docs: handover/STATE_MACHINE_HARDENING_REPORT.md):
# tests/state_machine/ marks itself; these existing deterministic suites own
# the rest of the tier's transition families and are marked here, in one
# place, rather than file by file. None may carry a live marker
# (tests/state_machine/test_sm_tier_guard.py).
STATE_MACHINE_TIER_FILES = frozenset({
    # retry / recovery / fallback
    "test_retry_policy.py", "test_prd026_retry_progress.py", "test_workflow_recovery_handback.py",
    "test_failure_signature_run_noise.py", "test_prd031_coordinators.py", "test_best_of_n.py",
    "test_prd017_fallback_transition.py",
    "test_attempt_lifecycle.py",  # E5: the Developer loop's typed attempt plan and iteration lifecycle
    "test_fallback_decision.py",  # E6: the llm_chain fallback decisions (selection, call-time substitution)
    "test_generation_service.py",  # E6: the Developer request assembly of every generation mode
    "test_repair_orchestrator.py",  # E7: the retry/repair preparation and the coordinated repair of every retry family
    "test_gate_orchestrator.py",  # E8: the candidate-gate order and evidence of every representative terminal path
    "test_runtime_verification.py",  # E9: runtime and managed-service verification: approval, execution, evidence order
    "test_candidate_transaction.py",  # E10: the per-file candidate staging: atomic refusal, staged identity, evidence order
    "test_e11_owner_modules.py",  # E11: planning request, plan revision, owner recovery and resume-support decisions
    "test_e11_milestones_real_engine.py",  # E11 (OI-29): the milestone path through the real engine
    "test_e12_enforce_characterization.py",  # E12: the enforce loop's, shadow run's and enforce trace's decisions
    "test_e13_agents_characterization.py",  # E13: every agent's decisions through its public methods (agents split)
    "test_e14_characterization.py",  # E14: the decisions of every symbol E14 moves out of attempt.py / workflow_controller.py
    # resume / invalidation
    "test_prd008_resume_fingerprints.py", "test_prd008a_resume_convergence.py", "test_resume_integrity.py",
    "test_prd008_recovery.py",
    # verification -> terminal gates -> commit, static analysis -> commit
    "test_candidate_verification_binding.py", "test_prd030_terminal_services.py",
    "test_prd008_commit_state_gate.py", "test_prd032_terminal_commit_stop.py", "test_prd032_chaos_commit.py",
    "test_prd032_chaos_static_analysis.py", "test_prd031a_static_analysis.py",
    # process lifecycle feeding workflow decisions
    "test_platform_process_control_contract.py", "test_prd032_chaos_runtime.py",
    # kernel seams: patched names and their call-through (full modularization E1; the W4 per-slice gate)
    "test_kernel_seams.py",
})


# --- module tiers (full modularization; handover/MODULARIZATION/TEST-MATRIX.md §1) ---------------------
# `pytest -m <module>` selects one logical module's owning suites. Built in slice A1 from the
# TEST-MATRIX name families (a family is a substring of the file name, never a glob) and listed
# explicitly so a rename is visible; every entry must exist (tests/architecture/test_import_direction.py).
# A file may carry several markers. tests/state_machine/ is `kernel` and tests/architecture/ is
# `architecture` by directory; tests/contracts/ and tests/integration/ join in the slices that create
# them. Q1 (test_module_selectors.py) makes the table total; until then a file outside it simply
# carries no module marker.
MODULE_TIER_FILES = {
    "kernel": frozenset({
        "test_attribution.py", "test_backend_final_closure_005_planner_guidance.py",
        "test_backend_final_closure_005_repair_cycle.py", "test_backend_final_closure_005_retry_grounding.py",
        "test_backend_readiness_v2_plan_grounding.py", "test_best_of_n.py", "test_candidate_verification_binding.py",
        "test_code_intel_index_correctness.py", "test_code_intel_planner_grounding.py", "test_code_intel_retry_t0.py",
        "test_context_budget.py", "test_context_edit_protocol_001.py", "test_context_edit_protocol_large_file_001.py",
        "test_corr016_planner_authority_gate.py", "test_corr018_general_case_closure.py",
        "test_d2_validator_attribution_authority.py", "test_d5b_recovery_evidence.py",
        "test_direct_plan_real_maven.py", "test_edit_revisions.py", "test_edit_safety_policy_audit.py",
        "test_enforce_verified_no_change.py", "test_failure_signature_run_noise.py",
        "test_file_integrity_contract_001.py", "test_file_integrity_contract_001b.py",
        "test_fs1_false_success_reproducer.py", "test_fs1a_test_execution_evidence.py",
        "test_fs1c0_named_test_oracle.py", "test_fs1c1_requirement_claims.py",
        "test_fs1c_named_test_oracle_dependency.py", "test_generation_time_budget.py",
        "test_gr0_retry_no_information_gain.py", "test_greenfield_direct_plan_runtime.py",
        "test_kernel_seams.py", "test_kup_evidence_corruption_matrix.py",
        "test_launch_refuses_milestone_mode.py", "test_live_prd017_019_model_roles.py",
        "test_lr_r1_m1_attempt_iteration.py", "test_lr_r1_m1_candidate_gates.py", "test_lr_r1_m1_recovery.py",
        "test_lr_r1_p4_verification_only_retry_reproducer.py", "test_lr_r1_p4_verification_retry_admission.py",
        "test_milestone2.py", "test_milestone3_4.py", "test_milestone_validation.py", "test_milestones.py",
        "test_outcome.py",  # E2: run outcome construction (result dict / terminal trace row) per terminal path
        "test_work_unit_stages.py",  # E3: the design stages (0-3) and their runner; E4: the review/apply/lesson stages
        "test_early_exit_traces.py",  # E4: the run-opening early exits and their short traces.db rows (OI-32)
        "test_development_loop.py",  # E5: the Developer + Quality Gates loop (stage 4) and its seam
        "test_attempt_lifecycle.py",  # E5: the attempt plan (== retry_policy.decide_for_state) and the iteration lifecycle
        "test_generation_service.py",  # E6: the Developer request assembly and generation (generation_service)
        "test_fallback_decision.py",  # E6: the llm_chain fallback decisions (fallback_decision)
        "test_repair_orchestrator.py",  # E7: the retry/repair preparation and coordinated repair (repair_orchestrator)
        "test_gate_orchestrator.py",  # E8: the candidate-gate orchestration (gate_orchestrator)
        "test_runtime_verification.py",  # E9: runtime and managed-service verification (runtime_verification)
        "test_candidate_transaction.py",  # E10: the candidate staging transaction (candidate_transaction)
        "test_e11_owner_modules.py",  # E11: planning_request / plan_revision / owner_recovery / resume_support
        "test_e11_milestones_real_engine.py",  # E11 (OI-29): execute_milestones through the real engine
        "test_e12_enforce_characterization.py",  # E12: enforce_loop / shadow_mode (the controller's enforce and shadow runs)
        "test_e13_agents_characterization.py",  # E13: the agents (escalation, base, planner, architect, developer, verifier, reviewer)
        "test_e14_characterization.py",  # E14: process_boundary and the E14 placements in the gate/candidate/repair/enforce owners
        "test_p2_compile_regression_attribution.py", "test_p2_regression_attribution_reproducer.py",
        "test_p3c_prose_candidate_delta.py", "test_plan_edit_feasibility_001.py", "test_plan_executability.py",
        "test_plan_external_package_capability_001.py", "test_plan_global_invariant_projection_001.py",
        "test_plan_obligation_superseded.py", "test_plan_schema.py", "test_plan_validation.py",
        "test_plan_verification_scope.py", "test_planner_candidate_evidence.py", "test_planner_context_fit.py",
        "test_planner_file_ownership.py", "test_planner_robust_001_repair.py", "test_planner_structured_output.py",
        "test_planner_target_consistency.py", "test_planner_test_stage_no_change.py",
        "test_planner_verification_contract.py", "test_platform_process_control_contract.py",
        "test_policy_enforcement.py", "test_policy_enforcement_adversarial.py", "test_prd006_candidate_workspace.py",
        "test_prd008_commit_state_gate.py", "test_prd008_recovery.py", "test_prd008_resume_fingerprints.py",
        "test_prd008_s4b_milestone_completion.py", "test_prd008_s4c_milestone_resume.py",
        "test_prd008a_plan_adapters.py", "test_prd008a_plan_executor.py", "test_prd008a_resume_convergence.py",
        "test_prd016_adaptive_budget.py", "test_prd016_token_budget.py", "test_prd017_fallback_transition.py",
        "test_prd019_milestone_route_resume.py", "test_prd020_milestone_requirements.py",
        "test_prd022_ownership_recovery.py", "test_prd026_retry_progress.py", "test_prd030_terminal_services.py",
        "test_prd031_coordinators.py", "test_prd031a_static_analysis.py", "test_prd032_chaos_commit.py",
        "test_prd032_chaos_runtime.py", "test_prd032_chaos_static_analysis.py", "test_prd032_planner_vocabulary.py",
        "test_prd032_planner_workspace_path.py", "test_prd032_terminal_commit_stop.py",
        "test_prompt_budget_fit_001ab.py", "test_prompt_budget_fit_001c.py", "test_prv17_preflight.py",
        "test_prv17_stage_contract_architecture.py", "test_reg_r1_workflow_reproducer.py",
        "test_reg_r2_workflow_reproducer.py", "test_regression_attribution.py",
        "test_repair_002_d1_candidate_gate_baseline.py", "test_repair_002_d2_structural_evidence.py",
        "test_repair_002_d3_file_resolution_scope.py", "test_repair_002_d4_identical_write.py",
        "test_repair_003_f1_residual_self_correction_rerun_environment_stop.py",
        "test_repair_003_f1_runtime_environment_stop.py", "test_repair_003_f3_suite_preservation_baseline_policy.py",
        "test_repair_003_p1_2_suite_preservation_attribution.py", "test_repair_003_p2_2_venv_environment_failure.py",
        "test_repair_contract.py", "test_repair_executor.py", "test_resume_integrity.py",
        "test_retry_inference_identity.py", "test_retry_package.py", "test_retry_policy.py",
        "test_self_correction.py", "test_subtask_checkpoint.py", "test_subtask_context_projection.py",
        "test_subtask_executor.py", "test_subtask_telemetry.py", "test_tool003_p2_oci_enforcement.py",
        "test_tool_subtask_hitl_confirmation.py", "test_val001_g1r3_retry_context.py", "test_workflow.py",
        "test_workflow_approval_policy_audit.py", "test_workflow_authorize_action.py", "test_workflow_controller.py",
        "test_workflow_controller_enforce.py", "test_workflow_execution_policy_config_wiring.py",
        "test_workflow_recovery_handback.py"
    }),
    "application": frozenset({
        "test_application_services.py", "test_application_write_services.py", "test_kup_catalog.py", "test_kup_change_review.py",
        "test_kup_config_approval.py", "test_kup_execution.py", "test_kup_project_context.py", "test_kup_project_init.py",
        "test_kup_runtime_command_review.py", "test_kup_workspace.py", "test_launch_approval.py", "test_run_service.py",
        "contracts/test_kriya_client_contract.py"
    }),
    "context": frozenset({
        "test_backend_readiness_004_platform_paths.py", "test_linux_oci_workspace_identity.py",
        "test_plat002_outside_workspace_identity.py", "test_request_context.py",
        "test_state001_checkpoint_workspace_identity.py", "test_workspace_identity.py"
    }),
    "authority": frozenset({
        "test_architecture_regression_index.py", "test_authority_cli_refusal.py", "test_authority_invariants.py", "test_authority_port.py",
        "test_risk_vocabulary_persistence.py", "test_approval_persistence.py",
        "test_backend_readiness_004_authority_request.py", "test_backend_readiness_v2_gradle_regression.py",
        "test_candidate_verification_binding.py", "test_corr016_planner_authority_gate.py",
        "test_d1_operation_mode_authority.py", "test_d2_validator_attribution_authority.py",
        "test_d8_terminal_toolchain_authority.py", "test_edit_safety_policy_audit.py",
        "test_empty_change_source_approval.py", "test_execution_policy_config.py",
        "test_gr0_negative_model_authority.py", "test_gr1b_spec_gate_model_authority.py",
        "test_kup_config_approval.py", "test_kup_content_authority.py", "test_launch_approval.py",
        "test_learn_egress_policy.py", "test_live_prd012_egress_injection.py",
        "test_llm_egress_policy_integration.py", "test_lr_r1_m1_authority_parse.py",
        "test_p2_compile_regression_attribution.py", "test_p2_regression_attribution_reproducer.py",
        "test_p3a_sent_request_anchor_authority.py", "test_policy_approval_rules.py",
        "test_policy_approved_sources.py", "test_policy_command_allowlist.py", "test_policy_enforcement.py",
        "test_policy_enforcement_adversarial.py", "test_policy_errors.py", "test_policy_execution.py",
        "test_policy_execution_sensitive_path_override.py", "test_policy_filesystem.py",
        "test_policy_filesystem_authorized_writer.py", "test_policy_git_destructive.py", "test_policy_injection.py",
        "test_policy_model.py", "test_policy_network_egress.py", "test_policy_package_supply_chain.py",
        "test_policy_telemetry.py", "test_policy_trust.py", "test_prd012_egress.py", "test_prd012_egress_docker.py",
        "test_prd012_network_inventory.py", "test_prd024_baseline_auto_policy.py",
        "test_prd028_authority_escalation.py", "test_reg_r1_pytest_regression_authority.py",
        "test_regression_attribution.py", "test_regression_unattributed_prose_001.py",
        "test_repair_003_f3_suite_preservation_baseline_policy.py", "test_retry_policy.py",
        "test_runtime_command_approval.py", "test_sec009_config_authority.py", "test_sec009_p2_authority_approval.py",
        "test_semantic_region_authority.py", "test_tool002_mcp_invocation_authority.py",
        "test_tool002_p2_invocation_approval.py", "test_tool002_p2_real_cli.py",
        "test_tool002_tool003_combined_closure.py", "test_tool003_mcp_capability_authority.py",
        "test_tool003_p2_deterministic.py", "test_tool003_p2_oci_enforcement.py", "test_validate_policy_audit.py",
        "test_validate_resource_authority.py", "test_verification_contract_003_authority.py",
        "test_web_policy_audit.py", "test_workflow_approval_policy_audit.py",
        "test_workflow_execution_policy_config_wiring.py", "test_worktree_policy_audit.py"
    }),
    "evidence": frozenset({
        "test_backend_readiness_004_evidence_tools.py", "test_batch6_live_evidence_status.py",
        "test_d5b_recovery_evidence.py", "test_decision_records.py", "test_fs1a_test_execution_evidence.py", "test_kup_evidence_call_content.py",
        "test_kup_evidence_change_content.py", "test_kup_evidence_cli.py", "test_kup_evidence_corruption_matrix.py",
        "test_kup_evidence_manifest.py", "test_kup_evidence_records.py", "test_kup_evidence_verify.py",
        "test_lr_r1_m1_0_inventory.py", "test_lr_r1_m1_attempt_iteration.py", "test_lr_r1_m1_authority_parse.py",
        "test_lr_r1_m1_candidate_gates.py", "test_lr_r1_m1_cli.py", "test_lr_r1_m1_doctor.py",
        "test_lr_r1_m1_equivalence.py", "test_lr_r1_m1_equivalence_scenarios.py", "test_lr_r1_m1_layout_tripwire.py",
        "test_lr_r1_m1_legacy_import.py", "test_lr_r1_m1_lv2_q4.py", "test_lr_r1_m1_mirroring.py",
        "test_lr_r1_m1_model_calls.py", "test_lr_r1_m1_native_wire_parity.py", "test_lr_r1_m1_reader_json_shape.py",
        "test_lr_r1_m1_reason_codes.py", "test_lr_r1_m1_recovery.py", "test_lr_r1_m1_retention.py",
        "test_lr_r1_m1_scopes.py", "test_lr_r1_m1_sections.py", "test_lr_r1_m1_store.py", "test_lr_r1_m1_t6_fixes.py",
        "test_lr_r1_m1_t6_paths.py", "test_lr_r1_m1_wire.py", "test_lr_r1_p5_integration_evidence.py",
        "test_model_evidence_hardening_001.py", "test_model_evidence_hardening_final.py",
        "test_planner_candidate_evidence.py", "test_prd011_toolchain_evidence.py", "test_prd025_verifier_evidence.py",
        "test_repair_002_d2_structural_evidence.py", "test_sec002_fail_closed_evidence.py",
        "test_ver004_pyproject_dependency_evidence.py", "contracts/test_evidence_state_stores_contract.py"
    }),
    "state": frozenset({
        "test_checkpoint_control_plane_hashes.py", "test_checkpoint_store.py", "test_control_artifact_persistence.py",
        "test_control_artifacts.py", "test_control_context.py", "test_control_contract_persistence.py",
        "test_control_contracts.py", "test_control_decisions.py", "test_control_persistence.py",
        "test_control_plane_end_to_end.py", "test_control_state.py", "test_control_telemetry.py", "test_history_store.py",
        "test_kup_acquisition.py", "test_kup_host_environment.py", "test_lr_r1_m1_retention.py",
        "test_plat039_trusted_control_paths.py", "test_platform_process_control_contract.py",
        "test_prd008_commit_state_gate.py", "test_prd008_recovery.py", "test_prd008_resume_fingerprints.py",
        "test_prd008_s4b_milestone_completion.py", "test_prd008_s4c_milestone_resume.py",
        "test_prd008a_cross_path.py", "test_prd008a_execution_plan.py", "test_prd008a_plan_adapters.py",
        "test_prd008a_plan_executor.py", "test_prd008a_resume_convergence.py",
        "test_prd019_milestone_route_resume.py", "test_reopened_project_history.py", "test_resume_integrity.py",
        "test_run_record.py", "test_state001_checkpoint_workspace_identity.py", "test_state_location.py",
        "test_subtask_checkpoint.py", "test_traces_command.py", "contracts/test_evidence_state_stores_contract.py"
    }),
    "config": frozenset({
        "test_autonomy_config_registry_hosts.py", "test_code_intel_config.py", "test_config.py",
        "test_config_command.py", "test_config_extra.py", "test_execution_policy_config.py",
        "test_kup_config_approval.py", "test_qual_config_001.py", "test_sec009_config_authority.py",
        "test_workflow_execution_policy_config_wiring.py", "test_environment_reader.py", "test_config_service.py",
        "contracts/test_config_resolution_contract.py"
    }),
    "provider": frozenset({
        "test_embedding_contract_001.py", "test_inf001_runtime_parity.py", "test_inf001_runtime_port.py",
        "test_learn_embedding_failure_warning.py", "test_live_prd013_016_model_runtime.py",
        "test_live_prd017_019_model_roles.py", "test_llm_egress_policy_integration.py", "test_llm_extra.py",
        "test_lr_r1_p1_capability_routing.py", "test_prd013_model_runtime.py", "test_prd014_model_qualification.py",
        "test_prd015_completion_result.py", "test_prd016_adaptive_budget.py", "test_prd016_allocation.py",
        "test_prd016_token_budget.py", "test_prd017_fallback_transition.py", "test_prd018_role_metrics.py",
        "test_prd019_milestone_route_resume.py", "test_prd019_model_routing.py", "test_prompt_budget_fit_001ab.py",
        "test_prompt_budget_fit_001c.py", "test_provider_contract_001.py", "test_provider_contract_001a.py",
        "test_provider_contract_native.py", "test_routing.py"
    }),
    "skills": frozenset({
        "test_auto_skills.py", "test_shared_skills_dir_guard.py", "test_skill_service.py", "test_skill_sources.py",
        "test_skills.py"
    }),
    "tools": frozenset({
        "test_backend_readiness_004_evidence_tools.py", "test_d8_terminal_toolchain_authority.py",
        "test_live_prd011_toolchain_parity.py", "test_mcp.py", "test_plugins.py", "test_plugins_command.py",
        "test_prd011_toolchain_evidence.py", "test_prd011_toolchain_fingerprint.py",
        "test_prd011_toolchain_identity.py", "test_prd011_toolchain_identity_oci.py",
        "test_prd011_toolchain_migration.py", "test_prd_tools.py", "test_sec003_mcp_env_isolation.py",
        "test_sec004_mcp_lifecycle.py", "test_tool001_autonomous_tool_execution.py",
        "test_tool002_mcp_invocation_authority.py", "test_tool002_p2_invocation_approval.py",
        "test_tool002_p2_real_cli.py", "test_tool002_tool003_combined_closure.py",
        "test_tool003_mcp_capability_authority.py", "test_tool003_p2_deterministic.py",
        "test_tool003_p2_oci_enforcement.py", "test_tool_service.py", "test_tool_subtask_hitl_confirmation.py",
        "test_tools.py", "test_tools_command.py"
    }),
    "execution": frozenset({
        "test_backend_readiness_v2_no_sandbox.py", "test_capability_adapters.py", "test_containment.py",
        "test_containment_gitfile_mask.py", "test_containment_oci.py", "test_containment_oci_registry_scoped_unit.py",
        "test_d2_validator_attribution_authority.py", "test_d3_diagnosis_mismatch_scope.py",
        "test_d3_runtime_prerequisite.py", "test_d4_runtime_entrypoint_ownership.py",
        "test_d5_runtime_resource_grounding.py", "test_direct_plan_real_maven.py",
        "test_gradle_wrapper_containment_001.py", "test_live_process_helper.py", "test_lsp.py",
        "test_platform_process_control_contract.py", "test_prd031a_semgrep_adapter.py",
        "test_prd031a_semgrep_live.py", "test_prd031a_static_analysis.py", "test_prd032_chaos_static_analysis.py",
        "test_process_controller.py", "test_process_controller_containment.py", "test_process_profile.py",
        "test_repair_002_d3_file_resolution_scope.py", "test_repair_002_d4_identical_write.py",
        "test_runtime_maven_acquisition.py", "test_sandbox.py", "test_service_runtime.py",
        "test_service_runtime_oci.py", "test_validate_maven_acquisition.py", "test_validate_oci.py",
        "test_validate_package_audit.py", "test_validate_policy_audit.py", "test_validate_resource_authority.py",
        "test_ver006_distrust_containment.py"
    }),
    "repository": frozenset({
        "test_atomic_write.py", "test_backend_final_closure_005_git_metadata.py",
        "test_backend_readiness_v2_terminal_masking_gate.py", "test_commit_mechanism.py",
        "test_d8_terminal_toolchain_authority.py", "test_edit_safety_policy_audit.py",
        "test_file_integrity_contract_001.py", "test_file_integrity_contract_001b.py",
        "test_prd004_commit_failure.py", "test_prd005_commit_transactions.py", "test_prd008_commit_state_gate.py",
        "test_prd030_terminal_services.py", "test_prd032_chaos_commit.py", "test_prd032_terminal_commit_stop.py",
        "test_worktree_canonical_root.py", "test_worktree_hooks.py", "test_worktree_policy_audit.py",
        "test_worktree_pollution_001.py"
    }),
    "knowledge": frozenset({
        "test_analyzer.py", "test_analyzer_cache.py", "test_cagc_ab_analyzer.py", "test_code_intel_chunks.py",
        "test_code_intel_callers_of.py", "test_code_intel_config.py", "test_code_intel_construction_sites.py", "test_code_intel_developer_t0.py",
        "test_code_intel_index_correctness.py", "test_code_intel_integration.py",
        "test_code_intel_localization_decision.py", "test_code_intel_planner_grounding.py",
        "test_code_intel_retrieval.py", "test_code_intel_retry_t0.py", "test_code_intel_service.py",
        "test_code_intel_structure.py", "test_demo_v2_knowledge_task.py", "test_demo_v2_knowledge_task_c2.py",
        "test_dependency_graph.py", "test_graph_context_empty_header_001.py", "test_graphify_oversize_request_001.py",
        "test_knowledge.py", "test_knowledge_extraction.py", "test_knowledge_readpath_001.py",
        "test_outbound_lookup.py", "test_prd027_context_certification.py", "test_prd027_precision_expansion_seeds.py",
        "test_prd027_retrieval_defects.py", "test_prd027_score_normalization_001.py"
    }),
    "qualification": frozenset({
        "test_doctor_command.py", "test_live_prd035_certification.py", "test_live_production_doctor.py",
        "test_lr_r1_m1_doctor.py", "test_model_qual_identity_001.py", "test_platform_release_identity.py",
        "test_prd014_model_qualification.py", "test_prd027_context_certification.py", "test_prd034_certification.py",
        "test_prd035_certification_records.py", "test_prd036_release_gate.py", "test_production_doctor.py",
        "test_qual_config_001.py", "test_qual_environment_identity.py", "test_qualification_artifact_stability_001.py"
    }),
    "adapters": frozenset({
        "test_authority_cli_refusal.py", "test_cli_smoke.py", "test_kup_cli.py", "test_kup_content_authority.py",
        "test_kup_display_goal.py", "test_kup_evidence_cli.py", "test_kup_request_fuzz.py", "test_kup_serve.py",
        "test_kup_write_boundary.py", "test_live_prd033_metrics.py", "test_lr_r1_m1_cli.py",
        "test_prd018_role_metrics.py", "test_prd033_events_and_cli.py", "test_prd033_metrics.py", "test_repl.py",
        "test_tool002_p2_real_cli.py"
    }),
    "architecture": frozenset({
        "test_architecture_regression_index.py", "test_auth_goal_contamination_001.py", "test_backlog_registry.py",
        "test_file_integrity_contract_001.py", "test_file_integrity_contract_001b.py",
        "test_knowledge_readpath_001.py", "test_lr_r1_m1_0_inventory.py", "test_platform_architecture_guard.py",
        "test_prd012_network_inventory.py", "test_prd030_terminal_services.py", "test_prd031_coordinators.py",
        "test_strict_doubles.py", "test_tool001_autonomous_tool_execution.py"
    }),
    "integration": frozenset({
        "test_direct_plan_real_maven.py", "test_live_prd032_chaos.py", "test_live_smoke.py",
        "test_plan_global_invariant_projection_001.py", "test_prd032_chaos_commit.py", "test_prd032_chaos_harness.py",
        "test_prd032_chaos_injection.py", "test_prd032_chaos_model.py", "test_prd032_chaos_runtime.py",
        "test_prd032_chaos_static_analysis.py", "test_prd032_planner_vocabulary.py",
        "test_prd032_planner_workspace_path.py", "test_prd032_terminal_commit_stop.py"
    }),
}
MODULE_TIER_DIRECTORIES = {"state_machine": "kernel", "architecture": "architecture", "integration": "integration"}
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_MODULE_MARKERS_BY_FILE = {}
for _marker, _names in MODULE_TIER_FILES.items():
    for _name in _names:
        _MODULE_MARKERS_BY_FILE.setdefault(_name, []).append(_marker)


def _module_markers(path):
    directory, name = os.path.split(str(path))
    if directory == _TESTS_DIR:
        return _MODULE_MARKERS_BY_FILE.get(name, [])
    parent, sub = os.path.split(directory)
    if parent == _TESTS_DIR and sub == "contracts":  # one shared suite per port: each file belongs to its port's module tier
        return _MODULE_MARKERS_BY_FILE.get(f"contracts/{name}", [])
    return [MODULE_TIER_DIRECTORIES[sub]] if parent == _TESTS_DIR and sub in MODULE_TIER_DIRECTORIES else []


# pyproject's addopts deselects these tiers by default, but an explicit `-m <module marker>` REPLACES that
# expression, so a module marker on one of their tests would pull a live/real-toolchain run into an ordinary
# module selection (W2 wave check: `-m adapters` selected test_live_prd033_metrics). They carry no module marker.
_DEFAULT_EXCLUDED_TIERS = ("live_model", "live_static_analysis", "real_toolchain")


def _in_default_excluded_tier(item):
    return any(marker.name in _DEFAULT_EXCLUDED_TIERS for marker in item.iter_markers())


# Parallel runs (`-n 8 --dist loadgroup`): every test that starts real
# containers runs on ONE worker, serially. Their leak checks list every
# kriya-oci-*/kriya-acq-* container on the daemon - deliberately global - so
# two such tests running at once see each other's live containers (measured:
# 7 parallel-only failures, zero real leftovers after the run). A real-Docker
# test is the one gated on Docker being there: a skip/skipif naming docker.
# Grouping by file text instead pinned ~540 tests (config tests that merely
# say "docker") to one worker and doubled the wall time.
def _needs_real_docker(item):
    return any("docker" in str(marker.kwargs.get("reason", "")).lower()
               for marker in item.iter_markers() if marker.name in ("skip", "skipif"))


# tryfirst: xdist's own hook turns the xdist_group marker into the node id
# suffix that --dist loadgroup schedules on; it must see the marker.
@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    import containment_census

    for item in items:
        entry = containment_census.classify(base_nodeid(item))
        if entry is not None and entry[0] == "H":
            # S8 deleted every legacy project-controlled host-mechanics test (their replacement controls are recorded in tests/containment_h_ledger.py); a new one
            # may not be added - there is no host execution left for it to characterize.
            raise pytest.UsageError(f"{item.nodeid} is classified H in tests/containment_census.py: S8 deleted every legacy host-execution test and no new one is allowed")
    for item in items:
        if item.path.name in STATE_MACHINE_TIER_FILES:
            item.add_marker(pytest.mark.state_machine)
        if not _in_default_excluded_tier(item):
            for marker in _module_markers(item.path):
                item.add_marker(getattr(pytest.mark, marker))
        if _needs_real_docker(item):
            item.add_marker(pytest.mark.xdist_group("docker"))


def strip_group_suffix(nodeid, group_names):
    """``nodeid`` without xdist's scheduling suffix: exactly ``@`` + the sorted xdist_group names joined by ``_``, and only at the very end.

    A parameter id may itself contain ``@`` (Java annotations: ``...[@Test-...]``); cutting at the last ``@`` truncated such ids (run 4: 8 false "missing"
    nodes in the tier audit). Nothing is stripped unless the id ends with the exact suffix xdist would have appended.
    """
    if not group_names:
        return nodeid
    suffix = "@" + "_".join(sorted(group_names))
    return nodeid[: -len(suffix)] if nodeid.endswith(suffix) else nodeid


def _xdist_group_names(item):
    # the same derivation xdist/remote.py uses: first positional argument, else ``name=``, else "default"
    return {str(marker.args[0] if marker.args else marker.kwargs.get("name", "default")) for marker in item.iter_markers("xdist_group")}


def base_nodeid(item):
    """The node id without xdist's ``@<group>`` suffix. xdist appends it only under ``--dist loadgroup``; in any other mode the id is untouched."""
    config = getattr(item, "config", None)  # a hand-built item in a collection-hook test has none: no xdist, nothing was appended
    if config is None or not config.getoption("loadgroup", False):
        return item.nodeid
    return strip_group_suffix(item.nodeid, _xdist_group_names(item))


@pytest.hookimpl(trylast=True, specname="pytest_collection_modifyitems")
def pytest_select_census_ids(config, items):
    """The exact-id selection runs LAST (after xdist rewrote the ids with its group suffix); a second hook of its own, never a shadow of the one above."""
    ids_file = config.getoption("--census-ids")
    if not ids_file:
        return
    import _census_selection

    kept, missing = _census_selection.select(items, _census_selection.read_ids(ids_file), key=base_nodeid)
    if missing:
        raise pytest.UsageError(f"--census-ids: {len(missing)} requested node id(s) were not collected (a qualification run must not silently omit a test): {missing[:5]}")
    config.hook.pytest_deselected(items=[item for item in items if item not in kept])
    items[:] = kept


def ungrouped_docker_ids(items):
    """Docker-grouped items whose node id did NOT receive xdist's ``@docker`` suffix. ``--dist loadgroup`` schedules on that suffix alone, so
    a missing one means the single-worker pin is silently off (MEASURED 2026-11-15: pytest 9.2.0 reads ``Item._id`` while pytest-xdist 3.8.0
    writes ``Item._nodeid``; real-container tests then ran on every worker and 22 global leak checks failed on each other's containers)."""
    return [item.nodeid for item in items if "docker" in _xdist_group_names(item) and not item.nodeid.endswith("@docker")]


@pytest.hookimpl(trylast=True, specname="pytest_collection_modifyitems")
def pytest_docker_pin_is_effective(config, items):
    """TEST-DOCKER-PIN-INERT-OFF-LOCK-001: in an xdist worker under ``--dist loadgroup`` the pin must be real, or the run refuses to start."""
    if not hasattr(config, "workerinput") or not config.getoption("loadgroup", False):
        return
    missing = ungrouped_docker_ids(items)
    if missing:
        raise pytest.UsageError(
            f"the docker single-worker pin is inert: {len(missing)} docker-grouped test(s) carry no @docker scheduling suffix (first: {missing[0]}). "
            "The installed pytest/pytest-xdist pair does not apply xdist_group; install the locked set: "
            "pip install -r requirements.txt && pip install -e . --no-deps")


_SKIPS = pytest.StashKey[list]()
_CERTIFICATION_CASES = pytest.StashKey[list]()
_KRIYA_IDENTITY_START = pytest.StashKey[dict]()
_ALLOWLIST = pytest.StashKey[tuple]()


def _certification_mode(config):
    return config.getoption("--certification") or os.environ.get("KRIYA_CERTIFICATION") == "1"


# TEST-HARNESS-SESSION-BASE-PATHNAME-REUSE-001: every pytest invocation gets a base directory whose pathname can never recur.
# pytest's own base is ``<temp root>/pytest-of-<user>/pytest-<N>`` with N = highest existing + 1, and a fully passing session removes
# its base, so the NEXT invocation is handed the same pathname (MEASURED 2026-11-11: three consecutive sessions on pytest-6539; the
# fully refused container sessions ran on such a recycled name). Here the temp root itself is a ``tempfile.mkdtemp`` directory - a
# random name, never derived from what exists - and pytest builds its usual tree beneath it (xdist workers included: popen-gwN lives
# under the controller's base). Whether this removes the backend's bind-source refusals is decided by the qualification, not asserted here.
SESSION_ROOT_PREFIX = "kriya-pytest-"
_SESSION_ROOT_MAX_AGE_SECONDS = 3 * 24 * 3600
_SESSION_ROOT = [None]   # this invocation's unique root (the controller's; None in an xdist worker or with an explicit --basetemp)


def _allocate_session_root(parent=None):
    """A new, empty, uniquely named directory for one pytest invocation (``tempfile.mkdtemp``: the name is random, so deleting an
    earlier root can never make its pathname come back)."""
    return tempfile.mkdtemp(prefix=SESSION_ROOT_PREFIX, dir=parent)


def _sweep_stale_session_roots(parent, now, max_age=_SESSION_ROOT_MAX_AGE_SECONDS):
    """Remove the session roots of long-finished invocations that were kept (a failed session keeps its base for diagnosis), so they
    do not pile up. Only this harness's own names, only when older than ``max_age``; a removed root's name is never handed out again."""
    removed = []
    try:
        entries = sorted(os.listdir(parent))
    except OSError:
        return removed
    for entry in entries:
        path = os.path.join(parent, entry)
        try:
            stale = entry.startswith(SESSION_ROOT_PREFIX) and os.path.isdir(path) and not os.path.islink(path) and now - os.path.getmtime(path) > max_age
        except OSError:
            continue
        if stale:
            _release_tree(path, ignore_errors=True)
            removed.append(path)
    return removed


def _use_a_session_unique_base(config):
    """Make pytest create its base temp under a fresh unique root, once, in the controller. A worker's base is given by its controller;
    an explicit ``--basetemp`` is the caller's own choice of pathname. ``PYTEST_DEBUG_TEMPROOT`` is pytest's standard temp-root knob: it
    is set only around the creation of the base and restored at once (nothing a test starts inherits it); a value the caller exported is
    honoured as the PARENT of the unique root."""
    factory = getattr(config, "_tmp_path_factory", None)
    if hasattr(config, "workerinput") or config.option.basetemp is not None or factory is None:
        return None
    import time

    given = os.environ.get("PYTEST_DEBUG_TEMPROOT")
    parent = given or tempfile.gettempdir()
    _sweep_stale_session_roots(parent, time.time())
    root = _allocate_session_root(parent)
    os.environ["PYTEST_DEBUG_TEMPROOT"] = root
    try:
        factory.getbasetemp()
    finally:
        if given is None:
            del os.environ["PYTEST_DEBUG_TEMPROOT"]
        else:
            os.environ["PYTEST_DEBUG_TEMPROOT"] = given
    _SESSION_ROOT[0] = root
    return root


def _release_session_root(root):
    """After the session: pytest has removed the base of a fully passing session; the now useless unique root goes too. A kept base
    (a failed test's directories) keeps its root. Nothing here can make a pathname recur."""
    import glob

    if root and not glob.glob(os.path.join(root, "pytest-of-*", "pytest-[0-9]*")):
        _release_tree(root, ignore_errors=True)


def pytest_report_header(config):
    if _SESSION_ROOT[0] is None:
        return None
    return f"kriya session base: {config._tmp_path_factory.getbasetemp()}"


def pytest_unconfigure(config):
    root, _SESSION_ROOT[0] = _SESSION_ROOT[0], None
    _release_session_root(root)


@pytest.hookimpl(trylast=True)   # after pytest's own tmpdir plugin created the factory this reads
def pytest_configure(config):
    from _certification import load_allowlist
    from _chaos_report import RESULTS

    config.stash[RESULTS] = []
    config.stash[_SKIPS] = []
    config.stash[_CERTIFICATION_CASES] = []
    # A malformed allowlist fails certification up front, never later.
    config.stash[_ALLOWLIST] = load_allowlist() if _certification_mode(config) else ()
    _use_a_session_unique_base(config)


def pytest_sessionstart(session):
    """PRD-035 revision binding: a live matrix records the Kriya identity it ran on, and refuses to start on a tracked worktree that is not its
    commit (such a run could never be bound to a revision)."""
    if not session.config.getoption("--model-certification"):
        return
    from _model_certification import kriya_identity

    identity = kriya_identity(str(session.config.rootpath), os.environ.get("KRIYA_RELEASE_CONFIG"))
    if not identity["tracked_worktree_clean"]:
        pytest.exit("PRD-035: the tracked worktree differs from HEAD; commit or stash first (the certification binds to the exact commit and tree)", returncode=2)
    session.config.stash[_KRIYA_IDENTITY_START] = identity


@pytest.fixture(scope="session", autouse=True)
def _interpreter_tools_on_path():
    """PRD-034: the environment under test is the interpreter running pytest.
    Tests that exercise Kriya running `python`/`pip` from PATH resolve them
    here, never from whatever the operator's shell happened to have first."""
    previous = os.environ.get("PATH", "")
    os.environ["PATH"] = os.pathsep.join([os.path.dirname(sys.executable), previous])
    yield
    os.environ["PATH"] = previous


def _audit_skip(item, report):
    """PRD-034: record every skip/xfail; in certification mode an
    unallowlisted one becomes a failure."""
    if not (report.skipped or hasattr(report, "wasxfail")):
        return
    from _certification import (
        declared_private_fixture,
        match_skip,
        not_applicable_equivalent,
        platform_satisfied,
        required_platform,
        skip_reason,
    )

    reason = str(getattr(report, "wasxfail", "")) or skip_reason(report.longrepr)
    entry, expired = match_skip(item.config.stash[_ALLOWLIST], item.nodeid, reason)
    allowed = entry is not None and not expired
    # A skip of a test that is mandatory on ANOTHER platform is PENDING evidence, not an allowed skip: it never counts as a pass (see
    # tests/_certification.py). On the required platform the same skip is unexpected like any other.
    markers = list(item.iter_markers())
    required = required_platform(markers)
    pending = required is not None and not platform_satisfied(required)
    # NOT APPLICABLE here (the mechanism is another platform's): an explicit, typed disposition naming the test that proves the invariant on THIS platform. Not an allowlist
    # entry; the execution audit requires the named equivalent to have passed.
    not_applicable = not_applicable_equivalent(markers)
    # EXTERNAL_PRIVATE_FIXTURE_REQUIRED: the fixture may not be redistributed to a hosted runner; the skip is recorded under its gate and discharged only by a bound private-gate record.
    private_fixture = declared_private_fixture(markers)
    item.config.stash[_SKIPS].append({
        "nodeid": item.nodeid, "phase": report.when, "reason": reason,
        "kind": "xfail" if hasattr(report, "wasxfail") else "skip",
        "allowlisted": entry.id if allowed else None, "expired_entry": entry.id if expired else None,
        "platform_pending": required if pending else None, "not_applicable": not_applicable, "external_private_fixture": private_fixture,
    })
    if _certification_mode(item.config) and not allowed and not pending and not_applicable is None and private_fixture is None:
        report.outcome = "failed"
        report.longrepr = (f"UNEXPECTED SKIP in certification mode: {reason}"
                           + (f" (allowlist entry {entry.id} expired)" if expired else ""))


def _record_chaos_phase(item, report):
    """PRD-032: every @chaos test's phases, verdict and observation."""
    marker = item.get_closest_marker("chaos")
    if marker is None:
        return
    from _chaos_report import PHASE_REPORTS, RESULTS, item_verdict

    phases = item.stash.setdefault(PHASE_REPORTS, {})
    phases[report.when] = report
    if report.when == "teardown":
        observation = next((value for key, value in item.user_properties if key == "chaos_observation"), None)
        item.config.stash[RESULTS].append({
            "scenario_id": marker.args[0], "nodeid": item.nodeid,
            "verdict": item_verdict(phases), "observation": observation,
        })


def _record_certification_case(item, report):
    """PRD-035: every live certification case's verdict and record."""
    marker = item.get_closest_marker("certification_case")
    if marker is None:
        return
    phases = item.stash.setdefault(_CERTIFICATION_PHASES, {})
    phases[report.when] = report
    if report.when == "teardown":
        from _chaos_report import item_verdict

        record = next((value for key, value in item.user_properties if key == "model_certification_case"), None)
        item.config.stash[_CERTIFICATION_CASES].append({
            "case_id": marker.args[0], "verdict": item_verdict(phases), "record": record or {},
        })


_CERTIFICATION_PHASES = pytest.StashKey[dict]()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.failed:
        item.stash[_TEST_FAILED] = True  # every phase: a setup/teardown error keeps the directories too
    _audit_skip(item, report)  # first: a certification failure is the verdict the chaos report records
    _record_chaos_phase(item, report)
    _record_certification_case(item, report)


@pytest.fixture
def requirements_closed():
    """S6 (C-02): the scripted run's requirements are closed at the one outcome owner, so a test that is about something else can
    still assert its run ENDS SUCCESS (``tests/_requirement_truth.py``). Opt in by naming the fixture; it is never autouse, and a
    test about the open run asserts ``applied_requirements_open`` instead."""
    from _requirement_truth import requirement_outcome_at_the_owner

    with requirement_outcome_at_the_owner():
        yield


@pytest.fixture
def bound_workspace(tmp_path):
    """W3-3: the test's ``tmp_path`` as a GIT-BACKED real workspace. The result-truth guards of ``kriya.workflow.file_resolution`` decide
    membership from the canonical bound tree (Git), never from a directory name, and a run only reaches them after ``create_git_worktree``
    has made the workspace a work tree; a plain directory is the typed ``BoundTreeError``. A fresh ``git init`` is enough: the test's files are
    untracked and not ignored, which the bound tree includes. Opt in by naming the fixture; it is never autouse."""
    import subprocess

    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True, env=env)
    return tmp_path


@pytest.fixture
def chaos_case(request, tmp_path):
    """PRD-032: the invariant checker of one @chaos scenario (tests/_chaos_harness.py)."""
    from _chaos_harness import close_case, open_case

    case = open_case(request, tmp_path)
    yield case
    close_case(request, case)


@pytest.fixture
def mcp_standin(monkeypatch):
    """The TEST-ONLY MCP containment stand-in (tests/_mcp_containment_standin.py), registered under its name for THIS test only: the contained branch of
    MCP startup, deterministic and without Docker. Not evidence of real isolation; production configuration cannot name it outside this fixture."""
    import _mcp_containment_standin
    from _mcp_containment_standin import STANDIN_BACKEND_NAME, ContainmentStandIn

    from kriya.tools import containment

    backend = ContainmentStandIn()
    monkeypatch.setitem(containment._PRODUCTION_BACKEND_REGISTRY, STANDIN_BACKEND_NAME, lambda: backend)  # noqa: SLF001 - the test-only seam
    monkeypatch.setattr(_mcp_containment_standin, "CURRENT", backend)
    return backend


@pytest.fixture(autouse=True)
def _containment_census_seam(request, monkeypatch):
    """S7: the closed migration census (tests/containment_census.py) decides what a test's harness provides, and fails a test that consults the canonical containment decision
    without a classification (the tripwire: a new migration-sensitive consumer cannot arrive unclassified).
    S: the shared mount-aware stand-in registered under the production name "oci" for THIS test only + the image-absent seam; F2: the image-absent seam only; N/H: nothing.
    A real-OCI (docker-grouped) test never gets a seam."""
    import containment_census

    from kriya.tools import containment

    entry = containment_census.classify(base_nodeid(request.node))
    seam = entry[0] if entry else None
    real_docker = _needs_real_docker(request.node)
    consulted = []
    original = containment._containment_is_mandatory

    @functools.wraps(original)
    def watching(autonomy, subject):
        consulted.append(subject)
        return original(autonomy, subject)

    monkeypatch.setattr(containment, "_containment_is_mandatory", watching)
    if not real_docker and seam in ("S", "F2"):
        from kriya.tools import containment_oci

        def image_absent(image):
            return containment_oci.ImageInspection(image, containment_oci.ImageInspectStatus.IMAGE_NOT_FOUND)

        monkeypatch.setattr(containment_oci, "local_image_inspection", image_absent)
    if not real_docker and seam == "S":
        from _containment_standin import MountAwareStandIn

        standin = MountAwareStandIn()
        monkeypatch.setitem(containment._PRODUCTION_BACKEND_REGISTRY, "oci", lambda: standin)  # noqa: SLF001 - the test-only seam
    yield
    if consulted and entry is None:
        pytest.fail(f"{request.node.nodeid} consults the canonical containment decision ({sorted(set(consulted))}) but is not classified in tests/containment_census.py - "
                    "add it (an exact id or its file rule) with its seam and class", pytrace=False)


def pytest_collection_finish(session):
    """PRD-034: the collected population, as the selection left it (``-m`` has already deselected); and the run's progress file."""
    census_path = session.config.getoption("--collection-census")
    progress_dir = session.config.getoption("--certification-report")
    if not census_path and not (progress_dir and not session.config.getoption("collectonly")):
        return
    from _certification_collection import census_record, tiers_of

    records = [census_record(base_nodeid(item), item.iter_markers(), _needs_real_docker(item)) for item in session.items]
    if census_path:
        from _certification_collection import write_census

        write_census(census_path, records, selection=session.config.getoption("-m") or "", args=list(session.config.invocation_params.args))
    if progress_dir and not session.config.getoption("collectonly"):
        from _certification_progress import ProgressWriter

        os.makedirs(progress_dir, exist_ok=True)
        tiers = {record["id"]: tiers_of(record) for record in records}
        _PROGRESS[0] = ProgressWriter(progress_dir, {item.nodeid: tiers.get(base_nodeid(item), ()) for item in session.items})
        from _mask_residue_sentinel import MaskResidueSentinel

        _MASK_SENTINEL[0] = MaskResidueSentinel(progress_dir, tempfile.gettempdir())


_PROGRESS: list = [None]  # the run's ProgressWriter (tests/_certification_progress.py), set when --certification-report is given
_MASK_SENTINEL: list = [None]  # CERT-TMP-MASK-RESIDUE-EXCLUSIVE-001: recording-only (tests/_mask_residue_sentinel.py), same activation as _PROGRESS


def pytest_runtest_logstart(nodeid, location):  # pylint: disable=unused-argument
    if _PROGRESS[0] is not None:
        _PROGRESS[0].start(nodeid)
    if _MASK_SENTINEL[0] is not None:
        _MASK_SENTINEL[0].start(nodeid)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_call(item):
    """The previous module's strict-config roots are no longer reachable here (its module/class fixtures are torn down): release them (CERT-TMP-GROWTH-001)."""
    from _strict_doubles import release_finished_modules

    release_finished_modules(item.nodeid.split("::", 1)[0])


def pytest_runtest_logreport(report):
    if _PROGRESS[0] is not None:
        _PROGRESS[0].report(report)
    if _MASK_SENTINEL[0] is not None and report.when == "teardown":
        _MASK_SENTINEL[0].end(report.nodeid)


def pytest_sessionfinish(session, exitstatus):
    from _strict_doubles import release_default_roots

    if _PROGRESS[0] is not None:
        _PROGRESS[0].finish(int(exitstatus))
    if _MASK_SENTINEL[0] is not None:
        _MASK_SENTINEL[0].finish()

    release_default_roots()
    model_dir = session.config.getoption("--model-certification")
    if model_dir:
        from _model_certification import build_report as build_model_report
        from _model_certification import kriya_identity
        from _model_certification import write_report as write_model_report

        start = session.config.stash.get(_KRIYA_IDENTITY_START, None)
        bound = None if start is None else {"start": start, "end": kriya_identity(str(session.config.rootpath), os.environ.get("KRIYA_RELEASE_CONFIG"))}
        write_model_report(model_dir, build_model_report(session.config.stash[_CERTIFICATION_CASES], bound))
    certification_dir = session.config.getoption("--certification-report")
    if certification_dir:
        from _certification import write_skips

        write_skips(certification_dir, session.config.stash[_SKIPS], bool(_certification_mode(session.config)))
    directory = session.config.getoption("--chaos-report")
    if not directory:
        return
    import platform
    import subprocess

    from _chaos_harness import SCENARIOS, SUPPORTING_SUITES
    from _chaos_report import RESULTS, build_report, write_report

    revision = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                              cwd=str(session.config.rootpath), check=False).stdout.strip() or None
    run = {"revision": revision, "python": platform.python_version(),
           "selection": session.config.getoption("-m") or "",
           "exit_status": int(session.exitstatus)}
    write_report(directory, build_report(session.config.stash[RESULTS], SCENARIOS, SUPPORTING_SUITES, run))


@pytest.fixture(autouse=True)
def _git_maintenance_cannot_race_a_repository_snapshot(request):
    """CERT-GIT-MAINTENANCE-CLASS-001 (tests/_git_quiescence.py): a test that lists ``.git`` / ``.git/objects`` of a repository whose fixture commit left git's detached auto-maintenance
    unguarded fails here, naming the helper. Derived from what the test actually ran; nothing to keep up to date. ``@pytest.mark.git_quiescence_exempt`` is for the tripwire's own tests only
    (tests/test_git_quiescence_tripwire.py pins that)."""
    _git_quiescence.begin_test(request.node.nodeid)
    yield
    if _git_quiescence.mode().startswith("report:"):          # the census mode: record, never fail
        _git_quiescence.report(_git_quiescence.violations_of_current_test(), _git_quiescence.mode()[len("report:"):], _git_quiescence.new_commit_records(request.node.nodeid))
        return
    if request.node.get_closest_marker("git_quiescence_exempt") or request.node.stash.get(_TEST_FAILED, False):
        return
    messages = _git_quiescence.judge(_git_quiescence.violations_of_current_test(), bool(request.node.get_closest_marker(_git_quiescence.PRODUCT_MARKER)))
    if messages:
        pytest.fail("\n".join(messages), pytrace=False)


@pytest.fixture
def keep_planned_units(monkeypatch):
    """EXECUTION-UNIT-SELECTION-001 (P3): a test about the machinery BETWEEN planned units (owner recovery across units, a
    later unit's own review, ...) keeps its units apart - the plans such tests script (dependent compile-only units) are
    otherwise executed as one cohesive unit under a non-human-in-the-loop mode. The REAL selection runs, asked as for a
    human-in-the-loop run (one approval boundary per unit), so the kept decision is the product's own. Opt in by name."""
    from kriya.workflow import enforce_loop, execution_units

    def _kept(plan, order, **kwargs):
        kwargs["human_in_the_loop"] = True
        return execution_units.select_execution_units(plan, order, **kwargs)

    monkeypatch.setattr(enforce_loop, "select_execution_units", _kept)
