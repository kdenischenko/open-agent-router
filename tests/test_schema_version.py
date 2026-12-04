"""Schema version guard: a database written by a newer build is refused untouched."""

from __future__ import annotations

import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_router.config import StorageSettings
from agent_router.export import ExportError
from agent_router.export import export as run_export
from agent_router.jobstore import open_jobstore
from agent_router.store import LATEST_SCHEMA, SchemaTooNewError, SqliteStore, open_store

FIXTURES = Path(__file__).parent / "fixtures"


def _current_database(home: Path) -> Path:
    store = open_store(StorageSettings(), home)
    try:
        open_jobstore(StorageSettings(), home, store)
        store.connection().execute("PRAGMA journal_mode = DELETE")
    finally:
        store.close()
    return home / "agent-router.sqlite"


def _future_database(home: Path) -> Path:
    path = _current_database(home)
    conn = sqlite3.connect(path)
    try:
        conn.execute(f"PRAGMA user_version = {LATEST_SCHEMA + 1}")
        conn.commit()
    finally:
        conn.close()
    return path


def _snapshot(home: Path) -> dict[str, bytes | None]:
    # only the database and its journals: other processes may drop transient files nearby
    names = ("agent-router.sqlite", "agent-router.sqlite-wal", "agent-router.sqlite-journal")
    return {name: (home / name).read_bytes() if (home / name).exists() else None for name in names}


def test_a_fresh_database_is_at_the_latest_schema(tmp_path: Path) -> None:
    path = _current_database(tmp_path)

    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone() == (LATEST_SCHEMA,)
    finally:
        conn.close()


@pytest.mark.parametrize(
    "opener",
    [
        lambda home: SqliteStore(home / "agent-router.sqlite"),
        lambda home: open_store(StorageSettings(), home),
    ],
    ids=["store", "open_store"],
)
def test_a_database_from_a_newer_build_is_refused_and_left_untouched(
    tmp_path: Path, opener
) -> None:
    _future_database(tmp_path)
    before = _snapshot(tmp_path)

    with pytest.raises(SchemaTooNewError) as error:
        opener(tmp_path)

    message = str(error.value)
    assert f"version {LATEST_SCHEMA + 1}" in message
    assert f"up to {LATEST_SCHEMA}" in message
    assert isinstance(error.value, sqlite3.Error)
    assert _snapshot(tmp_path) == before


def test_export_refuses_a_database_from_a_newer_build_and_leaves_it_untouched(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    db = _future_database(home)
    before = _snapshot(home)

    with pytest.raises(ExportError) as error:
        run_export(db, tmp_path / "out", datetime(2026, 1, 1, tzinfo=UTC), None, "jsonl")

    assert f"version {LATEST_SCHEMA + 1}" in str(error.value)
    assert f"up to {LATEST_SCHEMA}" in str(error.value)
    assert _snapshot(home) == before
    assert not (tmp_path / "out").exists()


def test_a_database_written_by_0_5_0_upgrades_and_keeps_its_rows(tmp_path: Path) -> None:
    shutil.copyfile(FIXTURES / "agent-router-0.5.0.sqlite", tmp_path / "agent-router.sqlite")
    store = open_store(StorageSettings(), tmp_path)
    try:
        jobs = open_jobstore(StorageSettings(), tmp_path, store)
        assert store.schema_version() == LATEST_SCHEMA
        job = jobs.get("j_050000000001")
        assert job is not None
        assert job.request.prompt == "prompt written by 0.5.0"
        assert job.status == "completed"
        assert job.text == "result written by 0.5.0"
        observation = store.last_observation("claude", "5h")
        assert observation is not None
        assert observation.fraction == 0.25
        assert observation.source == "manual"
    finally:
        store.close()


def test_a_wal_database_from_a_newer_build_keeps_its_database_and_wal_bytes(
    tmp_path: Path,
) -> None:
    store = open_store(StorageSettings(), tmp_path)
    store.close()
    path = tmp_path / "agent-router.sqlite"
    writer = sqlite3.connect(path)
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute(f"PRAGMA user_version = {LATEST_SCHEMA + 1}")
        writer.execute("CREATE TABLE from_the_future (x INTEGER)")
        writer.commit()
        wal = tmp_path / "agent-router.sqlite-wal"
        assert wal.stat().st_size > 0
        before = (path.read_bytes(), wal.read_bytes())

        with pytest.raises(SchemaTooNewError):
            open_store(StorageSettings(), tmp_path)
        with pytest.raises(ExportError):
            run_export(path, tmp_path / "out", datetime(2026, 1, 1, tzinfo=UTC), None, "jsonl")

        assert (path.read_bytes(), wal.read_bytes()) == before
    finally:
        writer.close()
