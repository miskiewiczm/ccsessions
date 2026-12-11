from __future__ import annotations

from pathlib import Path

import pytest

from ccsessions.core.paths import claude_config_dir


@pytest.mark.parametrize("value", [None, "", "  "])
def test_defaults_to_dot_claude(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", value)
    assert claude_config_dir() == Path.home() / ".claude"


def test_env_override(monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "~/.claude-work")
    assert claude_config_dir() == Path.home() / ".claude-work"
