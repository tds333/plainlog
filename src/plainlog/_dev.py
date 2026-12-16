"""Developer console rendering for plainlog."""

from __future__ import annotations

import sys
import traceback
from datetime import datetime, timezone
from io import StringIO
from typing import Any, Callable, Protocol, TextIO, Type, Union

from ._base import ADDITIONAL_KNOWN_KEYS, KNOWN_KEYS, Record
from ._utils import eval_lambda_dict, format_msg

__all__ = [
    "ConsoleRenderer",
]

_IS_WINDOWS = sys.platform == "win32"

_EVENT_WIDTH = 40  # pad the event name to so many characters

_EXCLUDE_KEYS = frozenset(
    KNOWN_KEYS + ADDITIONAL_KNOWN_KEYS + ("message", "formatted_message")
)


def _pad(s: str, length: int) -> str:
    """
    Pads *s* to length *length*.
    """
    missing = length - len(s)

    return s + " " * (missing if missing > 0 else 0)


RESET_ALL = "\033[0m"
BRIGHT = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
BLUE = "\033[34m"
CYAN = "\033[36m"
MAGENTA = "\033[35m"
YELLOW = "\033[33m"
GREEN = "\033[32m"
RED_BACK = "\033[41m"


if _IS_WINDOWS:  # pragma: no cover
    _use_colors = False
else:
    # On other OSes, use colors by default.
    _use_colors = True


class _Styles(Protocol):
    reset: str
    bright: str
    level_critical: str
    level_error: str
    level_warn: str
    level_info: str
    level_debug: str
    level_notset: str

    timestamp: str
    logger_name: str
    kv_key: str
    kv_value: str


Styles = Union[_Styles, Type[_Styles]]


class _ColorfulStyles:
    reset = RESET_ALL
    bright = BRIGHT

    level_critical = RED
    level_error = RED
    level_warn = YELLOW
    level_info = BLUE
    level_debug = GREEN
    level_notset = RED_BACK

    timestamp = DIM
    logger_name = BLUE
    kv_key = CYAN
    kv_value = MAGENTA


class _PlainStyles:
    reset = ""
    bright = ""

    level_critical = ""
    level_error = ""
    level_warn = ""
    level_info = ""
    level_debug = ""
    level_notset = ""

    timestamp = ""
    logger_name = ""
    kv_key = ""
    kv_value = ""


def default_exception_formatter(sio: TextIO, exc_info: tuple) -> None:
    """Write an exception traceback to *sio*.

    Args:
        sio: Writable text stream.
        exc_info: Tuple returned by ``sys.exc_info()``.
    """

    sio.write("\n")
    traceback.print_exception(exc_info[0], exc_info[1], exc_info[2], None, sio)


class ConsoleRenderer:
    """Developer-friendly colored renderer for plainlog records.

    Renders the record's message, level, logger name, timestamp, and remaining
    key-value pairs into ``record["formatted_message"]``. Instances are used as
    ordinary processors and run in the Core thread.

    Args:
        pad_event: Width used to pad the event/message column.
            Defaults to 40.
        colors: Enable ANSI color output. Defaults to auto-detection for the
            current platform.
        repr_native_str: Render string values with ``repr()`` when ``True``.
            Defaults to ``False``.
        level_styles: Mapping from level name to style string. When ``None``,
            the built-in level styles are used.
        exception_formatter: Callable that writes exception details to the
            provided stream. Defaults to :func:`default_exception_formatter`.
        sort_keys: Sort additional record keys in the output. Defaults to
            ``True``.
        short_level: Render levels as their first character. Defaults to
            ``True``.
        log_name: Include the logger name in the output. Defaults to ``True``.

    Attributes:
        formatted_message: The rendered output is stored on this record key.
    """

    def __init__(
        self,
        pad_event: int = _EVENT_WIDTH,
        colors: bool = _use_colors,
        repr_native_str: bool = False,
        level_styles: dict | None = None,
        exception_formatter: Callable[..., None] = default_exception_formatter,
        sort_keys: bool = True,
        short_level: bool = True,
        log_name: bool = True,
    ) -> None:
        styles: Styles
        if colors:
            styles = _ColorfulStyles
        else:
            styles = _PlainStyles

        self._styles = styles
        self._pad_event = pad_event

        self._level_to_color: dict = (
            self.get_default_level_styles(colors)
            if level_styles is None
            else level_styles
        )

        for key in self._level_to_color.keys():
            self._level_to_color[key] += styles.bright
        self._longest_level = len(
            max(self._level_to_color.keys(), key=lambda e: len(e))
        )

        self._repr_native_str = repr_native_str
        self._exception_formatter = exception_formatter
        self._sort_keys = sort_keys
        self._short_level = short_level
        self._log_name = log_name

    def _repr(self, val: Any) -> str:
        """
        Determine representation of *val* depending on its type &
        self._repr_native_str.
        """
        if self._repr_native_str is True:
            return repr(val)

        if isinstance(val, str):
            return val
        else:
            return repr(val)

    def __call__(self, record: Record) -> Record:
        sio = StringIO()

        created = record.get("created")
        if created is not None:
            ts = datetime.fromtimestamp(created, tz=timezone.utc)
            sio.write(
                self._styles.timestamp
                + ts.astimezone().strftime("%H:%M:%S.%f")
                + self._styles.reset
                + " "
            )
        level = record.get("level_name", None)
        if level is not None:
            if self._short_level:
                sio.write(
                    self._level_to_color.get(level, "")
                    + "["
                    + level[0]
                    + "] "
                    + self._styles.reset
                )
            else:
                sio.write(
                    self._level_to_color.get(level, "")
                    + _pad(level, self._longest_level + 1)
                    + self._styles.reset
                )
        record = eval_lambda_dict(record)
        message = record.get("message", None)
        if message is None:
            message = format_msg(record)

            record["message"] = message
        event = message
        logger_name = record.get("name", None)
        if not self._log_name:
            logger_name = None
        if logger_name:
            event = _pad(event, self._pad_event) + self._styles.reset + " "
        else:
            event += self._styles.reset
        sio.write(event)

        if logger_name is not None:
            sio.write(
                "[" + self._styles.logger_name + logger_name + self._styles.reset + "] "
            )

        exc = record.get("exception", None)

        if self._sort_keys:
            additional_keys = sorted(record.keys() - _EXCLUDE_KEYS)
        else:
            additional_keys = [key for key in record if key not in _EXCLUDE_KEYS]

        sio.write(
            " ".join(
                self._styles.kv_key
                + key
                + self._styles.reset
                + "="
                + self._styles.kv_value
                + self._repr(record[key])
                + self._styles.reset
                for key in additional_keys
            )
        )

        if exc is not None:
            self._exception_formatter(sio, (exc.type, exc.value, exc.traceback))

        record["formatted_message"] = sio.getvalue()

        return record

    @staticmethod
    def get_default_level_styles(colors: bool = True) -> dict[str, str]:
        """
        Get the default styles for log levels
        """
        styles: Styles
        if colors:
            styles = _ColorfulStyles
        else:
            styles = _PlainStyles
        return {
            "CRITICAL": styles.level_critical,
            "ERROR": styles.level_error,
            "WARNING": styles.level_warn,
            "INFO": styles.level_info,
            "DEBUG": styles.level_debug,
            "NOTSET": styles.level_notset,
        }
