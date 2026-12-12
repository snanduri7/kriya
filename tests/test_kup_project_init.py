"""project.initialize (PRODUCT-UX-COMPLETION): Project Setup writes Kriya's OWN recommended profile, validated by the real schema, only into a folder with no configuration.

Pins: the request carries nothing but the folder; the file is schema-valid and built from the packaged defaults; it never overwrites (kriya.yaml, kriya.yml, a dangling
symlink, a configuration that appears mid-write); it is written complete or not at all; it approves nothing (the protected settings it introduces still need the ordinary
configuration approval, which the GUI and the CLI share); and the module starts no process."""
from __future__ import annotations

import ast
import json
import os

import pytest
import yaml

import kriya.application.project_init as project_init_ops  # B3: Project Setup is ProjectService.initialize
from kriya.application.project_init import CONFIG_FILENAMES, recommended_profile
from kriya.config import AppConfig
from kriya.kup import policy, serve
from kriya.kup.cli_ops import run_kup_operation


@pytest.fixture
def folder(tmp_path):
    ws = tmp_path / "proj"
    ws.mkdir()
    return ws


@pytest.fixture(autouse=True)
def _own_authority_store(tmp_path, monkeypatch):
    monkeypatch.setenv("KRIYA_AUTHORITY_HOME", str(tmp_path / "authority"))


ASSESSED = []


@pytest.fixture(autouse=True)
def _qualified_host(monkeypatch):
    """The host assessment is the production admission's own (model_qualification.assess_role_bindings, which probes the model server);
    tests answer it. Default: every binding QUALIFIED. Records each assessed profile so a test can see what was assessed."""
    ASSESSED.clear()

    def qualified(profile, workspace):
        ASSESSED.append((profile, workspace))
        return ({"QUALIFIED"}, {"developer": [{"model": profile["llm"]["model"], "status": "QUALIFIED"}]},
                [{"model": profile["llm"]["model"], "answered": True, "problem": None}])
    monkeypatch.setattr(project_init_ops, "_assess_qualification", qualified)


def _init(ws):
    return run_kup_operation(AppConfig(), {"operation": "project.initialize", "workspace": str(ws)})


def test_creates_the_qualified_local_profile_after_assessing_it_on_this_host(folder):
    env = _init(folder)
    assert env["error"] is None, env["error"]
    data = env["data"]
    assert data["outcome"] == "created" and data["file"] == "kriya.yaml" and data["profile"] == project_init_ops.PROFILE_NAME
    text = (folder / "kriya.yaml").read_text(encoding="utf-8")
    parsed = yaml.safe_load(text)
    project_init_ops._effective(parsed)  # the real schema accepts exactly what was written, as load_config expands it
    assert parsed == recommended_profile() and parsed["runtime_profile"] == "production"  # production: admission refuses unqualified models
    assert parsed["workflow_controller"] == {"enabled": True, "mode": "enforce"}
    assert parsed["autonomy"]["mode"] == "human-in-the-loop" and parsed["autonomy"]["web_lookup_enabled"] is False
    assert parsed["autonomy"]["generation_time_budget_seconds"] == 3600 and parsed["autonomy"]["containment_backend"] == "oci"
    assert parsed["llm"]["model"] == "qwen3-coder:30b-kriya-60a16193a400"
    assert parsed["llm_chain"][0]["model"] == "qwen3.6:35b-a3b-q4_K_M-kriya-4c0c096ae6eb"
    assert parsed["llm"]["context_policy"] == {"max_context_tokens": 65536}
    assert data["summary"] == {"model": "qwen3-coder:30b-kriya-60a16193a400", "fallback_models": ["qwen3.6:35b-a3b-q4_K_M-kriya-4c0c096ae6eb"],
                               "workflow": "enforce", "changes": "held for your approval", "web_lookup": "off", "runtime_profile": "production",
                               "qualification": "QUALIFIED"}
    assert len(ASSESSED) == 1 and ASSESSED[0][0] == parsed and ASSESSED[0][1] == str(folder)  # exactly what is written was assessed
    # nothing outside the folder's configuration path, and no staging file left behind
    assert sorted(os.listdir(folder)) == ["kriya.yaml"]
    assert text.startswith("# Kriya project configuration - created by Project Setup.")


def test_no_path_or_state_setting_is_written_so_runs_use_the_operators_state_directory(folder):
    _init(folder)
    parsed = yaml.safe_load((folder / "kriya.yaml").read_text())
    assert "paths" not in parsed and "mcp" not in parsed and "search" not in parsed  # nothing that redirects state, tools or lookups


@pytest.mark.parametrize("existing", ["kriya.yaml", "kriya.yml"])
def test_never_overwrites_an_existing_configuration(folder, existing):
    (folder / existing).write_text("llm:\n  model: mine\n")
    env = _init(folder)
    assert env["error"]["code"] == policy.INVALID_REQUEST and env["error"]["reason"] == "already_configured"
    assert (folder / existing).read_text() == "llm:\n  model: mine\n"
    assert sorted(os.listdir(folder)) == [existing]


def test_a_dangling_symlink_named_like_the_config_counts_as_present_and_is_never_followed(folder, tmp_path):
    os.symlink(str(tmp_path / "elsewhere.yaml"), str(folder / "kriya.yaml"))
    env = _init(folder)
    assert env["error"]["reason"] == "already_configured"
    assert not (tmp_path / "elsewhere.yaml").exists()


def test_a_configuration_that_appears_while_writing_is_not_overwritten(folder, monkeypatch):
    real_link = os.link

    def racing_link(src, dst, *a, **k):
        (folder / "kriya.yaml").write_text("someone else wrote this\n")  # the race: it appears between the check and the link
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", racing_link)
    env = _init(folder)
    assert env["error"]["reason"] == "already_configured"
    assert (folder / "kriya.yaml").read_text() == "someone else wrote this\n"
    assert sorted(os.listdir(folder)) == ["kriya.yaml"]  # the staging file is gone too


def test_a_failed_write_leaves_no_partial_configuration(folder, monkeypatch):
    def failing_link(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "link", failing_link)
    env = _init(folder)
    assert env["error"]["code"] == policy.WORKSPACE_UNAVAILABLE and env["error"]["reason"] == "unwritable"
    assert os.listdir(folder) == []  # neither kriya.yaml nor a staging file


def test_a_folder_that_is_not_there_or_not_a_folder_is_refused(tmp_path):
    assert _init(tmp_path / "missing")["error"]["code"] == policy.WORKSPACE_UNAVAILABLE
    (tmp_path / "file.txt").write_text("x")
    assert _init(tmp_path / "file.txt")["error"]["code"] == policy.WORKSPACE_UNAVAILABLE


def test_it_approves_nothing_the_protected_settings_still_need_the_ordinary_approval(folder):
    before = run_kup_operation(AppConfig(), {"operation": "configuration.approval_status", "workspace": str(folder)})["data"]
    assert before["status"] == "not_required" and before["protected_fields"] == []  # a folder with no configuration needs no approval
    _init(folder)
    after = run_kup_operation(AppConfig(), {"operation": "configuration.approval_status", "workspace": str(folder)})["data"]
    assert after["status"] == "required" and after["can_approve"] is True and after["reason"] == "no_approval"
    assert {f["field"] for f in after["protected_fields"]} >= {"llm.base_url", "llm_chain", "workflow_controller.enabled", "workflow_controller.mode"}
    assert not os.path.exists(os.environ["KRIYA_AUTHORITY_HOME"]) or os.listdir(os.environ["KRIYA_AUTHORITY_HOME"]) == []  # nothing was approved on anyone's behalf
    # the GUI/CLI approval path then works on exactly what was written
    approved = run_kup_operation(AppConfig(), {"operation": "configuration.approve", "workspace": str(folder), "fingerprint": after["fingerprint"]})
    assert approved["error"] is None and approved["data"]["outcome"] == "approved"
    assert run_kup_operation(AppConfig(), {"operation": "execution.preflight", "workspace": str(folder)})["data"]["configuration"]["authority"]["status"] in ("approved", "no_findings")


def test_the_request_takes_exactly_a_workspace(folder):
    assert "project.initialize" in policy.OPERATIONS and serve.ARGUMENTS["project.initialize"] == frozenset({"workspace"})
    for extra in ({"workspace": str(folder), "model": "evil"}, {"workspace": str(folder), "yaml": "x: 1"}, {"workspace": str(folder), "path": "/etc"}):
        line = json.dumps({"id": "t1", "schema_version": 1, "operation": "project.initialize", "arguments": extra}).encode()
        assert "refusal" in serve.parse_request(line), extra
    assert run_kup_operation(AppConfig(), {"operation": "project.initialize"})["error"]["code"] == policy.INVALID_REQUEST  # and without a workspace there is nothing to do


def test_the_profile_is_pure_and_matches_the_schema():
    assert recommended_profile() == recommended_profile()
    project_init_ops._effective(recommended_profile())  # the schema, after load_config's runtime-profile expansion


def test_the_module_writes_one_file_and_starts_no_process():
    tree = ast.parse(open(project_init_ops.__file__, encoding="utf-8").read())
    imports = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not ({"subprocess", "shutil", "socket", "urllib", "requests", "httpx"} & imports)
    called = {f"{n.func.value.id}.{n.func.attr}" for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)}
    assert not ({"os.makedirs", "os.symlink", "os.rename", "os.replace", "os.remove", "os.rmdir", "os.system", "os.chmod"} & called)
    assert "os.link" in called and CONFIG_FILENAMES == ("kriya.yaml", "kriya.yml")


def test_a_profile_the_schema_rejects_is_never_written(folder, monkeypatch):
    bogus = recommended_profile()
    bogus["workflow_controller"]["mode"] = "bogus"
    monkeypatch.setattr(project_init_ops, "_packaged_profile", lambda: bogus)  # a defect in the packaged profile fails BEFORE any byte is written
    with pytest.raises(Exception):  # noqa: B017 - pydantic's ValidationError (or a typed refusal): either way, not a file
        env = _init(folder)
        assert env["error"] is not None
        raise RuntimeError("typed refusal")
    assert os.listdir(folder) == []


_PRIMARY_MODEL, _FALLBACK_MODEL = "qwen3-coder:30b-kriya-60a16193a400", "qwen3.6:35b-a3b-q4_K_M-kriya-4c0c096ae6eb"


@pytest.mark.parametrize("statuses,roles", [
    ({"NOT_EXACT"}, {"developer": [{"model": _PRIMARY_MODEL, "status": "NOT_EXACT", "admission": "blocked",
                                    "admission_reasons": ["the model runtime could not be identified"]}]}),   # model missing / server down
    ({"QUALIFIED", "NOT_QUALIFIED"}, {"developer": [{"model": _PRIMARY_MODEL, "status": "QUALIFIED", "admission": "admitted"},
                                                    {"model": _FALLBACK_MODEL, "status": "NOT_QUALIFIED", "admission": "blocked",
                                                     "admission_reasons": ["structured_json: FAIL (an operation every run uses)"]}]}),
    ({"STALE"}, {"planner": [{"model": _PRIMARY_MODEL, "status": "STALE"}]}),   # no admission outcome recorded: fail closed
])
def test_a_profile_admission_would_refuse_here_is_refused_and_nothing_is_written(folder, monkeypatch, statuses, roles):
    """DESKTOP-PROJECT-SETUP-UNQUALIFIED-PROFILE-001 + MODEL-QUALIFICATION-ADVISORY-001: fail closed - a binding admission would refuse
    (not served, unreachable, a failed operation case, or an entry with no admission outcome) is never written; the refusal names it."""
    monkeypatch.setattr(project_init_ops, "_assess_qualification", lambda profile, workspace: (statuses, roles, []))
    env = _init(folder)
    assert env["data"] is None and env["error"]["code"] == policy.INVALID_REQUEST
    assert env["error"]["reason"] == project_init_ops.MODEL_NOT_QUALIFIED
    bad = sorted({e["model"] + "=" + e["status"] for entries in roles.values() for e in entries if e["status"] != "QUALIFIED"})
    assert all(item in env["error"]["message"] for item in bad) and "nothing was written" in env["error"]["message"]
    assert os.listdir(folder) == []


@pytest.mark.parametrize("status,reason", [("MISSING", "no qualification record for this exact runtime and inference settings"),
                                           ("STALE", "the runtime fingerprint changed since qualification"),
                                           ("NOT_QUALIFIED", "over_context_refusal: FAIL")])
def test_a_profile_admitted_with_a_caution_is_written_and_says_what_is_not_known(folder, monkeypatch, status, reason):
    """MODEL-QUALIFICATION-ADVISORY-001 (owner GO 2026-12-12): qualification is advisory for ordinary development - a binding that is
    untested, stale or failed only a defensive case is written, and the preview and the creation both carry the caution."""
    roles = {"developer": [{"model": _PRIMARY_MODEL, "status": "QUALIFIED", "admission": "admitted"},
                           {"model": _FALLBACK_MODEL, "status": status, "reasons": [reason], "admission": "caution", "admission_reasons": []}]}
    monkeypatch.setattr(project_init_ops, "_assess_qualification", lambda profile, workspace: ({"QUALIFIED", status}, roles, []))
    data = _recommend(folder)["data"]
    assert data["qualified"] is False and data["admissible"] is True and data["can_initialize"] is True
    assert _FALLBACK_MODEL in data["caution"] and reason in data["caution"]
    env = _init(folder)
    assert env["error"] is None and env["data"]["outcome"] == "created"
    assert env["data"]["summary"]["qualification"] == "NOT_QUALIFIED" and _FALLBACK_MODEL in env["data"]["caution"]
    assert os.listdir(folder) == ["kriya.yaml"]


def test_an_assessment_that_cannot_run_is_a_refusal_not_a_qualification(folder, monkeypatch):
    def broken(profile, workspace):
        raise ConnectionError("model server unreachable")
    monkeypatch.setattr(project_init_ops, "_assess_qualification", broken)
    env = _init(folder)
    assert env["error"]["reason"] == project_init_ops.MODEL_NOT_QUALIFIED and "model server unreachable" in env["error"]["message"]
    assert os.listdir(folder) == []


def test_an_existing_configuration_is_never_assessed_or_changed(folder):
    (folder / "kriya.yaml").write_text("llm:\n  model: my-own-model\n", encoding="utf-8")
    env = _init(folder)
    assert env["error"]["reason"] == "already_configured" and ASSESSED == []
    assert (folder / "kriya.yaml").read_text(encoding="utf-8") == "llm:\n  model: my-own-model\n"


def test_the_real_assessment_is_the_production_admission_one_over_the_expanded_profile(folder, monkeypatch):
    """The default assessor calls model_qualification.assess_role_bindings (the doctor's and admission's) with the profile as load_config
    expands it (production sealed fields included), fresh, bound to the folder."""
    import kriya.core.model_qualification as mq  # the facade (kriya.qualification.service) re-exports its assess_with_probe
    import kriya.core.model_runtime as model_runtime
    seen = {}
    resolved = []

    from types import SimpleNamespace
    runtime = SimpleNamespace(provider_version="0.40.19", probe_errors=())

    def fake_resolve(config, model, *, fresh=False):
        resolved.append((model, fresh))
        if model.startswith("qwen3.6"):
            raise ConnectionError("connection refused")
        return runtime

    def fake_assess(config, *, workspace_root=None, runtimes=None, fresh=False):
        seen.update(model=config.llm.model, runtime_profile=config.runtime_profile, workspace=workspace_root, fresh=fresh,
                    shell_network=config.autonomy.shell_network, runtimes=dict(runtimes or {}))
        return {}, {"QUALIFIED"}
    monkeypatch.undo()  # drop the autouse answer: exercise the real _assess_qualification
    monkeypatch.setenv("KRIYA_AUTHORITY_HOME", str(folder.parent / "authority"))
    monkeypatch.setattr(mq, "assess_role_bindings", fake_assess)
    monkeypatch.setattr(model_runtime, "resolve_configured_model_runtime", fake_resolve)
    statuses, _roles, probes = project_init_ops._assess_qualification(recommended_profile(), str(folder))
    assert statuses == {"QUALIFIED"}
    primary, fallback = "qwen3-coder:30b-kriya-60a16193a400", "qwen3.6:35b-a3b-q4_K_M-kriya-4c0c096ae6eb"
    assert resolved == [(primary, True), (fallback, True)]  # each distinct model once, fresh
    # the resolved runtimes seed the one assessment; an unresolvable one is seeded None (the assessment's "not exact", never qualified)
    assert seen == {"model": primary, "runtime_profile": "production", "workspace": str(folder), "fresh": True, "shell_network": "denied",
                    "runtimes": {primary.casefold(): runtime, fallback.casefold(): None}}
    assert probes == [{"model": primary, "answered": True, "problem": None},
                      {"model": fallback, "answered": False, "problem": "ConnectionError: connection refused"}]


def test_the_documented_template_is_the_packaged_profile():
    """docs/templates/kriya.local-qualified.yaml (the daily-use guide) and the packaged profile cannot drift apart."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    documented = yaml.safe_load(open(os.path.join(root, "docs", "templates", "kriya.local-qualified.yaml"), encoding="utf-8"))
    assert documented == recommended_profile()


# ------------------------------------------------------------------ project.recommendation (DESKTOP-ONBOARDING-001)
def _recommend(ws=None):
    request = {"operation": "project.recommendation"}
    if ws is not None:
        request["workspace"] = str(ws)
    return run_kup_operation(AppConfig(), request)


def test_the_preview_is_exactly_what_setup_then_writes(folder):
    """One source of truth: the previewed document is byte-for-byte the file Create Project Configuration writes, and the preview writes nothing."""
    preview = _recommend(folder)
    assert preview["error"] is None, preview["error"]
    data = preview["data"]
    assert os.listdir(folder) == []  # read-only
    assert data["qualified"] is True and data["can_initialize"] is True and data["existing_configuration"] is None and data["problems"] == []
    assert yaml.safe_load(data["document"]) == recommended_profile()
    assert data["summary"]["model"] == "qwen3-coder:30b-kriya-60a16193a400" and data["summary"]["qualification"] == "QUALIFIED"
    assert data["summary"]["time_budget_seconds"] == 3600 and data["summary"]["contained_execution"] == "oci" and data["summary"]["context_window"] == 65536
    assert data["model_server"] == {"base_url": "http://localhost:11434/v1", "answered": True,
                                    "probes": [{"model": "qwen3-coder:30b-kriya-60a16193a400", "answered": True, "problem": None}]}
    assert data["bindings"] == [{"role": "developer", "model": "qwen3-coder:30b-kriya-60a16193a400", "identity": None, "status": "QUALIFIED", "reasons": []}]
    created = _init(folder)
    assert created["error"] is None
    assert (folder / "kriya.yaml").read_text(encoding="utf-8") == data["document"]
    assert {k: v for k, v in data["summary"].items() if k in created["data"]["summary"]} == created["data"]["summary"]


def test_without_a_folder_it_is_the_host_level_answer():
    data = _recommend()["data"]
    assert data["workspace"] is None and data["existing_configuration"] is None and data["qualified"] is True
    assert ASSESSED[-1][1] is None  # assessed with no workspace binding


def test_qualification_that_changes_after_the_preview_is_rechecked_at_creation(folder, monkeypatch):
    assert _recommend(folder)["data"]["can_initialize"] is True
    monkeypatch.setattr(project_init_ops, "_assess_qualification", lambda profile, workspace: (
        {"NOT_EXACT"}, {"developer": [{"model": profile["llm"]["model"], "status": "NOT_EXACT", "admission": "blocked"}]}, []))
    env = _init(folder)
    assert env["error"]["reason"] == project_init_ops.MODEL_NOT_QUALIFIED and "NOT_EXACT" in env["error"]["message"]
    assert os.listdir(folder) == []


@pytest.mark.parametrize("statuses", [{"NOT_EXACT"}, {"QUALIFIED", "NOT_EXACT"}])
def test_an_unqualified_preview_says_so_and_setup_refuses_on_the_same_answer(folder, monkeypatch, statuses):
    roles = {"developer": [{"model": f"m-{status}", "status": status} for status in sorted(statuses)]}
    monkeypatch.setattr(project_init_ops, "_assess_qualification", lambda profile, workspace: (statuses, roles, []))
    data = _recommend(folder)["data"]
    assert data["qualified"] is False and data["can_initialize"] is False and data["summary"]["qualification"] == "NOT_QUALIFIED"
    bad = sorted(f"m-{s}={s}" for s in statuses if s != "QUALIFIED")
    assert data["problems"] == bad
    env = _init(folder)
    assert env["error"]["reason"] == project_init_ops.MODEL_NOT_QUALIFIED and all(item in env["error"]["message"] for item in bad)
    assert os.listdir(folder) == []


def test_an_assessment_that_cannot_run_previews_as_not_qualified(folder, monkeypatch):
    def broken(profile, workspace):
        raise ConnectionError("model server unreachable")
    monkeypatch.setattr(project_init_ops, "_assess_qualification", broken)
    data = _recommend(folder)["data"]
    assert data["qualified"] is False and data["can_initialize"] is False
    assert data["problems"] == ["ConnectionError: model server unreachable"] and data["model_server"]["answered"] is False


def test_a_folder_with_a_configuration_is_reported_and_left_byte_for_byte(folder):
    original = b"llm:\n  model: my-own-model\n# keep me\r\n"
    (folder / "kriya.yml").write_bytes(original)
    data = _recommend(folder)["data"]
    assert data["existing_configuration"] == "kriya.yml" and data["can_initialize"] is False
    assert _init(folder)["error"]["reason"] == "already_configured"
    assert (folder / "kriya.yml").read_bytes() == original and sorted(os.listdir(folder)) == ["kriya.yml"]


def test_the_recommendation_takes_at_most_a_workspace_and_loads_no_service_configuration(folder):
    assert "project.recommendation" in policy.OPERATIONS and serve.ARGUMENTS["project.recommendation"] == frozenset({"workspace"})
    assert "project.recommendation" in serve.NO_CONFIGURATION_OPERATIONS
    for extra in ({"workspace": str(folder), "model": "evil"}, {"profile": "x"}):
        line = json.dumps({"id": "t1", "schema_version": 1, "operation": "project.recommendation", "arguments": extra}).encode()
        assert "refusal" in serve.parse_request(line), extra
    assert _recommend(folder.parent / "missing")["error"]["code"] == policy.WORKSPACE_UNAVAILABLE
    caps = run_kup_operation(AppConfig(), {"operation": "capabilities"})["data"]
    assert "project.recommendation" in caps["operations"]


def test_the_profile_leaves_skills_to_the_defaults_so_the_folder_preview_is_what_setup_yields():
    """DESKTOP-ONBOARDING-001: the Configure Project card previews Skills with skills.list on the still-unconfigured folder (the defaults). That is
    truthful only while the written profile carries no skills setting of its own."""
    assert "skills" not in recommended_profile()
    defaults = AppConfig().skills
    effective = project_init_ops._effective(recommended_profile()).skills
    assert (effective.load_global, effective.load_cwd) == (defaults.load_global, defaults.load_cwd)


@pytest.mark.parametrize("label,provider_version,probe_errors,answered,problem", [
    ("server down", "unavailable", ("/api/version: <urlopen error [Errno 61] Connection refused>",), False,
     "/api/version: <urlopen error [Errno 61] Connection refused>"),
    ("model absent, server up", "0.40.19", ("/api/tags: model 'm' is not served by this endpoint",), True, "/api/tags: model 'm' is not served by this endpoint"),
    ("served", "0.40.19", (), True, None),
])
def test_the_probe_reports_the_server_as_answering_only_when_it_reported_its_version(monkeypatch, label, provider_version, probe_errors, answered, problem):
    """MEASURED 2026-12-03 against the real host: resolution does not raise for an unreachable server; it returns a fingerprint with
    provider_version "unavailable" and the /api/version error (the fixture-only UI tests could not see this)."""
    from types import SimpleNamespace

    import kriya.core.model_qualification as mq
    import kriya.core.model_runtime as model_runtime
    monkeypatch.setattr(model_runtime, "resolve_configured_model_runtime",
                        lambda config, model, *, fresh=False: SimpleNamespace(provider_version=provider_version, probe_errors=probe_errors))
    monkeypatch.setattr(mq, "assess_role_bindings", lambda config, **_k: ({}, {"RUNTIME_NOT_EXACT"}))
    _roles, _statuses, probes = mq.assess_with_probe(project_init_ops._effective(recommended_profile()))
    assert probes[0] == {"model": "qwen3-coder:30b-kriya-60a16193a400", "answered": answered, "problem": problem}, label


def test_the_packaged_profile_admits_the_targeted_retry_live_0_0_27_was_refused():
    """GEN-BUDGET-0.0.29 / DEVELOPER-SELF-CORRECTION-TURNS-001: the packaged profile, loaded through the real schema, replayed on the measured
    refusal of live 20261211T212328-5bef7c06 (s8's targeted retry: 2168.9 s of the run used, a measured 166.8 s per file + the unchanged
    120 s gate reserve = 286.8 s required). Refused at 2400 s exactly as live; admitted at the packaged 3600 s. The reserve is not touched."""
    import time
    import types

    from kriya.workflow.attempt import _ensure_generation_time_budget
    from kriya.workflow.failure import QualityGateFailure
    from kriya.workflow.state import GenerationState
    from tests._strict_doubles import strict_kernel

    config = project_init_ops._effective(recommended_profile())
    autonomy = config.autonomy
    assert (autonomy.generation_time_budget_seconds, autonomy.generation_gate_reserve_seconds, autonomy.self_correction_loop_max_turns) == (3600, 120, 8)

    def state():
        measured = GenerationState()
        measured.budget_started_monotonic = time.monotonic() - 2168.9
        measured.generation_timings = [{"duration_seconds": 166.8, "file_count": 1, "model": "m"}]
        return measured
    _ensure_generation_time_budget(state(), types.SimpleNamespace(kernel=strict_kernel(config)), file_count=1, active_model="m")  # admitted
    live = config.model_copy(update={"autonomy": autonomy.model_copy(update={"generation_time_budget_seconds": 2400})})
    with pytest.raises(QualityGateFailure, match=r"with 23[01]\.\ds remaining; estimated generation plus gate reserve requires 286\.8s"):
        _ensure_generation_time_budget(state(), types.SimpleNamespace(kernel=strict_kernel(live)), file_count=1, active_model="m")
