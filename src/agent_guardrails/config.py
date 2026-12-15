"""Shared configuration and path resolution for agent-guardrails."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def get_state_dir() -> Path:
    raw = os.environ.get("AGENT_GUARDRAILS_STATE_DIR", "").strip()
    if raw:
        return Path(os.path.expanduser(raw)).resolve()
    return Path.home().resolve() / ".local" / "state" / "agent-guardrails"


def load_config() -> dict[str, Any]:
    raw_path = os.environ.get("AGENT_GUARDRAILS_CONFIG", "").strip()
    cfg_path = (
        Path(os.path.expanduser(raw_path)).resolve()
        if raw_path
        else Path.home().resolve() / ".config" / "agent-guardrails" / "config.json"
    )
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}
