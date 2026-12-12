"""C-09 (S1; owner ruling 7, 2026-11-15): the contract of production model admission.

The run owns production admission; the doctor is a preflight, not authority.
Under ``runtime_profile: production`` every generation binding a run
dispatches is assessed for the exact identity dispatched (runtime digest +
inference-settings digest + the effective qualification policy) before its
first use. MODEL-QUALIFICATION-ADVISORY-001 (owner GO 2026-12-12): with
``model_policy.qualification_admission: advisory`` (the default) only a known
incompatibility is refused (MODEL_BINDING_INCOMPATIBLE: the runtime cannot be
identified, a case Kriya relies on on every call FAILED, or the server does not
advertise a required operation); a stale, untested or partially qualified
binding runs with a caution. With ``required`` anything not QUALIFIED is
refused (MODEL_BINDING_NOT_QUALIFIED), typed, and nothing is sent. Outside
production the same assessment is recorded and never refuses.

Canonical runtime identity is the full qualified binding identity (provider
and endpoint, served model, window, adapter, inference settings), not the
model-name string alone. The current configuration requires model-name
uniqueness across distinct bindings only because lookup is name-keyed
(``config.binding_alias_conflicts``).

This module is a leaf (it imports nothing of Kriya): the reason codes, the
client purposes, the typed refusal and the enforcement predicate. The
decisions themselves live beside the one assessment they use
(``kriya/core/model_qualification.py``: ``admit_run``, ``admit_dispatch``,
``assess_role_bindings``, ``run_admission``), so no module joins an import
cycle to make them.
"""
from __future__ import annotations

from typing import Any, Dict

MODEL_BINDING_NOT_QUALIFIED = "MODEL_BINDING_NOT_QUALIFIED"
# MODEL-QUALIFICATION-ADVISORY-001 (owner GO 2026-12-12): under advisory admission a binding is refused only when what is
# known about it makes the run technically impossible or unsafe - a qualification case Kriya relies on on every call FAILED
# under this exact identity, the model server does not advertise an operation the binding requires, or the runtime cannot
# be identified at all (not served, server unreachable).
MODEL_BINDING_INCOMPATIBLE = "MODEL_BINDING_INCOMPATIBLE"
# Closed table (tripwire: tests/test_s1_runtime_identity_admission.py).
ADMISSION_REASON_CODES = frozenset({MODEL_BINDING_NOT_QUALIFIED, MODEL_BINDING_INCOMPATIBLE})
ADMISSION_SCHEMA = "kriya-model-admission/2"

# How production admission uses qualification (``model_policy.qualification_admission``). ``advisory`` (the default):
# qualification is a capability and reliability report - an untested, stale or partially qualified binding runs with a
# caution, and only a known incompatibility refuses. ``required``: the C-09 contract, unchanged - every dispatchable
# binding must be QUALIFIED for its exact identity (for sealed and certification workflows that mandate it).
ADMISSION_ADVISORY = "advisory"
ADMISSION_REQUIRED = "required"
ADMISSION_MODES = (ADMISSION_ADVISORY, ADMISSION_REQUIRED)

# Why an LLMClient exists. Only PURPOSE_RUN is subject to admission: a
# qualification run and the doctor's connectivity probe must be able to
# call a binding that is not qualified yet (that is what they establish).
PURPOSE_RUN = "run"
PURPOSE_QUALIFICATION = "qualification"
PURPOSE_PREFLIGHT = "preflight"
CLIENT_PURPOSES = frozenset({PURPOSE_RUN, PURPOSE_QUALIFICATION, PURPOSE_PREFLIGHT})


class ModelAdmissionError(RuntimeError):
    """Production admission refused the identity a run would dispatch
    (``details["reason_code"]``: not QUALIFIED under required admission, or
    incompatible under advisory admission). Raised before any inference request."""

    reason_code = MODEL_BINDING_NOT_QUALIFIED

    def __init__(self, message: str, details: Dict[str, Any]) -> None:
        self.details = details
        code = details.get("reason_code") if isinstance(details, dict) else None
        if code in ADMISSION_REASON_CODES:
            self.reason_code = code
        super().__init__(message)


def enforced(config: Any) -> bool:
    """Admission refuses only under the production runtime profile."""
    return getattr(config, "runtime_profile", None) == "production"


def mode(config: Any) -> str:
    """``model_policy.qualification_admission`` (advisory when unset)."""
    value = getattr(getattr(config, "model_policy", None), "qualification_admission", None)
    return value if value in ADMISSION_MODES else ADMISSION_ADVISORY


def qualification_required(config: Any) -> bool:
    """Whether this configuration refuses every binding that is not QUALIFIED: production, with required admission."""
    return enforced(config) and mode(config) == ADMISSION_REQUIRED


__all__ = [
    "ADMISSION_ADVISORY", "ADMISSION_MODES", "ADMISSION_REASON_CODES", "ADMISSION_REQUIRED", "ADMISSION_SCHEMA",
    "CLIENT_PURPOSES", "MODEL_BINDING_INCOMPATIBLE", "MODEL_BINDING_NOT_QUALIFIED", "ModelAdmissionError",
    "PURPOSE_PREFLIGHT", "PURPOSE_QUALIFICATION", "PURPOSE_RUN", "enforced", "mode", "qualification_required",
]
