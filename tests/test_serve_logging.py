"""Gateway log rotation through the serve command."""

import logging
import os
from pathlib import Path

import pytest
import uvicorn
from typer.testing import CliRunner

from agent_router import cli, cli_gateway
from helpers import full_config_text

LIMIT = 256
BACKUPS = 2
LOG = logging.getLogger("agent_router.test_serve_logging")


def _serve_with_logging(tmp_path, monkeypatch, emit, *, limit=LIMIT, backups=BACKUPS):
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        full_config_text().replace(
            "[server]",
            f"[server]\nlog_max_bytes = {limit}\nlog_backup_count = {backups}",
            1,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli_gateway, "_serve", lambda *_: emit(tmp_path / "serve.log"))
    result = CliRunner().invoke(cli.app, ["serve"])
    assert result.exit_code == 0, result.output or result.exception
    return result


def test_serve_rotates_and_bounds_log(tmp_path, monkeypatch):
    def emit(_):
        for index in range(30):
            LOG.warning("record %02d %s", index, "é" * 24)

    _serve_with_logging(tmp_path, monkeypatch, emit)
    paths = sorted(tmp_path.glob("serve.log*"))
    assert [path.name for path in paths] == ["serve.log", "serve.log.1", "serve.log.2"]
    assert all(0 < path.stat().st_size <= LIMIT for path in paths)
    assert "record 29" in paths[0].read_text(encoding="utf-8")
    assert all("record 00" not in path.read_text(encoding="utf-8") for path in paths)


def test_serve_keeps_logging_with_open_reader(tmp_path, monkeypatch):
    def emit(path):
        backup = path.with_suffix(".log.1")
        LOG.warning("first record")
        with path.open(encoding="utf-8") as reader:
            for index in range(12):
                LOG.warning("record %02d %s", index, "x" * 60)
            if os.name == "nt":
                # Windows' regular read handle blocks renaming the active file.
                assert path.stat().st_size > LIMIT
                assert not backup.exists()
                assert "record 11" in reader.read()
            else:
                # POSIX keeps the reader on the original inode after renaming.
                assert backup.exists()
                assert path.stat().st_size <= LIMIT
                assert "first record" in reader.read()
        LOG.warning("after closing reader")
        assert backup.exists()
        assert path.stat().st_size <= LIMIT
        assert "after closing reader" in path.read_text(encoding="utf-8")

    result = _serve_with_logging(tmp_path, monkeypatch, emit)
    assert "Logging error" not in result.output


def test_serve_preserves_backups_when_reader_blocks_rotation(tmp_path, monkeypatch):
    def emit(path):
        backups = [path.with_suffix(f".log.{index}") for index in range(1, 4)]
        for index in range(12):
            LOG.warning("initial %02d %s", index, "x" * 100)
        originals = [backup.read_bytes() for backup in backups]

        with path.open(encoding="utf-8") as reader, monkeypatch.context() as blocked:
            if os.name != "nt":
                rename = os.rename

                def rename_unless_active(source, destination):
                    if Path(source) == path:
                        raise PermissionError("active log is open")
                    rename(source, destination)

                blocked.setattr(os, "rename", rename_unless_active)

            for index in range(4):
                LOG.warning("blocked %02d %s", index, "x" * 100)
                assert sorted(tmp_path.glob("serve.log.*")) == backups
                assert [backup.read_bytes() for backup in backups] == originals
            assert path.stat().st_size > LIMIT
            assert "blocked 03" in reader.read()
            oversized_log = path.read_bytes()

        LOG.warning("after closing reader")
        assert sorted(tmp_path.glob("serve.log.*")) == backups
        assert [backup.read_bytes() for backup in backups] == [oversized_log, *originals[:2]]
        assert "after closing reader" in path.read_text(encoding="utf-8")

    result = _serve_with_logging(tmp_path, monkeypatch, emit, backups=3)
    assert "Logging error" not in result.output


@pytest.mark.parametrize("limit", [0, LIMIT])
def test_serve_logs_oversized_record(tmp_path, monkeypatch, limit):
    def emit(_):
        LOG.warning("%s", "é" * LIMIT)

    _serve_with_logging(tmp_path, monkeypatch, emit, limit=limit)
    path = tmp_path / "serve.log"
    assert sorted(tmp_path.glob("serve.log*")) == [path]
    log = path.read_text(encoding="utf-8")
    if limit:
        assert path.stat().st_size <= limit
        assert log.endswith(" [truncated]\n")
    else:
        assert log.endswith("é" * LIMIT + "\n")


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ("log_max_bytes = -1", "server.log_max_bytes: cannot be negative"),
        ("log_max_bytes = true", "server.log_max_bytes: expected an integer"),
        ("log_backup_count = 0", "server.log_backup_count: must be at least 1"),
        ('log_backup_count = "3"', "server.log_backup_count: expected an integer"),
    ],
)
def test_serve_logs_invalid_config(tmp_path, monkeypatch, setting, message):
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(f"[server]\n{setting}\n", encoding="utf-8")
    result = CliRunner().invoke(cli.app, ["serve"])
    assert result.exit_code == 1
    assert message in result.output
    assert message in (tmp_path / "serve.log").read_text(encoding="utf-8")


def test_serve_logs_store_error(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(full_config_text(), encoding="utf-8")

    def fail(*_):
        raise OSError("store unavailable")

    monkeypatch.setattr(cli_gateway, "open_store", fail)
    result = CliRunner().invoke(cli.app, ["serve"])
    assert result.exit_code == 1
    message = "failed to open the store: store unavailable"
    assert message in result.output
    assert message in (tmp_path / "serve.log").read_text(encoding="utf-8")


def test_serve_logs_uvicorn_records_and_port_error(tmp_path, monkeypatch, clock):
    monkeypatch.setenv("AGENT_ROUTER_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(full_config_text(), encoding="utf-8")
    monkeypatch.setattr(cli_gateway, "_port_in_use", lambda _: True)
    monkeypatch.setattr(cli_gateway, "SystemClock", lambda: clock)
    access = logging.getLogger("uvicorn.access")
    error = logging.getLogger("uvicorn.error")
    handlers = access.handlers[:]

    def fail(*_, log_config, **kwargs):
        assert log_config is None
        access.info("access record")
        try:
            raise RuntimeError("request failed")
        except RuntimeError:
            error.exception("request exception")
        error.error("bind failed")
        raise SystemExit(3)

    monkeypatch.setattr(uvicorn, "run", fail)
    result = CliRunner().invoke(cli.app, ["serve"])
    assert result.exit_code == 1
    log = (tmp_path / "serve.log").read_text(encoding="utf-8")
    for message in (
        "access record",
        "RuntimeError: request failed",
        "bind failed",
        "port 8787 on 127.0.0.1 is in use",
    ):
        assert message in result.output
        assert message in log
    assert access.handlers == handlers
