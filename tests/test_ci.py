"""CI workflow: Windows is required, Linux and macOS run as experimental."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
RELEASE = ROOT / ".github" / "workflows" / "release.yml"


def _workflow() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def test_ci_runs_on_three_systems() -> None:
    text = _workflow()
    assert "os: [windows-latest, ubuntu-latest, macos-latest]" in text
    assert "runs-on: ${{ matrix.os }}" in text
    assert "fail-fast: false" in text


def test_ci_only_windows_is_required() -> None:
    assert "continue-on-error: ${{ matrix.os != 'windows-latest' }}" in _workflow()


def test_ci_and_release_use_python_314() -> None:
    for workflow in (WORKFLOW, RELEASE):
        text = workflow.read_text(encoding="utf-8")
        assert 'python-version: "3.14"' in text
        assert '"3.12"' not in text
        assert '"3.13"' not in text


def test_ci_windows_runs_chromium_smoke() -> None:
    text = _workflow()
    smoke = text.index("- name: Install Chromium")
    build = text.index("- name: Build")
    step = text[smoke:build]

    assert step.count("if: matrix.os == 'windows-latest'") == 2
    assert "uv sync --locked --group smoke" in step
    assert "uv run --group smoke playwright install chromium" in step
    assert "run: uv run --group smoke pytest -q -n 0 -m smoke tests/test_web_smoke.py" in step


def test_ci_runs_the_gates() -> None:
    text = _workflow()
    for command in (
        "uv sync --locked",
        "uv run ruff check",
        "uv run ruff format --check",
        "uv run pytest -q",
    ):
        assert f"run: {command}" in text


def test_ci_ubuntu_suite_runs_without_installed_clis() -> None:
    text = _workflow()
    assert "- name: Test without installed CLIs" in text
    assert "if: matrix.os == 'ubuntu-latest'" in text
    assert "for cli in claude kimi opencode codex cline; do" in text
    assert 'export PATH="/usr/bin:/bin"' in text
    assert '"$uv_bin" run pytest -q' in text
