"""DESKTOP-CONFIG-001 (owner GO 2026-12-10): the desktop's read/write access to a folder's OWN ``kriya.yaml`` - the configuration a run in that
folder resolves - plus a lightweight list of the models the configured Ollama server has installed.

Kriya stays the only writer and the only judge. The renderer sends a folder, the digest of the document it was shown, and either typed field
edits or a whole document; this module:

* edits only the folder's own discovered ``kriya.yaml``/``kriya.yml`` (never an installation file, a file elsewhere, or a symlink);
* refuses a stale base (``CONFIGURATION_STALE``: the file's bytes changed since they were shown - another editor's change is never overwritten);
* builds the candidate with a round-trip YAML editor (comments, key order, quoting and unknown valid fields are kept);
* validates the candidate EXACTLY as a run would resolve it - ``resolve_config_state`` (sources, runtime-profile expansion, production seal,
  closed vocabularies, authority classification) and the real ``AppConfig`` schema - from a staged file in the same folder, so relative paths and
  containment are judged against the same anchor;
* writes atomically (stage, re-check the base digest, rename), keeping the file mode, and keeps the previous bytes as private history OUTSIDE the
  workspace (``<state>/config-history/<project>/``, 0600);
* reports what the change means: which operator-controlled (protected) settings changed - they need the ordinary configuration approval, which
  this module never gives - and every model binding's qualification status under the saved settings, assessed by the one assessment production
  admission uses (``assess_role_bindings``). Nothing here approves, qualifies, starts a run or bypasses admission.

``models`` performs no inference and no qualification: one ``GET /api/tags`` on the configured local server for the installed list, and the
existing qualification assessment for the CONFIGURED bindings only.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from kriya.application.services import (
    CONFIG_LOAD_FAILED,
    CONFIGURATION_STALE,
    INVALID_REQUEST,
    WORKSPACE_UNAVAILABLE,
    ApplicationRefusal,
)
from kriya.foundation.redaction import redact_text, safe_endpoint

CONFIG_FILENAMES = ("kriya.yaml", "kriya.yml")
MAX_DOCUMENT_BYTES = 256 * 1024
MAX_CHANGES = 64
HISTORY_KEEP = 50
# A field path: dotted keys, each optionally indexed (``llm_chain[1].model``). Keys are YAML mapping keys of the configuration.
_SEGMENT = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_]{0,63})(?:\[(?P<index>[0-9]{1,3})\])?$")
MAX_PATH_CHARS = 256
# The inference identity a qualification record binds (MODEL-QUAL-IDENTITY-001): changing one of these on a binding makes its record stale.
MODEL_BINDING_ALIAS_CONFLICT_CODE = "MODEL_BINDING_ALIAS_CONFLICT"  # kriya/config/config.py C-09 validator's message prefix
_INFERENCE_KEYS = ("model", "temperature", "reasoning", "reviewer_temperature", "retry_temperature", "extra_body", "context_window")

# Reason codes of a refused edit (closed table).
NOT_EDITABLE_REASONS = {
    "no_configuration": "This folder has no kriya.yaml yet. Create one with Project Setup first; Settings then edits it.",
    "not_in_folder": "The configuration in effect is not this folder's own kriya.yaml (it comes from the Kriya installation or elsewhere), so it is not edited here.",
    "symlink": "This folder's kriya.yaml is a symbolic link; Kriya does not write through links. Edit the target file directly.",
    "too_large": "This folder's kriya.yaml is larger than Settings edits; edit it in your editor.",
    "unreadable": "This folder's kriya.yaml cannot be read.",
}


def _yaml():
    from ruamel.yaml import YAML

    handler = YAML(typ="rt")
    handler.preserve_quotes = True
    handler.width = 4096
    handler.indent(mapping=2, sequence=4, offset=2)
    return handler


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _refuse(message: str, reason: str, code: str = INVALID_REQUEST) -> ApplicationRefusal:
    return ApplicationRefusal(code, message, reason=reason)


# --- the folder's own file -----------------------------------------------------------------------------------------------------------------------

def own_configuration_file(workspace: str) -> Tuple[Optional[str], Optional[str]]:
    """(path, None) for the folder's own configuration file, or (None, reason) when there is none Settings may edit."""
    found = [os.path.join(workspace, name) for name in CONFIG_FILENAMES if os.path.lexists(os.path.join(workspace, name))]
    if not found:
        return None, "no_configuration"
    path = found[0]
    if os.path.islink(path):
        return None, "symlink"
    try:
        if os.stat(path).st_size > MAX_DOCUMENT_BYTES:
            return None, "too_large"
    except OSError:
        return None, "unreadable"
    return path, None


def _read(path: str) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as handle:
        return handle.read(MAX_DOCUMENT_BYTES + 1)


# --- path edits ----------------------------------------------------------------------------------------------------------------------------------

def parse_path(path: Any) -> List[Tuple[str, Optional[int]]]:
    if not isinstance(path, str) or not path or len(path) > MAX_PATH_CHARS:
        raise _refuse("each change needs a field path such as llm.model or llm_chain[0].temperature", "invalid_path")
    parts = []
    for segment in path.split("."):
        match = _SEGMENT.match(segment)
        if match is None:
            raise _refuse(f"{path!r} is not a field path (dotted keys, optional [index])", "invalid_path")
        parts.append((match.group("key"), int(match.group("index")) if match.group("index") is not None else None))
    return parts


def _check_value(value: Any, path: str) -> Any:
    """Plain YAML scalars and lists/maps of them only; ``None`` deletes the key."""
    if value is None or isinstance(value, (bool, int, float, str)):
        if isinstance(value, str) and len(value) > 4096:
            raise _refuse(f"the value for {path} is too long", "invalid_value")
        return value
    if isinstance(value, list) and len(value) <= 256:
        return [_check_value(item, path) for item in value]
    if isinstance(value, dict) and len(value) <= 64 and all(isinstance(k, str) for k in value):
        return {k: _check_value(v, path) for k, v in value.items()}
    raise _refuse(f"the value for {path} is not a plain setting value", "invalid_value")


def apply_change(document: Any, path: str, value: Any) -> None:
    """Set (or, for ``None``, remove) ``path`` in the round-trip ``document`` in place. Missing mappings are created; a list index may address an
    existing entry or exactly one past the end (append). Comments and the order of everything else are untouched."""
    from ruamel.yaml.comments import CommentedMap

    parts = parse_path(path)
    value = _check_value(value, path)
    node = document
    for position, (key, index) in enumerate(parts):
        last = position == len(parts) - 1
        if not isinstance(node, dict):
            raise _refuse(f"{path}: {key!r} is not inside a mapping in this document", "invalid_path")
        if index is None:
            if last:
                if value is None:
                    node.pop(key, None)
                else:
                    node[key] = value
                return
            if key not in node or node[key] is None:
                if value is None:
                    return
                node[key] = CommentedMap()
            node = node[key]
            continue
        sequence = node.get(key)
        if sequence is None:
            if value is None:
                return
            if index != 0:
                raise _refuse(f"{path}: {key} has no entry {index}", "invalid_path")
            from ruamel.yaml.comments import CommentedSeq

            sequence = node[key] = CommentedSeq()
        if not isinstance(sequence, list):
            raise _refuse(f"{path}: {key} is not a list in this document", "invalid_path")
        if index > len(sequence) or (index == len(sequence) and value is None):
            raise _refuse(f"{path}: {key} has no entry {index}", "invalid_path")
        if last:
            if value is None:
                del sequence[index]
            elif index == len(sequence):
                sequence.append(value)
            else:
                sequence[index] = value
            return
        if index == len(sequence):
            sequence.append(CommentedMap())
        node = sequence[index]


def _dump(document: Any) -> str:
    stream = io.StringIO()
    _yaml().dump(document, stream)
    return stream.getvalue()


# --- validation as a run resolves it --------------------------------------------------------------------------------------------------------------

def _protected_values(state) -> Dict[str, str]:
    """{protected field path: canonical JSON of the value an approval binds} for a resolution state."""
    from kriya.config.authority import get_field_value

    values: Dict[str, str] = {}
    for violation in state.violations:
        top, _, leaf = violation.field_path.rpartition(".")
        value = get_field_value(state.config_dict, top or None, leaf if top else violation.field_path)
        values[violation.field_path] = json.dumps(value, sort_keys=True, default=str)
    return values


def _resolve(config_path: Optional[str] = None):
    from kriya.config.config import AppConfig, resolve_config_state

    state = resolve_config_state(config_path)
    return state, AppConfig(**state.config_dict)


def _validate_candidate(target: str, text: str):
    """Stage ``text`` next to ``target`` and resolve it as a run would (the caller stands in the folder). Returns (staging path, state, cfg); the
    staging file is removed on refusal and left for the caller to rename on success."""
    staging = os.path.join(os.path.dirname(target), f".{os.path.basename(target)}.staging-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    try:
        state, cfg = _resolve(staging)
    except Exception as error:  # noqa: BLE001 - every resolution/schema failure of the candidate is the typed refusal below
        _unlink(staging)
        if MODEL_BINDING_ALIAS_CONFLICT_CODE in str(error):
            # The one refusal a Settings user meets by choosing one model for two roles (C-09): said in the editor's words, with the fix.
            raise _refuse("the configuration was not saved: the same model is chosen for two roles (for example Primary and Fallback) with "
                          "different settings, and a model name can have only one set of settings. Choose a different model for one of them "
                          "(a fallback to the same model would only retry the model that just failed).",
                          "model_binding_alias_conflict", CONFIG_LOAD_FAILED) from error
        raise _refuse(f"the configuration was not saved: it does not validate ({type(error).__name__}: {redact_text(str(error))[:600]})",
                      "invalid_configuration", CONFIG_LOAD_FAILED) from error
    return staging, state, cfg


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


# --- history outside the workspace ----------------------------------------------------------------------------------------------------------------

def history_directory(workspace: str) -> str:
    from kriya.config.resolution import ambient_state_directory
    from kriya.context.workspace_identity import workspace_identity

    project = hashlib.sha256(str(workspace_identity(workspace)).encode("utf-8")).hexdigest()[:16]
    return os.path.join(ambient_state_directory(None), "config-history", project)


def _keep_history(workspace: str, previous: bytes, digest: str) -> str:
    from kriya.config.resolution import ambient_state_directory
    from kriya.platform.private_store import ensure_private_directories, ensure_private_directory

    directory = history_directory(workspace)
    ensure_private_directory(ambient_state_directory(None))
    ensure_private_directories(ambient_state_directory(None), directory)
    name = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}-{digest.removeprefix('sha256:')[:12]}.yaml"
    path = os.path.join(directory, name)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(previous)
    entries = sorted(entry for entry in os.listdir(directory) if entry.endswith(".yaml"))
    for stale in entries[:-HISTORY_KEEP]:
        _unlink(os.path.join(directory, stale))
    return path


# --- what the document says, for the form ---------------------------------------------------------------------------------------------------------

def _binding_view(binding: Any, prefix: str, role: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    """One model binding as the form shows it. ``context_window_path`` is the setting that actually decides the window Kriya requests (an
    explicit ``extra_body.options.num_ctx`` wins over ``context_window``, model_runtime.requested_context_window), so the form edits that one."""
    from kriya.core.model_runtime import admission_ceiling, requested_context_window

    extra = getattr(binding, "extra_body", None) or {}
    options = raw.get("extra_body", {}).get("options", {}) if isinstance(raw.get("extra_body"), dict) else {}
    num_ctx_set = isinstance(options, dict) and "num_ctx" in options
    return {
        "role": role, "path": prefix, "model": binding.model, "temperature": binding.temperature,
        "max_tokens": getattr(binding, "max_tokens", None), "reasoning": bool(getattr(binding, "reasoning", False)),
        "context_window": requested_context_window(extra, getattr(binding, "context_window", None), None),
        "context_window_path": f"{prefix}.extra_body.options.num_ctx" if num_ctx_set else f"{prefix}.context_window",
        "context_ceiling": admission_ceiling(binding), "context_ceiling_path": f"{prefix}.context_policy.max_context_tokens",
        "inference_runtime": getattr(binding, "inference_runtime", None),
        "endpoint": safe_endpoint(getattr(binding, "base_url", "") or ""),
    }


def _bindings(cfg, config_dict: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = [_binding_view(cfg.llm, "llm", "primary", config_dict.get("llm") or {})]
    raw_chain = config_dict.get("llm_chain") or []
    for index, entry in enumerate(cfg.llm_chain):
        raw = raw_chain[index] if index < len(raw_chain) and isinstance(raw_chain[index], dict) else {}
        out.append(_binding_view(entry, f"llm_chain[{index}]", "fallback", raw))
    return out


def field_effect(path: str) -> Dict[str, str]:
    """What changing ``path`` asks for: its authority classification (the static/field-level table; value-gated fields say so) and whether it is
    part of a binding's qualified inference identity."""
    from kriya.config.authority import LLM_CHAIN_PROTECTED_KEYS, FieldClassification, classify_field

    parts = [key for key, _index in parse_path(path)]
    if parts[0] == "llm_chain":
        protected = len(parts) < 2 or parts[1] in LLM_CHAIN_PROTECTED_KEYS
        classification = FieldClassification.SECURITY_AUTHORITY if protected else FieldClassification.REPOSITORY_SAFE
    elif len(parts) == 1:
        classification = classify_field(None, parts[0])
    else:
        classification = classify_field(parts[0], parts[1])
    binding_key = parts[1] if parts[0] in ("llm", "llm_chain") and len(parts) > 1 else None
    return {"path": path, "classification": classification.value,
            "approval": "required" if classification is not FieldClassification.REPOSITORY_SAFE else "not_required",
            "qualification": "affected" if binding_key in _INFERENCE_KEYS else "unaffected"}


def _skills_view(cfg, workspace: str) -> Dict[str, Any]:
    from kriya.platform.filesystem_semantics import PathRelation, path_relation
    from kriya.skills.skill import SkillEngine

    available: List[Dict[str, Any]] = []
    error = None
    try:
        engine = SkillEngine.from_config(cfg, workspace_path=workspace)
        engine.discover_and_load()
        install = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
        for key, skill in sorted(engine._skills.items()):  # noqa: SLF001 - the loaded set, keyed as the engine resolves names
            source = skill.source_path or ""
            scope = ("workspace" if source and path_relation(workspace, source) is PathRelation.WITHIN
                     else "installation" if source and path_relation(install, source) is PathRelation.WITHIN else "configured")
            available.append({"id": key, "name": skill.name, "description": (skill.description or "")[:200], "scope": scope, "enabled": True})
        for key in sorted(engine.disabled_found):
            available.append({"id": key, "name": key, "description": "", "scope": "disabled", "enabled": False})
    except Exception as err:  # noqa: BLE001 - an unreadable skills tree is reported, never hides the rest of the document
        error = f"{type(err).__name__}: {redact_text(str(err))[:200]}"
    return {"load_global": cfg.skills.load_global, "load_cwd": cfg.skills.load_cwd, "disabled": list(cfg.skills.disabled),
            "available": available, "error": error, "project_folder": os.path.join(workspace, "skills"),
            "project_folder_exists": os.path.isdir(os.path.join(workspace, "skills"))}


def document(workspace: str) -> Dict[str, Any]:
    """``configuration.document``: the folder's own configuration file, its digest and text, what a run resolves from it, the form's view of the
    model bindings and Skills, and each editable field's effect. Read-only. The caller stands in the folder (``ConfigService.inside``)."""
    path, reason = own_configuration_file(workspace)
    data: Dict[str, Any] = {"workspace": workspace, "file": path, "editable": path is not None, "not_editable_reason": reason,
                            "not_editable_message": NOT_EDITABLE_REASONS.get(reason) if reason else None, "digest": None, "document": None,
                            "load_error": None, "runtime_profile": None, "admission_enforced": None, "bindings": [], "skills": None,
                            "fields": [], "history_directory": history_directory(workspace)}
    if path is not None:
        try:
            raw = _read(path)
        except OSError:
            data.update(editable=False, not_editable_reason="unreadable", not_editable_message=NOT_EDITABLE_REASONS["unreadable"])
            raw = None
        if raw is not None:
            data.update(digest=_digest(raw), document=raw.decode("utf-8", errors="replace"))
    try:
        state, cfg = _resolve()
    except Exception as error:  # noqa: BLE001 - a document that does not validate is still shown, with the reason, so it can be fixed here
        data["load_error"] = f"{type(error).__name__}: {redact_text(str(error))[:600]}"
        return data
    from kriya.core.model_qualification import admission_enforced

    data.update(runtime_profile=state.config_dict.get("runtime_profile"), admission_enforced=bool(admission_enforced(cfg)),
                bindings=_bindings(cfg, state.config_dict), skills=_skills_view(cfg, workspace),
                # PLAN-REVIEW-001: whether an interactive desktop run shows the validated plan for confirmation before any code is written
                review={"confirm_plan_before_implementation": cfg.autonomy.confirm_plan_before_implementation,
                        # the run's own bounds, edited here rather than only in YAML: the generation time bound and the self-correction turns
                        "generation_time_budget_seconds": cfg.autonomy.generation_time_budget_seconds,
                        "self_correction_loop_max_turns": cfg.autonomy.self_correction_loop_max_turns})
    paths = ["skills.disabled", "skills.load_global", "skills.load_cwd", "autonomy.confirm_plan_before_implementation",
             "autonomy.generation_time_budget_seconds", "autonomy.self_correction_loop_max_turns"]
    for binding in data["bindings"]:
        prefix = binding["path"]
        paths += [f"{prefix}.model", f"{prefix}.temperature", f"{prefix}.max_tokens", f"{prefix}.reasoning", binding["context_window_path"],
                  binding["context_ceiling_path"]]
    data["fields"] = [field_effect(item) for item in paths]
    return data


def _assessment(cfg, workspace: str) -> Dict[str, Any]:
    """Every configured binding's qualification status under ``cfg`` (the one assessment production admission uses), or the reason it could not
    be assessed. Reads records and probes only the configured models' identity; never runs inference."""
    from kriya.core.model_qualification import admission_enforced, admission_mode
    from kriya.qualification.service import assess_role_bindings

    try:
        roles, statuses = assess_role_bindings(cfg, workspace_root=workspace, fresh=True)
    except Exception as error:  # noqa: BLE001 - an assessment that cannot run establishes nothing (reported, never "qualified")
        return {"enforced": bool(admission_enforced(cfg)), "mode": admission_mode(cfg), "all_qualified": False, "bindings": [], "error": f"{type(error).__name__}: {redact_text(str(error))[:300]}"}
    # MODEL-QUALIFICATION-ADVISORY-001: each row also says what admission does with it (admitted, caution, blocked) and why it blocks.
    rows = [{"role": role, "model": entry.get("model"), "status": entry.get("status"), "identity": entry.get("identity"),
             "reasons": [redact_text(str(reason))[:300] for reason in (entry.get("reasons") or ())][:5],
             "admission": entry.get("admission"),
             "admission_reasons": [redact_text(str(reason))[:300] for reason in (entry.get("admission_reasons") or ())][:5]}
            for role, entries in roles.items() for entry in entries]
    return {"enforced": bool(admission_enforced(cfg)), "mode": admission_mode(cfg), "all_qualified": statuses == {"QUALIFIED"},
            "bindings": rows, "error": None}


def update(workspace: str, base_digest: Any, *, changes: Optional[List[Dict[str, Any]]] = None, text: Optional[str] = None,
           validate_only: bool = False, trust_file: Optional[str] = None) -> Dict[str, Any]:
    """``configuration.update``: apply typed ``changes`` (or replace the whole document with ``text``) to the folder's own configuration, if it is
    still exactly the document whose digest is ``base_digest``. Refused, with nothing written, when stale, when a change cannot apply, or when the
    result does not validate as a run would resolve it. The caller stands in the folder."""
    if (changes is None) == (text is None):
        raise _refuse("send exactly one of changes or a whole document", "invalid_request")
    path, reason = own_configuration_file(workspace)
    if path is None:
        raise _refuse(NOT_EDITABLE_REASONS[reason], reason, WORKSPACE_UNAVAILABLE)
    if not isinstance(base_digest, str) or not re.match(r"^sha256:[0-9a-f]{64}$", base_digest):
        raise _refuse("base_digest must be the digest Kriya gave for the document you edited (sha256:<64 hex>)", "invalid_digest")
    current = _read(path)
    if _digest(current) != base_digest:
        raise _refuse("The configuration file changed after it was shown (another editor or Kriya changed it); nothing was saved. Reload it and "
                      "apply your change again.", "configuration_changed", CONFIGURATION_STALE)
    if text is not None:
        if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_DOCUMENT_BYTES:
            raise _refuse("the document is too large", "too_large")
        candidate = text
    else:
        if not isinstance(changes, list) or not changes or len(changes) > MAX_CHANGES:
            raise _refuse(f"changes must be a list of 1..{MAX_CHANGES} {{path, value}} edits", "invalid_changes")
        try:
            loaded = _yaml().load(current.decode("utf-8"))
        except Exception as error:  # noqa: BLE001 - a document the round-trip parser cannot read is edited as a whole document instead
            raise _refuse(f"this kriya.yaml cannot be edited field by field ({type(error).__name__}); use the advanced editor", "unparseable") from error
        document_root = loaded if loaded is not None else {}
        if not isinstance(document_root, dict):
            raise _refuse("this kriya.yaml is not a mapping; use the advanced editor", "unparseable")
        for change in changes:
            if not isinstance(change, dict) or set(change) != {"path", "value"}:
                raise _refuse("each change is exactly {path, value}", "invalid_changes")
            apply_change(document_root, change["path"], change["value"])
        candidate = _dump(document_root)
    try:
        before_state, _before_cfg = _resolve()
        before_protected = _protected_values(before_state)
    except Exception:  # noqa: BLE001 - a currently invalid file has no protected baseline: every protected field of the result is "changed"
        before_protected = {}
    staging, after_state, after_cfg = _validate_candidate(path, candidate)
    after_protected = _protected_values(after_state)
    changed_protected = sorted(name for name in set(before_protected) | set(after_protected) if before_protected.get(name) != after_protected.get(name))
    result: Dict[str, Any] = {"workspace": workspace, "file": path, "outcome": "valid" if validate_only else "saved", "previous_digest": base_digest,
                              "digest": _digest(candidate.encode("utf-8")), "changed_protected_fields": changed_protected,
                              "unchanged": candidate.encode("utf-8") == current}
    if validate_only or result["unchanged"]:
        _unlink(staging)
        if result["unchanged"] and not validate_only:
            result.update(outcome="unchanged", digest=base_digest)
        result.update(approval_required=None, qualification=None, history_file=None)
        return result
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
        os.chmod(staging, mode)
        if _digest(_read(path)) != base_digest:  # re-checked at the last moment: a change that landed while we validated is never overwritten
            raise _refuse("The configuration file changed while it was being saved; nothing was saved. Reload it and apply your change again.",
                          "configuration_changed", CONFIGURATION_STALE)
        result["history_file"] = _keep_history(workspace, current, base_digest)
        os.replace(staging, path)
    except OSError as error:
        raise _refuse(f"the configuration could not be saved: {error.strerror or error}", "unwritable", WORKSPACE_UNAVAILABLE) from error
    finally:
        _unlink(staging)
    from kriya.config.authority_approval import resolve_with_approval

    saved_state, saved_cfg = _resolve()
    remaining = resolve_with_approval(saved_state.violations, saved_state.config_dict, saved_state.workspace_root, trust_file) if saved_state.violations else []
    result["approval_required"] = bool(remaining)
    result["approval_fields"] = sorted(v.field_path for v in remaining)
    result["qualification"] = _assessment(saved_cfg, workspace)
    del after_cfg
    return result


# --- installed models ------------------------------------------------------------------------------------------------------------------------------

def _tags(base_url: str, api_key: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    from kriya.core import model_runtime
    from kriya.core.llm import is_local_url

    if not model_runtime.probing_enabled():
        return [], "model server probing is disabled (KRIYA_MODEL_RUNTIME_PROBE)"
    if not is_local_url(base_url):
        return [], "the model server is not local; Kriya lists installed models only from a local server"
    root = base_url.rstrip("/")
    root = root[:-3] if root.endswith("/v1") else root
    try:
        answer = model_runtime._http_json(f"{root}/api/tags", None, api_key)  # noqa: SLF001 - the one native-metadata transport
    except Exception as error:  # noqa: BLE001 - an absent server is reported, not raised
        return [], f"the model server did not answer: {redact_text(str(error))[:200]}"
    models = []
    for item in answer.get("models", []) if isinstance(answer.get("models"), list) else []:
        if not isinstance(item, dict):
            continue
        details = item.get("details") if isinstance(item.get("details"), dict) else {}
        models.append({"name": str(item.get("name") or item.get("model") or ""), "digest": str(item.get("digest") or "")[:12],
                       "size_bytes": item.get("size") if isinstance(item.get("size"), int) else None,
                       "family": details.get("family"), "parameter_size": details.get("parameter_size"),
                       "quantization": details.get("quantization_level"), "modified_at": item.get("modified_at")})
    return sorted(models, key=lambda m: m["name"]), None


def models(workspace: str) -> Dict[str, Any]:
    """``models.list``: the models the folder's configured local Ollama server has installed (one GET /api/tags), and the configured bindings'
    qualification status. A model that is installed but not configured has no assessment here: it is assessed once it is selected and saved."""
    try:
        state, cfg = _resolve()
    except Exception as error:  # noqa: BLE001 - typed: the list needs the folder's model server
        raise _refuse(f"the configuration cannot be read: {type(error).__name__}: {redact_text(str(error))[:300]}", "invalid_configuration",
                      CONFIG_LOAD_FAILED) from error
    installed, problem = _tags(cfg.llm.base_url, cfg.llm.api_key)
    configured = {binding["model"].casefold(): binding["role"] for binding in _bindings(cfg, state.config_dict)}
    for model in installed:
        model["configured_as"] = configured.get(model["name"].casefold())
    return {"workspace": workspace, "endpoint": safe_endpoint(cfg.llm.base_url), "installed": installed, "problem": problem,
            "qualification": _assessment(cfg, workspace),
            "note": "Listing reads the server's installed models and existing qualification records only; nothing is sent to a model."}


__all__ = ["CONFIGURATION_STALE", "NOT_EDITABLE_REASONS", "apply_change", "document", "field_effect", "history_directory", "models",
           "own_configuration_file", "parse_path", "update"]
