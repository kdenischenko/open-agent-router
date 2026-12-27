"""Job store: the JobStore protocol on each backend and schema migration 1 → 2."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_router import jobstore as jobstore_module
from agent_router.config import ConfigError, StorageSettings
from agent_router.jobs import Attempt, AttemptResult, Job, JobRequest, Rating, Vote
from agent_router.jobstore import GatewayUsage, SqliteJobStore, open_jobstore
from agent_router.policy import PoolBlock
from agent_router.review_findings import Evidence, FileEvidence, ReviewFinding
from agent_router.store import CounterSample, Observation, SqliteStore, to_us

T0 = datetime(2026, 11, 13, 9, 0, tzinfo=UTC)


def make_job(job_id: str, *, status: str = "queued", created_at: datetime = T0) -> Job:
    return Job(
        id=job_id,
        request=JobRequest("задание", Path("/work/проект")),  # non-ascii on purpose
        status=status,  # type: ignore[arg-type]
        tier="standard",
        tier_source="default",
        repo_root=None,
        created_at=created_at,
    )


def make_attempt(job_id: str, n: int, pool: str, started: datetime, **fields) -> Attempt:
    return Attempt(
        job_id=job_id, n=n, route=f"{pool}/model", pool=pool, started_at=started, **fields
    )


# --- schema -----------------------------------------------------------------------


def test_migration_from_1_keeps_observations(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        assert store.schema_version() == 1
        obs = Observation("claude-pro", "5h", 0.42, T0, T0 + timedelta(hours=3), "manual")
        store.add_observation(obs)
        SqliteJobStore(store)  # a fresh database runs all migrations up to the latest version
        assert store.schema_version() == 22
        assert store.last_observation("claude-pro", "5h") == obs
        SqliteJobStore(store)  # reopening does not touch the schema
        assert store.schema_version() == 22
    finally:
        store.close()


def test_open_jobstore_sqlite(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        jobstore = open_jobstore(StorageSettings(), tmp_path, store)
        assert isinstance(jobstore, SqliteJobStore)
        jobstore.close()  # connections belong to SqliteStore
        assert store.schema_version() == 22
        with pytest.raises(ConfigError):
            open_jobstore(StorageSettings(), tmp_path, object())  # type: ignore[arg-type]
    finally:
        store.close()


def test_schema_21_adds_route_attempt_index(tmp_path: Path) -> None:
    path = tmp_path / "agent-router.sqlite"
    store = SqliteStore(path)
    SqliteJobStore(store)
    store.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP INDEX IF EXISTS attempts_route")
        conn.execute("PRAGMA user_version = 21")
        conn.commit()
    finally:
        conn.close()

    reopened = SqliteStore(path)
    try:
        SqliteJobStore(reopened)
        assert reopened.schema_version() == 22
        indexes = reopened.connection().execute("PRAGMA index_list(attempts)").fetchall()
        assert any(row[1] == "attempts_route" for row in indexes)
    finally:
        reopened.close()


def test_schema_18_ratings_migrate_to_nullable_value(tmp_path: Path) -> None:
    path = tmp_path / "agent-router.sqlite"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE attempts (
                id INTEGER PRIMARY KEY,
                route TEXT,
                outcome TEXT,
                finished_at INTEGER
            );
            CREATE TABLE ratings (
                id INTEGER PRIMARY KEY,
                job_id TEXT NOT NULL,
                value TEXT NOT NULL,
                should_tier TEXT,
                by TEXT,
                note_sha256 TEXT,
                note_chars INTEGER,
                at TEXT NOT NULL
            );
            CREATE INDEX ratings_job_id ON ratings (job_id, id);
            CREATE TABLE task_profiles (job_id TEXT);
            INSERT INTO ratings VALUES
                (7, 'j_a', 'good', 'cheap', 'agent', NULL, NULL, '2026-11-13T09:00:00+00:00');
            PRAGMA user_version = 18;
            """
        )
    finally:
        conn.close()

    store = SqliteStore(path)
    try:
        jobs = SqliteJobStore(store)
        assert store.schema_version() == 22
        previous = jobs.last_rating("j_a")
        assert previous is not None
        assert (previous.value, previous.should_tier, previous.by) == ("good", "cheap", "agent")
        label = Rating("j_a", None, "strong", None, None, None, T0)
        jobs.add_rating(label)
        assert jobs.last_rating("j_a") == label
        indexes = store.connection().execute("PRAGMA index_list(ratings)").fetchall()
        assert any(row[1] == "ratings_job_id" for row in indexes)
    finally:
        store.close()


def test_schema_19_task_profiles_upgrade_with_a_missing_domain(tmp_path: Path) -> None:
    from agent_router.task_profile import TaskProfile, TaskProfileRecord

    path = tmp_path / "agent-router.sqlite"
    store = SqliteStore(path)
    jobs = SqliteJobStore(store)
    jobs.create(
        make_job("j_before_domain"),
        TaskProfileRecord("j_before_domain", TaskProfile("research"), "rules-v1", "none", 0, None),
    )
    store.close()
    conn = sqlite3.connect(path)
    try:
        # a schema 19 database has neither the effort columns of schema 20 nor the domain ones
        for column in ("domain_reason", "domain_confidence", "domain_source", "domain"):
            conn.execute(f"ALTER TABLE task_profiles DROP COLUMN {column}")
        for column in ("effort_not_sent_reason", "effort_sent"):
            conn.execute(f"ALTER TABLE attempts DROP COLUMN {column}")
        conn.execute("PRAGMA user_version = 19")
        conn.commit()
    finally:
        conn.close()

    reopened = SqliteStore(path)
    try:
        jobs = SqliteJobStore(reopened)
        assert reopened.schema_version() == 22
        stored = jobs.task_profile("j_before_domain")
        assert stored is not None
        assert stored.profile.domain is None
        assert stored.profile.domain_source is None
        assert stored.profile.domain_confidence is None
        assert stored.profile.domain_reason is None
    finally:
        reopened.close()


def test_model_unavailable_marks_survive_reopen_and_expire(tmp_path: Path) -> None:
    path = tmp_path / "agent-router.sqlite"
    store = SqliteStore(path)
    jobs = SqliteJobStore(store)
    until = T0 + timedelta(minutes=30)
    jobs.mark_model_unavailable("a/main", "model-x", T0, until)
    jobs.mark_model_unavailable("a/main", "model-y", T0, until)
    jobs.mark_model_unavailable("b/main", "model-x", T0, until)
    store.close()

    reopened = SqliteStore(path)
    try:
        jobs = SqliteJobStore(reopened)
        assert jobs.active_model_unavailable(T0) == {
            ("a/main", "model-x"): until,
            ("a/main", "model-y"): until,
            ("b/main", "model-x"): until,
        }
        assert jobs.active_model_unavailable(until) == {}
    finally:
        reopened.close()


def test_active_model_unavailable_without_expired_marks_does_not_write(jobstore) -> None:
    until = T0 + timedelta(minutes=30)
    jobstore.mark_model_unavailable("a/main", "model-x", T0, until)
    conn = jobstore._store.connection()
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    before = conn.total_changes
    try:
        active = jobstore.active_model_unavailable(T0)
    finally:
        conn.set_trace_callback(None)

    assert active == {("a/main", "model-x"): until}
    assert conn.total_changes == before
    assert "BEGIN IMMEDIATE" not in statements
    assert not any(statement.startswith("DELETE") for statement in statements)


def test_model_unavailable_mark_is_cleared_per_route_and_model(jobstore) -> None:
    until = T0 + timedelta(minutes=30)
    jobstore.mark_model_unavailable("a/main", "model-x", T0, until)
    jobstore.mark_model_unavailable("a/main", "model-y", T0, until)

    jobstore.clear_model_unavailable("a/main", "model-x", T0 + timedelta(minutes=1))

    assert jobstore.active_model_unavailable(T0) == {("a/main", "model-y"): until}


def test_older_success_does_not_clear_model_unavailable_mark(jobstore) -> None:
    marked_at = T0 + timedelta(minutes=1)
    until = T0 + timedelta(minutes=30)
    jobstore.mark_model_unavailable("a/main", "model-x", marked_at, until)

    jobstore.clear_model_unavailable("a/main", "model-x", T0)
    assert jobstore.active_model_unavailable(T0) == {("a/main", "model-x"): until}

    jobstore.clear_model_unavailable("a/main", "model-x", marked_at + timedelta(seconds=1))
    assert jobstore.active_model_unavailable(T0) == {}


def test_older_failure_does_not_replace_newer_model_unavailable_mark(jobstore) -> None:
    marked_at = T0 + timedelta(minutes=1)
    until = T0 + timedelta(minutes=30)
    jobstore.mark_model_unavailable("a/main", "model-x", marked_at, until)

    jobstore.mark_model_unavailable("a/main", "model-x", T0, T0 + timedelta(minutes=10))

    assert jobstore.active_model_unavailable(T0) == {("a/main", "model-x"): until}


def test_success_with_another_model_does_not_suppress_model_unavailable_mark(jobstore) -> None:
    succeeded_at = T0 + timedelta(minutes=1)
    jobstore.create(make_job("j_a"))
    jobstore.add_attempt(
        Attempt(
            job_id="j_a",
            n=1,
            route="a/main",
            pool="pool-a",
            started_at=T0,
            finished_at=succeeded_at,
            outcome="ok",
            observed_model="model-y",
            model_evidence="reported",
        )
    )
    marked_at = T0 + timedelta(seconds=30)
    until = T0 + timedelta(minutes=30)

    jobstore.mark_model_unavailable("a/main", "model-x", marked_at, until)

    assert jobstore.active_model_unavailable(marked_at) == {("a/main", "model-x"): until}


def test_open_jobstore_plugin_gets_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_router import plugins

    seen: list[tuple] = []

    class Plugin:
        @staticmethod
        def open_jobstore(options, home, store):
            seen.append((dict(options), home, store))
            return "third-party store"

    monkeypatch.setattr(plugins, "load_plugin", lambda group, name: Plugin)
    marker = object()
    settings = StorageSettings(backend="other", options={"dsn": "x"})
    opened = open_jobstore(settings, tmp_path, marker)
    assert opened == "third-party store"  # type: ignore[arg-type]
    assert seen == [({"dsn": "x"}, tmp_path, marker)]


# --- jobs ---------------------------------------------------------------------------


def test_job_roundtrip_with_all_fields(jobstore) -> None:
    job = Job(
        id="j_0123456789ab",
        request=JobRequest(
            prompt="сделай «это» и то\nвторая строка",  # non-ascii on purpose
            cwd=Path("/work/проект с пробелом"),  # non-ascii on purpose
            mode="write",
            tier="strong",
            kind="review",
            caller="claude-code",
            route="kimi/k3",
            timeout_s=900,
            excluded_pools=frozenset({"claude-pro"}),
            preferred_routes=("kimi/k3", "opencode/big"),
            review_of="j_author",
            structured_findings=True,
            resume_of="j_previous",
        ),
        status="awaiting_approval",
        tier="strong",
        tier_source="caller",
        repo_root=Path("/work/проект с пробелом"),  # non-ascii on purpose
        resume_session_id="session-1",
        route="kimi/k3",
        reason="лучший запас",  # non-ascii on purpose
        approval_route="kimi/k3",
        approval_deadline=T0 + timedelta(minutes=10),
        approved_route="opencode/big",
        had_refusal=True,
        excluded_routes=frozenset({"a/b", "c/d"}),
        excluded_pools=frozenset({"claude-pro"}),
        cancel_requested=True,
        text="итог работы",  # non-ascii on purpose
        work_state="needs_input",
        work_state_inputs=("решение по каталогу", "учётные данные"),  # non-ascii on purpose
        work_state_provenance="footer_unverified",
        review_findings=(
            ReviewFinding(
                severity="blocker",
                category="correctness",
                claim="ошибка разбора",  # non-ascii on purpose
                evidence=Evidence(
                    files=(FileEvidence("src/файл один.py", "3-8"),),  # non-ascii on purpose
                ),
                status="reported",
            ),
        ),
        changed_files=("src/файл один.py", "README.md"),  # non-ascii on purpose
        no_changes=False,
        violations=("head_moved",),
        error_code="timeout",
        error_message="не уложился",  # non-ascii on purpose
        classifier_tier="cheap",
        classifier_confidence=0.75,
        runner="local",
        same_model=True,
        created_at=T0,
        finished_at=T0 + timedelta(minutes=5, microseconds=7),
        inferred_model_group="mk-author",
        inferred_pool="pool-a",
    )
    jobstore.create(job)
    assert jobstore.get(job.id) == job
    assert jobstore.get("j_missing") is None


def test_job_defaults_roundtrip_and_update(jobstore) -> None:
    job = make_job("j_a")
    jobstore.create(job)
    loaded = jobstore.get("j_a")
    assert loaded == job
    assert loaded.changed_files is None and loaded.violations == ()
    loaded.status = "running"
    loaded.route = "kimi/k3"
    loaded.changed_files = ()
    jobstore.update(loaded)
    again = jobstore.get("j_a")
    assert again.status == "running" and again.route == "kimi/k3" and again.changed_files == ()


def test_optimizer_history_includes_work_state(jobstore) -> None:
    job = make_job("j_a", status="completed")
    job.route = "kimi-code/model"
    job.finished_at = T0
    job.work_state = "needs_input"
    jobstore.create(job)
    jobstore.add_attempt(make_attempt(job.id, 1, "kimi-code", T0, finished_at=T0, outcome="ok"))

    (row,) = list(jobstore.optimizer_history(job.id))

    assert row[-2] == "needs_input"
    assert row[-1] == 0


def test_optimizer_history_marks_tier_only_label_as_rated(jobstore) -> None:
    job = make_job("j_a", status="completed")
    job.route = "kimi-code/model"
    job.finished_at = T0
    jobstore.create(job)
    jobstore.add_rating(Rating(job.id, None, "strong", None, None, None, T0))

    (row,) = list(jobstore.optimizer_history(job.id))

    assert row[7] is None
    assert row[-1] == 1


def test_classifier_agreement_counts_caller_hints_only(jobstore) -> None:
    matched = make_job("j_1")
    matched.tier = "cheap"
    matched.tier_source = "caller"
    matched.classifier_tier = "cheap"
    mismatched = make_job("j_2")
    mismatched.tier = "strong"
    mismatched.tier_source = "caller"
    mismatched.classifier_tier = "cheap"
    defaulted = make_job("j_3")
    defaulted.classifier_tier = "standard"
    without_classifier = make_job("j_4")
    without_classifier.tier_source = "caller"
    for job in (matched, mismatched, defaulted, without_classifier):
        jobstore.create(job)

    assert jobstore.classifier_agreement() == (1, 2)
    assert jobstore.classifier_agreement(limit=1) == (0, 1)


def test_classifier_agreement_limit_takes_latest_jobs(jobstore) -> None:
    # job ids are random hex, so the latest job may sort first or last by id
    for job_id, minutes, classifier_tier in (("j_f", 0, "strong"), ("j_0", 10, "cheap")):
        job = make_job(job_id, created_at=T0 + timedelta(minutes=minutes))
        job.tier = "cheap"
        job.tier_source = "caller"
        job.classifier_tier = classifier_tier
        jobstore.create(job)

    assert jobstore.classifier_agreement(limit=1) == (1, 1)


def test_duplicate_id_is_rejected(jobstore) -> None:
    jobstore.create(make_job("j_a"))
    with pytest.raises(sqlite3.IntegrityError):  # duplicate id is rejected by the database
        jobstore.create(make_job("j_a"))


def test_list_newest_first_with_status_and_limit(jobstore) -> None:
    for index in range(5):
        status = "completed" if index % 2 else "queued"
        jobstore.create(
            make_job(f"j_{index}", status=status, created_at=T0 + timedelta(seconds=index))
        )
    assert [job.id for job in jobstore.list()] == ["j_4", "j_3", "j_2", "j_1", "j_0"]
    assert [job.id for job in jobstore.list(limit=2)] == ["j_4", "j_3"]
    assert [job.id for job in jobstore.list(status="completed")] == ["j_3", "j_1"]
    assert jobstore.list(status="failed") == []


def test_queued_order_by_creation_then_insertion(jobstore) -> None:
    jobstore.create(make_job("j_late", created_at=T0 + timedelta(seconds=5)))
    jobstore.create(make_job("j_same2", created_at=T0))  # same time: insertion order
    jobstore.create(make_job("j_same1", created_at=T0))
    jobstore.create(make_job("j_done", status="completed", created_at=T0))
    jobstore.create(make_job("j_early", created_at=T0 - timedelta(seconds=1)))
    assert [job.id for job in jobstore.queued(10)] == ["j_early", "j_same2", "j_same1", "j_late"]
    assert [job.id for job in jobstore.queued(2)] == ["j_early", "j_same2"]


def test_queued_pages_through_after(jobstore) -> None:
    ids = [f"j_{index}" for index in range(6)]
    for job_id in ids:
        jobstore.create(make_job(job_id))  # identical created_at timestamps
    first = jobstore.queued(2)
    assert [job.id for job in first] == ids[:2]
    # previous page's jobs changed status — their position in the order stays put
    for job in first:
        job.status = "running"
        jobstore.update(job)
    second = jobstore.queued(2, after=first[-1].id)
    assert [job.id for job in second] == ids[2:4]
    third = jobstore.queued(10, after=second[-1].id)
    assert [job.id for job in third] == ids[4:]
    assert jobstore.queued(10, after=ids[-1]) == []
    unknown_id = "j_неизвестная"  # non-ascii on purpose
    assert [job.id for job in jobstore.queued(10, after=unknown_id)] == ids[2:]


def test_count_waiting(jobstore) -> None:
    assert jobstore.count_waiting() == 0
    statuses = [
        "queued",
        "queued",
        "awaiting_approval",
        "running",
        "completed",
        "failed",
        "declined",
        "cancelled",
        "partial",
    ]
    for index, status in enumerate(statuses):
        jobstore.create(make_job(f"j_{index}", status=status))
    assert jobstore.count_waiting() == 3


# --- attempts -----------------------------------------------------------------------


def test_attempt_roundtrip_and_update(jobstore) -> None:
    jobstore.create(make_job("j_a"))
    changed_file = "src/файл один.py"  # non-ascii on purpose
    first = make_attempt(
        "j_a",
        1,
        "kimi-code",
        T0,
        head_before="abc123",
        tree_before={
            changed_file: (" M", 120, 1_700_000_000_123_456_789),
            "gone": ("D", -1, -1),
        },
        pid=4321,
        exe_name="kimi.exe",
        patch_unavailable="patch_too_large",
        containment="posix_group",
        observed_model="kimi-code/k3",
        model_evidence="reported",
        session_id="session-1",
    )
    jobstore.add_attempt(first)
    assert jobstore.attempts("j_a") == [first]
    first.finished_at = T0 + timedelta(seconds=90)
    first.outcome = "ok"
    first.duration_s = 90.5
    first.tokens_in = 1000
    first.tokens_out = 250
    first.cost_usd = 0.0125
    first.log_tail = "хвост вывода"  # non-ascii on purpose
    first.session_id = "session-2"
    jobstore.update_attempt(first)
    second = make_attempt("j_a", 2, "opencode-go", T0 + timedelta(minutes=2))
    jobstore.add_attempt(second)
    assert jobstore.attempts("j_a") == [first, second]
    assert jobstore.attempts("j_missing") == []


def test_attempt_result_roundtrip(jobstore) -> None:
    jobstore.create(make_job("j_a"))
    first = make_attempt("j_a", 1, "kimi-code", T0)
    jobstore.add_attempt(first)
    assert jobstore.attempts("j_a")[0].result is None
    full = AttemptResult(
        "limit",
        text="ответ «итог»\nвторая строка",  # non-ascii on purpose
        error="упор в лимит",  # non-ascii on purpose
        limit_reset_at=T0 + timedelta(hours=2, microseconds=123456),
        changed=("src/файл один.py", "документ два.txt"),  # non-ascii on purpose
        head_moved=True,
        changes_unknown=True,
        survived=True,
        resumed=True,
        work_state="incomplete",
        work_state_inputs=("нужный файл",),  # non-ascii on purpose
        work_state_provenance="typed",
    )
    first.result = full
    jobstore.update_attempt(first)
    assert jobstore.attempts("j_a")[0].result == full
    # directory outside git: changed is None
    plain = AttemptResult("ok", text="готово")  # non-ascii on purpose
    jobstore.add_attempt(make_attempt("j_a", 2, "kimi-code", T0, result=plain))
    assert [a.result for a in jobstore.attempts("j_a")] == [full, plain]
    first.result = None
    jobstore.update_attempt(first)
    assert jobstore.attempts("j_a")[0].result is None


def test_timeout_kind_roundtrip_and_legacy_result(jobstore) -> None:
    jobstore.create(make_job("j_a"))
    results = (
        AttemptResult("timeout", timeout_kind="hard"),
        AttemptResult("timeout", timeout_kind="idle"),
        AttemptResult("timeout"),
        AttemptResult("ok"),
    )
    for n, result in enumerate(results, start=1):
        jobstore.add_attempt(make_attempt("j_a", n, "kimi-code", T0, result=result))

    assert [a.result for a in jobstore.attempts("j_a")] == list(results)

    legacy = json.dumps(
        {
            "outcome": "timeout",
            "text": "",
            "error": "executor exceeded the allotted time",
            "limit_reset_at": None,
            "changed": [],
            "head_moved": False,
            "changes_unknown": False,
            "survived": False,
        }
    )
    parsed = jobstore_module._attempt_result(legacy)
    assert parsed is not None and parsed.timeout_kind is None


def test_refusal_class_roundtrip(jobstore) -> None:
    jobstore.create(make_job("j_a"))
    results = (
        AttemptResult("error", refusal="content_refused"),
        AttemptResult("error", refusal="model_unavailable"),
        AttemptResult("error"),
    )
    for n, result in enumerate(results, start=1):
        jobstore.add_attempt(make_attempt("j_a", n, "kimi-code", T0, result=result))

    assert [a.result for a in jobstore.attempts("j_a")] == list(results)


def test_legacy_job_without_no_changes_reads_as_unknown(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        jobstore = SqliteJobStore(store)
        job = make_job("j_a", status="completed")
        job.request = JobRequest(job.request.prompt, job.request.cwd, mode="write")
        job.no_changes = True
        jobstore.create(job)
        with store.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET data = json_remove(data, '$.no_changes') WHERE id = ?",
                (job.id,),
            )
        loaded = jobstore.get(job.id)
        assert loaded is not None and loaded.no_changes is None
    finally:
        store.close()


def test_start_attempt_writes_both_or_nothing(jobstore) -> None:
    job = make_job("j_a")
    jobstore.create(job)
    attempt = make_attempt("j_a", 1, "kimi-code", T0)
    job.status = "running"
    jobstore.start_attempt(job, attempt)
    stored = jobstore.get("j_a")
    assert stored is not None and stored.status == "running"
    assert jobstore.attempts("j_a") == [attempt]
    job.status = "completed"
    with pytest.raises(sqlite3.IntegrityError):  # duplicate (job_id, n): the job row is unchanged
        jobstore.start_attempt(job, attempt)
    stored = jobstore.get("j_a")
    assert stored is not None and stored.status == "running"
    assert jobstore.attempts("j_a") == [attempt]
    ghost = make_job("j_missing", status="running")
    with pytest.raises(KeyError):  # no such job: no attempt row is left behind
        ghost_attempt = make_attempt("j_missing", 1, "kimi-code", T0)
        jobstore.start_attempt(ghost, ghost_attempt)
    assert jobstore.attempts("j_missing") == []


def test_schema_v2_database_migrates(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        store.migrate(2, jobstore_module._SCHEMA_V2)
        job = make_job("j_a", status="running")
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO jobs (id, status, created_at, finished_at, data)"
                " VALUES (?, ?, ?, NULL, ?)",
                (job.id, job.status, to_us(job.created_at), jobstore_module._job_data(job)),
            )
            conn.execute(
                "INSERT INTO attempts (job_id, n, route, pool, started_at, outcome)"
                " VALUES ('j_a', 1, 'kimi-code/model', 'kimi-code', ?, 'ok')",
                (to_us(T0),),
            )
        jobstore = SqliteJobStore(store)
        assert store.schema_version() == 22
        stored = jobstore.get("j_a")
        assert stored is not None and stored.status == "running"
        (attempt,) = jobstore.attempts("j_a")
        assert (attempt.outcome, attempt.result) == ("ok", None)
        assert (attempt.observed_model, attempt.model_evidence) == (None, "unknown")
        attempt.result = AttemptResult("ok", text="готово")  # non-ascii on purpose
        jobstore.update_attempt(attempt)
        assert jobstore.attempts("j_a")[0].result == attempt.result
    finally:
        store.close()


@pytest.mark.parametrize(
    "raw",
    [
        "не json",  # non-ascii on purpose
        "[]",
        "{}",
        (
            '{"outcome": "нет такого", "text": "",'  # non-ascii on purpose
            ' "error": null, "limit_reset_at": null, "changed": null,'
            ' "head_moved": false, "changes_unknown": false, "survived": false}'
        ),
        (
            '{"outcome": "ok", "text": "", "error": null,'
            ' "limit_reset_at": "вчера", "changed": null,'  # non-ascii on purpose
            ' "head_moved": false, "changes_unknown": false, "survived": false}'
        ),
        '{"outcome": "ok", "text": "", "error": null, "limit_reset_at": null,'
        ' "changed": 5, "head_moved": false, "changes_unknown": false, "survived": false}',
        '{"outcome": "ok", "text": "", "error": null, "limit_reset_at": null,'
        ' "changed": ["a.txt", 5], "head_moved": false, "changes_unknown": false,'
        ' "survived": false}',
        '{"outcome": "ok", "text": 5, "error": null, "limit_reset_at": null,'
        ' "changed": null, "head_moved": false, "changes_unknown": false, "survived": false}',
        '{"outcome": "ok", "text": "", "error": [], "limit_reset_at": null,'
        ' "changed": null, "head_moved": false, "changes_unknown": false, "survived": false}',
        (
            '{"outcome": "ok", "text": "", "error": null, "limit_reset_at": null,'
            ' "changed": null, "head_moved": "да",'  # non-ascii on purpose
            ' "changes_unknown": false, "survived": false}'
        ),
        '{"outcome": "ok", "text": "", "error": null, "limit_reset_at": null,'
        ' "changed": null, "head_moved": false, "changes_unknown": false, "survived": 1}',
        '{"outcome": "ok", "text": "", "error": null, "limit_reset_at": 1.5,'
        ' "changed": null, "head_moved": false, "changes_unknown": false, "survived": false}',
    ],
)
def test_unreadable_result_reads_as_none(tmp_path: Path, raw: str) -> None:
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        jobstore = SqliteJobStore(store)
        ok_result = AttemptResult("ok", text="готово")  # non-ascii on purpose
        jobstore.add_attempt(make_attempt("j_a", 1, "kimi-code", T0, result=ok_result))
        with store.transaction() as conn:
            conn.execute("UPDATE attempts SET result = ?", (raw,))
        (attempt,) = jobstore.attempts("j_a")
        assert attempt.result is None and attempt.n == 1
    finally:
        store.close()


def test_usage_since_counts_pool_attempts_after_moment(jobstore) -> None:
    assert jobstore.usage_since("kimi-code", None) == GatewayUsage(0, 0.0, 0)
    jobstore.add_attempt(
        make_attempt("j_a", 1, "kimi-code", T0, duration_s=60.0, tokens_in=100, tokens_out=50)
    )
    jobstore.add_attempt(
        make_attempt("j_a", 2, "kimi-code", T0 + timedelta(hours=1), duration_s=30.0, tokens_in=10)
    )
    jobstore.add_attempt(
        make_attempt("j_b", 1, "kimi-code", T0 + timedelta(hours=2), duration_s=12.5)
    )
    jobstore.add_attempt(
        make_attempt(
            "j_c", 1, "opencode-go", T0 + timedelta(hours=2), duration_s=500.0, tokens_out=9
        )
    )
    assert jobstore.usage_since("kimi-code", None) == GatewayUsage(2, 102.5, 160)
    assert jobstore.usage_since("kimi-code", T0 + timedelta(minutes=30)) == GatewayUsage(
        2, 42.5, 10
    )
    assert jobstore.usage_since("kimi-code", T0 + timedelta(hours=2)) == GatewayUsage(1, 12.5, 0)
    assert jobstore.usage_since("kimi-code", T0 + timedelta(hours=3)) == GatewayUsage(0, 0.0, 0)
    assert jobstore.usage_since("opencode-go", None) == GatewayUsage(1, 500.0, 9)


def test_limit_hits_in_row(jobstore) -> None:
    assert jobstore.limit_hits_in_row("kimi-code") == 0
    outcomes = ["limit", "ok", "limit", "error", "limit"]
    for index, outcome in enumerate(outcomes):
        started = T0 + timedelta(minutes=index)
        jobstore.add_attempt(
            make_attempt(
                f"j_{index}",
                1,
                "kimi-code",
                started,
                outcome=outcome,
                finished_at=started + timedelta(seconds=30),
            )
        )
    jobstore.add_attempt(make_attempt("j_x", 1, "opencode-go", T0, outcome="limit", finished_at=T0))
    assert jobstore.limit_hits_in_row("kimi-code") == 2
    assert jobstore.limit_hits_in_row("opencode-go") == 1
    # an unfinished attempt is not part of the streak, whatever outcome it carries
    jobstore.add_attempt(
        make_attempt("j_u", 1, "kimi-code", T0 + timedelta(minutes=30), outcome="limit")
    )
    assert jobstore.limit_hits_in_row("kimi-code") == 2
    late = T0 + timedelta(hours=1)
    jobstore.add_attempt(make_attempt("j_y", 1, "kimi-code", late, outcome="ok", finished_at=late))
    assert jobstore.limit_hits_in_row("kimi-code") == 0


def test_limit_hits_counts_by_finish_time(jobstore) -> None:
    """Streak order is set by finish time, not by row insertion order."""
    t2, t3 = T0 + timedelta(minutes=2), T0 + timedelta(minutes=3)
    jobstore.add_attempt(make_attempt("j_a", 1, "kimi-code", T0, outcome="limit", finished_at=t3))
    jobstore.add_attempt(make_attempt("j_b", 1, "kimi-code", T0, outcome="ok", finished_at=t2))
    assert jobstore.limit_hits_in_row("kimi-code") == 1
    jobstore.add_attempt(make_attempt("j_c", 1, "opencode-go", T0, outcome="ok", finished_at=t3))
    jobstore.add_attempt(make_attempt("j_d", 1, "opencode-go", T0, outcome="limit", finished_at=t2))
    assert jobstore.limit_hits_in_row("opencode-go") == 0


def test_limit_hits_same_finish_time_breaks_tie_by_id(jobstore) -> None:
    jobstore.add_attempt(make_attempt("j_a", 1, "kimi-code", T0, outcome="ok", finished_at=T0))
    jobstore.add_attempt(make_attempt("j_b", 1, "kimi-code", T0, outcome="limit", finished_at=T0))
    assert jobstore.limit_hits_in_row("kimi-code") == 1
    jobstore.add_attempt(make_attempt("j_c", 1, "opencode-go", T0, outcome="limit", finished_at=T0))
    jobstore.add_attempt(make_attempt("j_d", 1, "opencode-go", T0, outcome="ok", finished_at=T0))
    assert jobstore.limit_hits_in_row("opencode-go") == 0


# --- pool blocks --------------------------------------------------------------------


def test_block_expires_by_time(jobstore) -> None:
    until = T0 + timedelta(minutes=30)
    block = PoolBlock("kimi-code", until, "limit hit")
    jobstore.add_block(block, "j_a")
    assert jobstore.active_blocks(T0) == {"kimi-code": block}
    assert jobstore.active_blocks(until - timedelta(microseconds=1)) == {"kimi-code": block}
    assert jobstore.active_blocks(until) == {}
    assert jobstore.active_blocks(until + timedelta(hours=1)) == {}


def test_new_block_replaces_old_one(jobstore) -> None:
    first_block = PoolBlock("kimi-code", T0 + timedelta(minutes=30), "first")
    jobstore.add_block(first_block, None)
    longer = PoolBlock("kimi-code", T0 + timedelta(hours=1), "second")
    assert jobstore.add_block(longer, "j_b") == longer
    assert jobstore.active_blocks(T0) == {"kimi-code": longer}


def test_add_block_keeps_later_deadline(jobstore) -> None:
    reset_known = "reset known"
    long = PoolBlock("kimi-code", T0 + timedelta(hours=5), reset_known)
    assert jobstore.add_block(long, "j_a") == long
    short = PoolBlock("kimi-code", T0 + timedelta(seconds=60), "fallback")
    assert jobstore.add_block(short, "j_b") == long
    assert jobstore.active_blocks(T0) == {"kimi-code": long}
    same = PoolBlock("kimi-code", T0 + timedelta(hours=5), "same deadline")
    assert jobstore.add_block(same, "j_c") == long
    longer = PoolBlock("kimi-code", T0 + timedelta(hours=6), "later")
    assert jobstore.add_block(longer, "j_d") == longer
    assert jobstore.active_blocks(T0) == {"kimi-code": longer}


def test_clear_block(jobstore) -> None:
    jobstore.add_block(PoolBlock("kimi-code", T0 + timedelta(hours=1), "limit hit"), None)
    other = PoolBlock("opencode-go", T0 + timedelta(hours=1), "limit hit")
    jobstore.add_block(other, None)
    jobstore.clear_block("kimi-code")
    jobstore.clear_block("no-such-pool")
    assert jobstore.active_blocks(T0) == {"opencode-go": other}


def test_expire_blocks_removes_only_expired(jobstore) -> None:
    jobstore.add_block(PoolBlock("kimi-code", T0 + timedelta(minutes=10), "limit hit"), None)
    jobstore.add_block(PoolBlock("claude-pro", T0 + timedelta(minutes=5), "limit hit"), None)
    alive = PoolBlock("opencode-go", T0 + timedelta(hours=1), "limit hit")
    jobstore.add_block(alive, None)
    assert jobstore.expire_blocks(T0) == []
    assert jobstore.expire_blocks(T0 + timedelta(minutes=10)) == ["claude-pro", "kimi-code"]
    assert jobstore.expire_blocks(T0 + timedelta(minutes=10)) == []
    assert jobstore.active_blocks(T0) == {"opencode-go": alive}


# --- schema 4: attempt process start time -------------------------------------------


def test_schema_3_database_opens_as_4(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        store.migrate(2, jobstore_module._SCHEMA_V2)
        store.migrate(3, ["ALTER TABLE attempts ADD COLUMN result TEXT"])
        assert store.schema_version() == 3
        job = make_job("j_a", status="running")
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO jobs (id, status, created_at, finished_at, data)"
                " VALUES (?, ?, ?, NULL, ?)",
                (job.id, job.status, to_us(job.created_at), jobstore_module._job_data(job)),
            )
            conn.execute(
                "INSERT INTO attempts (job_id, n, route, pool, started_at, pid, exe_name)"
                " VALUES ('j_a', 1, 'kimi-code/model', 'kimi-code', ?, 4321, 'kimi.exe')",
                (to_us(T0),),
            )
        jobstore = SqliteJobStore(store)
        assert store.schema_version() == 22
        (attempt,) = jobstore.attempts("j_a")
        assert (attempt.pid, attempt.exe_name, attempt.proc_started) == (4321, "kimi.exe", None)
        assert attempt.containment is None
        assert attempt.started_at == T0 and attempt.finished_at is None and attempt.result is None
        attempt.proc_started = 1731000000.25
        attempt.containment = "posix_group"
        jobstore.update_attempt(attempt)
        (stored,) = jobstore.attempts("j_a")
        assert (stored.proc_started, stored.containment) == (1731000000.25, "posix_group")
        SqliteJobStore(store)  # reopening does not touch the schema
        assert store.schema_version() == 22
    finally:
        store.close()


def test_schema_5_database_opens_as_12(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        store.migrate(2, jobstore_module._SCHEMA_V2)
        store.migrate(3, ["ALTER TABLE attempts ADD COLUMN result TEXT"])
        store.migrate(4, ["ALTER TABLE attempts ADD COLUMN proc_started REAL"])
        store.migrate(5, jobstore_module._SCHEMA_V5)
        assert store.schema_version() == 5
        jobstore = SqliteJobStore(store)
        assert store.schema_version() == 22
        tables = {
            row[0]
            for row in store.connection().execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "settings" in tables
        jobstore.close()
        SqliteJobStore(store)  # reopening does not touch the schema
        assert store.schema_version() == 22
    finally:
        store.close()


def test_schema_6_database_opens_as_12(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        store.migrate(2, jobstore_module._SCHEMA_V2)
        store.migrate(3, ["ALTER TABLE attempts ADD COLUMN result TEXT"])
        store.migrate(4, ["ALTER TABLE attempts ADD COLUMN proc_started REAL"])
        store.migrate(5, jobstore_module._SCHEMA_V5)
        store.migrate(6, jobstore_module._SCHEMA_V6)
        assert store.schema_version() == 6
        job = make_job("j_a", status="running")
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO jobs (id, status, created_at, finished_at, data)"
                " VALUES (?, ?, ?, NULL, ?)",
                (job.id, job.status, to_us(job.created_at), jobstore_module._job_data(job)),
            )
            conn.execute(
                "INSERT INTO attempts (job_id, n, route, pool, started_at, outcome)"
                " VALUES ('j_a', 1, 'kimi-code/model', 'kimi-code', ?, 'ok')",
                (to_us(T0),),
            )
        jobstore = SqliteJobStore(store)
        assert store.schema_version() == 22
        (attempt,) = jobstore.attempts("j_a")
        assert attempt.decision is None and attempt.outcome == "ok"
        jobstore.close()
        SqliteJobStore(store)  # reopening does not touch the schema
        assert store.schema_version() == 22
    finally:
        store.close()


def test_schema_7_database_opens_as_12(tmp_path: Path) -> None:
    """A version-7 database opens at 10: the ratings table appears."""
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        store.migrate(2, jobstore_module._SCHEMA_V2)
        store.migrate(3, ["ALTER TABLE attempts ADD COLUMN result TEXT"])
        store.migrate(4, ["ALTER TABLE attempts ADD COLUMN proc_started REAL"])
        store.migrate(5, jobstore_module._SCHEMA_V5)
        store.migrate(6, jobstore_module._SCHEMA_V6)
        store.migrate(7, jobstore_module._SCHEMA_V7)
        assert store.schema_version() == 7
        job = make_job("j_a", status="completed")
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO jobs (id, status, created_at, finished_at, data)"
                " VALUES (?, ?, ?, NULL, ?)",
                (job.id, job.status, to_us(job.created_at), jobstore_module._job_data(job)),
            )
        jobstore = SqliteJobStore(store)
        assert store.schema_version() == 22
        tables = {
            row[0]
            for row in store.connection().execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "ratings" in tables
        assert jobstore.last_rating("j_a") is None
        jobstore.close()
        SqliteJobStore(store)  # reopening does not touch the schema
        assert store.schema_version() == 22
    finally:
        store.close()


def test_schema_8_database_opens_as_12(tmp_path: Path) -> None:
    """A version-8 database opens at version 11: old attempts and observations
    can be read with empty new fields."""
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        store.migrate(2, jobstore_module._SCHEMA_V2)
        store.migrate(3, ["ALTER TABLE attempts ADD COLUMN result TEXT"])
        store.migrate(4, ["ALTER TABLE attempts ADD COLUMN proc_started REAL"])
        store.migrate(5, jobstore_module._SCHEMA_V5)
        store.migrate(6, jobstore_module._SCHEMA_V6)
        store.migrate(7, jobstore_module._SCHEMA_V7)
        store.migrate(8, jobstore_module._SCHEMA_V8)
        assert store.schema_version() == 8
        store.add_counter_sample(CounterSample("opencode-go", 1.5, T0))
        job = make_job("j_a", status="completed")
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO jobs (id, status, created_at, finished_at, data)"
                " VALUES (?, ?, ?, NULL, ?)",
                (job.id, job.status, to_us(job.created_at), jobstore_module._job_data(job)),
            )
            conn.execute(
                "INSERT INTO attempts (job_id, n, route, pool, started_at, outcome, cost_usd)"
                " VALUES ('j_a', 1, 'opencode-cli/glm-5.3', 'opencode-go', ?, 'ok', 0.25)",
                (to_us(T0),),
            )
        jobstore = SqliteJobStore(store)
        assert store.schema_version() == 22
        (attempt,) = jobstore.attempts("j_a")
        assert attempt.cost_usd == 0.25 and attempt.cost_estimated is False
        sample = store.last_counter("opencode-go")
        assert sample is not None and sample.scale_hash is None
        store.add_counter_sample(CounterSample("opencode-go", 2.0, T0 + timedelta(hours=1), "abc"))
        assert store.last_counter("opencode-go").scale_hash == "abc"
        attempt.cost_usd, attempt.cost_estimated = 0.42, True
        jobstore.update_attempt(attempt)
        assert jobstore.attempts("j_a")[0].cost_estimated is True
        SqliteJobStore(store)  # reopening does not touch the schema
        assert store.schema_version() == 22
    finally:
        store.close()


def test_old_attempt_rows_read_with_null_decision(tmp_path: Path) -> None:
    """Attempt rows from before migration 7 still read: missing `decision` becomes None."""
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        store.migrate(2, jobstore_module._SCHEMA_V2)
        store.migrate(3, ["ALTER TABLE attempts ADD COLUMN result TEXT"])
        store.migrate(4, ["ALTER TABLE attempts ADD COLUMN proc_started REAL"])
        store.migrate(5, jobstore_module._SCHEMA_V5)
        store.migrate(6, jobstore_module._SCHEMA_V6)
        job = make_job("j_a", status="running")
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO jobs (id, status, created_at, finished_at, data)"
                " VALUES (?, ?, ?, NULL, ?)",
                (job.id, job.status, to_us(job.created_at), jobstore_module._job_data(job)),
            )
            conn.execute(
                "INSERT INTO attempts (job_id, n, route, pool, started_at, outcome)"
                " VALUES ('j_a', 1, 'kimi-code/model', 'kimi-code', ?, 'ok')",
                (to_us(T0),),
            )
        jobstore = SqliteJobStore(store)
        (attempt,) = jobstore.attempts("j_a")
        assert attempt.decision is None
        attempt.decision = {"route": "kimi-code/модель", "model": "модель"}  # non-ascii on purpose
        jobstore.update_attempt(attempt)
        assert jobstore.attempts("j_a")[0].decision == {
            "route": "kimi-code/модель",  # non-ascii on purpose
            "model": "модель",  # non-ascii on purpose
        }
    finally:
        store.close()


def test_old_job_json_without_prompt_fields_reads(tmp_path: Path) -> None:
    """A job written before `prompt_sha256`/`prompt_chars` existed still reads via `.get()`."""
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        store.migrate(2, jobstore_module._SCHEMA_V2)
        store.migrate(3, ["ALTER TABLE attempts ADD COLUMN result TEXT"])
        store.migrate(4, ["ALTER TABLE attempts ADD COLUMN proc_started REAL"])
        store.migrate(5, jobstore_module._SCHEMA_V5)
        store.migrate(6, jobstore_module._SCHEMA_V6)
        old_data = {
            "request": {
                "prompt": "задание",  # non-ascii on purpose
                "cwd": "/work/проект",  # non-ascii on purpose
                "mode": "read",
                "tier": None,
                "kind": None,
                "caller": None,
                "route": None,
                "timeout_s": None,
            },
            "tier": "standard",
            "tier_source": "default",
            "repo_root": None,
            "route": None,
            "reason": None,
            "approval_route": None,
            "approval_deadline": None,
            "approved_route": None,
            "had_refusal": False,
            "excluded_routes": [],
            "excluded_pools": [],
            "cancel_requested": False,
            "text": None,
            "changed_files": None,
            "violations": [],
            "error_code": None,
            "error_message": None,
            "classifier_tier": None,
            "classifier_confidence": None,
            "runner": "local",
        }
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO jobs (id, status, created_at, finished_at, data)"
                " VALUES ('j_old', 'queued', ?, NULL, ?)",
                (to_us(T0), json.dumps(old_data, ensure_ascii=False)),
            )
        jobstore = SqliteJobStore(store)
        loaded = jobstore.get("j_old")
        assert loaded is not None
        assert loaded.prompt_sha256 is None and loaded.prompt_chars is None
    finally:
        store.close()


def test_old_job_json_without_tier_pending_reads(tmp_path: Path) -> None:
    """A job written before the `tier_pending` key existed reads with `tier_pending = False`."""
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        jobstore = SqliteJobStore(store)
        old_data = (
            '{"request": {"prompt": "задание", "cwd": "/work/проект",'  # non-ascii on purpose
            ' "mode": "read", "tier": null, "kind": null, "caller": null,'
            ' "route": null, "timeout_s": null}, "tier": "standard",'
            ' "tier_source": "default", "repo_root": null, "route": null,'
            ' "reason": null, "approval_route": null, "approval_deadline": null,'
            ' "approved_route": null, "had_refusal": false, "excluded_routes": [],'
            ' "excluded_pools": [], "cancel_requested": false, "text": null,'
            ' "changed_files": null, "violations": [], "error_code": null,'
            ' "error_message": null, "classifier_tier": null, "classifier_confidence": null,'
            ' "runner": "local", "prompt_sha256": "abc", "prompt_chars": 7}'
        )
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO jobs (id, status, created_at, finished_at, data)"
                " VALUES ('j_old', 'queued', ?, NULL, ?)",
                (to_us(T0), old_data),
            )
        loaded = jobstore.get("j_old")
        assert loaded is not None
        assert loaded.tier_pending is False
        assert loaded.tier_source == "default"
        assert loaded.request.review_of is None  # written before the field existed
        [queued] = jobstore.queued(10)
        assert queued.id == "j_old" and queued.tier_pending is False
    finally:
        store.close()


def test_tier_pending_and_classifier_source_roundtrip(jobstore) -> None:
    job = make_job("j_a")
    job.tier_pending = True
    jobstore.create(job)
    loaded = jobstore.get("j_a")
    assert loaded is not None and loaded.tier_pending is True

    loaded.tier = "cheap"
    loaded.tier_source = "classifier"
    loaded.tier_pending = False
    jobstore.update(loaded)
    again = jobstore.get("j_a")
    assert again is not None
    assert (again.tier, again.tier_source, again.tier_pending) == ("cheap", "classifier", False)

    # a job no source is sure about keeps the vote on record next to the triage source
    again.tier_source = "needs_triage"
    again.classifier_tier = "cheap"
    again.classifier_confidence = 0.59
    jobstore.update(again)
    jobstore.add_vote("j_a", Vote("systemone", "m", "cheap", 0.59, 100, None), T0)
    triaged = jobstore.get("j_a")
    assert triaged is not None
    assert (triaged.tier_source, triaged.classifier_tier, triaged.classifier_confidence) == (
        "needs_triage",
        "cheap",
        0.59,
    )
    [row] = jobstore.votes_since(T0)
    assert (row.job_id, row.tier_source, row.tier, row.confidence) == (
        "j_a",
        "needs_triage",
        "cheap",
        0.59,
    )


# --- ratings ------------------------------------------------------------------------


def test_rating_roundtrip_last_wins(jobstore) -> None:
    """Ratings are stored as rows; the last one wins, including its empty should_tier."""
    jobstore.create(make_job("j_a", status="completed"))
    first = Rating(
        job_id="j_a",
        value="good",
        should_tier="strong",
        by="agent-a",
        note_sha256="хэш заметки",  # non-ascii on purpose
        note_chars=12,
        at=T0,
    )
    jobstore.add_rating(first)
    assert jobstore.last_rating("j_a") == first
    second = Rating(
        job_id="j_a",
        value="bad",
        should_tier=None,
        by=None,
        note_sha256=None,
        note_chars=None,
        at=T0 + timedelta(minutes=1),
    )
    jobstore.add_rating(second)
    assert jobstore.last_rating("j_a") == second
    assert jobstore.last_rating("j_missing") is None


def test_tier_label_roundtrip_has_no_outcome_value(jobstore) -> None:
    jobstore.create(make_job("j_a", status="completed"))
    label = Rating("j_a", None, "standard", None, None, None, T0)

    jobstore.add_rating(label)

    assert jobstore.last_rating("j_a") == label


def test_rating_note_text_is_not_stored(tmp_path: Path) -> None:
    """The rating row holds no note text — only its hash and length."""
    store = SqliteStore(tmp_path / "agent-router.sqlite")
    try:
        jobstore = SqliteJobStore(store)
        jobstore.create(make_job("j_a", status="completed"))
        secret = "заметка про C:/Users/<user>/секрет"  # non-ascii on purpose
        jobstore.add_rating(
            Rating(
                job_id="j_a",
                value="good",
                should_tier=None,
                by=None,
                note_sha256=hashlib.sha256(secret.encode("utf-8")).hexdigest(),
                note_chars=len(secret),
                at=T0,
            )
        )
        row = (
            store.connection()
            .execute(
                "SELECT job_id, value, should_tier, by, note_sha256, note_chars, at"
                " FROM ratings WHERE job_id = 'j_a'"
            )
            .fetchone()
        )
        assert row is not None
        assert secret not in " ".join(str(part) for part in row)
    finally:
        store.close()


def test_attempt_proc_started_roundtrip(jobstore) -> None:
    jobstore.create(make_job("j_a"))
    first = make_attempt(
        "j_a", 1, "kimi-code", T0, pid=4321, exe_name="kimi.exe", proc_started=1731000000.125
    )
    jobstore.add_attempt(first)
    assert jobstore.attempts("j_a") == [first]
    job = make_job("j_b")
    jobstore.create(job)
    job.status = "running"
    second = make_attempt("j_b", 1, "kimi-code", T0)
    jobstore.start_attempt(job, second)
    assert jobstore.attempts("j_b")[0].proc_started is None
    second.pid, second.exe_name, second.proc_started = 77, "node", 1731000111.5
    jobstore.update_attempt(second)
    assert jobstore.attempts("j_b") == [second]
    first.proc_started = None
    jobstore.update_attempt(first)
    assert jobstore.attempts("j_a")[0].proc_started is None


def test_route_errors_in_row_uses_route_attempt_index(jobstore) -> None:
    conn = jobstore._store.connection()
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        jobstore.route_errors_in_row("kimi-code/model")
    finally:
        conn.set_trace_callback(None)
    queries = [
        statement
        for statement in statements
        if statement.startswith("SELECT") and "FROM attempts" in statement
    ]
    assert len(queries) == 2
    for query in queries:
        plan = conn.execute(f"EXPLAIN QUERY PLAN {query}").fetchall()
        details = [row[3] for row in plan]
        assert any("attempts_route" in detail for detail in details)
        assert all("SCAN attempts" not in detail for detail in details)


def test_route_errors_in_row_counts_after_last_ok(jobstore) -> None:
    route = "kimi-code/model"
    assert jobstore.route_errors_in_row(route) == (0, None)
    outcomes = ["error", "ok", "error", "limit", "error"]
    for index, outcome in enumerate(outcomes):
        started = T0 + timedelta(minutes=index)
        jobstore.add_attempt(
            make_attempt(
                f"j_{index}",
                1,
                "kimi-code",
                started,
                outcome=outcome,
                finished_at=started + timedelta(seconds=30),
            )
        )
    jobstore.add_attempt(make_attempt("j_x", 1, "opencode-go", T0, outcome="error", finished_at=T0))
    last = T0 + timedelta(minutes=4, seconds=30)
    assert jobstore.route_errors_in_row(route) == (2, last)
    assert jobstore.route_errors_in_row("opencode-go/model") == (1, T0)
    # an unfinished attempt is not part of the streak
    jobstore.add_attempt(
        make_attempt("j_u", 1, "kimi-code", T0 + timedelta(minutes=30), outcome="error")
    )
    assert jobstore.route_errors_in_row(route) == (2, last)
    late = T0 + timedelta(hours=1)
    jobstore.add_attempt(make_attempt("j_y", 1, "kimi-code", late, outcome="ok", finished_at=late))
    assert jobstore.route_errors_in_row(route) == (0, None)


def test_route_errors_in_row_orders_by_finish_time(jobstore) -> None:
    t2, t3 = T0 + timedelta(minutes=2), T0 + timedelta(minutes=3)
    jobstore.add_attempt(make_attempt("j_a", 1, "kimi-code", T0, outcome="error", finished_at=t3))
    jobstore.add_attempt(make_attempt("j_b", 1, "kimi-code", T0, outcome="ok", finished_at=t2))
    assert jobstore.route_errors_in_row("kimi-code/model") == (1, t3)


def test_purge_removes_optimizer_and_late_profiles(jobstore, tmp_path):
    from agent_router.task_profile import Brief, TaskProfile, caller_record

    job = make_job("j_purged_shadow", status="completed")
    job.finished_at = T0
    record = caller_record(job.id, TaskProfile("fix", (), None), Brief("", "none", 0, None))
    jobstore.create(job, record)
    jobstore.record_optimizer(
        job.id,
        1,
        {
            "actual": "a",
            "selected": "a",
            "exploring": True,
            "reason": "same",
            "version": 1,
            "candidates": {},
        },
    )
    assert jobstore.optimizer_recent() == [True]
    jobstore.purge(T0 + timedelta(days=1), tmp_path / "jobs")
    jobstore.put_task_profile(record)
    assert jobstore.profile_records(job.id) == []
    assert jobstore.optimizer_recent() == []


def test_upgrade_v12_adds_shadow_storage_and_preserves_jobs(tmp_path, monkeypatch):
    store = SqliteStore(tmp_path / "old.sqlite")
    try:
        migrate = store.migrate
        with monkeypatch.context() as patch:
            patch.setattr(store, "migrate", lambda n, sql: migrate(n, sql) if n < 13 else None)
            old = SqliteJobStore(store)
            old.create(make_job("j_before_profiles"))
        assert store.schema_version() == 12
        upgraded = SqliteJobStore(store)
        assert store.schema_version() == 22
        assert upgraded.get("j_before_profiles").status == "queued"
        assert upgraded.profile_records("j_before_profiles") == []
        assert list(upgraded.optimizer_report_rows()) == []
    finally:
        store.close()


def test_upgrade_v14_adds_revert_capture_column_and_keeps_containment(tmp_path, monkeypatch):
    store = SqliteStore(tmp_path / "old.sqlite")
    try:
        migrate = store.migrate
        with monkeypatch.context() as patch:
            patch.setattr(store, "migrate", lambda n, sql: migrate(n, sql) if n < 15 else None)
            old = SqliteJobStore(store)
            old.create(make_job("j_a"))
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO attempts (job_id, n, route, pool, started_at, pid, exe_name,"
                " containment) VALUES ('j_a', 1, 'kimi-code/model', 'kimi-code', ?, 4321,"
                " 'kimi.exe', 'windows_job')",
                (to_us(T0),),
            )
        assert store.schema_version() == 14
        upgraded = SqliteJobStore(store)
        assert store.schema_version() == 22
        (attempt,) = upgraded.attempts("j_a")
        # an attempt written before the revert capture existed has no patch to revert
        assert (attempt.pid, attempt.containment, attempt.patch_unavailable) == (
            4321,
            "windows_job",
            None,
        )
        attempt.patch_unavailable = "capture_failed"
        upgraded.update_attempt(attempt)
        (stored,) = upgraded.attempts("j_a")
        assert (stored.containment, stored.patch_unavailable) == ("windows_job", "capture_failed")
    finally:
        store.close()


def test_upgrade_v15_adds_the_observed_model_columns(tmp_path, monkeypatch):
    store = SqliteStore(tmp_path / "old.sqlite")
    try:
        migrate = store.migrate
        with monkeypatch.context() as patch:
            patch.setattr(store, "migrate", lambda n, sql: migrate(n, sql) if n < 16 else None)
            old = SqliteJobStore(store)
            old.create(make_job("j_a"))
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO attempts (job_id, n, route, pool, started_at, pid, exe_name,"
                " containment, patch_unavailable)"
                " VALUES ('j_a', 1, 'kimi-code/model', 'kimi-code', ?, 4321, 'kimi.exe',"
                " 'windows_job', 'capture_failed')",
                (to_us(T0),),
            )
        assert store.schema_version() == 15
        upgraded = SqliteJobStore(store)
        assert store.schema_version() == 22
        (attempt,) = upgraded.attempts("j_a")
        # an attempt written before the model was recorded keeps its columns and reports none
        assert (attempt.containment, attempt.patch_unavailable) == ("windows_job", "capture_failed")
        assert (attempt.observed_model, attempt.model_evidence) == (None, "unknown")
        attempt.observed_model, attempt.model_evidence = "kimi-code/k3", "reported"
        upgraded.update_attempt(attempt)
        (stored,) = upgraded.attempts("j_a")
        assert (stored.observed_model, stored.model_evidence) == ("kimi-code/k3", "reported")
        assert (stored.containment, stored.patch_unavailable) == ("windows_job", "capture_failed")
    finally:
        store.close()


def test_upgrade_v17_adds_session_id(tmp_path, monkeypatch):
    store = SqliteStore(tmp_path / "old.sqlite")
    try:
        migrate = store.migrate
        with monkeypatch.context() as patch:
            patch.setattr(store, "migrate", lambda n, sql: migrate(n, sql) if n < 17 else None)
            old = SqliteJobStore(store)
            old.create(make_job("j_a"))
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO attempts (job_id, n, route, pool, started_at, containment,"
                " patch_unavailable, observed_model, model_evidence)"
                " VALUES ('j_a', 1, 'kimi-code/model', 'kimi-code', ?, 'windows_job',"
                " 'capture_failed', 'kimi-code/k3', 'reported')",
                (to_us(T0),),
            )
        assert store.schema_version() == 16
        upgraded = SqliteJobStore(store)
        assert store.schema_version() == 22
        (attempt,) = upgraded.attempts("j_a")
        assert attempt.session_id is None
        assert (attempt.containment, attempt.patch_unavailable) == ("windows_job", "capture_failed")
        assert (attempt.observed_model, attempt.model_evidence) == ("kimi-code/k3", "reported")
        attempt.session_id = "session-1"
        upgraded.update_attempt(attempt)
        (stored,) = upgraded.attempts("j_a")
        assert stored.session_id == "session-1"
        assert (stored.containment, stored.patch_unavailable) == ("windows_job", "capture_failed")
        assert (stored.observed_model, stored.model_evidence) == ("kimi-code/k3", "reported")
    finally:
        store.close()
