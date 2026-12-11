from __future__ import annotations

import os
from pathlib import Path


def claude_config_dir() -> Path:
    """Claude Code's data directory: $CLAUDE_CONFIG_DIR, or ~/.claude when unset."""
    override = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".claude"
