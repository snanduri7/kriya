"""QUALIFICATION's public service contract: the one model-binding assessment that production admission
(``model_qualification.admit_run``) and the doctor use, for callers outside the module (DESKTOP-PROJECT-SETUP-UNQUALIFIED-PROFILE-001:
Project Setup writes its profile only when every binding is QUALIFIED here). Re-exports only; the decision stays in
``kriya.core.model_qualification``."""
from __future__ import annotations

from kriya.core.model_qualification import QUALIFIED as QUALIFIED
from kriya.core.model_qualification import assess_role_bindings as assess_role_bindings

__all__ = ["QUALIFIED", "assess_role_bindings"]
