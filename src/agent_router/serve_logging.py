"""Console and rotating file logging for the gateway process."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path

from agent_router.config_model import DEFAULT_LOG_BACKUP_COUNT, DEFAULT_LOG_MAX_BYTES

MESSAGES = logging.getLogger("agent_router.serve_messages")


class ServeLogHandler(RotatingFileHandler):
    def _open(self):
        return open(
            self.baseFilename, self.mode, encoding=self.encoding, errors=self.errors, newline="\n"
        )

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None

        try:
            if self.backupCount <= 0:
                return

            pending = self.baseFilename + ".rotating"
            if os.path.exists(pending):
                raise PermissionError("a staged gateway log already exists")

            # Move the active log before touching any backup, since a reader may block it.
            os.rename(self.baseFilename, pending)
            try:
                for index in range(self.backupCount - 1, 0, -1):
                    source = self.rotation_filename(f"{self.baseFilename}.{index}")
                    if os.path.exists(source):
                        destination = self.rotation_filename(f"{self.baseFilename}.{index + 1}")
                        os.replace(source, destination)
                os.replace(pending, self.rotation_filename(self.baseFilename + ".1"))
            except OSError:
                os.rename(pending, self.baseFilename)
                raise
        finally:
            if not self.delay:
                self.stream = self._open()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
            if self.maxBytes:
                data = (message + "\n").encode("utf-8", "backslashreplace")
                if len(data) > self.maxBytes:
                    suffix = b" [truncated]\n"[-self.maxBytes :]
                    prefix = data[: self.maxBytes - len(suffix)]
                    data = prefix.decode("utf-8", "ignore").encode("utf-8") + suffix
                if self.stream.tell() + len(data) > self.maxBytes:
                    # A reader can prevent renames on Windows. Retry on the next record.
                    with suppress(PermissionError):
                        self.doRollover()
                self.stream.write(data.decode("utf-8"))
            else:
                self.stream.write(message + "\n")
            self.flush()
        except Exception:
            self.handleError(record)


def open_serve_log(home: Path) -> ServeLogHandler:
    home.mkdir(parents=True, exist_ok=True)
    return ServeLogHandler(
        home / "serve.log",
        maxBytes=DEFAULT_LOG_MAX_BYTES,
        backupCount=DEFAULT_LOG_BACKUP_COUNT,
        encoding="utf-8",
        errors="backslashreplace",
    )


@contextmanager
def serve_logging(file_handler: ServeLogHandler) -> Iterator[None]:
    file_handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    gateway = logging.getLogger("agent_router")
    console = (
        logging.StreamHandler(sys.stderr) if sys.stderr and not gateway.hasHandlers() else None
    )
    gateway.addHandler(file_handler)
    if console is not None:
        gateway.addHandler(console)
    MESSAGES.addHandler(file_handler)
    message_level, message_propagate = MESSAGES.level, MESSAGES.propagate
    MESSAGES.setLevel(logging.INFO)
    MESSAGES.propagate = False

    states = []
    for name, stream in (
        ("uvicorn", sys.stderr),
        ("uvicorn.error", None),
        ("uvicorn.access", sys.stdout),
    ):
        logger = logging.getLogger(name)
        states.append((logger, logger.handlers[:], logger.level, logger.propagate))
        logger.handlers = []
        logger.setLevel(logging.INFO)
        logger.propagate = name == "uvicorn.error"
        if not logger.propagate:
            logger.addHandler(file_handler)
            if stream is not None:
                logger.addHandler(logging.StreamHandler(stream))
    try:
        yield
    finally:
        for logger, handlers, level, propagate in states:
            logger.handlers = handlers
            logger.setLevel(level)
            logger.propagate = propagate
        MESSAGES.removeHandler(file_handler)
        MESSAGES.setLevel(message_level)
        MESSAGES.propagate = message_propagate
        if console is not None:
            gateway.removeHandler(console)
        gateway.removeHandler(file_handler)
        file_handler.close()
