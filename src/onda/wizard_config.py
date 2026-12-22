"""Settings chosen in the web wizard (v0.3, M2 web part 2).

The wizard runs inside the daemon, which cannot write `/etc/onda/onda.env`
(owned by root). Its choices are stored in `<node_dir>/wizard.json` (mode
0600) and applied with this precedence (decision D5):

    CLI flags  >  ONDA_* environment (and .env)  >  wizard.json  >  defaults

"Set by CLI or environment" is what pydantic-settings records in
`model_fields_set`: the CLI passes only the flags the user typed, and every
value read from the environment is in the set too. A wizard value is
applied only to a field outside that set; such a field is reported as
*locked* so the UI can say why a choice does not take effect.

Only the LLM choice is stored (`WIZARD_KEYS`); the API key of an
OpenAI-compatible server is not (the wizard looks for local servers, which
do not need one; a key stays in the environment, never in a file the web
UI writes). A node that never ran the wizard has no file and behaves as
before (tested).

Alternatives considered:
- *Write a drop-in env file* (`/etc/onda/onda.env.d/`): needs root or a
  writable /etc path for the service user, and would outrank nothing (env
  files are all the same level), so CLI/env precedence could not be shown.
- *Store the choice in profile.sqlite*: the profile is about the owner; the
  engine choice is node configuration, and a plain JSON file is easy to
  inspect or delete by hand (`rm wizard.json` = back to defaults).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError

from .config import OndaSettings
from .log import get_logger

log = get_logger(__name__)

WIZARD_FILE = "wizard.json"
FORMAT_VERSION = 1

# The settings the wizard may choose. Must stay out of the .deb onda.env
# (tests/test_packaging_deb.py checks both lists).
WIZARD_KEYS: tuple[str, ...] = (
    "llm_backend",
    "ollama_url",
    "ollama_model",
    "openai_compat_url",
    "openai_compat_model",
)


class WizardConfigError(ValueError):
    """A wizard value that does not fit its setting."""


def validate_llm_values(values: dict[str, Any]) -> dict[str, Any]:
    """Validate wizard LLM values against the settings' own field types."""

    out: dict[str, Any] = {}
    for key, value in values.items():
        if key not in WIZARD_KEYS:
            raise WizardConfigError(f"not a wizard setting: {key!r}")
        annotation = OndaSettings.model_fields[key].annotation
        if annotation is None:  # every OndaSettings field is annotated; narrows the type
            raise WizardConfigError(f"{key}: no type")
        try:
            out[key] = TypeAdapter(annotation).validate_python(value)
        except ValidationError as exc:
            raise WizardConfigError(f"{key}: {exc.errors()[0]['msg']}") from None
    return out


@dataclass
class WizardConfig:
    llm: dict[str, Any] = field(default_factory=dict)
    llm_tested_at: str | None = None
    completed_at: str | None = None
    # The owner put the interview off ("later"): the wizard goes on without it.
    interview_later_at: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "version": FORMAT_VERSION,
            "llm": self.llm,
            "llm_tested_at": self.llm_tested_at,
            "completed_at": self.completed_at,
            "interview_later_at": self.interview_later_at,
        }


def config_path(settings: OndaSettings) -> Path:
    return settings.node_dir / WIZARD_FILE


def load(path: Path) -> WizardConfig:
    """Read wizard.json; a missing file is an empty config.

    A damaged file is logged and ignored (the node must still start so the
    owner can reach the UI and choose again); it is not deleted.
    """

    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return WizardConfig()
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("llm", {}), dict):
            raise ValueError("not a wizard config object")
        llm = validate_llm_values(dict(data.get("llm") or {}))
    except (ValueError, WizardConfigError) as exc:
        log.warning("wizard.config_ignored", path=str(path), error=str(exc))
        return WizardConfig()
    tested = data.get("llm_tested_at")
    completed = data.get("completed_at")
    later = data.get("interview_later_at")
    return WizardConfig(
        llm=llm,
        llm_tested_at=tested if isinstance(tested, str) else None,
        completed_at=completed if isinstance(completed, str) else None,
        interview_later_at=later if isinstance(later, str) else None,
    )


def save(path: Path, config: WizardConfig) -> None:
    """Write atomically, mode 0600 (temp file in the same dir + rename)."""

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(config.to_json(), fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def locked_keys(settings: OndaSettings) -> frozenset[str]:
    """Wizard keys set by CLI or environment (the wizard cannot change them)."""

    return frozenset(k for k in WIZARD_KEYS if k in settings.model_fields_set)


def apply(settings: OndaSettings, config: WizardConfig) -> OndaSettings:
    """Settings with the wizard's values on the fields not set by CLI/env.

    `settings` must be the object built from CLI + environment (its
    `model_fields_set` is the precedence record). Returns the same object
    when there is nothing to apply.
    """

    locked = locked_keys(settings)
    update = {k: v for k, v in config.llm.items() if k in WIZARD_KEYS and k not in locked}
    if not update:
        return settings
    return settings.model_copy(update=update)


__all__ = [
    "FORMAT_VERSION",
    "WIZARD_FILE",
    "WIZARD_KEYS",
    "WizardConfig",
    "WizardConfigError",
    "apply",
    "config_path",
    "load",
    "locked_keys",
    "save",
    "validate_llm_values",
]
