"""Project Setup (slice B3: ``ProjectService.initialize``, extracted unchanged from ``kriya/kup/project_init_ops.py``, KUP ``project.initialize``):
a Kriya configuration for a folder that has no configuration yet (PRODUCT-UX-COMPLETION).

The desktop renderer never writes ``kriya.yaml``. This is the ONE place it can ask Kriya to create one, and what it creates is not renderer text: the request carries
only the folder, and the file is Kriya's own qualified local profile (kriya/config/qualified_local_profile.yaml), validated by the real ``AppConfig``
schema, and written only when admission would run every model binding it names on this host (DESKTOP-PROJECT-SETUP-UNQUALIFIED-PROFILE-001;
MODEL-QUALIFICATION-ADVISORY-001: a binding admitted without full qualification is written with its caution).

Why a profile at all (MEASURED against the packaged defaults): the defaults leave the governed workflow in shadow mode (``workflow_controller.enabled: false``); this
profile turns the enforced workflow on and pins the local-model settings the demo was validated with. A folder with no ``kriya.yaml`` is already runnable on the
defaults, so Setup is a recommendation, not a prerequisite.

What it never does: approve anything (the protected settings it writes go through the ordinary configuration approval), overwrite an existing configuration, write
outside the folder, follow a symlink, start a process, or write a partial file (the document is staged and hard-linked into place, so it appears complete or not at all).
"""
from __future__ import annotations

import copy
import os
import uuid
from typing import Any, Dict, List, Optional, Tuple

import yaml

import kriya.config.config as config_module
from kriya.application.services import INVALID_REQUEST, WORKSPACE_UNAVAILABLE, ApplicationRefusal
from kriya.config.config import AppConfig
from kriya.config.resolution import runtime_profile_preset_fields

CONFIG_FILENAMES = ("kriya.yaml", "kriya.yml")
PROFILE_NAME = "local-models-governed"
HEADER = ("# Kriya project configuration - created by Project Setup.\n"
          "# Recommended profile for local models: Kriya's qualified local profile (production runtime profile, qualified models), the governed\n"
          "# (enforced) workflow, changes held for your approval, contained execution, no live web lookup.\n"
          "# Settings Kriya treats as operator-controlled (model server addresses, the workflow mode) need your approval before a run; change this file and it will ask again.\n")

QUALIFIED_PROFILE_FILE = "qualified_local_profile.yaml"
# DESKTOP-PROJECT-SETUP-UNQUALIFIED-PROFILE-001: the reason Project Setup refuses when the profile's models are not all qualified here.
MODEL_NOT_QUALIFIED = "model_not_qualified"


def _packaged_profile() -> Dict[str, Any]:
    with open(os.path.join(os.path.dirname(os.path.abspath(config_module.__file__)), QUALIFIED_PROFILE_FILE), "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _effective(profile: Dict[str, Any]) -> AppConfig:
    """The configuration the profile becomes once ``load_config`` expands its runtime profile (production's sealed fields fill what the
    profile leaves unset, exactly as at run time), validated by the real schema."""
    expanded = copy.deepcopy(profile)
    for (top, leaf), value in runtime_profile_preset_fields(profile.get("runtime_profile")).items():
        section = expanded.setdefault(top, {})
        if isinstance(section, dict) and leaf not in section:
            section[leaf] = value
    return AppConfig.model_validate(expanded)


def recommended_profile() -> Dict[str, Any]:
    """The profile as a plain dict, validated by the real schema. Pure: reads the packaged qualified profile only.

    DESKTOP-PROJECT-SETUP-UNQUALIFIED-PROFILE-001 (TRACED 2026-12-03): this used to be the packaged defaults (model qwen3-coder:30b, not
    installed on the production host; context 32768; 900 s; no runtime profile, so production admission never refused an unqualified
    model). It is now the operating profile the Scenario C live desktop run qualified (kriya/config/qualified_local_profile.yaml)."""
    profile = _packaged_profile()
    _effective(profile)  # a profile the schema rejects is a defect here, never a file on disk
    return profile


def _assess_qualification(profile: Dict[str, Any], workspace: Optional[str]) -> Tuple[set, Dict[str, Any], List[Dict[str, Any]]]:
    """Every role binding of ``profile``, assessed on this host by the one assessment production admission and the doctor use, fresh
    (never a cached answer), plus whether the model server answered for each model."""
    from kriya.qualification.service import assess_with_probe

    roles, statuses, probes = assess_with_probe(_effective(profile), workspace_root=workspace)
    return statuses, roles, probes


def _document(profile: Dict[str, Any]) -> str:
    """The exact text Project Setup writes (the preview shows this same text)."""
    return HEADER + yaml.safe_dump(profile, sort_keys=False, default_flow_style=False, allow_unicode=True)


def _summary(profile: Dict[str, Any], qualification: str) -> Dict[str, Any]:
    llm = profile["llm"]
    return {"model": llm.get("model"), "fallback_models": [str(item.get("model")) for item in profile.get("llm_chain", [])],
            "workflow": "enforce", "changes": "held for your approval", "web_lookup": "off",
            "runtime_profile": profile.get("runtime_profile"), "qualification": qualification}


def assess_recommendation(workspace: Optional[str]) -> Dict[str, Any]:
    """THE one source of truth for Project Setup (DESKTOP-ONBOARDING-001): the recommended profile, the exact document it becomes, and its
    fresh qualification on this host. ``project.recommendation`` reports it; ``initialize_project`` calls it again at creation time and
    writes only what it says, so a preview can never stand in for the check made when the file is written."""
    profile = recommended_profile()
    try:
        statuses, roles, probes = _assess_qualification(profile, workspace)
    except Exception as error:  # an assessment that cannot run establishes nothing
        statuses, roles, probes = {"UNDETERMINED"}, {"error": f"{type(error).__name__}: {error}"}, []
    problems = sorted({f"{entry.get('model')}={entry.get('status')}" for entries in roles.values() if isinstance(entries, list)
                       for entry in entries if entry.get("status") != "QUALIFIED"})
    if statuses != {"QUALIFIED"} and not problems:
        problems = [str(roles.get("error") or "no binding assessed")]
    # MODEL-QUALIFICATION-ADVISORY-001 (owner GO 2026-12-12): Setup writes the profile when admission would run it - every binding
    # assessed and none that admission refuses (model_qualification.admission_outcome); a binding admitted without full qualification
    # is a caution, said before the file is written. An assessment that did not run admits nothing.
    from kriya.qualification.service import ADMISSION_BLOCKED, admission_caution_message, entry_admission

    entries = [{"role": role, **entry} for role, items in roles.items() if isinstance(items, list) for entry in items]
    blocked = [entry for entry in entries if entry_admission(entry) == ADMISSION_BLOCKED]
    admissible = statuses == {"QUALIFIED"} or (bool(entries) and not blocked and "UNDETERMINED" not in statuses)
    caution = admission_caution_message({"cautions": [entry for entry in entries if entry.get("status") != "QUALIFIED"]})
    return {"profile": profile, "document": _document(profile), "qualified": statuses == {"QUALIFIED"}, "statuses": statuses,
            "roles": roles, "probes": probes, "problems": problems, "admissible": admissible,
            "blocked": sorted({f"{entry.get('model')}={entry.get('status')}: "
                               f"{'; '.join(entry.get('admission_reasons') or entry.get('reasons') or ())}".rstrip(": ")
                               for entry in blocked}),
            "caution": caution if admissible else None}


def _bindings(roles: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [{"role": role, "model": entry.get("model"), "identity": entry.get("identity"), "status": entry.get("status"),
             "reasons": [str(reason) for reason in (entry.get("reasons") or ())][:5]}
            for role, entries in roles.items() if isinstance(entries, list) for entry in entries]


def recommend_project(workspace: Optional[str]) -> Dict[str, Any]:
    """``project.recommendation``: what Project Setup would write and whether it may (read-only: nothing is written, approved or started).
    ``workspace`` is optional: without one this is the host-level answer (which models the recommended profile names and whether they are
    qualified here); with one it also says whether that folder already has a configuration (which Setup never overwrites)."""
    assessed = assess_recommendation(workspace)
    profile = assessed["profile"]
    existing = next((name for name in CONFIG_FILENAMES if workspace and os.path.lexists(os.path.join(workspace, name))), None)
    answered = [probe for probe in assessed["probes"] if probe["answered"]]
    base_url = (profile.get("llm") or {}).get("base_url")
    return {
        "workspace": workspace, "existing_configuration": existing, "file": CONFIG_FILENAMES[0], "profile": PROFILE_NAME,
        "summary": {**_summary(profile, "QUALIFIED" if assessed["qualified"] else "NOT_QUALIFIED"),
                    "embedding_model": (profile.get("embedding") or {}).get("model"),
                    "context_window": ((profile.get("llm") or {}).get("context_policy") or {}).get("max_context_tokens"),
                    "time_budget_seconds": (profile.get("autonomy") or {}).get("generation_time_budget_seconds"),
                    "contained_execution": (profile.get("autonomy") or {}).get("containment_backend")},
        "qualified": assessed["qualified"], "problems": assessed["problems"], "bindings": _bindings(assessed["roles"]),
        "model_server": {"base_url": base_url, "answered": bool(answered),
                         "probes": [{"model": probe["model"], "answered": probe["answered"], "problem": probe["problem"]} for probe in assessed["probes"]]},
        "document": assessed["document"],
        "admissible": assessed["admissible"], "caution": assessed["caution"],
        "can_initialize": assessed["admissible"] and existing is None,
        "note": "A preview. Create Project Configuration assesses the models again and writes only if they can still run here; the "
                "configuration then needs your approval before a run.",
    }


def _refuse(message: str, reason: str) -> ApplicationRefusal:
    return ApplicationRefusal(INVALID_REQUEST, message, reason=reason)


def initialize_project(workspace: str) -> Dict[str, Any]:
    """The configuration created in the admitted folder ``workspace`` (canonical), or a typed refusal; nothing is ever overwritten."""
    for name in CONFIG_FILENAMES:
        if os.path.lexists(os.path.join(workspace, name)):  # lexists: a dangling symlink named kriya.yaml is "there" too
            raise _refuse(f"this folder already has {name}; Project Setup never overwrites a configuration", "already_configured")
    # Fail closed: a profile admission would refuse here (a model not served, the server unreachable, a known incompatibility, or an
    # assessment that could not run) is not written; the refusal names each binding. Nothing is written, nothing is approved. Assessed NOW,
    # never taken from a preview. MODEL-QUALIFICATION-ADVISORY-001: a model admitted without full qualification is written with its caution.
    assessed = assess_recommendation(workspace)
    if not assessed["admissible"]:
        raise _refuse("the recommended profile's models cannot run on this machine ("
                      + "; ".join(assessed["blocked"] or assessed["problems"]) + "); "
                      "nothing was written - start the model server, or choose models that are installed",
                      MODEL_NOT_QUALIFIED)
    profile = assessed["profile"]
    text = assessed["document"]
    target = os.path.join(workspace, CONFIG_FILENAMES[0])
    staging = f"{target}.staging-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.link(staging, target)  # fails with FileExistsError when anything is there, however it got there: the file appears complete or not at all
    except FileExistsError as error:
        raise _refuse("a configuration appeared in this folder while it was being created; nothing was overwritten", "already_configured") from error
    except OSError as error:
        raise ApplicationRefusal(WORKSPACE_UNAVAILABLE, f"the configuration could not be created in this folder: {error.strerror or error}", reason="unwritable") from error
    finally:
        try:
            os.unlink(staging)
        except FileNotFoundError:
            pass
    data = {
        "workspace": workspace, "outcome": "created", "file": CONFIG_FILENAMES[0], "profile": PROFILE_NAME,
        "summary": _summary(profile, "QUALIFIED" if assessed["qualified"] else "NOT_QUALIFIED"),
        **({"caution": assessed["caution"]} if assessed["caution"] else {}),
        "next": "configuration approval is required before a run: review it with configuration.approval_status",
    }
    return data


__all__ = ["CONFIG_FILENAMES", "HEADER", "MODEL_NOT_QUALIFIED", "PROFILE_NAME", "QUALIFIED_PROFILE_FILE", "assess_recommendation", "initialize_project",
           "recommend_project", "recommended_profile"]
