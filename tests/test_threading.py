# SPDX-FileCopyrightText: 2023 Wolfgang Langner <tds333@mailbox.org>
#
# SPDX-License-Identifier: BSD-3-Clause
from __future__ import annotations

import multiprocessing as mp
import os
import threading
import time
import warnings
from typing import Any

import pytest

from plainlog._base import Record
from plainlog._logger import (
    LEVEL_DEBUG,
    Core,
    Logger,
    _reset_for_fork,
    logger_core,
)


class CountingHandler:
    def __init__(self) -> None:
        self.count = 0
        self._lock = threading.Lock()

    def __call__(self, record: Record) -> Any:
        with self._lock:
            self.count += 1
        return record


def _fork_available() -> Any:
    try:
        mp.get_context("fork")
        return True
    except ValueError:
        return False


def test_concurrent_reconfigure_and_log() -> None:
    core = Core()
    handler = CountingHandler()
    log = Logger(core=core, name="root")

    core.configure(processors=[handler], level="DEBUG")

    stop = False
    threads = []

    def log_loop() -> None:
        while not stop:
            log.info("x")

    def configure_loop() -> None:
        while not stop:
            core.configure(processors=[handler], level="DEBUG")

    for _ in range(4):
        threads.append(threading.Thread(target=log_loop))
    for _ in range(2):
        threads.append(threading.Thread(target=configure_loop))

    for t in threads:
        t.start()
    time.sleep(0.3)
    stop = True
    for t in threads:
        t.join()

    core.shutdown()

    assert handler.count > 0


def test_concurrent_first_configure_is_race_free() -> None:
    # Regression test for the unsynchronised first-start race: several threads
    # calling configure() for the first time used to reach Thread.start() on
    # the same Thread object. The window is tiny on GIL builds but the
    # free-threaded interpreter reproduces it within a few rounds.
    for _ in range(20):
        core = Core()
        handler = CountingHandler()
        barrier = threading.Barrier(4)
        errors: list[BaseException] = []
        errors_lock = threading.Lock()

        def configure() -> None:
            try:
                barrier.wait()
                core.configure(processors=[handler], level="DEBUG")
            except BaseException as exc:  # noqa: BLE001 - collected for assertion
                with errors_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=configure) for _ in range(4)]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            assert errors == []
            assert core.is_alive()
            assert core._started is True

            Logger(core=core, name="t").info("after race")
            core.wait_for_processed(2)
            assert handler.count >= 1
        finally:
            core.shutdown()


def test_start_worker_twice_starts_once() -> None:
    core = Core()
    try:
        core._start_worker()
        core._start_worker()

        assert core.is_alive()
        assert core._started is True
    finally:
        core.shutdown()


class _FailingStartThread:
    def __init__(self) -> None:
        self.attempts = 0

    def start(self) -> None:
        self.attempts += 1
        if self.attempts == 1:
            raise RuntimeError("can't start new thread")


def test_start_worker_failure_allows_retry() -> None:
    core = Core()
    real_thread = core._thread
    core._thread = _FailingStartThread()  # type: ignore[assignment]
    try:
        with pytest.raises(RuntimeError, match="can't start new thread"):
            core._start_worker()
        assert core._started is False

        core._thread = real_thread
        core._start_worker()
        assert core.is_alive()
        assert core._started is True
    finally:
        core._thread = real_thread
        core.shutdown()


def test_core_starts_worker_lazily() -> None:
    core = Core()
    try:
        assert not core.is_alive()
        core.configure(processors=[], level="DEBUG")
        assert core.is_alive()
    finally:
        core.shutdown()


def test_core_noop_configure_does_not_start_worker() -> None:
    core = Core()
    try:
        core.configure(processors=None, level=None)
        assert not core.is_alive()
    finally:
        core.shutdown()


def test_core_level_only_configure_does_not_start_worker() -> None:
    core = Core()
    try:
        core.configure(processors=None, level="DEBUG")
        assert not core.is_alive()
        assert core.min_level == LEVEL_DEBUG
    finally:
        core.shutdown()


def test_stop_and_join_before_start_do_not_break_worker() -> None:
    core = Core()
    try:
        core.stop()
        core.join()
        assert not core.is_alive()

        handler = CountingHandler()
        core.configure(processors=[handler], level="DEBUG")

        assert core.is_alive()

        log = Logger(core=core, name="t")
        log.info("still processed")
        core.wait_for_processed(2)

        assert handler.count == 1
    finally:
        core.shutdown()


def test_shutdown_then_configure_no_hang() -> None:
    core = Core()
    core.configure(processors=[CountingHandler()], level="DEBUG")
    core.shutdown()
    assert not core.is_alive()

    start = time.monotonic()
    core.configure(processors=[CountingHandler()], level="DEBUG")
    elapsed = time.monotonic() - start

    assert elapsed < 1.0


def test_shutdown_idempotent() -> None:
    core = Core()
    core.configure(processors=[CountingHandler()], level="DEBUG")
    core.shutdown()
    core.shutdown()

    assert not core.is_alive()


def test_wait_for_processed_dead_core() -> None:
    core = Core()
    core.shutdown()
    # Must return immediately on a dead worker, not block on an Event
    # the worker will never set.
    core.wait_for_processed()
    assert not core.is_alive()


def test_register_fork_hook_skipped_without_register_at_fork(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import plainlog._logger as mod

    monkeypatch.delattr(os, "register_at_fork", raising=False)
    # Should not raise and should skip registration (false branch).
    mod._register_fork_hook()


def test_worker_ignores_processor_returning_non_dict() -> None:
    class Poison:
        def __call__(self, record: Record) -> Any:
            return "poisoned"

    captured = []

    class Recorder:
        def __call__(self, record: Record) -> Any:
            captured.append(record)
            return record

    core = Core()
    log = Logger(core=core, name="t")
    core.configure(processors=[Poison(), Recorder()], level="DEBUG")

    log.info("one message")
    core.wait_for_processed(2)
    assert core.is_alive()
    assert captured, "downstream processor never ran"
    record = captured[0]
    assert isinstance(record, dict)
    assert record["msg"] == "one message"
    assert "processor_error_message" not in record
    assert "processor_error_name_repr" not in record

    log.info("second message")
    core.wait_for_processed(2)
    assert core.is_alive()
    assert len(captured) == 2
    assert captured[1]["msg"] == "second message"

    core.stop()
    core.join()


def test_worker_survives_poisoned_record_and_processor_exception() -> None:
    class Poison:
        def __call__(self, record: Record) -> Any:
            return "poisoned"

    class Raising:
        def __call__(self, record: Record) -> Record:
            raise ValueError("boom")

    captured = []

    class Recorder:
        def __call__(self, record: Record) -> Any:
            captured.append(record)
            return record

    core = Core()
    log = Logger(core=core, name="t")
    core.configure(processors=[Poison(), Raising(), Recorder()], level="DEBUG")

    log.info("one message")
    core.wait_for_processed(2)
    assert core.is_alive()
    assert captured, "downstream processor never ran"
    record = captured[0]
    assert isinstance(record, dict)
    assert record["processor_error_message"] == "boom"
    assert "Raising" in record["processor_error_name_repr"]

    core.stop()
    core.join()


def test_worker_survives_processor_exception() -> None:
    captured = []

    class Recorder:
        def __call__(self, record: Record) -> Any:
            captured.append(record)
            return record

    class Raising:
        def __call__(self, record: Record) -> Record:
            raise ValueError("boom")

    core = Core()
    log = Logger(core=core, name="t")
    core.configure(processors=[Raising(), Recorder()], level="DEBUG")

    log.info("first message")
    core.wait_for_processed(2)
    assert core.is_alive()
    assert captured
    assert captured[0]["processor_error_message"] == "boom"

    core.stop()
    core.join()


def test_worker_survives_hostile_repr() -> None:
    class Hostile:
        def __call__(self, record: Record) -> Record:
            raise ValueError("boom")

        def __repr__(self) -> str:
            raise RuntimeError("bad repr")

    captured = []

    class Recorder:
        def __call__(self, record: Record) -> Any:
            captured.append(record)
            return record

    core = Core()
    log = Logger(core=core, name="t")
    core.configure(processors=[Hostile(), Recorder()], level="DEBUG")

    log.info("one message")
    core.wait_for_processed(2)

    assert core.is_alive()
    assert captured
    record = captured[0]
    assert record["processor_error_message"] == "boom"
    assert record["processor_error_name_repr"] == "<unprintable>"

    core.stop()
    core.join()


def test_worker_survives_hostile_str_exception() -> None:
    class BadStrError(Exception):
        def __str__(self) -> str:
            raise RuntimeError("bad str")

    class Raising:
        def __call__(self, record: Record) -> Record:
            raise BadStrError()

    captured = []

    class Recorder:
        def __call__(self, record: Record) -> Any:
            captured.append(record)
            return record

    core = Core()
    log = Logger(core=core, name="t")
    core.configure(processors=[Raising(), Recorder()], level="DEBUG")

    log.info("one message")
    core.wait_for_processed(2)

    assert core.is_alive()
    assert captured
    assert captured[0]["processor_error_message"] == "<unprintable>"

    core.stop()
    core.join()


def test_worker_ignores_unknown_queue_value() -> None:
    captured = []

    class Recorder:
        def __call__(self, record: Record) -> Any:
            captured.append(record)
            return record

    core = Core()
    log = Logger(core=core, name="t")
    core.configure(processors=[Recorder()], level="DEBUG")

    core._queue.put(object())
    log.info("still processed")
    core.wait_for_processed(2)

    assert core.is_alive()
    assert captured
    assert captured[0]["msg"] == "still processed"

    core.stop()
    core.join()


def test_configure_from_processor_does_not_stall() -> None:
    core = Core()
    log = Logger(core=core, name="t")

    calls = []

    class Reentrant:
        def __call__(self, record: Record) -> Any:
            if not calls:
                calls.append(True)
                core.configure(processors=[Reentrant()], level="DEBUG")
            return record

    core.configure(processors=[Reentrant()], level="DEBUG")

    start = time.monotonic()
    log.info("trigger")
    core.wait_for_processed(10)
    elapsed = time.monotonic() - start

    assert core.is_alive()
    assert elapsed < 2.0

    core.stop()
    core.join()


def test_wait_for_processed_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    import plainlog._logger as mod

    core = Core()
    # stop the real worker so nothing consumes the EVENT command
    core.stop()
    core.join()

    class FakeThread:
        def is_alive(self) -> Any:
            return True

        def join(self) -> None:
            pass

    core._thread = FakeThread()  # type: ignore
    monkeypatch.setattr(mod._env, "DEFAULT_WAIT_TIMEOUT", 0.05)

    start = time.monotonic()
    worker = threading.Thread(target=core.wait_for_processed, daemon=True)
    worker.start()
    worker.join(2.0)
    elapsed = time.monotonic() - start

    assert not worker.is_alive(), "wait_for_processed did not return"
    assert elapsed < 1.0


def test_reset_for_fork_keeps_unstarted_worker_lazy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import plainlog._logger as mod

    core = Core()
    monkeypatch.setattr(mod, "logger_core", core)

    mod._reset_for_fork()

    assert core._started is False
    assert not core.is_alive()


def test_reset_for_fork_restarts_worker() -> None:
    old_thread = logger_core._thread
    old_queue = logger_core._queue

    _reset_for_fork()

    try:
        assert logger_core._thread is not old_thread
        assert logger_core._thread.is_alive()
        assert logger_core._queue is not old_queue
    finally:
        logger_core.stop()
        logger_core.join()
        logger_core._thread = old_thread
        logger_core._queue = old_queue

    assert old_thread.is_alive()


def _child_log(q: Any) -> None:
    from plainlog import configure_log, logger

    class QHandler:
        def __call__(self, record: Record) -> Any:
            q.put(record["msg"])
            return record

    configure_log(processors=[QHandler()], level="DEBUG")
    logger.info("child-message")
    logger_core.wait_for_processed()


@pytest.mark.skipif(
    not _fork_available(),
    reason="fork start method not available on this platform",
)
def test_fork_reset_logs_in_child() -> None:
    ctx = mp.get_context("fork")
    q = ctx.Queue()
    p = ctx.Process(target=_child_log, args=(q,))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        p.start()
    p.join(timeout=10)

    assert p.exitcode == 0
    assert q.get(timeout=5) == "child-message"


class SpyProcessor:
    def __init__(self) -> None:
        self.closed = False

    def __call__(self, record: Record) -> Any:
        return record

    def close(self) -> None:
        self.closed = True


class NoWeakRefProcessor:
    __slots__ = ("closed",)

    def __init__(self) -> None:
        self.closed = False

    def __call__(self, record: Record) -> Any:
        return record

    def close(self) -> None:
        self.closed = True


class RaisingCloseProcessor:
    def __call__(self, record: Record) -> Any:
        return record

    def close(self) -> None:
        raise RuntimeError("boom")


def test_configure_does_not_close_outgoing() -> None:
    core = Core()
    try:
        first = SpyProcessor()
        core.configure(processors=[first], level="DEBUG")
        core.configure(processors=[], level="DEBUG")
        assert first.closed is False
    finally:
        core.shutdown()


def test_close_releases_resources_but_keeps_worker_alive() -> None:
    core = Core()
    try:
        spy = SpyProcessor()
        core.configure(processors=[spy], level="DEBUG")
        core.close()
        assert spy.closed is True
        assert core.is_alive() is True
    finally:
        core.shutdown()


def test_close_closes_processor_with_no_external_reference() -> None:
    core = Core()
    try:
        closed: list[str] = []

        class Spy:
            def __call__(self, record: Record) -> Any:
                return record

            def close(self) -> None:
                closed.append("closed")

        core.configure(processors=[Spy()], level="DEBUG")
        core.close()

        assert closed == ["closed"]
    finally:
        core.shutdown()


def test_close_closes_replaced_processors() -> None:
    core = Core()
    try:
        first = SpyProcessor()
        second = SpyProcessor()
        core.configure(processors=[first], level="DEBUG")
        core.configure(processors=[second], level="DEBUG")
        assert first.closed is False
        assert second.closed is False
        core.close()
        assert first.closed is True
        assert second.closed is True
    finally:
        core.shutdown()


def test_close_skips_non_weakrefable_processor() -> None:
    core = Core()
    try:
        spy = NoWeakRefProcessor()
        core.configure(processors=[spy], level="DEBUG")
        core.close()
        assert spy.closed is False
    finally:
        core.shutdown()


def test_close_suppresses_processor_close_errors() -> None:
    core = Core()
    try:
        core.configure(processors=[RaisingCloseProcessor()], level="DEBUG")
        core.close()
        assert core.is_alive()
    finally:
        core.shutdown()


def test_close_is_idempotent_and_keeps_worker_alive() -> None:
    core = Core()
    try:
        core.configure(processors=[], level="DEBUG")
        core.close()
        core.close()
        assert core.is_alive()
    finally:
        core.shutdown()


def test_shutdown_closes_and_stops() -> None:
    core = Core()
    spy = SpyProcessor()
    core.configure(processors=[spy], level="DEBUG")
    core.shutdown()
    assert spy.closed is True
    assert core.is_alive() is False


def test_shutdown_is_idempotent() -> None:
    core = Core()
    core.shutdown()
    core.shutdown()
    assert core.is_alive() is False


def test_close_after_shutdown_is_noop() -> None:
    core = Core()
    core.shutdown()
    core.close()
    assert core.is_alive() is False
