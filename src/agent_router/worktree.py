"""Git snapshots, checked patches, and isolated worktree creation and removal."""

from __future__ import annotations

import contextlib
import hashlib
import json
import ntpath
import os
import posixpath
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from agent_router.config import home_dir

TreeSnapshot = dict[str, tuple[str, int, int]]

_TIMEOUT_S = 30
_CHECKOUT_TIMEOUT_S = 300
_WINDOWS_CWD_MAX = 259
PATCH_LIMIT_BYTES = 20 * 1024 * 1024
_BEFORE_NAME = "revert-before.json"
_PATCH_NAME = "revert.patch"
_AFTER_NAME = "revert.json"
_SCRATCH_CONFIG = (
    "-c",
    "core.splitIndex=false",
    "-c",
    "index.sparse=false",
    "-c",
    "core.untrackedCache=false",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.ignoreStat=false",
    "-c",
    "core.autocrlf=false",
    "-c",
    "core.eol=lf",
)
# git replies that reliably mean "not in a working tree" (text as printed with LC_ALL=C)
_NOT_A_WORKTREE = ("not a git repository", "must be run in a work tree")
# a `file://` address is an on-disk path: we do not protect it, the path rule will replace it
_URL_RE = re.compile(r"(?<![A-Za-z0-9+.-])(?!(?i:file)://)[A-Za-z][A-Za-z0-9+.-]*://[^\s\"']+")
_ABSOLUTE_PATH_RE = re.compile(
    r"""
    (?:
        (?<!\w)\\{2,4}\?\\{1,2}(?i:unc)\\{1,2}[^\s"'<>|]*
        |
        (?<!\w)(?:\\{2,4}\?\\{1,2})?[A-Za-z]:[\\/]{1,2}[^\s"'<>|]*
        |
        \\{2,4}(?![?\\])[^\s"'<>|]*
        |
        (?<![\w/.])/[^\s"'<>|]*
    )
    """,
    re.VERBOSE,
)
_HTTP_METHOD_RE = re.compile(r"(?<!\w)(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) $")
_HTTP_METHOD_MAX = len("OPTIONS ") + 1  # tail before the path, scanned for an HTTP method verb
_EXTENDED_PREFIX = r"(?:\\{2,4}\?\\{1,2})?"
_ROOT_BOUNDARY = r"(?=[\\/\s\"'<>|]|$|[.,:;)](?![^\W_]))"
_PARENT_ROOT_BOUNDARY = r"(?=[\s\"'<>|]|$|[.,:;)](?![^\W_]))"
_PATH_PLACEHOLDERS = ("~", "<dir>", "<path>")
_PROTECTED_POSIX_PREFIXES = ("/bin/", "/sbin/", "/usr/bin/", "/usr/sbin/", "/usr/local/bin/")
_TRAILING_PUNCTUATION = ".,:;)"
_DOT_PART_RE = re.compile(r"[\\/]\.{1,2}(?=[\\/]|$)")
_DOT_TAIL_RE = re.compile(r"(\.|\.\.)[,:;)]*")


class WorktreeError(Exception):
    """git failed to start, exceeded its deadline, or returned an error: tree state unknown."""


class RevertRefusal(Exception):
    """The saved after-state no longer matches or its patch cannot be reversed."""


def _run(
    cwd: Path,
    *args: str,
    data: bytes | None = None,
    extra_env: dict[str, str] | None = None,
    timeout: float = _TIMEOUT_S,
) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ, LC_ALL="C")
    if extra_env is not None:
        env.update(extra_env)
    kwargs: dict[str, object] = {
        "cwd": cwd,
        "capture_output": True,
        "timeout": timeout,
        "env": env,
    }
    if data is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = data
    try:
        return subprocess.run(
            ["git", "-c", "core.quotepath=off", "-c", "core.longpaths=true", *args], **kwargs
        )
    except subprocess.TimeoutExpired as exc:
        raise WorktreeError(f"git {args[0]}: no response within {timeout:g} s") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        # the OS exception text may contain the job directory path — only the type is kept
        raise WorktreeError(f"git {args[0]}: failed to start ({type(exc).__name__})") from exc


def _path_end(text: str, start: int, end: int) -> int:
    if start and text[start - 1] in "'\"":
        quote = text[start - 1]
        closing = text.find(quote, end)
        if closing >= 0:
            return closing
    can_continue = not text[start:end].startswith("/") or text[start:end].count("/") >= 2
    while can_continue and end < len(text) and text[end] == " ":
        word_start = end + 1
        word_end = word_start
        while (
            word_end < len(text) and not text[word_end].isspace() and text[word_end] not in "'\"<>|"
        ):
            word_end += 1
        if _ABSOLUTE_PATH_RE.match(text, word_start) or not {"\\", "/"}.intersection(
            text[word_start:word_end]
        ):
            break
        end = word_end
    return end


def _normalized_root_replacement(path: str, folders: list[tuple[Path, str, bool]]) -> str | None:
    for folder, replacement, is_parent in folders:
        variants = dict.fromkeys(
            (str(folder), folder.as_posix(), str(folder).replace("\\", "\\\\"))
        )
        for known in variants:
            boundary = "$" if is_parent else r"(?=$|[\\/])"
            pattern = re.compile(
                "^" + _EXTENDED_PREFIX + re.escape(known) + boundary, re.IGNORECASE
            )
            if match := pattern.match(path):
                return replacement if is_parent else replacement + path[match.end() :]
    return None


def _replace_absolute_paths(
    text: str, folders: list[tuple[Path, str, bool]], *, dotted_only: bool = False
) -> str:
    result = []
    cursor = 0
    search_from = 0
    while match := _ABSOLUTE_PATH_RE.search(text, search_from):
        start = match.start()
        matched = match.group()
        if text[:start].endswith(_PATH_PLACEHOLDERS):
            search_from = match.end()
            continue
        end = _path_end(text, start, match.end())
        path = text[start:end].rstrip(_TRAILING_PUNCTUATION)
        trailing = text[start + len(path) : end]
        dot_tail = _DOT_TAIL_RE.fullmatch(trailing)
        if dot_tail and path.endswith(("/", "\\")):
            path += dot_tail.group(1)
        end = start + len(path)
        has_dot_parts = _DOT_PART_RE.search(path) is not None
        if has_dot_parts:
            normalize = posixpath.normpath if path.startswith("/") else ntpath.normpath
            normalized = normalize(path)
            replacement = _normalized_root_replacement(normalized, folders) or "<path>"
        else:
            if dotted_only:
                search_from = end
                continue
            if matched.startswith("/") and (
                _HTTP_METHOD_RE.search(text[max(0, start - _HTTP_METHOD_MAX) : start])
                or matched.startswith(_PROTECTED_POSIX_PREFIXES)
            ):
                search_from = match.end()
                continue
            if path.startswith("/") and path.count("/") < 2:
                search_from = match.end()
                continue
            replacement = "<path>"
        result.extend((text[cursor:start], replacement))
        cursor = end
        search_from = end
    result.append(text[cursor:])
    return "".join(result)


def _without_paths_in_segment(text: str, folders: list[tuple[Path, str, bool]]) -> str:
    text = _replace_absolute_paths(text, folders, dotted_only=True)
    for folder, replacement, is_parent in folders:
        variants = dict.fromkeys(
            (str(folder), folder.as_posix(), str(folder).replace("\\", "\\\\"))
        )
        for known in variants:
            boundary = _PARENT_ROOT_BOUNDARY if is_parent else _ROOT_BOUNDARY
            pattern = re.compile(_EXTENDED_PREFIX + re.escape(known) + boundary, re.IGNORECASE)
            text = pattern.sub(replacement, text)
    return _replace_absolute_paths(text, folders)


def _raw_and_resolved(root: Path) -> tuple[Path, ...]:
    try:
        return root, root.resolve()
    except (OSError, RuntimeError):
        return (root,)


def without_paths(text: str, cwd: Path) -> str:
    """Replaces known roots and remaining absolute paths, keeping URL addresses."""
    roots = _raw_and_resolved(cwd)
    folder_kinds: dict[Path, tuple[str, bool]] = {}
    for root in roots:
        folder_kinds[root] = ("<dir>", False)
        for parent in root.parents:
            folder_kinds.setdefault(parent, ("<dir>", True))

    known_roots = [(home_dir(), "<path>")]
    for name in ("TEMP", "TMP", "TMPDIR"):
        if value := os.environ.get(name):
            known_roots.append((Path(value), "<path>"))
    try:
        home = Path.home()
    except (RuntimeError, KeyError, OSError):
        home = None
    if home is not None:
        known_roots.append((home, "~"))
    for known_root, replacement in known_roots:
        for root in _raw_and_resolved(known_root):
            if root not in roots:
                folder_kinds[root] = (replacement, False)

    folders = sorted(
        (
            (folder, replacement, is_parent)
            for folder, (replacement, is_parent) in folder_kinds.items()
            if len(folder.parts) > 1
        ),
        key=lambda item: (len(str(item[0])), len(item[0].parts)),
        reverse=True,
    )

    result = []
    cursor = 0
    for match in _URL_RE.finditer(text):
        result.append(_without_paths_in_segment(text[cursor : match.start()], folders))
        result.append(match.group())
        cursor = match.end()
    result.append(_without_paths_in_segment(text[cursor:], folders))
    return "".join(result)


def _failure(cwd: Path, command: str, done: subprocess.CompletedProcess[bytes]) -> WorktreeError:
    """git error: command, exit code, and first stderr line with the job directory path removed."""
    lines = (done.stderr or b"").decode("utf-8", "replace").strip().splitlines()
    detail = without_paths(lines[0], cwd) if lines else "no message"
    return WorktreeError(f"git {command}: exit code {done.returncode}: {detail}")


def _git(cwd: Path, *args: str, errors: str = "replace", timeout: float | None = None) -> str:
    options = {} if timeout is None else {"timeout": timeout}
    done = _run(cwd, *args, **options)
    if done.returncode != 0:
        raise _failure(cwd, args[0], done)
    return done.stdout.decode("utf-8", errors)


def _shown_name(name: str) -> str:
    """Name from git output, for the report: non-UTF-8 bytes are escaped as `\\xff`,
    without surrogates."""
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


def git_dir(cwd: Path) -> Path:
    """Resolve the real git directory, which for a linked worktree lies in the main repository."""
    return Path(
        _git(cwd, "rev-parse", "--absolute-git-dir", errors="surrogateescape").rstrip("\r\n")
    )


def repo_root(cwd: Path) -> Path | None:
    """Working tree root; None only when "outside git" is certain, a git failure raises
    WorktreeError."""
    if not cwd.is_dir():
        return None
    done = _run(cwd, "rev-parse", "--show-toplevel")
    if done.returncode == 0:
        output = done.stdout.decode("utf-8", "replace").rstrip("\r\n")
        if not output:
            raise WorktreeError("git rev-parse: empty response")
        return Path(output)
    message = (done.stderr or b"").decode("utf-8", "replace").lower()
    if done.returncode == 128 and any(mark in message for mark in _NOT_A_WORKTREE):
        return None
    raise _failure(cwd, "rev-parse", done)


def linked_worktree_project(root: Path) -> str | None:
    """Get the main checkout's name from Git's linked worktree metadata."""
    try:
        # A linked checkout has a .git file. Separate git dirs and submodules can too.
        if not (root / ".git").is_file():
            return None
        listing = _git(root, "worktree", "list", "--porcelain", "-z")
    except (OSError, WorktreeError):
        return None
    records = listing.split("\0\0")
    paths = [
        Path(record.partition("\0")[0].removeprefix("worktree "))
        for record in records
        if record.startswith("worktree ")
    ]
    if root in paths[1:]:
        return paths[0].name
    return None


def _require_root(cwd: Path, command: str) -> Path:
    root = repo_root(cwd)
    if root is None:
        raise WorktreeError(f"git {command}: directory outside a git working tree")
    return root


def _git_path(cwd: Path, name: str) -> Path:
    path = Path(_git(cwd, "rev-parse", "--git-path", name).rstrip("\r\n"))
    return path if path.is_absolute() else cwd / path


def _branch_is_unborn(cwd: Path) -> bool:
    """HEAD points at a branch that exists neither as a file nor as a line in packed-refs."""
    done = _run(cwd, "symbolic-ref", "-q", "HEAD")
    ref = done.stdout.decode("utf-8", "replace").strip()
    if done.returncode != 0 or not ref:
        return False
    if _git_path(cwd, ref).exists():
        return False
    try:
        packed = _git_path(cwd, "packed-refs").read_bytes().decode("utf-8", "replace")
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return not any(line.endswith(" " + ref) for line in packed.splitlines())


def _branch_exists(cwd: Path, branch: str) -> bool:
    """Whether the branch ref exists; any other git answer raises WorktreeError."""
    done = _run(cwd, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
    if done.returncode == 0:
        return True
    if done.returncode == 1:
        return False
    raise _failure(cwd, "show-ref", done)


def head(cwd: Path) -> str | None:
    """HEAD hash; None only for "no commits yet", a git failure or directory outside git raises
    WorktreeError."""
    done = _run(cwd, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    output = done.stdout.decode("utf-8", "replace").strip()
    if done.returncode == 0 and output:
        return output
    # with -q git prints no error at exit code 1 (a real failure is exit code 128), but warnings
    # (`warning: ...` about settings) stay in stderr: the branch check decides, not stderr
    if done.returncode == 1 and not output:
        if _branch_is_unborn(cwd):
            return None
        raise WorktreeError("git rev-parse: HEAD ref corrupted or does not point at a commit")
    raise _failure(cwd, "rev-parse", done)


@dataclass(frozen=True)
class IsolatedWorktree:
    path: Path
    cwd: Path
    branch: str
    base_commit: str


def _fs_path(path: Path) -> str:
    text = str(path)
    if os.name == "nt" and path.is_absolute() and not text.startswith("\\\\?\\"):
        if text.startswith(("\\\\", "//")):
            return "\\\\?\\UNC\\" + text[2:].replace("/", "\\")
        return "\\\\?\\" + text
    return text


_rmtree = shutil.rmtree


def _remove_readonly(func, path: str, exc: BaseException) -> None:
    if isinstance(exc, PermissionError):
        os.chmod(path, stat.S_IWRITE)
        func(path)
        return
    raise exc


def _staging_path(path: Path) -> Path:
    return path.with_name(f".removing-{path.name}")


def _registration_dir(path: Path, root: Path) -> Path | None:
    """The linked worktree's own administrative entry, without pruning other registrations."""
    try:
        text = (path / ".git").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    directive, separator, value = text.strip().partition(" ")
    if directive != "gitdir:" or not separator or not value:
        raise WorktreeError("worktree gitdir file is invalid")
    registration = Path(value)
    if not registration.is_absolute():
        registration = path / registration
    registration = registration.resolve()
    common_dir = Path(
        _git(
            root,
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
            errors="surrogateescape",
        ).rstrip("\r\n")
    )
    registrations = (common_dir / "worktrees").resolve()
    if registration.parent != registrations:
        raise WorktreeError("worktree gitdir is outside the repository worktree registry")
    return registration


def remove_isolated(
    path: Path, root: Path, branch: str | None = None, *, delete_branch: bool = False
) -> bool:
    """Unregister first, then delete; a staged tree remains retryable after an OS failure.

    Returns whether the branch was deleted. A branch that is already gone is nothing to do,
    so a repeated removal succeeds.
    """
    staging = _staging_path(path)
    path_exists = os.path.exists(_fs_path(path))
    staging_exists = os.path.exists(_fs_path(staging))
    if path_exists and staging_exists:
        raise WorktreeError("worktree removal is already incomplete; retry the original path")
    try:
        if path_exists:
            registration = _registration_dir(path, root)
            if registration is not None and registration.exists():
                _rmtree(_fs_path(registration), onexc=_remove_readonly)
            os.rename(_fs_path(path), _fs_path(staging))
            staging_exists = True
        if staging_exists:
            _rmtree(_fs_path(staging), onexc=_remove_readonly)
    except WorktreeError:
        raise
    except OSError as exc:
        raise WorktreeError(
            f"worktree files could not be removed; retry ({type(exc).__name__})"
        ) from exc
    if delete_branch and branch is not None and _branch_exists(root, branch):
        _git(root, "branch", "-D", branch)
        return True
    return False


def remove_staged(path: Path) -> None:
    """Finish deleting an unregistered worktree left by an interrupted removal."""
    if not path.name.startswith(".removing-j_"):
        raise WorktreeError("not a staged job worktree")
    try:
        _rmtree(_fs_path(path), onexc=_remove_readonly)
    except OSError as exc:
        raise WorktreeError(
            f"worktree files could not be removed; retry ({type(exc).__name__})"
        ) from exc


def create_isolated(cwd: Path, root: Path, directory: Path, job_id: str) -> IsolatedWorktree:
    """Create a clean job branch at HEAD and its worktree, preserving the relative cwd.

    The job directory must exist in the caller's tree. The checkout holds only HEAD, so a
    directory that is not tracked there is created empty in the worktree.
    """
    if not cwd.is_dir():
        raise WorktreeError("job directory does not exist")
    base = head(cwd)
    if base is None:
        raise WorktreeError("worktree isolation requires a repository with a commit")
    try:
        resolved_cwd = cwd.resolve()
        resolved_root = root.resolve()
        relative = resolved_cwd.relative_to(resolved_root)
        directory = directory.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorktreeError("job directory is outside the repository root") from exc
    try:
        directory.relative_to(resolved_root)
    except ValueError:
        pass
    else:
        raise WorktreeError("worktree directory must be outside the caller repository")
    path = directory / job_id
    execution_cwd = path / relative
    if os.name == "nt" and len(str(execution_cwd)) > _WINDOWS_CWD_MAX:
        raise WorktreeError(
            f"worktree job directory exceeds the Windows current-directory limit of "
            f"{_WINDOWS_CWD_MAX} characters"
        )
    branch = f"agent-router/{job_id}"
    if os.path.lexists(_fs_path(path)):
        raise WorktreeError(f"worktree directory already exists: {path.name}")
    if _branch_exists(cwd, branch):
        raise WorktreeError(f"worktree branch already exists: {branch}")
    path_owned = False
    branch_owned = False
    try:
        try:
            os.makedirs(_fs_path(directory), exist_ok=True)
            os.mkdir(_fs_path(path))
        except FileExistsError:
            raise WorktreeError(f"worktree directory already exists: {path.name}") from None
        except OSError as exc:
            raise WorktreeError(
                f"worktree directory is not writable ({type(exc).__name__})"
            ) from exc
        path_owned = True
        _git(cwd, "branch", branch, base)
        branch_owned = True
        _git(
            cwd,
            "worktree",
            "add",
            str(path),
            branch,
            timeout=_CHECKOUT_TIMEOUT_S,
        )
        if not os.path.isdir(_fs_path(execution_cwd)):
            # untracked, ignored or new in the caller's tree: the checkout has no such directory
            try:
                os.makedirs(_fs_path(execution_cwd))
            except OSError as exc:
                raise WorktreeError(
                    f"worktree job directory could not be created ({type(exc).__name__})"
                ) from exc
    except Exception:
        if path_owned:
            with contextlib.suppress(Exception):
                remove_isolated(
                    path,
                    resolved_root,
                    branch if branch_owned else None,
                    delete_branch=branch_owned,
                )
        raise
    resolved_path = path.resolve()
    return IsolatedWorktree(resolved_path, resolved_path / relative, branch, base)


def tree_snapshot(cwd: Path) -> TreeSnapshot:
    """State of modified and new files; a git failure or directory outside git raises
    WorktreeError."""
    root = _require_root(cwd, "status")
    # surrogateescape: distinct non-UTF-8 filename bytes stay distinct snapshot keys
    output = _git(
        root, "status", "--porcelain=v1", "-z", "--untracked-files=all", errors="surrogateescape"
    )

    snapshot: TreeSnapshot = {}
    records = output.split("\0")
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if len(record) < 4:
            continue
        status = record[:2]
        paths = [record[3:]]
        if ("R" in status or "C" in status) and index < len(records):
            paths.append(records[index])
            index += 1
        for relative in paths:
            try:
                stat = (root / relative).stat()
                size, mtime_ns = stat.st_size, stat.st_mtime_ns
            except (OSError, UnicodeError):
                size, mtime_ns = -1, -1
            snapshot[relative] = (status, size, mtime_ns)
    return snapshot


def changed_files(before: TreeSnapshot, after: TreeSnapshot) -> list[str]:
    return sorted(
        _shown_name(path)
        for path in before.keys() | after.keys()
        if before.get(path) != after.get(path)
    )


def uncommitted_files(cwd: Path) -> list[str]:
    """Tracked paths in the working tree and index diff against HEAD."""
    root = _require_root(cwd, "diff")
    output = _git(root, "diff", "--name-only", "-z", "HEAD", "--", errors="surrogateescape")
    return [_shown_name(path) for path in output.split("\0") if path]


def committed_files(cwd: Path, head_before: str | None, head_after: str) -> list[str]:
    """Files of the commits between two HEADs; without `head_before`, the whole first-commit
    tree."""
    if head_before is None:
        root = _require_root(cwd, "ls-tree")
        args = ("ls-tree", "-r", "--name-only", "-z", "--full-tree", head_after)
    else:
        root = _require_root(cwd, "diff")
        args = ("diff", "--name-only", "-z", head_before, head_after)
    output = _git(root, *args, errors="surrogateescape")
    return [_shown_name(path) for path in output.split("\0") if path]


def _capture_object_env(root: Path, attempt_dir: Path) -> dict[str, str]:
    return {
        "GIT_OBJECT_DIRECTORY": str(attempt_dir / "revert-objects"),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(_git_path(root, "objects")),
    }


def _scratch_git(
    root: Path,
    index: Path,
    *args: str,
    data: bytes | None = None,
    capture_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    extra_env = {"GIT_INDEX_FILE": str(index), "GIT_OPTIONAL_LOCKS": "0"}
    if capture_env is not None:
        extra_env.update(capture_env)
    done = _run(
        root,
        *_SCRATCH_CONFIG,
        *args,
        data=data,
        extra_env=extra_env,
    )
    if done.returncode != 0:
        raise _failure(root, args[0], done)
    return done


def _raw_index_entries(root: Path, index: Path, capture_env: dict[str, str]) -> None:
    """Replace cleaned regular-file blobs with the exact working-tree bytes."""
    output = _scratch_git(root, index, "ls-files", "--stage", "-z", capture_env=capture_env).stdout
    entries: list[tuple[str, str]] = []
    for raw in output.split(b"\0"):
        if not raw:
            continue
        record = raw.decode("utf-8", "surrogateescape")
        metadata, path = record.split("\t", 1)
        mode = metadata.split(" ", 1)[0]
        if mode in {"100644", "100755"}:
            entries.append((mode, path))
    start = 0
    while start < len(entries):
        size = 0
        stop = start
        while stop < len(entries) and size + len(entries[stop][1]) + 1 < 8000:
            size += len(entries[stop][1]) + 1
            stop += 1
        if stop == start:
            stop += 1
        chunk = entries[start:stop]
        paths = [path for _, path in chunk]
        done = _scratch_git(
            root,
            index,
            "hash-object",
            "-w",
            "--no-filters",
            "--",
            *paths,
            capture_env=capture_env,
        )
        hashes = done.stdout.decode("ascii").splitlines()
        if len(hashes) != len(chunk):
            raise WorktreeError("git hash-object: incomplete response")
        index_info = "".join(
            f"{mode} {digest}\t{path}\0" for (mode, path), digest in zip(chunk, hashes, strict=True)
        ).encode("utf-8", "surrogateescape")
        _scratch_git(
            root,
            index,
            "update-index",
            "-z",
            "--index-info",
            data=index_info,
            capture_env=capture_env,
        )
        start = stop


def _capture_tree(cwd: Path, attempt_dir: Path, head_value: str | None) -> str:
    root = _require_root(cwd, "write-tree")
    attempt_dir.mkdir(parents=True, exist_ok=True)
    (attempt_dir / "revert-objects").mkdir(exist_ok=True)
    capture_env = _capture_object_env(root, attempt_dir)
    index = attempt_dir / "revert.index"
    index.unlink(missing_ok=True)
    try:
        if head_value is None:
            _scratch_git(root, index, "read-tree", "--empty", capture_env=capture_env)
        else:
            _scratch_git(root, index, "read-tree", head_value, capture_env=capture_env)
        _scratch_git(root, index, "add", "--all", "--", ".", capture_env=capture_env)
        _raw_index_entries(root, index, capture_env)
        tree = (
            _scratch_git(root, index, "write-tree", capture_env=capture_env)
            .stdout.decode("ascii")
            .strip()
        )
        if not tree:
            raise WorktreeError("git write-tree: empty response")
        return tree
    finally:
        index.unlink(missing_ok=True)
        (attempt_dir / "revert.index.lock").unlink(missing_ok=True)


def _write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=True, sort_keys=True), encoding="utf-8")


def capture_before(cwd: Path, attempt_dir: Path) -> None:
    """Save the exact pre-attempt tree through an index private to the job directory."""
    head_before = head(cwd)
    tree = _capture_tree(cwd, attempt_dir, head_before)
    target = attempt_dir / _BEFORE_NAME
    temporary = attempt_dir / f"{_BEFORE_NAME}.tmp"
    try:
        _write_json(temporary, {"version": 1, "head": head_before, "tree": tree})
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _fingerprint(root: Path, relative: str) -> dict[str, str | int] | None:
    path = root / relative
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISLNK(info.st_mode):
        data = os.readlink(path).encode("utf-8", "surrogateescape")
        kind = "symlink"
    elif stat.S_ISREG(info.st_mode):
        kind = "file"
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        return {"kind": kind, "mode": mode, "sha256": digest.hexdigest()}
    elif stat.S_ISDIR(info.st_mode):
        if (path / ".git").exists():
            raise WorktreeError(f"revert capture: changed gitlink at {_shown_name(relative)}")
        return None
    else:
        raise WorktreeError(f"revert capture: unsupported file type at {_shown_name(relative)}")
    return {"kind": kind, "mode": mode, "sha256": hashlib.sha256(data).hexdigest()}


def capture_after(cwd: Path, attempt_dir: Path, max_bytes: int | None = None) -> str | None:
    """Save a binary-safe attempt patch and after-state; return its explicit size refusal."""
    root = _require_root(cwd, "diff")
    try:
        before = json.loads((attempt_dir / _BEFORE_NAME).read_text(encoding="utf-8"))
        head_after = head(root)
        tree_after = _capture_tree(root, attempt_dir, head_after)
        capture_env = _capture_object_env(root, attempt_dir)
        patch = _run(
            root,
            "diff",
            "--binary",
            "--full-index",
            "--no-renames",
            before["tree"],
            tree_after,
            extra_env=capture_env,
        )
        if patch.returncode != 0:
            raise _failure(root, "diff", patch)
        patch_bytes = patch.stdout
        limit = PATCH_LIMIT_BYTES if max_bytes is None else max_bytes
        if len(patch_bytes) > limit:
            return "patch_too_large"
        names = _run(
            root,
            "diff",
            "--name-only",
            "-z",
            "--no-renames",
            before["tree"],
            tree_after,
            extra_env=capture_env,
        )
        if names.returncode != 0:
            raise _failure(root, "diff", names)
        paths = sorted(
            path for path in names.stdout.decode("utf-8", "surrogateescape").split("\0") if path
        )
        after = {
            "version": 1,
            "before_head": before["head"],
            "head": head_after,
            "paths": paths,
            "files": {path: _fingerprint(root, path) for path in paths},
        }
        patch_tmp = attempt_dir / f"{_PATCH_NAME}.tmp"
        after_tmp = attempt_dir / f"{_AFTER_NAME}.tmp"
        patch_target = attempt_dir / _PATCH_NAME
        after_target = attempt_dir / _AFTER_NAME
        try:
            patch_tmp.write_bytes(patch_bytes)
            _write_json(after_tmp, after)
            os.replace(patch_tmp, patch_target)
            os.replace(after_tmp, after_target)
        except Exception:
            patch_target.unlink(missing_ok=True)
            after_target.unlink(missing_ok=True)
            raise
        finally:
            patch_tmp.unlink(missing_ok=True)
            after_tmp.unlink(missing_ok=True)
        return None
    finally:
        (attempt_dir / f"{_PATCH_NAME}.tmp").unlink(missing_ok=True)
        (attempt_dir / f"{_AFTER_NAME}.tmp").unlink(missing_ok=True)


def _load_after(attempt_dir: Path) -> tuple[dict, bytes]:
    try:
        after = json.loads((attempt_dir / _AFTER_NAME).read_text(encoding="utf-8"))
        patch = (attempt_dir / _PATCH_NAME).read_bytes()
    except (OSError, json.JSONDecodeError) as exc:
        raise RevertRefusal("revert artifacts unavailable: capture_failed") from exc
    return after, patch


def _check_after_state(root: Path, after: dict) -> None:
    if after.get("before_head") != after.get("head"):
        raise RevertRefusal("attempt moved HEAD; commits cannot be reverted")
    if head(root) != after.get("head"):
        raise RevertRefusal("HEAD changed after the attempt")
    for path in after.get("paths", []):
        if _fingerprint(root, path) != after["files"][path]:
            raise RevertRefusal(f"working tree changed after the attempt: {_shown_name(path)}")


def _apply_reverse(root: Path, patch: bytes, *, check: bool) -> None:
    args = ["apply", "--no-index", "--reverse", "--whitespace=nowarn"]
    if check:
        args.append("--check")
    done = _run(
        root,
        *_SCRATCH_CONFIG,
        *args,
        "-",
        data=patch,
        extra_env={"GIT_DIR": str(root)},
    )
    if done.returncode != 0:
        action = "reverse apply check failed" if check else "reverse apply failed"
        raise RevertRefusal(str(_failure(root, action, done)))


def attempt_paths(attempt_dir: Path) -> list[str]:
    """Paths named by a saved patch, for a stacked dry run after the newest attempt."""
    after, _ = _load_after(attempt_dir)
    return list(after.get("paths", []))


def revert_attempt(cwd: Path, attempt_dir: Path, dry_run: bool = False) -> list[str]:
    """Return intended paths; reverse only an unchanged after-state, without index updates."""
    root = _require_root(cwd, "apply")
    after, patch = _load_after(attempt_dir)
    _check_after_state(root, after)
    if patch:
        _apply_reverse(root, patch, check=True)
        if not dry_run:
            _apply_reverse(root, patch, check=False)
    return list(after.get("paths", []))
