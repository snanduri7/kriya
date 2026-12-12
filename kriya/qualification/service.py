"""QUALIFICATION's public service contract: the one model-binding assessment that production admission
(``model_qualification.admit_run``) and the doctor use, for callers outside the module (DESKTOP-PROJECT-SETUP-UNQUALIFIED-PROFILE-001:
Project Setup writes its profile only when every binding is QUALIFIED here). The decision stays in ``kriya.core.model_qualification``;
``assess_with_probe`` (also in ``kriya.core.model_qualification``) only adds, per distinct model, whether the model server answered for it (DESKTOP-ONBOARDING-001: the desktop shows
the model server's state truthfully instead of guessing it from a status)."""
from __future__ import annotations

from kriya.core.model_qualification import ADMISSION_BLOCKED as ADMISSION_BLOCKED
from kriya.core.model_qualification import QUALIFIED as QUALIFIED
from kriya.core.model_qualification import admission_caution_message as admission_caution_message
from kriya.core.model_qualification import assess_role_bindings as assess_role_bindings
from kriya.core.model_qualification import assess_with_probe as assess_with_probe
from kriya.core.model_qualification import entry_admission as entry_admission

# MODEL-QUALIFICATION-ADVISORY-001: what admission does with each assessed binding (entry_admission), and the one caution text.
__all__ = ["ADMISSION_BLOCKED", "QUALIFIED", "admission_caution_message", "assess_role_bindings", "assess_with_probe", "entry_admission"]
