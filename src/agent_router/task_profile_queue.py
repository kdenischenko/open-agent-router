"""One background worker for shadow task profiles, independent of job executors."""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from agent_router.config import Mode, TaskProfileSettings
from agent_router.task_profile import (
    RULES_VERSION,
    Brief,
    TaskProfileRecord,
)
from agent_router.task_profile_extractor import Extraction, extract_profile, rules_profile

PROFILE_BACKLOG = 64


@dataclass(frozen=True)
class _Work:
    job_id: str
    prompt: str
    brief: Brief
    mode: Mode
    request_kind: str | None


class ProfileQueue:
    """Bounded asynchronous extraction; overflow still produces a local rules profile."""

    def __init__(
        self,
        settings: TaskProfileSettings,
        *,
        extract: Callable[..., Extraction] = extract_profile,
        backlog: int = PROFILE_BACKLOG,
        start: bool = True,
    ) -> None:
        self._settings = settings
        self._extract = extract
        self._backlog = backlog
        self._cond = threading.Condition(threading.Lock())
        self._pending: deque[_Work] = deque()
        self._ready: list[TaskProfileRecord] = []
        self._closed = False
        self._thread: threading.Thread | None = None
        if start:
            self._thread = threading.Thread(target=self._run, name="task-profile", daemon=True)
            self._thread.start()

    def _rules_record(self, work: _Work, error: str | None = None) -> TaskProfileRecord:
        profile = rules_profile(work.prompt, work.brief.text, work.mode, work.request_kind)
        return TaskProfileRecord(
            work.job_id,
            profile,
            RULES_VERSION,
            work.brief.resolved,
            work.brief.count,
            work.brief.sha256,
            error,
            0 if error is not None else None,
        )

    def submit(
        self,
        job_id: str,
        prompt: str,
        brief: Brief,
        mode: Mode,
        request_kind: str | None,
    ) -> None:
        work = _Work(job_id, prompt, brief, mode, request_kind)
        with self._cond:
            if self._closed:
                self._ready.append(self._rules_record(work, "queue_closed"))
            elif len(self._pending) >= self._backlog:
                self._ready.append(self._rules_record(work, "dropped"))
            else:
                self._pending.append(work)
                self._cond.notify()

    def step(self) -> bool:
        """Extract one queued profile synchronously; False means no work is pending."""
        with self._cond:
            if self._closed or not self._pending:
                return False
            work = self._pending.popleft()
        try:
            result = self._extract(
                job_id=work.job_id,
                prompt=work.prompt,
                brief=work.brief.text,
                mode=work.mode,
                request_kind=work.request_kind,
                settings=self._settings,
            )
            record = TaskProfileRecord(
                work.job_id,
                result.profile,
                result.extractor_version,
                work.brief.resolved,
                work.brief.count,
                work.brief.sha256,
                result.error,
                result.latency_ms,
            )
        except Exception:
            record = self._rules_record(work, "unavailable")
        with self._cond:
            self._ready.append(record)
        return True

    def drain(self) -> list[TaskProfileRecord]:
        with self._cond:
            ready, self._ready = self._ready, []
            return ready

    def _run(self) -> None:
        while True:
            with self._cond:
                if self._closed:
                    return
            if self.step():
                continue
            with self._cond:
                if self._closed:
                    return
                self._cond.wait(timeout=1.0)

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        thread = self._thread
        if wait and thread is not None and thread is not threading.current_thread():
            thread.join()
