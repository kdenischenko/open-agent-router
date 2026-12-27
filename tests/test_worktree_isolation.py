from __future__ import annotations

import concurrent.futures
import stat
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PureWindowsPath

import pytest
from typer.testing import CliRunner

from agent_router import cli
from agent_router import worktree as worktree_module
from agent_router.api import job_json
from agent_router.jobs import Job, JobRequest, RequestRejected
from agent_router.jobstore import open_jobstore
from agent_router.store import open_store
from agent_router.worktree import create_isolated, remove_isolated, repo_root, tree_snapshot
from helpers import git, make_git_repo, requires_git
from test_dispatcher import Step, _link_dir, make_rig  # noqa: F401  (fixture)

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


@requires_git
def test_create_isolated_preserves_relative_cwd_and_copies_nothing(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "repo")
    nested = repo / "nested" / "inner"
    nested.mkdir(parents=True)
    (nested / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    git(repo, "add", "nested/inner/tracked.txt")
    git(repo, "commit", "-q", "-m", "nested")
    (repo / "ignored.txt").write_text("local only\n", encoding="utf-8")
    (repo / "caller.txt").write_text("caller only\n", encoding="utf-8")
    base = git(repo, "rev-parse", "HEAD").strip()

    created = create_isolated(nested, repo, tmp_path / "home" / "worktrees", "j_0123456789ab")

    assert created.path == tmp_path / "home" / "worktrees" / "j_0123456789ab"
    assert created.cwd == created.path / "nested" / "inner"
    assert created.branch == "agent-router/j_0123456789ab"
    assert created.base_commit == base
    assert (created.cwd / "tracked.txt").read_text(encoding="utf-8") == "tracked\n"
    assert not (created.path / "ignored.txt").exists()
    assert not (created.path / "caller.txt").exists()
    assert git(repo, "rev-parse", "HEAD").strip() == base
    assert git(created.path, "rev-parse", "--abbrev-ref", "HEAD").strip() == created.branch


@requires_git
def test_create_isolated_creates_an_untracked_cwd_as_an_empty_directory(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "repo")
    untracked = repo / "scratch" / "inner"
    untracked.mkdir(parents=True)
    (untracked / "local.txt").write_text("caller only\n", encoding="utf-8")

    created = create_isolated(untracked, repo, tmp_path / "worktrees", "j_0123456789ab")

    assert created.cwd == created.path / "scratch" / "inner"
    assert created.cwd.is_dir()
    assert list(created.cwd.iterdir()) == []
    assert git(created.path, "status", "--porcelain").strip() == ""
    assert (untracked / "local.txt").read_text(encoding="utf-8") == "caller only\n"


@requires_git
def test_create_isolated_requires_an_existing_job_directory(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "repo")

    with pytest.raises(worktree_module.WorktreeError, match="job directory does not exist"):
        create_isolated(repo / "missing", repo, tmp_path / "worktrees", "j_0123456789ab")

    assert not (tmp_path / "worktrees").exists()
    assert git(repo, "branch", "--list", "agent-router/*").strip() == ""


@requires_git
def test_create_isolated_rolls_back_when_the_job_directory_cannot_be_created(
    tmp_path: Path,
) -> None:
    repo = make_git_repo(tmp_path / "repo")
    job_id = "j_0123456789ab"
    (repo / "occupied").write_text("a file in HEAD\n", encoding="utf-8")
    git(repo, "add", "occupied")
    git(repo, "commit", "-q", "-m", "file where the job asks for a directory")
    (repo / "occupied").unlink()  # the caller's tree has a directory where HEAD has a file
    occupied = repo / "occupied" / "nested"
    occupied.mkdir(parents=True)

    with pytest.raises(worktree_module.WorktreeError, match="job directory could not be created"):
        create_isolated(occupied, repo, tmp_path / "worktrees", job_id)

    assert not (tmp_path / "worktrees" / job_id).exists()
    assert git(repo, "branch", "--list", f"agent-router/{job_id}").strip() == ""


@requires_git
def test_remove_isolated_reports_whether_the_branch_was_deleted(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "repo")
    created = create_isolated(repo, repo, tmp_path / "worktrees", "j_0123456789ab")

    assert remove_isolated(created.path, repo, created.branch, delete_branch=True) is True
    assert git(repo, "branch", "--list", created.branch).strip() == ""

    assert remove_isolated(created.path, repo, created.branch, delete_branch=True) is False


@requires_git
def test_remove_isolated_handles_read_only_files_and_preserves_branch(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "repo")
    created = create_isolated(repo, repo, tmp_path / "worktrees", "j_0123456789ab")
    target = created.path / "readonly.txt"
    target.write_text("keep the branch, remove the file\n", encoding="utf-8")
    target.chmod(stat.S_IREAD)

    remove_isolated(created.path, repo, created.branch)

    assert not created.path.exists()
    assert git(repo, "branch", "--list", created.branch).strip() == created.branch
    assert created.path.as_posix() not in git(repo, "worktree", "list", "--porcelain")

    remove_isolated(created.path, repo, created.branch, delete_branch=True)

    assert git(repo, "branch", "--list", created.branch).strip() == ""


@requires_git
def test_remove_isolated_from_linked_worktree_uses_common_registry(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "repo")
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "-b", "linked", str(linked))
    created = create_isolated(linked, linked, tmp_path / "worktrees", "j_0123456789ab")

    remove_isolated(created.path, linked, created.branch)

    assert not created.path.exists()
    assert created.path.as_posix() not in git(repo, "worktree", "list", "--porcelain")
    assert git(repo, "branch", "--list", created.branch).strip() == created.branch


def test_fs_path_uses_extended_unc_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worktree_module.os, "name", "nt")
    path = PureWindowsPath(r"\\server\share\worktrees\job")

    assert worktree_module._fs_path(path) == r"\\?\UNC\server\share\worktrees\job"


@requires_git
def test_failed_file_removal_is_retryable_without_a_registered_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_git_repo(tmp_path / "repo")
    created = create_isolated(repo, repo, tmp_path / "worktrees", "j_0123456789ab")
    (created.path / "result.txt").write_text("uncommitted\n", encoding="utf-8")
    remove = worktree_module._rmtree

    def fail_once(path, **kwargs) -> None:
        if Path(path) == Path(
            worktree_module._fs_path(worktree_module._staging_path(created.path))
        ):
            raise PermissionError("locked")
        remove(path, **kwargs)

    monkeypatch.setattr(worktree_module, "_rmtree", fail_once)
    with pytest.raises(worktree_module.WorktreeError, match="retry"):
        remove_isolated(created.path, repo, created.branch)

    assert created.path.as_posix() not in git(repo, "worktree", "list", "--porcelain")
    assert any(path.name.startswith(".removing-") for path in created.path.parent.iterdir())

    monkeypatch.setattr(worktree_module, "_rmtree", remove)
    remove_isolated(created.path, repo, created.branch)

    assert not created.path.exists()
    assert list(created.path.parent.iterdir()) == []


@requires_git
def test_remove_isolated_retry_after_interruption_clears_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_git_repo(tmp_path / "repo")
    created = create_isolated(repo, repo, tmp_path / "worktrees", "j_0123456789ab")
    registration = worktree_module._registration_dir(created.path, repo)
    assert registration is not None
    remove = worktree_module._rmtree
    interrupted = False

    def interrupt_registration(path, **kwargs) -> None:
        nonlocal interrupted
        if not interrupted and Path(path) == Path(worktree_module._fs_path(registration)):
            interrupted = True
            raise RuntimeError("interrupted")
        remove(path, **kwargs)

    monkeypatch.setattr(worktree_module, "_rmtree", interrupt_registration)
    with pytest.raises(RuntimeError, match="interrupted"):
        remove_isolated(created.path, repo, created.branch)

    assert registration.exists()
    monkeypatch.setattr(worktree_module, "_rmtree", remove)
    remove_isolated(created.path, repo, created.branch)

    assert not created.path.exists()
    assert not worktree_module._staging_path(created.path).exists()
    assert created.path.as_posix() not in git(repo, "worktree", "list", "--porcelain")


def _nested_at_worktree_cwd_length(repo: Path, directory: Path, job_id: str, length: int) -> Path:
    future_parent = directory / job_id / "nested"
    name = "d" * (length - len(str(future_parent)) - 1)
    assert name
    nested = repo / "nested" / name
    nested.mkdir(parents=True)
    (nested / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "nested")
    return nested


@requires_git
@pytest.mark.skipif(sys.platform != "win32", reason="Windows process cwd limit")
def test_isolated_worktree_starts_process_near_windows_cwd_limit(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "repo")
    directory = tmp_path / "worktrees"
    job_id = "j_0123456789ab"
    nested = _nested_at_worktree_cwd_length(repo, directory, job_id, 250)

    created = create_isolated(nested, repo, directory, job_id)
    done = subprocess.run(
        [sys.executable, "-c", "from pathlib import Path; print(Path.cwd().name)"],
        cwd=created.cwd,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )

    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    assert done.stdout.decode("utf-8").strip() == created.cwd.name
    assert len(str(created.cwd)) == 250

    remove_isolated(created.path, repo, created.branch, delete_branch=True)
    assert not created.path.exists()


@requires_git
@pytest.mark.skipif(sys.platform != "win32", reason="Windows process cwd limit")
def test_create_isolated_rejects_cwd_beyond_windows_process_limit(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "repo")
    directory = tmp_path / ("gateway-" + "g" * 180) / "worktrees"
    job_id = "j_0123456789ab"
    nested = repo / "nested"
    nested.mkdir()
    assert len(str(directory / job_id / "nested")) > 259

    with pytest.raises(worktree_module.WorktreeError, match="current-directory limit"):
        create_isolated(nested, repo, directory, job_id)

    assert not (directory / job_id).exists()
    assert git(repo, "branch", "--list", f"agent-router/{job_id}").strip() == ""


@requires_git
def test_two_isolated_writers_run_in_parallel_without_touching_caller(
    make_rig,  # noqa: F811
) -> None:
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    rig = make_rig(executor, max_parallel=2)
    repo = rig.repo()
    caller_file = repo / "caller-local.txt"
    caller_file.write_text("leave me\n", encoding="utf-8")
    caller_head = git(repo, "rev-parse", "HEAD").strip()
    caller_before = tree_snapshot(repo)
    release = threading.Event()
    steps = [
        Step(
            action=lambda cwd: (cwd / "first.txt").write_text("first\n", encoding="utf-8"),
            release=release,
        ),
        Step(
            action=lambda cwd: (cwd / "second.txt").write_text("second\n", encoding="utf-8"),
            release=release,
        ),
    ]
    rig.runner.add(*steps)
    first = rig.submit(repo, "write", isolation="worktree")
    second = rig.submit(repo, "write", isolation="worktree")
    try:
        rig.tick()
        assert steps[0].started.wait(30)
        assert steps[1].started.wait(30), "isolated writers serialized on the caller repository"
        assert len(rig.dispatcher._active_snapshot()) == 2
        assert git(repo, "rev-parse", "HEAD").strip() == caller_head
        assert tree_snapshot(repo) == caller_before
    finally:
        release.set()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        rig.tick()
        if rig.status(first) == "completed" and rig.status(second) == "completed":
            break
        time.sleep(0.02)
    executor.shutdown(wait=True)

    done_first, done_second = rig.job(first), rig.job(second)
    assert done_first.status == done_second.status == "completed"
    assert done_first.changed_files is not None and done_second.changed_files is not None
    # either harness may ask the fake runner first and take the first step, so a job is paired
    # with the one file its own worktree received rather than with a fixed step
    assert sorted(done_first.changed_files + done_second.changed_files) == [
        "first.txt",
        "second.txt",
    ]
    assert done_first.worktree_path != done_second.worktree_path
    assert done_first.violations == done_second.violations == ()
    for done in (done_first, done_second):
        assert len(done.changed_files) == 1
        name = done.changed_files[0]
        assert done.request.cwd == repo
        assert done.repo_root == repo
        assert done.worktree_path is not None and done.worktree_path.is_dir()
        assert done.worktree_cwd == done.worktree_path
        assert done.worktree_branch == f"agent-router/{done.id}"
        assert done.base_commit == caller_head
        assert (done.worktree_path / name).is_file()
        assert not (done.worktree_path / "caller-local.txt").exists()
        assert git(done.worktree_path, "status", "--porcelain").strip() == f"?? {name}"
        payload = job_json(done, rig.attempts(done))
        assert payload["isolation"] == "worktree"
        assert payload["worktree_path"] == str(done.worktree_path)
        assert payload["worktree_branch"] == done.worktree_branch
        assert payload["base_commit"] == caller_head
    assert git(repo, "rev-parse", "HEAD").strip() == caller_head
    assert tree_snapshot(repo) == caller_before
    assert not (repo / "first.txt").exists() and not (repo / "second.txt").exists()


@requires_git
def test_cancelled_isolated_job_keeps_uncommitted_changes(make_rig) -> None:  # noqa: F811
    rig = make_rig()
    repo = rig.repo()
    rig.runner.add(
        Step(
            action=lambda cwd: (cwd / "cancelled.txt").write_text("partial\n", encoding="utf-8"),
            cancels=True,
        )
    )
    job = rig.submit(repo, "write", isolation="worktree")

    rig.tick(2)

    done = rig.job(job)
    assert done.status == "cancelled"
    assert done.changed_files == ("cancelled.txt",)
    assert done.worktree_path is not None
    assert (done.worktree_path / "cancelled.txt").is_file()
    assert not (repo / "cancelled.txt").exists()


@requires_git
def test_recovery_captures_patch_inside_isolated_worktree(make_rig) -> None:  # noqa: F811
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    rig = make_rig(executor)
    release = threading.Event()
    step = Step(
        action=lambda cwd: (cwd / "recovered.txt").write_text("recovered\n", encoding="utf-8"),
        release=release,
    )
    rig.runner.add(step)
    job = rig.submit(rig.repo(), "write", isolation="worktree")
    artifacts = rig.home / "jobs" / job.id / "attempt-1"
    try:
        rig.tick()
        assert step.started.wait(30)

        rig.restart().recover()

        done = rig.job(job)
        assert done.status == "partial"
        assert done.changed_files == ("recovered.txt",)
        (attempt,) = rig.attempts(job)
        assert attempt.patch_unavailable is None
        assert (artifacts / "revert.patch").is_file()
    finally:
        release.set()
        executor.shutdown(wait=True)


@pytest.mark.parametrize(
    ("mode", "isolation", "code"),
    [
        ("read", "worktree", "isolation_requires_write"),
        ("write", "other", "bad_isolation"),
    ],
)
@requires_git
def test_isolation_validation(make_rig, mode: str, isolation: str, code: str) -> None:  # noqa: F811
    rig = make_rig()
    with pytest.raises(RequestRejected) as caught:
        rig.submit(rig.repo(), mode, isolation=isolation)
    assert caught.value.code == code


@requires_git
def test_second_queue_check_does_not_turn_queue_full_into_replay(
    make_rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = make_rig(max_queued=1)
    repo = rig.repo()
    existing = rig.submit(repo, "write", isolation="worktree", request_id="req-race")
    assert existing.worktree_path is not None
    replay = rig.dispatcher._request_replay
    replay_calls = 0

    def twin_arrives_after_fast_path(request):
        nonlocal replay_calls
        replay_calls += 1
        return None if replay_calls == 1 else replay(request)

    waiting_counts = iter((0, 1))
    monkeypatch.setattr(rig.dispatcher, "_request_replay", twin_arrives_after_fast_path)
    monkeypatch.setattr(rig.jobs, "count_waiting", lambda: next(waiting_counts))

    with pytest.raises(RequestRejected) as caught:
        rig.submit(repo, "write", isolation="worktree", request_id="req-race")

    assert caught.value.code == "queue_full"
    assert list(existing.worktree_path.parent.iterdir()) == [existing.worktree_path]


@requires_git
def test_purge_removes_isolated_worktree_and_keeps_branch(jobstore, tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "repo")
    created = create_isolated(repo, repo, tmp_path / "worktrees", "j_0123456789ab")
    (created.path / "result.txt").write_text("uncommitted\n", encoding="utf-8")
    job = Job(
        id="j_0123456789ab",
        request=JobRequest("write", repo, "write", isolation="worktree"),
        status="cancelled",
        tier="standard",
        tier_source="default",
        repo_root=repo,
        worktree_path=created.path,
        worktree_cwd=created.cwd,
        worktree_branch=created.branch,
        base_commit=created.base_commit,
        created_at=NOW - timedelta(days=40),
        finished_at=NOW - timedelta(days=31),
    )
    jobstore.create(job)

    assert jobstore.purge(
        NOW - timedelta(days=30), tmp_path / "jobs", worktrees_dir=created.path.parent
    ) == ([job.id], [])

    assert not created.path.exists()
    assert jobstore.get(job.id) is None
    assert git(repo, "branch", "--list", created.branch).strip() == created.branch


@requires_git
def test_purge_retries_staged_worktree_removal_with_durable_job_row(
    jobstore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_git_repo(tmp_path / "repo")
    created = create_isolated(repo, repo, tmp_path / "worktrees", "j_0123456789ab")
    job = Job(
        id="j_0123456789ab",
        request=JobRequest("write", repo, "write", isolation="worktree"),
        status="completed",
        tier="standard",
        tier_source="default",
        repo_root=repo,
        worktree_path=created.path,
        worktree_cwd=created.cwd,
        worktree_branch=created.branch,
        base_commit=created.base_commit,
        created_at=NOW - timedelta(days=40),
        finished_at=NOW - timedelta(days=31),
    )
    jobstore.create(job)
    remove = worktree_module._rmtree

    def fail_once(path, **kwargs) -> None:
        if Path(path) == Path(
            worktree_module._fs_path(worktree_module._staging_path(created.path))
        ):
            raise PermissionError("locked")
        remove(path, **kwargs)

    monkeypatch.setattr(worktree_module, "_rmtree", fail_once)
    assert jobstore.purge(
        NOW - timedelta(days=30), tmp_path / "jobs", worktrees_dir=created.path.parent
    ) == ([], [created.path])
    staged = created.path.parent / f".removing-{created.path.name}"
    assert staged.is_dir()
    assert jobstore.get(job.id) is not None

    monkeypatch.setattr(worktree_module, "_rmtree", remove)
    assert jobstore.purge(
        NOW - timedelta(days=30), tmp_path / "jobs", worktrees_dir=created.path.parent
    ) == ([job.id], [])
    assert not staged.exists()
    assert jobstore.get(job.id) is None


@requires_git
def test_worktree_remove_command_preserves_then_deletes_branch(
    config, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    repo = make_git_repo(tmp_path / "repo")
    created = create_isolated(
        repo, repo, config.tasks.worktree_dir or home / "worktrees", "j_0123456789ab"
    )
    store = open_store(config.storage, home)
    try:
        jobs = open_jobstore(config.storage, home, store)
        jobs.create(
            Job(
                id="j_0123456789ab",
                request=JobRequest("write", repo, "write", isolation="worktree"),
                status="completed",
                tier="standard",
                tier_source="default",
                repo_root=repo,
                worktree_path=created.path,
                worktree_cwd=created.cwd,
                worktree_branch=created.branch,
                base_commit=created.base_commit,
                created_at=NOW,
                finished_at=NOW,
            )
        )
    finally:
        store.close()
    runner = CliRunner()

    removed = runner.invoke(cli.app, ["worktree", "remove", created.path.name])

    assert removed.exit_code == 0, removed.output
    assert not created.path.exists()
    assert git(repo, "branch", "--list", created.branch).strip() == created.branch

    branch_removed = runner.invoke(
        cli.app, ["worktree", "remove", created.path.name, "--delete-branch"]
    )

    assert branch_removed.exit_code == 0, branch_removed.output
    assert git(repo, "branch", "--list", created.branch).strip() == ""
    assert repo_root(repo) == repo


@requires_git
def test_worktree_remove_delete_branch_is_idempotent(
    config, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(home))
    repo = make_git_repo(tmp_path / "repo")
    created = create_isolated(
        repo, repo, config.tasks.worktree_dir or home / "worktrees", "j_0123456789ab"
    )
    store = open_store(config.storage, home)
    try:
        jobs = open_jobstore(config.storage, home, store)
        jobs.create(
            Job(
                id=created.path.name,
                request=JobRequest("write", repo, "write", isolation="worktree"),
                status="completed",
                tier="standard",
                tier_source="default",
                repo_root=repo,
                worktree_path=created.path,
                worktree_cwd=created.cwd,
                worktree_branch=created.branch,
                base_commit=created.base_commit,
                created_at=NOW,
                finished_at=NOW,
            )
        )
    finally:
        store.close()
    runner = CliRunner()

    first = runner.invoke(cli.app, ["worktree", "remove", created.path.name, "--delete-branch"])

    assert first.exit_code == 0, first.output
    assert "deleted branch:" in first.output
    assert git(repo, "branch", "--list", created.branch).strip() == ""

    again = runner.invoke(cli.app, ["worktree", "remove", created.path.name, "--delete-branch"])

    assert again.exit_code == 0, again.output
    assert "branch already gone:" in again.output
    assert git(repo, "branch", "--list", created.branch).strip() == ""


@requires_git
def test_failed_create_preserves_preexisting_directory_and_branch(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "repo")
    directory = tmp_path / "worktrees"
    job_id = "j_0123456789ab"
    branch = f"agent-router/{job_id}"
    target = directory / job_id
    target.mkdir(parents=True)
    sentinel = target / "keep.txt"
    sentinel.write_text("pre-existing\n", encoding="utf-8")
    git(repo, "branch", branch)

    with pytest.raises(worktree_module.WorktreeError):
        create_isolated(repo, repo, directory, job_id)

    assert sentinel.read_text(encoding="utf-8") == "pre-existing\n"
    assert git(repo, "branch", "--list", branch).strip() == branch


@requires_git
def test_failed_create_preserves_artifacts_created_after_prechecks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_git_repo(tmp_path / "repo")
    directory = tmp_path / "worktrees"
    job_id = "j_0123456789ab"
    branch = f"agent-router/{job_id}"
    target = directory / job_id
    sentinel = target / "keep.txt"
    make_parents = worktree_module.os.makedirs

    def create_competing_artifacts(path, *args, **kwargs):
        if Path(path) == Path(worktree_module._fs_path(directory)):
            target.mkdir(parents=True)
            sentinel.write_text("pre-existing\n", encoding="utf-8")
            git(repo, "branch", branch)
        return make_parents(path, *args, **kwargs)

    monkeypatch.setattr(worktree_module.os, "makedirs", create_competing_artifacts)
    with pytest.raises(worktree_module.WorktreeError):
        create_isolated(repo, repo, directory, job_id)

    assert sentinel.read_text(encoding="utf-8") == "pre-existing\n"
    assert git(repo, "branch", "--list", branch).strip() == branch


@requires_git
def test_remove_isolated_preserves_unrelated_unavailable_registration(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "repo")
    unrelated = tmp_path / "unrelated"
    git(repo, "worktree", "add", "-q", "-b", "unrelated", str(unrelated))
    unavailable = tmp_path / "unavailable"
    unrelated.rename(unavailable)
    created = create_isolated(repo, repo, tmp_path / "worktrees", "j_0123456789ab")

    remove_isolated(created.path, repo, created.branch)

    assert unrelated.as_posix() in git(repo, "worktree", "list", "--porcelain")
    unavailable.rename(unrelated)
    git(repo, "worktree", "remove", "--force", str(unrelated))


@requires_git
def test_purge_retries_when_worktree_failure_happens_before_staging(
    jobstore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_git_repo(tmp_path / "repo")
    created = create_isolated(repo, repo, tmp_path / "worktrees", "j_0123456789ab")
    job = Job(
        id="j_0123456789ab",
        request=JobRequest("write", repo, "write", isolation="worktree"),
        status="completed",
        tier="standard",
        tier_source="default",
        repo_root=repo,
        worktree_path=created.path,
        worktree_cwd=created.cwd,
        worktree_branch=created.branch,
        base_commit=created.base_commit,
        created_at=NOW - timedelta(days=40),
        finished_at=NOW - timedelta(days=31),
    )
    jobstore.create(job)
    rename = worktree_module.os.rename

    def fail_staging(source, target) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(worktree_module.os, "rename", fail_staging)
    assert jobstore.purge(
        NOW - timedelta(days=30), tmp_path / "jobs", worktrees_dir=created.path.parent
    ) == ([], [created.path])
    assert jobstore.get(job.id) is not None
    assert created.path.is_dir()

    monkeypatch.setattr(worktree_module.os, "rename", rename)
    assert jobstore.purge(
        NOW - timedelta(days=30), tmp_path / "jobs", worktrees_dir=created.path.parent
    ) == ([job.id], [])
    assert jobstore.get(job.id) is None
    assert not created.path.exists()


@requires_git
def test_worktree_parent_inside_caller_repository_is_rejected(make_rig) -> None:  # noqa: F811
    rig = make_rig()
    repo = rig.repo()
    before = tree_snapshot(repo)
    rig.dispatcher.config = replace(
        rig.config, tasks=replace(rig.config.tasks, worktree_dir=repo / "gateway-worktrees")
    )

    with pytest.raises(RequestRejected) as caught:
        rig.submit(repo, "write", isolation="worktree")

    assert caught.value.code == "worktree_unavailable"
    assert tree_snapshot(repo) == before
    assert not (repo / "gateway-worktrees").exists()


@requires_git
def test_isolated_job_runs_with_junction_spelled_gateway_home(make_rig) -> None:  # noqa: F811
    rig = make_rig()
    alias = rig.home.parent / "gateway-home-link"
    _link_dir(alias, rig.home)
    rig.dispatcher.home = alias
    repo = rig.repo()
    before = tree_snapshot(repo)

    job = rig.submit(repo, "write", isolation="worktree")
    rig.tick(2)

    done = rig.job(job)
    assert done.status == "completed", done.error_message
    assert done.worktree_path is not None
    assert done.worktree_path == done.worktree_path.resolve()
    assert rig.runner.calls[0].cwd == done.worktree_cwd
    assert tree_snapshot(repo) == before


@requires_git
def test_isolated_job_runs_in_an_untracked_working_directory(make_rig) -> None:  # noqa: F811
    rig = make_rig()
    repo = rig.repo()
    untracked = repo / "untracked" / "inner"
    untracked.mkdir(parents=True)
    (untracked / "local.txt").write_text("caller only\n", encoding="utf-8")
    caller_before = tree_snapshot(repo)

    job = rig.submit(untracked, "write", isolation="worktree")
    rig.tick(2)

    done = rig.job(job)
    assert done.status == "completed", done.error_message
    assert done.worktree_path is not None
    assert done.worktree_cwd == done.worktree_path / "untracked" / "inner"
    assert rig.runner.calls[0].cwd == done.worktree_cwd
    assert done.changed_files == ()
    assert not (done.worktree_cwd / "local.txt").exists()
    assert tree_snapshot(repo) == caller_before


@requires_git
def test_isolated_checkout_does_not_hold_dispatcher_lock(
    make_rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = make_rig()
    repo = rig.repo()
    create = worktree_module.create_isolated
    entered = threading.Event()
    release = threading.Event()

    def blocked_create(*args):
        entered.set()
        assert release.wait(10)
        return create(*args)

    monkeypatch.setattr(worktree_module, "create_isolated", blocked_create)
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    submitting = executor.submit(rig.submit, repo, "write", isolation="worktree")
    assert entered.wait(30)
    ticking = executor.submit(rig.tick)
    try:
        finished, _ = concurrent.futures.wait((ticking,), timeout=1)
        assert ticking in finished, "checkout blocked dispatcher tick"
    finally:
        release.set()
    submitting.result(timeout=10)
    ticking.result(timeout=10)
    executor.shutdown(wait=True)


@requires_git
def test_create_isolated_uses_separate_checkout_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_git_repo(tmp_path / "repo")
    run = worktree_module._run
    deadlines = []

    def capture(cwd, *args, **kwargs):
        if args[:2] == ("worktree", "add"):
            deadlines.append(kwargs.get("timeout"))
        return run(cwd, *args, **kwargs)

    monkeypatch.setattr(worktree_module, "_run", capture)
    create_isolated(repo, repo, tmp_path / "worktrees", "j_0123456789ab")

    assert len(deadlines) == 1
    assert deadlines[0] is not None and deadlines[0] > 30


@requires_git
def test_failed_checkout_rolls_back_locked_registration_and_new_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_git_repo(tmp_path / "repo")
    directory = tmp_path / "worktrees"
    job_id = "j_0123456789ab"
    path = directory / job_id
    branch = f"agent-router/{job_id}"
    real_git = worktree_module._git

    def timeout_after_locked_add(cwd, *args, **kwargs):
        if args[:2] == ("worktree", "add"):
            real_git(cwd, *args, **kwargs)
            git(repo, "worktree", "lock", str(path))
            raise worktree_module.WorktreeError("git worktree: checkout deadline exceeded")
        return real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(worktree_module, "_git", timeout_after_locked_add)
    with pytest.raises(worktree_module.WorktreeError, match="checkout deadline"):
        create_isolated(repo, repo, directory, job_id)

    assert not path.exists()
    assert path.as_posix() not in git(repo, "worktree", "list", "--porcelain")
    assert git(repo, "branch", "--list", branch).strip() == ""
