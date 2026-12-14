"""Repository hygiene: nothing personal or secret in the public files."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
ALLOWED_EMAILS = {"noreply@anthropic.com", "git@github.com"}
PUBLIC_DIRS = ("src/", "tests/", "integrations/", "docs/", ".github/")
PUBLIC_ROOT_FILES = {
    ".gitattributes",
    ".gitignore",
    "AGENTS.md",
    "CHANGELOG.md",
    "CLAUDE.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "README.md",
    "ROADMAP.md",
    "SECURITY.md",
    "pyproject.toml",
    "uv.lock",
}
USER_PATHS = [
    re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+(?!<)[^\\/\s<>\"'`*|)]+", re.IGNORECASE),
    re.compile(r"/home/(?!<)[A-Za-z0-9._-]+"),
    re.compile(r"/Users/(?!<)[A-Za-z0-9._-]+"),
]
TOKENS = [
    re.compile(r"\d{8,10}:AA[\w-]{30,}"),
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{30,}"),
]
SESSION_IDS = [
    re.compile(r"session_[0-9a-f]{8}-[0-9a-f]{4}-"),
    re.compile(r"ses_[0-9A-Za-z]{20,}"),
]


def is_public(name: str) -> bool:
    """Files that belong to the project; local working files are not checked."""
    return name.startswith(PUBLIC_DIRS) or name in PUBLIC_ROOT_FILES


def parse_git_names(raw: bytes) -> list[str]:
    try:
        decoded = os.fsdecode(raw)
    except UnicodeDecodeError:
        # Windows uses surrogatepass, which rejects undecodable bytes.
        decoded = raw.decode("utf-8", errors="surrogateescape")
    return [name for name in decoded.split("\0") if name]


def test_parse_git_names_preserves_non_utf8_bytes():
    assert parse_git_names(b"docs/caf\xe9.md\0src/ok.py\0") == [
        "docs/caf\udce9.md",
        "src/ok.py",
    ]


def tracked_texts(root: Path = ROOT) -> list[tuple[str, str]]:
    done = subprocess.run(
        [
            "git",
            "-c",
            "core.quotepath=off",
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
        ],
        cwd=root,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=True,
    )
    texts = []
    for name in parse_git_names(done.stdout):
        if not is_public(name):
            continue
        path = root / name
        if not path.is_file():
            continue
        try:
            texts.append((name, path.read_bytes().decode("utf-8")))
        except UnicodeDecodeError:
            continue  # binary file
    return texts


@pytest.fixture(scope="module")
def texts() -> list[tuple[str, str]]:
    if shutil.which("git") is None:
        pytest.skip("git is required to list working tree files")
    found = tracked_texts()
    assert found, "git ls-files returned nothing"
    return found


@pytest.fixture
def listing_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if shutil.which("git") is None:
        pytest.skip("git is required to list working tree files")
    for name in list(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    subprocess.run(
        ["git", "init", "--quiet"],
        cwd=tmp_path,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=True,
    )
    excludes = tmp_path / "empty-excludes"
    excludes.write_bytes(b"")
    subprocess.run(
        ["git", "config", "--local", "core.excludesFile", str(excludes)],
        cwd=tmp_path,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=True,
    )
    (tmp_path / ".gitignore").write_text("docs/ignored.md\ndocs/ignored/\n", encoding="utf-8")
    return tmp_path


def test_untracked_public_file_is_listed(listing_repo: Path):
    text = "PL" + "AN_" + "draft\n"
    path = listing_repo / "docs" / "new.md"
    path.parent.mkdir()
    path.write_bytes(text.encode("utf-8"))

    assert ("docs/new.md", text) in tracked_texts(listing_repo)


def test_user_ignore_rules_do_not_hide_public_files(
    listing_repo: Path, monkeypatch: pytest.MonkeyPatch
):
    config = listing_repo / "config"
    git_config = config / "git"
    git_config.mkdir(parents=True)
    (git_config / "ignore").write_bytes(b"*.md\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    docs = listing_repo / "docs"
    docs.mkdir()
    (docs / "new.md").write_bytes(b"clean\n")

    assert ("docs/new.md", "clean\n") in tracked_texts(listing_repo)


def test_ignored_files_are_not_listed(listing_repo: Path):
    docs = listing_repo / "docs"
    ignored_dir = docs / "ignored"
    ignored_dir.mkdir(parents=True)
    (docs / "ignored.md").write_text("ignored\n", encoding="utf-8")
    (ignored_dir / "nested.md").write_text("ignored\n", encoding="utf-8")
    (docs / "visible.md").write_bytes(b"visible\n")

    texts = dict(tracked_texts(listing_repo))
    assert "docs/ignored.md" not in texts
    assert "docs/ignored/nested.md" not in texts
    assert texts.get("docs/visible.md") == "visible\n"


def test_staged_file_is_listed_once(listing_repo: Path):
    docs = listing_repo / "docs"
    docs.mkdir()
    (docs / "staged.md").write_text("clean\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "--", "docs/staged.md"],
        cwd=listing_repo,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=True,
    )

    names = [name for name, _ in tracked_texts(listing_repo)]
    assert names.count("docs/staged.md") == 1


def find(texts: list[tuple[str, str]], patterns: list[re.Pattern[str]]) -> list[str]:
    hits = []
    for name, text in texts:
        for pattern in patterns:
            for match in pattern.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                hits.append(f"{name}:{line}: {match.group(0)[:12]}…")
    return hits


def test_no_emails(texts):
    hits = []
    for name, text in texts:
        for match in EMAIL.finditer(text):
            address = match.group(0).lower()
            if address in ALLOWED_EMAILS or address.endswith("@example.com"):
                continue
            line = text.count("\n", 0, match.start()) + 1
            hits.append(f"{name}:{line}")
    assert hits == []


def test_no_user_paths(texts):
    assert find(texts, USER_PATHS) == []


def test_no_tokens(texts):
    assert find(texts, TOKENS) == []


def test_no_session_ids(texts):
    assert find(texts, SESSION_IDS) == []


def test_patterns_catch_samples():
    """The patterns themselves work: they catch samples assembled piece by piece."""
    assert EMAIL.search("some" + "body@" + "mail.example.org")
    sep = chr(92)
    assert USER_PATHS[0].search("C:" + sep + "Users" + sep + "someone" + sep + "x")
    assert USER_PATHS[0].search("c:/" + "users/" + "someone/x")
    assert not USER_PATHS[0].search("C:" + sep + "Users" + sep + "<name>" + sep + "x")
    assert USER_PATHS[1].search("/ho" + "me/someone/x")
    assert TOKENS[0].search("123456789" + ":AA" + "b" * 32)
    assert TOKENS[1].search("sk" + "-" + "a" * 24)
    assert not TOKENS[1].search("task" + "-" + "a" * 24)
    assert SESSION_IDS[0].search("session" + "_0123abcd-ef01-")
    assert SESSION_IDS[1].search("ses" + "_" + "A1" * 12)
    # a plan file is named at the start of a word; an identifier that merely contains the
    # same letters, such as the variable of a coding plan key, is not a history reference
    assert HISTORY_REFS.search("see " + "PLAN_x.md")
    assert not HISTORY_REFS.search("CODING_" + "PLAN_API_KEY")


def test_license_present():
    assert (ROOT / "LICENSE").is_file()
    assert 'license = "MIT"' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")


def test_dependencies_have_lower_bounds():
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert [dep for dep in project["dependencies"] if ">=" not in dep] == []


HISTORY_REFS = re.compile(
    r"\bT\d+\.\d+\b|\bstage\s*\d|SPEC_|\bPLAN_|(?i:sp" + "ike)|сп" + "айк|" + "эт" + "ап|сп" + "ек"
)
CYRILLIC = re.compile("[Ѐ-ӿ]")
NON_ASCII_MARK = "non-ascii on purpose"


def test_no_history_refs(texts):
    """Comments and docs describe the code, not the history of its changes."""
    hits = [
        f"{name}:{text.count(chr(10), 0, match.start()) + 1}: {match.group(0)}"
        for name, text in texts
        if name != "tests/test_hygiene.py"
        for match in HISTORY_REFS.finditer(text)
    ]
    assert hits == []


def test_no_cyrillic_in_code(texts):
    """Code is in English; non-ASCII test data is marked explicitly."""
    hits = []
    for name, text in texts:
        if not name.startswith(("src/", "tests/", "integrations/")):
            continue
        if name.startswith("tests/fixtures/") or name == "tests/test_hygiene.py":
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if CYRILLIC.search(line) and NON_ASCII_MARK not in line:
                hits.append(f"{name}:{number}")
    assert hits == []
