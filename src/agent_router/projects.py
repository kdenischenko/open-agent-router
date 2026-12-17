"""Project names derived from job directories."""

from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from time import monotonic

from agent_router.worktree import linked_worktree_project


@lru_cache(maxsize=4096)
def _legacy_worktree_project(root: Path, time_bucket: int) -> str | None:
    # The time bucket lets Jobs reuse both hits and misses across polls.
    return linked_worktree_project(root)


def _pure_path(value: str) -> PurePosixPath | PureWindowsPath:
    windows = PureWindowsPath(value)
    if windows.drive or "\\" in value:
        return windows
    return PurePosixPath(value)


def _worktree(path: PurePosixPath | PureWindowsPath) -> tuple[str, str] | None:
    parts = path.parts[1:] if path.anchor else path.parts
    for index in range(1, len(parts) - 2):
        if parts[index : index + 2] == (".claude", "worktrees"):
            return parts[index - 1], parts[index + 2]
    return None


def job_project(
    repo_root: str | None, cwd: str, worktree_project: str | None = None
) -> tuple[str, str | None]:
    """Return the project name and optional worktree label."""
    base = repo_root or cwd
    path = _pure_path(base)
    if worktree_project is None and repo_root is not None and Path(repo_root).is_absolute():
        worktree_project = _legacy_worktree_project(Path(repo_root), int(monotonic()) // 30)
    if worktree_project:
        return worktree_project, path.name
    # The checkout's repo root may end at the worktree name.
    worktree = _worktree(path) or _worktree(_pure_path(cwd))
    if worktree is not None:
        return worktree
    return path.name or base, None
