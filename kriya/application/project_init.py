"""Project Setup (slice B3: ``ProjectService.initialize``, extracted unchanged from ``kriya/kup/project_init_ops.py``, KUP ``project.initialize``):
a Kriya configuration for a folder that has no configuration yet (PRODUCT-UX-COMPLETION).

The desktop renderer never writes ``kriya.yaml``. This is the ONE place it can ask Kriya to create one, and what it creates is not renderer text: the request carries
only the folder, and the file is Kriya's own qualified local profile (kriya/config/qualified_local_profile.yaml), validated by the real ``AppConfig``
schema, and written only when every model binding it names is QUALIFIED on this host (DESKTOP-PROJECT-SETUP-UNQUALIFIED-PROFILE-001).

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
from typing import Any, Dict, Tuple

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


def _assess_qualification(profile: Dict[str, Any], workspace: str) -> Tuple[set, Dict[str, Any]]:
    """Every role binding of ``profile``, assessed on this host by the one assessment production admission and the doctor use."""
    from kriya.qualification.service import assess_role_bindings

    roles, statuses = assess_role_bindings(_effective(profile), workspace_root=workspace, fresh=True)
    return statuses, roles


def _refuse(message: str, reason: str) -> ApplicationRefusal:
    return ApplicationRefusal(INVALID_REQUEST, message, reason=reason)


def initialize_project(workspace: str) -> Dict[str, Any]:
    """The configuration created in the admitted folder ``workspace`` (canonical), or a typed refusal; nothing is ever overwritten."""
    for name in CONFIG_FILENAMES:
        if os.path.lexists(os.path.join(workspace, name)):  # lexists: a dangling symlink named kriya.yaml is "there" too
            raise _refuse(f"this folder already has {name}; Project Setup never overwrites a configuration", "already_configured")
    profile = recommended_profile()
    # Fail closed: a profile whose models are not QUALIFIED here (missing, unreachable, stale or never qualified with these exact settings)
    # is not written; the refusal names each binding and its status. Nothing is written, nothing is approved.
    try:
        statuses, roles = _assess_qualification(profile, workspace)
    except Exception as error:  # an assessment that cannot run establishes nothing
        statuses, roles = {"UNDETERMINED"}, {"error": f"{type(error).__name__}: {error}"}
    if statuses != {"QUALIFIED"}:
        problems = sorted({f"{entry.get('model')}={entry.get('status')}" for entries in roles.values() if isinstance(entries, list)
                           for entry in entries if entry.get("status") != "QUALIFIED"}) or [str(roles.get("error") or "no binding assessed")]
        raise _refuse("the recommended profile's models are not qualified on this machine (" + "; ".join(problems) + "); "
                      "nothing was written - start the model server, or qualify each model with `kriya model qualify --model <model>`",
                      MODEL_NOT_QUALIFIED)
    text = HEADER + yaml.safe_dump(profile, sort_keys=False, default_flow_style=False, allow_unicode=True)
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
    llm = profile["llm"]
    data = {
        "workspace": workspace, "outcome": "created", "file": CONFIG_FILENAMES[0], "profile": PROFILE_NAME,
        "summary": {"model": llm.get("model"), "fallback_models": [str(item.get("model")) for item in profile.get("llm_chain", [])],
                    "workflow": "enforce", "changes": "held for your approval", "web_lookup": "off",
                    "runtime_profile": profile.get("runtime_profile"), "qualification": "QUALIFIED"},
        "next": "configuration approval is required before a run: review it with configuration.approval_status",
    }
    return data


__all__ = ["CONFIG_FILENAMES", "HEADER", "MODEL_NOT_QUALIFIED", "PROFILE_NAME", "QUALIFIED_PROFILE_FILE", "initialize_project", "recommended_profile"]
