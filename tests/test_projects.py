import pytest

from agent_router.projects import job_project


@pytest.mark.parametrize(
    ("repo_root", "cwd", "expected"),
    [
        (None, "/repos/atlas", ("atlas", None)),
        ("/repos/atlas", "/repos/atlas/src", ("atlas", None)),
        (None, r"C:\repos\atlas\.claude\worktrees\fix\src", ("atlas", "fix")),
        ("/checkout/fix", "/repos/atlas/.claude/worktrees/fix/src", ("atlas", "fix")),
        ("/repos/atlas/.claude/worktrees/fix", "/checkout/src", ("atlas", "fix")),
        (None, "/repos/atlas/.claude-backup/worktrees/fix", ("fix", None)),
        (None, "C:\\", ("C:\\", None)),
        (None, "/", ("/", None)),
        (None, r"\\server\share", (r"\\server\share", None)),
        (None, "/repos/atlas/", ("atlas", None)),
        (None, "C:\\repos\\atlas\\", ("atlas", None)),
    ],
)
def test_job_project(repo_root, cwd, expected) -> None:
    assert job_project(repo_root, cwd) == expected
