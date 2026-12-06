"""Project names derived from job directories."""

from pathlib import PurePosixPath, PureWindowsPath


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


def job_project(repo_root: str | None, cwd: str) -> tuple[str, str | None]:
    """Return the project name and optional Claude worktree label."""
    base = repo_root or cwd
    path = _pure_path(base)
    # The checkout's repo root may end at the worktree name.
    worktree = _worktree(path) or _worktree(_pure_path(cwd))
    if worktree is not None:
        return worktree
    return path.name or base, None
