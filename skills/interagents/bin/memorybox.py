"""Project identity and explicit, revisioned project-memory operations."""

from __future__ import annotations

import hashlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from bin.ports import ProjectMemoryEntry, ProjectMemoryStore

SECTIONS = ("overview", "rules", "handoff")
MAX_CONTENT_CHARS = 16_000
MAX_HISTORY = 1_000
_PROJECT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_AUTHOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,79}$")


class ProjectMemoryError(ValueError):
    """Invalid identity or memory content; the message never quotes content."""


class ProjectIdentityError(ProjectMemoryError):
    """The current directory cannot identify a project unambiguously."""


@dataclass(frozen=True)
class ProjectIdentity:
    project_id: str
    name: str


def _git_output(directory: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=2.0,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def validate_project_id(project_id: str) -> str:
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
        raise ProjectIdentityError("project id must use 1 to 64 lowercase safe characters")
    return project_id


def resolve_project(
    directory: str | Path | None = None, *, project_id: str | None = None,
) -> ProjectIdentity:
    path = Path.cwd() if directory is None else Path(directory)
    if project_id is not None:
        valid_id = validate_project_id(project_id)
        return ProjectIdentity(valid_id, path.name or "project")

    root = _git_output(path, "rev-parse", "--show-toplevel")
    common_dir = _git_output(
        path, "rev-parse", "--path-format=absolute", "--git-common-dir",
    )
    if not root or not common_dir:
        raise ProjectIdentityError(
            "cannot identify a Git project here; pass an explicit --project-id"
        )
    root_path = Path(root).resolve()
    common_path = Path(common_dir).resolve()
    digest = hashlib.sha256(str(common_path).encode("utf-8")).hexdigest()[:32]
    return ProjectIdentity(f"git-{digest}", root_path.name or "project")


def validate_section(section: str) -> str:
    if section not in SECTIONS:
        raise ProjectMemoryError("section must be overview, rules, or handoff")
    return section


def _validate_content(content: str) -> str:
    if not isinstance(content, str) or not content.strip() or "\x00" in content:
        raise ProjectMemoryError("content must be non-empty text without NUL characters")
    if len(content) > MAX_CONTENT_CHARS:
        raise ProjectMemoryError(f"content exceeds {MAX_CONTENT_CHARS} characters")
    return content


def _validate_author(author: str) -> str:
    if not isinstance(author, str) or not _AUTHOR_RE.fullmatch(author):
        raise ProjectMemoryError("author must be 1 to 80 safe characters")
    return author


def _validate_revision(revision: int) -> int:
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ProjectMemoryError("expected revision must be a nonnegative integer")
    return revision


def current(
    store: ProjectMemoryStore, project_id: str, section: str,
) -> ProjectMemoryEntry | None:
    return store.current(validate_project_id(project_id), validate_section(section))


def sections(store: ProjectMemoryStore, project_id: str) -> list[ProjectMemoryEntry]:
    return store.sections(validate_project_id(project_id))


def history(
    store: ProjectMemoryStore, project_id: str, section: str, *, limit: int = 50,
) -> list[ProjectMemoryEntry]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_HISTORY:
        raise ProjectMemoryError(f"history limit must be from 1 to {MAX_HISTORY}")
    return store.history(
        validate_project_id(project_id), validate_section(section), limit,
    )


def save(
    store: ProjectMemoryStore,
    *,
    project_id: str,
    section: str,
    content: str,
    author: str,
    expected_revision: int,
    changed_at: str,
) -> ProjectMemoryEntry:
    if not isinstance(changed_at, str) or not changed_at.strip():
        raise ProjectMemoryError("changed_at must be a non-empty timestamp")
    return store.save(
        project_id=validate_project_id(project_id),
        section=validate_section(section),
        content=_validate_content(content),
        author=_validate_author(author),
        expected_revision=_validate_revision(expected_revision),
        changed_at=changed_at,
    )
