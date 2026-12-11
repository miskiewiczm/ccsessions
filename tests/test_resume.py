from __future__ import annotations

from ccsessions.core.resume import ResumeRequest, build_resume_command


def test_command_includes_cd_for_existing_directory(tmp_path):
    proj = tmp_path / "my project"  # space forces quoting
    proj.mkdir()
    cmd = build_resume_command(ResumeRequest(session_id="abc-123", cwd=str(proj)))
    assert cmd == f"cd '{proj}' && claude --resume abc-123"


def test_command_skips_cd_for_missing_directory(tmp_path):
    cmd = build_resume_command(
        ResumeRequest(session_id="abc-123", cwd=str(tmp_path / "gone"))
    )
    assert cmd == "claude --resume abc-123"


def test_command_carries_config_dir_override(tmp_path, monkeypatch):
    config = tmp_path / "claude work"  # space forces quoting
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    cmd = build_resume_command(ResumeRequest(session_id="abc-123", cwd=str(tmp_path)))
    assert cmd == f"cd {tmp_path} && CLAUDE_CONFIG_DIR='{config}' claude --resume abc-123"
