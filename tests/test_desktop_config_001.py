"""DESKTOP-CONFIG-001 (owner GO 2026-12-10): the desktop edits a folder's own kriya.yaml THROUGH Kriya, model switching without a rebuild, field-level
authority for llm_chain, and skills.disabled. Model-free; each test names the decision it can change.

Driven through the real ConfigurationService (the use case behind KUP configuration.document / configuration.update) on a real folder holding Kriya's
qualified local profile - the exact document Project Setup writes and the owner edits.
"""
import json
import os
import shutil
from pathlib import Path

import pytest

import kriya.config.config as config_module
from kriya.application import configuration_edit
from kriya.application.services import ApplicationRefusal
from kriya.client.local import local_client

PROFILE = Path(config_module.__file__).with_name("qualified_local_profile.yaml")


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("KRIYA_MODEL_RUNTIME_PROBE", "0")
    workspace = tmp_path / "project"
    workspace.mkdir()
    text = PROFILE.read_text(encoding="utf-8").replace("runtime_profile: production\n", "runtime_profile: production\nunknown_note_kept: false # a comment kept\n", 1)
    (workspace / "kriya.yaml").write_text(text, encoding="utf-8")
    return str(workspace.resolve())


def _service(workspace):
    client = local_client()
    return client.configuration, client.context(workspace_root=workspace, request_id="t")


def _approve(conf, ctx, workspace):
    status = conf.approval_status(ctx, workspace)
    assert conf.approve(ctx, status["fingerprint"])["outcome"] == "approved"


def _profile_without_unknown(folder):
    # The plain qualified profile (the unknown key is only for the preservation test).
    path = Path(folder) / "kriya.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("unknown_note_kept: false # a comment kept\n", ""), encoding="utf-8")


def test_model_switch_keeps_comments_order_quotes_and_needs_no_reapproval(folder):
    """Decision: a model/sampling change of the primary AND of a fallback entry saves without asking for approval again (R2 projection), and the
    file keeps its comments, key order and quoting (round-trip edit)."""
    _profile_without_unknown(folder)
    conf, ctx = _service(folder)
    _approve(conf, ctx, folder)
    before = Path(folder, "kriya.yaml").read_text(encoding="utf-8")
    doc = conf.document(ctx, folder)
    assert doc["editable"] and doc["bindings"][0]["context_window_path"] == "llm.extra_body.options.num_ctx"  # the setting that decides the window
    result = conf.update(ctx, folder, doc["digest"], changes=[
        {"path": "llm.model", "value": "qwen4:latest"}, {"path": "llm.extra_body.options.num_ctx", "value": 32768},
        {"path": "llm_chain[0].model", "value": "qwen3-coder:30b-kriya-60a16193a400"}, {"path": "llm_chain[0].temperature", "value": 0.3}])
    assert result["outcome"] == "saved"
    assert result["changed_protected_fields"] == [] and result["approval_required"] is False, result
    after = Path(folder, "kriya.yaml").read_text(encoding="utf-8")
    assert after.splitlines()[:5] == before.splitlines()[:5]  # the header comment block
    assert 'model: "qwen4:latest"' in after and "num_ctx: 32768" in after and 'provider: "openai"' in after
    assert [line.split(":")[0] for line in after.splitlines() if line and not line.startswith((" ", "#"))] == \
        [line.split(":")[0] for line in before.splitlines() if line and not line.startswith((" ", "#"))]
    assert conf.approval_status(ctx, folder)["status"] == "approved"  # the existing approval still covers it
    # History of the previous bytes, outside the folder, private.
    history = Path(result["history_file"])
    assert history.read_text(encoding="utf-8") == before and not str(history).startswith(folder)
    assert oct(history.stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize("path,value", [("llm_chain[0].base_url", "http://127.0.0.1:11434/v1"), ("llm.context_policy.max_context_tokens", 131072),
                                        ("llm_chain[0].context_policy.max_context_tokens", 131072)])
def test_protected_changes_still_require_approval(folder, path, value):
    """Decision (negative control of the projection): an endpoint or resource-ceiling change - top level or inside a fallback entry - is reported as
    a protected change and the existing approval stops covering the configuration."""
    _profile_without_unknown(folder)
    conf, ctx = _service(folder)
    _approve(conf, ctx, folder)
    doc = conf.document(ctx, folder)
    result = conf.update(ctx, folder, doc["digest"], changes=[{"path": path, "value": value}])
    assert result["approval_required"] is True and result["changed_protected_fields"], result
    assert conf.approval_status(ctx, folder)["status"] == "required"


def test_adding_a_fallback_entry_changes_the_approved_value():
    """Decision: adding/reordering llm_chain entries is still bound by the approval (only the per-entry protected keys are projected)."""
    from kriya.config.authority import get_field_value

    one = {"llm_chain": [{"model": "a", "base_url": "http://localhost:11434/v1"}]}
    swapped = {"llm_chain": [{"model": "b", "base_url": "http://localhost:11434/v1", "temperature": 0.9}]}
    two = {"llm_chain": [{"model": "a", "base_url": "http://localhost:11434/v1"}, {"model": "b"}]}
    assert get_field_value(one, None, "llm_chain") == get_field_value(swapped, None, "llm_chain")
    assert get_field_value(one, None, "llm_chain") != get_field_value(two, None, "llm_chain")
    assert get_field_value({"llm_chain": "not-a-list"}, None, "llm_chain") == "not-a-list"  # anything else is bound whole


def test_stale_digest_and_invalid_schema_are_refused_and_nothing_is_written(folder):
    """Decision: another editor's change is never overwritten (CONFIGURATION_STALE), and a value the real schema refuses is never written."""
    _profile_without_unknown(folder)
    conf, ctx = _service(folder)
    doc = conf.document(ctx, folder)
    target = Path(folder, "kriya.yaml")
    target.write_text(target.read_text(encoding="utf-8") + "\n# edited elsewhere\n", encoding="utf-8")
    with pytest.raises(ApplicationRefusal) as stale:
        conf.update(ctx, folder, doc["digest"], changes=[{"path": "llm.temperature", "value": 0.5}])
    assert stale.value.reason_code == "CONFIGURATION_STALE"
    assert target.read_text(encoding="utf-8").endswith("# edited elsewhere\n")
    current = conf.document(ctx, folder)
    with pytest.raises(ApplicationRefusal) as invalid:
        conf.update(ctx, folder, current["digest"], changes=[{"path": "llm.temperature", "value": "hot"}])
    assert invalid.value.reason_code == "CONFIG_LOAD_FAILED"
    assert configuration_edit._digest(target.read_bytes()) == current["digest"]  # noqa: SLF001 - unchanged bytes
    assert not [name for name in os.listdir(folder) if "staging" in name]  # no staged file left behind


def test_unknown_fields_and_comments_survive_field_and_whole_document_edits(folder):
    """Decision: a setting Kriya does not model (an unknown key and its comment) survives a field save, and the advanced editor's whole-document save
    goes through the same validation and writes exactly the text sent; an invalid whole document writes nothing."""
    conf, ctx = _service(folder)
    doc = conf.document(ctx, folder)
    assert doc["load_error"] is None, doc["load_error"]
    saved = conf.update(ctx, folder, doc["digest"], changes=[{"path": "llm.temperature", "value": 0.4}])
    text = Path(folder, "kriya.yaml").read_text(encoding="utf-8")
    assert "unknown_note_kept: false # a comment kept" in text and saved["outcome"] == "saved"
    broken = text.replace("temperature: 0.4", "temperature: [hot]", 1)
    with pytest.raises(ApplicationRefusal) as invalid:
        conf.update(ctx, folder, saved["digest"], text=broken)
    assert invalid.value.reason_code == "CONFIG_LOAD_FAILED"
    assert Path(folder, "kriya.yaml").read_text(encoding="utf-8") == text
    edited = text.replace("# a comment kept", "# a comment edited by hand")
    result = conf.update(ctx, folder, saved["digest"], text=edited)
    assert result["outcome"] == "saved" and Path(folder, "kriya.yaml").read_text(encoding="utf-8") == edited


def test_inference_setting_change_changes_the_qualified_identity(folder):
    """Decision: a saved temperature change is a different inference identity of the binding (its qualification record stops matching); a saved
    endpoint change is not an inference-identity change (it is a runtime/authority change instead). Resolved exactly as a run resolves the file."""
    from kriya.core.inference_settings import role_inference_identities

    _profile_without_unknown(folder)
    conf, ctx = _service(folder)
    target = str(Path(folder, "kriya.yaml"))

    def identity():
        _state, cfg = configuration_edit._resolve(target)  # noqa: SLF001 - the layered resolution a run uses
        return [s.digest for _label, s in role_inference_identities(cfg, "developer", cfg.llm.model)]

    base = identity()
    conf.update(ctx, folder, conf.document(ctx, folder)["digest"], changes=[{"path": "llm.base_url", "value": "http://127.0.0.1:11434/v1"}])
    assert identity() == base
    conf.update(ctx, folder, conf.document(ctx, folder)["digest"], changes=[{"path": "llm.temperature", "value": 0.9}])
    assert identity() != base


def test_not_editable_without_a_folder_configuration(tmp_path, monkeypatch):
    """Decision: Settings never writes a configuration the folder does not own; it points to Project Setup."""
    monkeypatch.setenv("KRIYA_MODEL_RUNTIME_PROBE", "0")
    conf, ctx = _service(str(tmp_path.resolve()))
    doc = conf.document(ctx, str(tmp_path.resolve()))
    assert doc["editable"] is False and doc["not_editable_reason"] == "no_configuration"
    with pytest.raises(ApplicationRefusal):
        conf.update(ctx, str(tmp_path.resolve()), "sha256:" + "0" * 64, changes=[{"path": "llm.model", "value": "x"}])


def test_disabled_skill_is_not_loaded_and_is_reported(tmp_path):
    """Decision: skills.disabled removes the skill from what a run loads (no rules, no instructions) and reports it as found-but-disabled."""
    from kriya.skills.skill import SkillEngine

    root = tmp_path / "skills"
    for name in ("alpha", "beta"):
        (root / name).mkdir(parents=True)
        (root / name / "skill.yaml").write_text(f"name: {name}\ndescription: {name}\n", encoding="utf-8")
        (root / name / "rules.txt").write_text(f"rule of {name}\n", encoding="utf-8")
    engine = SkillEngine(str(root), load_global=False, load_cwd=False, workspace_path=str(tmp_path), disabled=["Beta"])
    engine.discover_and_load()
    assert [s.name for s in engine.list_skills()] == ["alpha"]
    assert list(engine.disabled_found) == ["beta"]
    control = SkillEngine(str(root), load_global=False, load_cwd=False, workspace_path=str(tmp_path))
    control.discover_and_load()
    assert sorted(s.name for s in control.list_skills()) == ["alpha", "beta"]


def test_preflight_names_unqualified_models_of_a_configured_production_folder(folder, monkeypatch):
    """Decision: a configured production folder whose model is not QUALIFIED is not Ready (MODELS_NOT_QUALIFIED, in admission's words), and is when
    admission is not enforced or every binding is qualified."""
    import kriya.core.model_qualification as mq
    from kriya.application import run as run_module

    _profile_without_unknown(folder)
    conf, ctx = _service(folder)
    _approve(conf, ctx, folder)
    from kriya.config.config import AppConfig, resolve_config_state
    with_cwd = os.getcwd()
    os.chdir(folder)
    try:
        cfg = AppConfig(**resolve_config_state().config_dict)
    finally:
        os.chdir(with_cwd)
    missing = {"role": "developer", "model": "qwen4:latest", "identity": "normal", "status": "MISSING",
               "reasons": ["no qualification record for this exact runtime and inference settings"], "admission": "caution"}
    refused = {"admitted": False, "reason_code": "MODEL_BINDING_NOT_QUALIFIED", "unqualified": [missing], "refused": [missing], "cautions": []}
    monkeypatch.setattr(mq, "run_admission", lambda config, workspace_root=None: refused)
    blocker, caution = run_module._configured_model_blocker(cfg, folder)  # noqa: SLF001
    assert blocker["code"] == "MODELS_NOT_QUALIFIED" and "qwen4:latest" in blocker["message"] and "MISSING" in blocker["message"]
    assert caution is None
    # MODEL-QUALIFICATION-ADVISORY-001: under advisory admission the same binding is Ready with one caution that says what is not known.
    failed_defensive = {**missing, "status": "NOT_QUALIFIED", "reasons": [
        "over_context_refusal: FAIL (not refused: the server reported evaluating the whole 81928-token prompt beyond the configured "
        "65536-token window - served, not truncated, by its own count (not recall-verified))"]}
    advisory = {"admitted": True, "reason_code": None, "unqualified": [failed_defensive], "refused": [], "cautions": [failed_defensive]}
    monkeypatch.setattr(mq, "run_admission", lambda config, workspace_root=None: advisory)
    blocker, caution = run_module._configured_model_blocker(cfg, folder)  # noqa: SLF001
    assert blocker is None and "qwen4:latest did not pass every qualification case" in caution and "served, not truncated" in caution
    incompatible = {**missing, "status": "NOT_QUALIFIED", "admission": "blocked", "admission_reasons": ["structured_json: FAIL (an operation every run uses)"]}
    monkeypatch.setattr(mq, "run_admission", lambda config, workspace_root=None: {
        "admitted": False, "reason_code": "MODEL_BINDING_INCOMPATIBLE", "unqualified": [incompatible], "refused": [incompatible], "cautions": []})
    blocker, caution = run_module._configured_model_blocker(cfg, folder)  # noqa: SLF001
    assert blocker["code"] == "MODELS_NOT_QUALIFIED" and "MODEL_BINDING_INCOMPATIBLE" in blocker["message"] and "structured_json" in blocker["message"]
    monkeypatch.setattr(mq, "run_admission", lambda config, workspace_root=None: {"admitted": True, "unqualified": [], "cautions": []})
    assert run_module._configured_model_blocker(cfg, folder) == (None, None)  # noqa: SLF001
    monkeypatch.setattr(mq, "admission_enforced", lambda config: False)
    monkeypatch.setattr(mq, "run_admission", lambda config, workspace_root=None: pytest.fail("not assessed when admission is not enforced"))
    assert run_module._configured_model_blocker(cfg, folder) == (None, None)  # noqa: SLF001


def test_kup_update_is_dispatched_and_refuses_ambiguous_requests(folder):
    """Decision: the KUP adapter forwards exactly one of changes_json / document and refuses both or neither before the service runs."""
    from kriya.kup.cli_ops import run_kup_operation

    _profile_without_unknown(folder)
    conf, ctx = _service(folder)
    digest = conf.document(ctx, folder)["digest"]
    both = run_kup_operation(None, {"operation": "configuration.update", "workspace": folder, "base_digest": digest, "changes_json": "[]", "document": "x: 1"})
    assert both["error"]["code"] == "INVALID_REQUEST"
    ok = run_kup_operation(None, {"operation": "configuration.update", "workspace": folder, "base_digest": digest,
                                  "changes_json": json.dumps([{"path": "llm.temperature", "value": 0.6}]), "validate_only": True})
    assert ok["data"]["outcome"] == "valid", ok
    assert configuration_edit._digest(Path(folder, "kriya.yaml").read_bytes()) == digest  # noqa: SLF001 - validate_only writes nothing
    shutil.rmtree(Path(folder) / ".kriya", ignore_errors=True)


def test_one_model_for_primary_and_fallback_is_refused_in_plain_words_and_nothing_is_written(folder):
    """Decision (owner 0.0.31 live, 2026-12-12): choosing the primary's model for the fallback too is refused as one plain sentence with the fix
    (reason model_binding_alias_conflict), not a raw validation dump, and the file is unchanged; a different fallback saves."""
    _profile_without_unknown(folder)
    conf, ctx = _service(folder)
    doc = conf.document(ctx, folder)
    target = Path(folder, "kriya.yaml")
    with pytest.raises(ApplicationRefusal) as same:
        conf.update(ctx, folder, doc["digest"], changes=[{"path": "llm.model", "value": "qwen4:latest"},
                                                         {"path": "llm_chain[0].model", "value": "qwen4:latest"}])
    assert same.value.reason_code == "CONFIG_LOAD_FAILED" and same.value.extra["reason"] == "model_binding_alias_conflict"
    assert "same model is chosen for two roles" in same.value.message and "ValidationError" not in same.value.message
    assert configuration_edit._digest(target.read_bytes()) == doc["digest"]  # noqa: SLF001 - unchanged bytes
    saved = conf.update(ctx, folder, doc["digest"], changes=[{"path": "llm.model", "value": "qwen4:latest"}])
    assert saved["outcome"] == "saved"


def test_run_bounds_are_shown_and_saved_through_settings(folder):
    """Decision: the time budget and the self-correction turns are in the Settings document (as the run resolves them) with their authority
    effect, and a save of 2700 s / 6 turns writes exactly those values and asks for no approval (the turn bound is repository-safe: only enabling
    the loop is authority; a budget up to the one-hour ceiling only tightens)."""
    _profile_without_unknown(folder)
    conf, ctx = _service(folder)
    doc = conf.document(ctx, folder)
    assert set(doc["review"]) >= {"generation_time_budget_seconds", "self_correction_loop_max_turns"}
    effects = {field["path"]: field for field in doc["fields"]}
    assert effects["autonomy.self_correction_loop_max_turns"]["approval"] == "not_required"
    result = conf.update(ctx, folder, doc["digest"], changes=[{"path": "autonomy.generation_time_budget_seconds", "value": 2700},
                                                              {"path": "autonomy.self_correction_loop_max_turns", "value": 6}])
    assert result["outcome"] == "saved" and result["changed_protected_fields"] == []
    after = conf.document(ctx, folder)["review"]
    assert after["generation_time_budget_seconds"] == 2700 and after["self_correction_loop_max_turns"] == 6


def test_models_list_reads_the_installed_models_through_the_model_runtime(folder, monkeypatch):
    """Decision (INF-001 seam, final certification 2026-12-18): ``models.list`` reads the installed models only through the model runtime's
    installed-models read (one native listing at the server root, never at ``/v1``), marks the configured ones, and reports an absent server
    as a problem string, never a raise."""
    from kriya.core import model_runtime

    _profile_without_unknown(folder)
    monkeypatch.setenv("KRIYA_MODEL_RUNTIME_PROBE", "1")
    calls = []

    def transport(url, payload, api_key):
        calls.append((url, payload))
        return {"models": [{"name": "zeta:1", "digest": "f" * 64, "size": 7, "details": {"family": "z"}}, "not-a-dict",
                           {"model": "qwen3-coder:30b-kriya-60a16193a400", "digest": "a" * 64, "size": "big",
                            "details": {"family": "qwen3", "parameter_size": "30B", "quantization_level": "Q4"}}]}

    monkeypatch.setattr(model_runtime, "_http_json", transport)
    conf, ctx = _service(folder)
    answer = conf.models(ctx, folder)
    # The listing is the first request; the rest are the qualification assessment's own runtime probes (the existing assessment).
    assert calls[0] == ("http://localhost:11434/api/tags", None) and not any("/v1/api/" in url for url, _ in calls)
    assert answer["problem"] is None
    assert answer["installed"] == [
        {"name": "qwen3-coder:30b-kriya-60a16193a400", "digest": "a" * 12, "size_bytes": None, "family": "qwen3", "parameter_size": "30B",
         "quantization": "Q4", "modified_at": None, "configured_as": "primary"},
        {"name": "zeta:1", "digest": "f" * 12, "size_bytes": 7, "family": "z", "parameter_size": None, "quantization": None, "modified_at": None,
         "configured_as": None}]

    def absent(url, payload, api_key):
        raise ValueError("connection refused")

    monkeypatch.setattr(model_runtime, "_http_json", absent)
    answer = conf.models(ctx, folder)
    assert answer["installed"] == [] and answer["problem"].startswith("the model server did not answer: connection refused")


def test_the_context_window_path_is_the_runtimes_option_only_when_the_raw_document_sets_it():
    """Decision: the form edits the explicit per-request option only when the document as written sets it (it wins over context_window)."""
    from kriya.core import model_runtime

    section, key = model_runtime.CONTEXT_WINDOW_REQUEST_OPTION
    assert model_runtime.context_window_option_path({section: {key: 0}}) == f"extra_body.{section}.{key}"
    assert model_runtime.context_window_option_path({section: {"temperature": 1}}) is None
    assert model_runtime.context_window_option_path({section: "x"}) is None
    assert model_runtime.context_window_option_path(None) is None
