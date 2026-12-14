"""Store for observations and counter readings: the Store protocol and a SQLite implementation."""

from __future__ import annotations

import sqlite3
import threading
import weakref
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from agent_router import plugins
from agent_router.clock import to_utc
from agent_router.config import ConfigError, StorageSettings
from agent_router.config_values import builtin_option_errors

STORAGE_GROUP = "agent_router.storage"
SQLITE_OPTIONS = frozenset({"retention_days"})
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def to_us(moment: datetime) -> int:
    """Moment -> whole epoch microseconds (exact storage and comparison)."""
    return (to_utc(moment) - _EPOCH) // timedelta(microseconds=1)


def from_us(value: int) -> datetime:
    return _EPOCH + timedelta(microseconds=value)


@dataclass(frozen=True)
class Observation:
    pool: str
    window: str
    fraction: float
    observed_at: datetime
    resets_at: datetime | None
    source: str
    # the length of the provider's limit period behind the figure, when the provider defines it
    length: timedelta | None = None

    def __post_init__(self) -> None:
        if isinstance(self.fraction, bool) or not isinstance(self.fraction, int | float):
            raise ValueError("fraction must be a number")
        if self.length is not None and self.length <= timedelta(0):
            raise ValueError(f"window length must be positive: {self.length!r}")
        if not 0.0 <= self.fraction <= 1.0:  # NaN also ends up here
            raise ValueError(f"fraction outside 0..1: {self.fraction!r}")
        object.__setattr__(self, "fraction", float(self.fraction))
        object.__setattr__(self, "observed_at", to_utc(self.observed_at))
        if self.resets_at is not None:
            object.__setattr__(self, "resets_at", to_utc(self.resets_at))


@dataclass(frozen=True)
class CounterSample:
    pool: str
    value_usd: float
    sampled_at: datetime
    scale_hash: str | None = None  # model-weight fingerprint; None: old sample or no weights

    def __post_init__(self) -> None:
        if isinstance(self.value_usd, bool) or not isinstance(self.value_usd, int | float):
            raise ValueError("counter value must be a number")
        if not self.value_usd >= 0.0 or self.value_usd == float("inf"):
            raise ValueError(f"counter value must be finite and non-negative: {self.value_usd!r}")
        object.__setattr__(self, "value_usd", float(self.value_usd))
        object.__setattr__(self, "sampled_at", to_utc(self.sampled_at))


class Store(Protocol):
    """The core only knows this protocol."""

    def close(self) -> None: ...

    def add_observation(self, obs: Observation) -> bool:
        """True if a new row was inserted, False if the last row's time was updated."""
        ...

    def last_observation(self, pool: str, window: str) -> Observation | None: ...

    def observations(self, pool: str, window: str, limit: int = 100) -> list[Observation]:
        """Window history, newest first."""
        ...

    def earlier_reset(self, pool: str, window: str, before: datetime) -> datetime | None:
        """Latest reset a non-manual source reported for the window that lies before `before`."""
        ...

    def last_length(self, pool: str, window: str) -> timedelta | None:
        """Window length from the latest non-manual observation that carries one."""
        ...

    def add_counter_sample(self, sample: CounterSample) -> None: ...

    def counter_at(self, pool: str, moment: datetime, tolerance: timedelta) -> CounterSample | None:
        """Sample nearest to `moment` from either side, when within `tolerance`."""
        ...

    def last_counter(self, pool: str) -> CounterSample | None: ...

    def counter_samples_since(self, pool: str, since: datetime) -> list[CounterSample]:
        """Pool samples with `sampled_at >= since`, time-ordered; the anchor sample is included."""
        ...


_SCHEMA_V1 = (
    """
    CREATE TABLE observations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pool TEXT NOT NULL,
        window TEXT NOT NULL,
        fraction REAL NOT NULL,
        observed_at INTEGER NOT NULL,
        resets_at INTEGER,
        source TEXT NOT NULL
    )
    """,
    "CREATE INDEX observations_window ON observations (pool, window, observed_at, id)",
    """
    CREATE TABLE counter_samples (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pool TEXT NOT NULL,
        value_usd REAL NOT NULL,
        sampled_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX counter_samples_pool ON counter_samples (pool, sampled_at, id)",
)


# Latest schema version this build reads and writes; the job store migrations end here
LATEST_SCHEMA = 13


class SchemaTooNewError(sqlite3.DatabaseError):
    """The database was written by a newer build; nothing in it was changed."""


def schema_too_new_message(found: int) -> str:
    return (
        f"database schema is version {found}, this build supports up to {LATEST_SCHEMA}:"
        " upgrade agent-router or restore a backup taken with this version"
    )


def check_schema_not_newer(path: Path) -> None:
    """Raises SchemaTooNewError for a database newer than this build; reads only."""
    if not path.exists():
        return
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        found = int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()
    if found > LATEST_SCHEMA:
        raise SchemaTooNewError(schema_too_new_message(found))


class SqliteStore:
    """SQLite: WAL, synchronous=NORMAL, 5 s busy_timeout, one connection per thread."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        check_schema_not_newer(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._connections: dict[weakref.ref[threading.Thread], sqlite3.Connection] = {}
        self._closed = False
        self._scale_hash_column: bool | None = None  # caches a positive answer
        self._obs_length_column: bool | None = None  # caches a positive answer
        self.migrate(1, _SCHEMA_V1)

    # --- connections and schema -------------------------------------------------

    def connection(self) -> sqlite3.Connection:
        """The current thread's connection; created on first use."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            thread_ref = weakref.ref(threading.current_thread())
            with self._lock:
                if self._closed:
                    raise RuntimeError("store is closed")
                stale = []
                for candidate in self._connections:
                    thread = candidate()
                    if thread is None or not thread.is_alive():
                        stale.append(candidate)
                for candidate in stale:
                    self._connections.pop(candidate).close()
                conn = sqlite3.connect(
                    self.path, timeout=5, isolation_level=None, check_same_thread=False
                )
                conn.execute("PRAGMA busy_timeout = 5000")
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
                self._connections[thread_ref] = conn
            self._local.conn = conn
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Write transaction: takes the database lock first; reads and writes are atomic."""
        conn = self.connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    def schema_version(self) -> int:
        return int(self.connection().execute("PRAGMA user_version").fetchone()[0])

    def migrate(self, version: int, statements: Sequence[str]) -> None:
        """Migrate schema to `version` (from `version - 1`); a completed migration is skipped."""
        with self.transaction() as conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > LATEST_SCHEMA:
                raise SchemaTooNewError(schema_too_new_message(current))
            if current >= version:
                return
            if current != version - 1:
                raise RuntimeError(
                    f"schema at version {current}: migration to {version} out of order"
                )
            for statement in statements:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {int(version)}")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            connections, self._connections = self._connections, {}
        for conn in connections.values():
            conn.close()

    # --- observations ---------------------------------------------------------

    _OBS_COLUMNS = "pool, window, fraction, observed_at, resets_at, source"

    def _has_obs_length(self) -> bool:
        """Whether observations.length_s exists; older databases may not have it yet."""
        if self._obs_length_column:
            return True
        rows = self.connection().execute("PRAGMA table_info(observations)").fetchall()
        present = any(row[1] == "length_s" for row in rows)
        if present:
            self._obs_length_column = True
        return present

    def _obs_columns(self) -> str:
        if self._has_obs_length():
            return self._OBS_COLUMNS + ", length_s"
        return self._OBS_COLUMNS

    @staticmethod
    def _observation(row: Sequence[Any]) -> Observation:
        length = row[6] if len(row) > 6 else None
        return Observation(
            pool=row[0],
            window=row[1],
            fraction=row[2],
            observed_at=from_us(row[3]),
            resets_at=None if row[4] is None else from_us(row[4]),
            source=row[5],
            length=None if length is None else timedelta(seconds=length),
        )

    def add_observation(self, obs: Observation) -> bool:
        observed = to_us(obs.observed_at)
        resets = None if obs.resets_at is None else to_us(obs.resets_at)
        length = None if obs.length is None else int(obs.length.total_seconds())
        with_length = self._has_obs_length()
        if length is not None and not with_length:
            raise RuntimeError(
                "database has no observations.length_s column: upgrade the store schema to"
                " version 12"
            )
        with self.transaction() as conn:
            last = conn.execute(
                f"SELECT id, fraction, observed_at, resets_at, source"
                f"{', length_s' if with_length else ''} FROM observations"
                " WHERE pool = ? AND window = ? ORDER BY observed_at DESC, id DESC LIMIT 1",
                (obs.pool, obs.window),
            ).fetchone()
            same = (
                last is not None
                and last[4] == obs.source
                and last[1] == obs.fraction
                and last[3] == resets
                and (not with_length or last[5] == length)
            )
            if same:
                conn.execute(
                    "UPDATE observations SET observed_at = ? WHERE id = ?",
                    (max(observed, last[2]), last[0]),
                )
                return False
            values: tuple[Any, ...] = (
                obs.pool,
                obs.window,
                obs.fraction,
                observed,
                resets,
                obs.source,
            )
            if with_length:
                values += (length,)
            conn.execute(
                f"INSERT INTO observations ({self._obs_columns()})"
                f" VALUES ({', '.join('?' * len(values))})",
                values,
            )
            return True

    def last_observation(self, pool: str, window: str) -> Observation | None:
        found = self.observations(pool, window, limit=1)
        return found[0] if found else None

    def observations(self, pool: str, window: str, limit: int = 100) -> list[Observation]:
        rows = self.connection().execute(
            f"SELECT {self._obs_columns()} FROM observations WHERE pool = ? AND window = ?"
            " ORDER BY observed_at DESC, id DESC LIMIT ?",
            (pool, window, int(limit)),
        )
        return [self._observation(row) for row in rows.fetchall()]

    def earlier_reset(self, pool: str, window: str, before: datetime) -> datetime | None:
        row = (
            self.connection()
            .execute(
                "SELECT resets_at FROM observations WHERE pool = ? AND window = ?"
                " AND source != 'manual' AND resets_at IS NOT NULL AND resets_at < ?"
                " ORDER BY observed_at DESC, id DESC LIMIT 1",
                (pool, window, to_us(before)),
            )
            .fetchone()
        )
        return None if row is None else from_us(row[0])

    def last_length(self, pool: str, window: str) -> timedelta | None:
        if not self._has_obs_length():
            return None
        row = (
            self.connection()
            .execute(
                "SELECT length_s FROM observations WHERE pool = ? AND window = ?"
                " AND source != 'manual' AND length_s IS NOT NULL"
                " ORDER BY observed_at DESC, id DESC LIMIT 1",
                (pool, window),
            )
            .fetchone()
        )
        return None if row is None else timedelta(seconds=row[0])

    # --- counter ------------------------------------------------------------

    def _has_scale_hash(self) -> bool:
        """Whether counter_samples.scale_hash exists; older databases may not have it yet."""
        if self._scale_hash_column:
            return True
        rows = self.connection().execute("PRAGMA table_info(counter_samples)").fetchall()
        present = any(row[1] == "scale_hash" for row in rows)
        if present:
            self._scale_hash_column = True
        return present

    def _counter_columns(self) -> str:
        if self._has_scale_hash():
            return "pool, value_usd, sampled_at, scale_hash"
        return "pool, value_usd, sampled_at"

    @staticmethod
    def _sample(row: Sequence[Any] | None) -> CounterSample | None:
        if row is None:
            return None
        scale_hash = row[3] if len(row) > 3 else None
        return CounterSample(
            pool=row[0], value_usd=row[1], sampled_at=from_us(row[2]), scale_hash=scale_hash
        )

    def add_counter_sample(self, sample: CounterSample) -> None:
        with self.transaction() as conn:
            if self._has_scale_hash():
                conn.execute(
                    "INSERT INTO counter_samples (pool, value_usd, sampled_at, scale_hash)"
                    " VALUES (?, ?, ?, ?)",
                    (sample.pool, sample.value_usd, to_us(sample.sampled_at), sample.scale_hash),
                )
            elif sample.scale_hash is not None:
                raise RuntimeError(
                    "database has no counter_samples.scale_hash column:"
                    " upgrade the store schema to version 9"
                )
            else:
                conn.execute(
                    "INSERT INTO counter_samples (pool, value_usd, sampled_at) VALUES (?, ?, ?)",
                    (sample.pool, sample.value_usd, to_us(sample.sampled_at)),
                )

    def counter_at(self, pool: str, moment: datetime, tolerance: timedelta) -> CounterSample | None:
        moment = to_utc(moment)
        at = to_us(moment)
        columns = self._counter_columns()
        conn = self.connection()
        past = conn.execute(
            f"SELECT {columns} FROM counter_samples"
            " WHERE pool = ? AND sampled_at <= ? ORDER BY sampled_at DESC, id DESC LIMIT 1",
            (pool, at),
        ).fetchone()
        future = conn.execute(
            f"SELECT {columns} FROM counter_samples"
            " WHERE pool = ? AND sampled_at > ? ORDER BY sampled_at ASC, id ASC LIMIT 1",
            (pool, at),
        ).fetchone()
        candidates = [s for s in (self._sample(past), self._sample(future)) if s is not None]
        sample = min(
            candidates, key=lambda s: (abs(s.sampled_at - moment), s.sampled_at), default=None
        )
        if sample is None or abs(sample.sampled_at - moment) > tolerance:
            return None
        return sample

    def last_counter(self, pool: str) -> CounterSample | None:
        row = (
            self.connection()
            .execute(
                f"SELECT {self._counter_columns()} FROM counter_samples"
                " WHERE pool = ? ORDER BY sampled_at DESC, id DESC LIMIT 1",
                (pool,),
            )
            .fetchone()
        )
        return self._sample(row)

    def counter_samples_since(self, pool: str, since: datetime) -> list[CounterSample]:
        rows = self.connection().execute(
            f"SELECT {self._counter_columns()} FROM counter_samples"
            " WHERE pool = ? AND sampled_at >= ? ORDER BY sampled_at, id",
            (pool, to_us(since)),
        )
        return [self._sample(row) for row in rows.fetchall()]


def plugin_call(group: str, name: str, function: str, *args: Any) -> Any:
    """Call a backend plugin function; any failure becomes a ConfigError naming the plugin."""
    plugin = plugins.load_plugin(group, name)
    target = getattr(plugin, function, None)
    if not callable(target):
        raise ConfigError([f'plugin "{name}" in group {group}: no function {function}'])
    try:
        return target(*args)
    except ConfigError:
        raise
    except Exception as exc:
        raise ConfigError([f'plugin "{name}" in group {group}: {function} failed: {exc}']) from exc


def open_store(settings: StorageSettings, home: Path) -> Store:
    """Open the store from settings: built-in SQLite or a named third-party backend."""
    if settings.backend == "sqlite":
        if errors := builtin_option_errors(settings.options, SQLITE_OPTIONS, "storage"):
            raise ConfigError(errors)
        return SqliteStore(Path(home) / "agent-router.sqlite")
    options: Mapping[str, Any] = settings.options
    return plugin_call(STORAGE_GROUP, settings.backend, "open_store", options, Path(home))
