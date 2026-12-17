"""
Processors transform a log record in the Core thread. They can add,
modify and output log records.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import stat
import sys
import traceback
from asyncio import CancelledError
from collections import deque
from concurrent.futures import Future
from contextlib import suppress
from copy import copy
from datetime import datetime, timezone
from functools import lru_cache
from typing import IO, Any, Callable, Dict, Iterable, Optional, Union

from . import _env
from ._base import Record, UniversalProcessorProtocol
from ._dev import ConsoleRenderer  # noqa
from ._utils import (
    format_msg,
    get_formatted_record,
    get_message,
    handle_close,
)


def _redact(mask: str, matches: Callable[[str], bool]) -> Callable[[Record], Record]:
    def redact_value(key: Any, value: Any) -> Any:
        if isinstance(value, dict):
            return {k: redact_value(k, v) for k, v in value.items()}
        if isinstance(value, list):
            return [redact_value(None, item) for item in value]
        if isinstance(value, tuple):
            return tuple(redact_value(None, item) for item in value)
        if isinstance(key, str) and matches(key):
            return mask
        return value

    def redactor(record: Record) -> Record:
        record = redact_value(None, record)
        return record

    return redactor


def redact_fields(
    *fields: Any, mask: str = "***REDACTED***"
) -> Callable[[Record], Record]:
    """Return a processor that masks fields whose names exactly match.

    Matching is case-insensitive and recurses through nested dictionaries and
    lists.

    Args:
        *fields: Field names to mask.
        mask: Replacement value for masked fields.

    Returns:
        A processor callable.
    """

    names = {str(field).lower() for field in fields}
    return _redact(mask, lambda key: key.lower() in names)


def redact_by_pattern(
    *patterns: Any, mask: str = "***REDACTED***"
) -> Callable[[Record], Record]:
    """Return a processor that masks fields whose names contain a pattern.

    Matching is case-insensitive and recurses through nested dictionaries and
    lists.

    Args:
        *patterns: Substrings to match against field names.
        mask: Replacement value for masked fields.

    Returns:
        A processor callable.
    """

    needles = tuple(str(pattern).lower() for pattern in patterns)
    return _redact(mask, lambda key: any(needle in key.lower() for needle in needles))


# Filter, are processors, but do not modify record, only return {} if filtered out


def filter_None(record: Record) -> Record:
    """Drop records whose ``name`` is ``None``.

    Args:
        record: Log record to filter.

    Returns:
        The unchanged record, or an empty dict when dropped.
    """

    if record["name"] is None:
        return {}
    return record


def filter_all(record: Record) -> Record:
    """Drop every record.

    Args:
        record: Log record to filter.

    Returns:
        An empty dict.
    """

    return {}


def filter_by_name(parent: str) -> Callable[[Record], Record]:
    """Return a processor that drops records whose name starts with *parent*.

    Args:
        parent: Prefix to match against the record's ``name``.

    Returns:
        A processor callable.
    """

    def namefilter(record: Record) -> Record:
        name = record["name"]
        if name is None:
            return {}
        elif name.startswith(parent):
            return {}
        return record

    return namefilter


def allow_by_name(parent: str) -> Callable[[Record], Record]:
    """Return a processor that keeps only records whose name starts with *parent*.

    Args:
        parent: Prefix to match against the record's ``name``.

    Returns:
        A processor callable.
    """

    def allow_name(record: Record) -> Record:
        name = record["name"]
        if name and name.startswith(parent):
            return record
        return {}

    return allow_name


def filter_by_level(level_per_module: Dict[str, Any]) -> Callable[[Record], Record]:
    """Return a per-module minimum-level filter.

    Args:
        level_per_module: Mapping from module name to minimum level. Use
            ``False`` to block a module entirely.

    Returns:
        A processor callable.
    """

    def levelfilter(record: Record) -> Record:
        name = record["name"]

        while name:
            level = level_per_module.get(name, None)
            if level is False:
                return {}
            if level is not None:
                if record["level"] < level:
                    return {}
            index = name.rfind(".")
            name = name[:index] if index != -1 else ""

        return record

    return levelfilter


_PARTITION_CACHE_SIZE = 128


def _split_name(name: str) -> set:
    """Return the dotted prefixes of *name* (``a.b.c`` → ``{a, a.b, a.b.c}``)."""
    parts = name.split(".")
    return {".".join(parts[:i]) for i in range(1, len(parts) + 1)}


class FilterList:
    """Name-based deny/allow list processor.

    Args:
        blacklist: Iterable of dotted names to deny.
        whitelist: Optional iterable of dotted names to allow. When omitted,
            only the blacklist applies.

    Attributes:
        _whitelist: Frozen set of whitelisted names.
        _blacklist: Frozen set of blacklisted names.
    """

    def __init__(
        self, blacklist: Iterable[str], whitelist: Optional[Iterable[str]] = None
    ) -> None:
        self._whitelist = frozenset() if whitelist is None else frozenset(whitelist)
        self._blacklist = frozenset(blacklist)
        self._partition = lru_cache(maxsize=_PARTITION_CACHE_SIZE)(_split_name)

    def partition(self, name: str) -> set:
        return self._partition(name)

    def __call__(self, record: Record) -> Record:
        name = record["name"]
        name_parts = self.partition(name)

        whitelist = name_parts.isdisjoint(self._whitelist)
        blacklist = not name_parts.isdisjoint(self._blacklist)

        if whitelist and blacklist:
            return {}
        return record


class WhitelistLevel:
    """Per-module minimum-level allow list.

    Only records whose name or a dotted prefix appears in *whitelist* are
    kept. The configured level for a matching name is applied as a minimum
    level.

    Args:
        whitelist: Mapping from logger name to minimum level.

    Attributes:
        _whitelist_names: Frozen set of whitelisted names.
        _whitelist_levels: Mapping from logger name to level.
    """

    def __init__(self, whitelist: Dict[str, int]) -> None:
        self._whitelist_names = frozenset(whitelist)
        self._whitelist_levels = whitelist
        self._partition = lru_cache(maxsize=_PARTITION_CACHE_SIZE)(_split_name)

    def partition(self, name: str) -> set:
        return self._partition(name)

    def __call__(self, record: Record) -> Record:
        name = record["name"]
        level_no = record["level"]
        name_parts = self.partition(name)

        whitelisted: bool = not name_parts.isdisjoint(self._whitelist_names)
        if not whitelisted:
            return {}
        # else check level
        for name in name_parts:
            level = self._whitelist_levels.get(name)
            if level is not None:
                if level_no < level:
                    return {}

        return record


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------


def eval_lambda(record: Record) -> Record:
    for name, value in record.items():
        if callable(value) and value.__name__ == "<lambda>":
            with suppress(Exception):
                record[name] = value()

    return record


def timestamper(record: Record) -> Record:
    created = float(record["created"])
    record["timestamp"] = datetime.fromtimestamp(created, tz=timezone.utc)

    return record


def format_message(record: Record) -> Record:
    """Fill ``record["message"]`` from ``msg`` when it is missing.

    On Python 3.14+ a :class:`string.templatelib.Template` ``msg`` is
    interpolated; string messages are formatted with ``str.format`` using the
    record's fields, and other values are converted with ``str()``.

    Args:
        record: Log record to update.

    Returns:
        The updated record.
    """

    message = record.get("message", None)
    if message is None:
        message = format_msg(record)

        record["message"] = message

    return record


def print_processor_error(record: Record) -> Record:
    """Print a processor error stored on the record to stderr.

    Args:
        record: Log record to inspect.

    Returns:
        The unchanged record.
    """

    error_message = record.get("processor_error_message", None)
    error_processor_name = record.get("processor_error_name_repr", None)
    if error_message is not None:
        print(
            f"Got processor {error_processor_name} error: {error_message}.",
            file=sys.stderr,
            flush=True,
        )

    return record


class SimpleFormatter:
    """Format a record as a single line text message.

    Uses Python ``str.format_map`` syntax; any record field can be used as a
    placeholder (for example ``{name}``, ``{level_name}``, or a user-supplied
    field). The result is stored in ``record["formatted_record"]``. A
    record's ``exception`` is rendered as a traceback and appended to the
    formatted message.

    Args:
        fmt: Format string. Defaults to :attr:`DEFAULT_FORMAT`, which renders
            a UTC timestamp, level name, logger name, and message.
    """

    DEFAULT_FORMAT = (
        "{timestamp:%Y-%m-%d %H:%M:%S.%f} {level_name:<8} [{name}] {message}"
    )

    def __init__(self, fmt: Optional[str] = None) -> None:
        self._fmt = fmt if fmt is not None else self.DEFAULT_FORMAT

    def __call__(self, record: Record) -> Record:
        timestamp = record.get("timestamp")
        if timestamp is None:
            record = timestamper(record)
        if record.get("message") is None:
            record = format_message(record)
        message = self._fmt.format_map(record)

        record["formatted_record"] = message

        return record


class JsonFormatter:
    """Format a record as a JSON string.

    Serializes a fixed set of keys (``message``, ``name``, ``created``,
    ``level_name``, ``level_no``, ``process_id``, ``process_name``) plus any
    other record fields whose values can be serialized as JSON. Internal
    bookkeeping fields are skipped, and *exclude_keys* can omit additional
    fields (including fixed ones). A record's ``exception`` is serialized as
    an object with ``type``, ``value``, ``traceback`` (boolean), and
    ``traceback_text``. The result is stored in ``record["formatted_record"]``.

    Args:
        converter: Callable used as ``json.dumps(default=...)`` for values
            that are not JSON-serializable. Defaults to ``str``.
        indent: Number of spaces to indent nested JSON. Defaults to ``None``
            (single-line output).
        separators: Optional ``(item_separator, key_separator)`` tuple passed
            to ``json.dumps``. Defaults to ``None`` (stdlib defaults).
        sort_keys: Sort object keys in the JSON output. Defaults to ``False``.
        exclude_keys: Optional iterable of record keys to omit from the output.
    """

    _INTERNAL_KEYS = frozenset(
        (
            "level",
            "msg",
            "message",
            "exception",
            "formatted_record",
            "caller_info",
            "exc_info",
            "processor_error_message",
            "processor_error_name_repr",
            "path",
        )
    )

    def __init__(
        self,
        converter: Optional[Callable[[Any], Any]] = None,
        indent: Optional[int] = None,
        separators: Optional[tuple[str, str]] = None,
        sort_keys: bool = False,
        exclude_keys: Optional[Iterable[str]] = None,
    ) -> None:
        if converter is None:
            converter = str
        self._converter = converter
        self._indent = indent
        self._separators = separators
        self._sort_keys = sort_keys
        self._exclude_keys = frozenset(() if exclude_keys is None else exclude_keys)

    def __call__(self, record: Record) -> Record:
        exception = record.get("exception")

        if exception is not None:
            traceback_text = None
            if exception.traceback is not None:
                traceback_text = "".join(
                    traceback.format_exception(
                        exception.type, exception.value, exception.traceback
                    )
                ).rstrip("\n")
            exception = {
                "type": None if exception.type is None else exception.type.__name__,
                "value": exception.value,
                "traceback": bool(exception.traceback),
                "traceback_text": traceback_text,
            }

        message = get_message(record)

        serializable = {
            "message": message,
            "name": record["name"],
            "created": record["created"],
            "level_name": record["level_name"],
            "level_no": record["level"],
            "process_id": record["process_id"],
            "process_name": record["process_name"],
        }
        if exception:
            serializable["exception"] = exception
        for key, value in record.items():
            if (
                key in self._exclude_keys
                or key in serializable
                or key in self._INTERNAL_KEYS
            ):
                continue
            try:
                json.dumps(value, default=self._converter, ensure_ascii=False)
            except (TypeError, ValueError, OverflowError, RecursionError):
                continue
            serializable[key] = value
        for key in self._exclude_keys:
            serializable.pop(key, None)
        message = json.dumps(
            serializable,
            default=self._converter,
            ensure_ascii=False,
            indent=self._indent,
            separators=self._separators,
            sort_keys=self._sort_keys,
        )
        record["formatted_record"] = message

        return record


# ---------------------------------------------------------------------------
# Processing Handlers
# ---------------------------------------------------------------------------


class SubProcessor:
    """Processor that runs sub processors in order on a copy of the record.

    Args:
        processors: List of callables run one after another.

    Example::

        from plainlog.processors import Stream, SubProcessor, format_message

        handler = SubProcessor([format_message, Stream()])
    """

    def __init__(
        self, processors: Optional[Iterable[UniversalProcessorProtocol]] = None
    ) -> None:
        self._processors = () if processors is None else tuple(processors)

    def __call__(self, record: Record) -> Record:
        record = copy(record)
        for processor in self._processors:
            record = processor(record)
            if not record:  # stop processing
                return record

        return record

    def close(self) -> None:
        for processor in self._processors:
            with suppress(Exception):
                handle_close(processor)


class Stream:
    """Writes a record's formatted ``formatted_record`` to a file-like stream.

    Args:
        stream: A file-like object with a ``write`` method.
            Defaults to ``sys.stderr``.
    """

    def __init__(self, stream: Optional[IO[Any]] = None) -> None:
        if stream is None:
            stream = sys.stderr
        self._stream = stream
        self._flushable = callable(getattr(stream, "flush", None))
        self.terminator = "\n"

    def __call__(self, record: Record) -> Record:
        formatted_record = get_formatted_record(record)
        self.write(formatted_record)

        return record

    def close(self) -> None:
        pass

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}"

    def write(self, message: str) -> None:
        self._stream.write(message + self.terminator)
        if self._flushable:
            self._stream.flush()


class WrapStandardHandler:
    """Wraps a stdlib ``logging.Handler`` to receive plainlog records.

    Converts plainlog record dicts into ``logging.LogRecord`` instances
    and forwards them to the wrapped handler.

    The rendered message is used as the log message. A record's
    ``exception`` is attached as ``exc_info`` so the stdlib formatter renders
    the traceback — unless the message already contains one (a plainlog
    renderer ran before this handler), which avoids duplication. Caller info
    and origin metadata (``file_path`` or ``path``, ``line``, ``function``,
    ``thread_id``/``thread_name``, ``process_id``/``process_name``,
    ``created``) are forwarded when present.

    Args:
        handler: A stdlib ``logging.Handler`` instance.
    """

    factory: Callable[..., logging.LogRecord] = logging.getLogRecordFactory()

    def __init__(self, handler: logging.Handler) -> None:
        self._handler = handler

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(handler={self._handler!r})"

    def __call__(self, record: Record) -> Record:
        formatted_record = get_formatted_record(record)
        exc = record.get("exception")
        if exc is not None and "Traceback (most recent call last)" in formatted_record:
            # A plainlog renderer already embedded the traceback in the
            # message; let the stdlib formatter skip re-rendering it.
            exc = None
        file_path = str(record.get("file_path") or record.get("path") or "")
        lrecord = self.factory(
            record["name"],
            record["level"],
            file_path,
            record.get("line", 0),
            formatted_record,
            (),
            (exc.type, exc.value, exc.traceback) if exc is not None else None,
            record.get("function", ""),
        )
        for attribute, key in (
            ("thread", "thread_id"),
            ("threadName", "thread_name"),
            ("process", "process_id"),
            ("processName", "process_name"),
        ):
            value = record.get(key)
            if value is not None:
                setattr(lrecord, attribute, value)
        created = record.get("created")
        if created is not None:
            lrecord.created = created
            lrecord.msecs = (created - int(created)) * 1000
        self._handler.handle(lrecord)

        return record

    def close(self) -> None:
        self._handler.close()


class FingersCrossed:
    """Buffers records until a threshold level triggers a flush.

    Records are buffered up to ``buffer_size``. When a record at or above
    ``action_level`` arrives, all buffered records plus the triggering
    record are forwarded to the wrapped handler.

    Args:
        processor: Wrapped processor with a ``close()`` method to flush to.
        action_level: Log level number that triggers the flush.
            Defaults to 40 (ERROR).
        buffer_size: Maximum number of records to buffer.
            Defaults to 1.
        reset: If ``True``, the handler resets after each flush and
            buffers again. Defaults to ``False``.

    Inspired by Monolog's FingersCrossedHandler.
    """

    def __init__(
        self,
        processor: UniversalProcessorProtocol,
        action_level: Optional[Union[str, int]] = None,
        buffer_size: Optional[int] = None,
        reset: Optional[bool] = None,
    ) -> None:
        self._processor = processor
        action_level = (
            40 if action_level is None else action_level
        )  # default action_level ERROR
        self._level = logging._checkLevel(action_level)  # type: ignore
        buffer_size = 1 if buffer_size is None else int(buffer_size)
        self.buffered_records: deque = deque(maxlen=buffer_size)
        self._action_triggered = False
        self._reset = False if reset is None else reset

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(action_level={self._level!r}, processor={self._processor!r})"

    def enqueue(self, record: Record) -> bool:
        if self._action_triggered:
            self._processor(record)
        else:
            self.buffered_records.append(record)
            return record["level"] >= self._level

        return False

    def rollover(self) -> None:
        while self.buffered_records:
            record = self.buffered_records.popleft()
            self._processor(record)

        self._action_triggered = not self._reset

    def __call__(self, record: Record) -> Record:
        if self.enqueue(record):
            self.rollover()

        return record

    def close(self) -> None:
        handle_close(self._processor)


class FileWriter:
    """Writes formatted log records to a file.

    Supports delayed file creation and log rotation detection via inode
    watching (useful with logrotate).

    Args:
        path: File path to write to.
        delay: Defer file creation until the first log record.
        watch: Reopen the file if the inode changes (log rotation).
        mode: File open mode. Defaults to ``"a"``.
        buffering: File buffering. Defaults to 1 (line buffered).
        encoding: File encoding. Defaults to ``"utf8"``.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        delay: bool = False,
        watch: bool = False,
        mode: str = "a",
        buffering: int = 1,
        encoding: str = "utf8",
    ) -> None:
        self._path = pathlib.Path(path)
        self._encoding = encoding
        self._mode = mode
        self._buffering = buffering
        self._watch = watch

        self._file: IO[Any] | None = None

        self._file_dev = -1
        self._file_ino = -1
        self.terminator = "\n"

        if not delay:
            self._create_file()

    def __call__(self, record: Record) -> Record:
        formatted_record = get_formatted_record(record)
        self.write(formatted_record)

        return record

    def write(self, message: str) -> None:
        if self._file is None:
            self._create_file()

        if self._watch:
            self._reopen_if_needed()

        self._file.write(message)  # type: ignore
        self._file.write(self.terminator)  # type: ignore

    def close(self) -> None:
        if self._watch:
            self._reopen_if_needed()

        self._close_file()

    def _create_file(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self._path.open(
            mode=self._mode, encoding=self._encoding, buffering=self._buffering
        )

        if self._watch:
            fileno: int = self._file.fileno()
            result = os.stat(fileno)
            self._file_dev = result[stat.ST_DEV]
            self._file_ino = result[stat.ST_INO]

    def _close_file(self) -> None:
        if self._file:
            self._file.flush()
            self._file.close()

        self._file = None
        self._file_dev = -1
        self._file_ino = -1

    def _reopen_if_needed(self) -> None:
        if not self._file:
            return

        try:
            result = self._path.stat()
        except FileNotFoundError:
            result = None

        if (
            not result
            or result[stat.ST_DEV] != self._file_dev
            or result[stat.ST_INO] != self._file_ino
        ):
            self._close_file()
            self._create_file()


class AsyncBridge:
    """Base handler for async integrations.

    Schedules writes via ``asyncio.run_coroutine_threadsafe`` on the
    given event loop. Subclasses must override `write()` to perform
    the actual async I/O. The configured ``terminator`` is appended to
    each message before ``write()`` is called.

    Args:
        loop: The ``asyncio.AbstractEventLoop`` to schedule writes on.
            If ``None`` (default) and a loop is currently running in the
            building thread, that loop is captured; otherwise the handler
            is a no-op until a loop is supplied. Construction never raises.
    """

    def __init__(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
        self.loop = loop
        self.terminator = "\n"
        self._futures: set = set()

    def __call__(self, record: Record) -> Record:
        formatted_record = get_formatted_record(record)
        loop = self.loop
        if loop is None or not loop.is_running():
            return record
        try:
            future = asyncio.run_coroutine_threadsafe(
                self.write(formatted_record + self.terminator), loop
            )
        except RuntimeError:
            return record
        done = [f for f in self._futures if f.done()]
        for f in done:
            self._futures.discard(f)
        self._futures.add(future)

        return record

    async def write(self, message: str) -> None:  # pragma: no cover
        pass

    def close(self) -> None:
        for future in self._futures:
            try:
                if isinstance(future, Future):
                    future.result(_env.DEFAULT_WAIT_TIMEOUT)
                else:
                    future.result()
            except (TimeoutError, CancelledError):
                pass
        self._futures.clear()
