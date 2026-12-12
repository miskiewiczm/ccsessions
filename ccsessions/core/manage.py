from __future__ import annotations

import json
import shutil
from pathlib import Path

from .models import Project, Session

ARCHIVE_SUBDIR = "archived"
PROJECTS_DIR = Path.home() / ".claude" / "projects"
PROJECTS_ARCHIVE_DIR = Path.home() / ".claude" / "projects-archive"


class ManageError(RuntimeError):
    pass


def _move_session_dir(src_dir: Path, dest_dir: Path, session_id: str) -> None:
    """Move the <session-id>/ directory (subagents/, tool-results/) along with
    the transcript, so `claude --resume` still finds it after a restore."""
    src = src_dir / session_id
    dest = dest_dir / session_id
    if src.is_dir() and not dest.exists():
        shutil.move(str(src), str(dest))


def archive_session(session: Session) -> Path:
    """Move the .jsonl into the archived/ subdirectory — it disappears from
    `claude --resume` but stays on disk and can be restored."""
    if not session.jsonl_path.is_file():
        raise ManageError("JSONL file not on this machine")
    dest_dir = session.jsonl_path.parent / ARCHIVE_SUBDIR
    try:
        dest_dir.mkdir(exist_ok=True)
        dest = dest_dir / session.jsonl_path.name
        session.jsonl_path.rename(dest)
        _move_session_dir(session.jsonl_path.parent, dest_dir, session.session_id)
    except OSError as e:
        raise ManageError(str(e)) from e
    return dest


def restore_session(session: Session) -> Path:
    """Move the .jsonl from archived/ back into the project directory."""
    if not session.jsonl_path.is_file():
        raise ManageError("file not found in the archive")
    if session.jsonl_path.parent.name != ARCHIVE_SUBDIR:
        raise ManageError("session is not archived")
    dest = session.jsonl_path.parent.parent / session.jsonl_path.name
    try:
        session.jsonl_path.rename(dest)
        _move_session_dir(session.jsonl_path.parent, dest.parent, session.session_id)
    except OSError as e:
        raise ManageError(str(e)) from e
    return dest


def _remove_index_entry(proj_dir: Path, session_id: str) -> None:
    index_path = proj_dir / "sessions-index.json"
    if not index_path.is_file():
        return
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    entries = data.get("entries")
    if not isinstance(entries, list):
        return
    kept = [e for e in entries if not (isinstance(e, dict) and e.get("sessionId") == session_id)]
    if len(kept) != len(entries):
        data["entries"] = kept
        # the file belongs to Claude Code: never leave it half written
        tmp = index_path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            tmp.replace(index_path)
        except OSError as e:
            raise ManageError(str(e)) from e


def _is_legacy_agent_of(path: Path, session_id: str) -> bool:
    """Older Claude Code versions wrote subagent transcripts as agent-*.jsonl
    next to the session file; their first record names the parent session."""
    try:
        with path.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    return json.loads(line).get("sessionId") == session_id
    except (OSError, ValueError, AttributeError):
        pass
    return False


def _session_artifacts(proj_dir: Path, session_id: str) -> list[Path]:
    """Everything Claude Code keeps on disk for one session besides the .jsonl.

    `proj_dir` is <claude dir>/projects/<project> (or projects-archive/...), so
    the Claude config dir is two levels up — this also covers CLAUDE_CONFIG_DIR.
    """
    if not session_id or "/" in session_id or session_id in (".", ".."):
        return []
    claude_dir = proj_dir.parent.parent
    paths: list[Path] = []
    for base in (proj_dir, proj_dir / ARCHIVE_SUBDIR):
        paths.append(base / session_id)  # subagents/, tool-results/
        paths += [p for p in base.glob("agent-*.jsonl") if _is_legacy_agent_of(p, session_id)]
    paths += [
        claude_dir / "session-env" / session_id,
        claude_dir / "file-history" / session_id,
        claude_dir / "debug" / f"{session_id}.txt",
        *(claude_dir / "todos").glob(f"{session_id}-*.json"),
    ]
    return paths


def delete_session(session: Session) -> None:
    """Delete the transcript, its subagent/tool-result directory, the other
    per-session data Claude Code keeps, and its sessions-index.json entry."""
    try:
        if session.jsonl_path.is_file():
            session.jsonl_path.unlink()
    except OSError as e:
        raise ManageError(str(e)) from e
    proj_dir = session.jsonl_path.parent
    if proj_dir.name == ARCHIVE_SUBDIR:
        proj_dir = proj_dir.parent
    failed: list[str] = []
    for path in _session_artifacts(proj_dir, session.session_id):
        try:
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path)
        except OSError:
            failed.append(path.name)
    _remove_index_entry(proj_dir, session.session_id)
    if failed:
        raise ManageError("transcript deleted, but could not remove: " + ", ".join(failed))


def archive_project(project: Project) -> Path:
    """Move the whole project directory into ~/.claude/projects-archive/."""
    try:
        PROJECTS_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise ManageError(str(e)) from e
    dest = PROJECTS_ARCHIVE_DIR / project.encoded_dir.name
    if dest.exists():
        raise ManageError(f"archive already contains directory {dest.name}")
    try:
        shutil.move(str(project.encoded_dir), str(dest))
    except OSError as e:
        raise ManageError(str(e)) from e
    return dest


def restore_project(project: Project) -> Path:
    """Move an archived project directory back into ~/.claude/projects/."""
    if not project.encoded_dir.is_dir():
        raise ManageError("project directory not found")
    dest = PROJECTS_DIR / project.encoded_dir.name
    if dest.exists():
        raise ManageError(f"projects directory already contains {dest.name}")
    try:
        shutil.move(str(project.encoded_dir), str(dest))
    except OSError as e:
        raise ManageError(str(e)) from e
    return dest


def delete_project(project: Project) -> None:
    """Permanently delete the whole project directory from ~/.claude/projects/."""
    try:
        shutil.rmtree(project.encoded_dir)
    except OSError as e:
        raise ManageError(str(e)) from e
