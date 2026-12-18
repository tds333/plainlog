# Processors

Processors live in `plainlog.processors`:

**Processors** transform or handle a log record in the Core's background thread.

Every processor is a callable (function or class) with the signature `__call__(record: Record) -> Record` and
may optionally provide a `close()` method for cleanup:

- **`__call__(record: Record) -> Record`** — runs in the Core's background thread after
  dequeueing. This is where I/O happens. Return an empty dict `{}`
  to stop processing for that record.
- **`close()`** — cleanup resources (close files, wait for futures, etc.). Optional.

Processors are configured as a Sequence and run in order. A typical setup is a
formatting processor followed by a processor doing the output:

```python
from plainlog import configure_log
from plainlog.processors import SimpleFormatter, Stream

configure_log(processors=[SimpleFormatter(), Stream()])
```

## Record Keys

A log record is a plain `dict`. Its keys come from the logger, from optional
features such as caller info, and from processors that run in the pipeline. The
type aliases and the canonical key lists are documented in
[Base Types](base.md#record-keys).

### Keys set by the logger

| Key | Type | Meaning |
|-----|------|---------|
| `level` | `int` | Numeric log level, e.g. `20` |
| `level_name` | `str` | Human-readable level name, e.g. `"INFO"` |
| `msg` | `Any` | Raw message; may be a format template or a non-string value |
| `name` | `str \| None` | Logger name |
| `created` | `float` | Creation time as an epoch timestamp |
| `process_id` | `int` | Process id |
| `process_name` | `str` | Process name |
| `exception` | `RecordException \| None` | Exception info (`type`, `value`, `traceback`) when `exc_info=True` |

Keyword arguments passed to `log.debug()`, `log.info()`, etc. are stored
directly on the record — there is no `extra` dict. With `caller_info=True` the
logger additionally sets `function`, `line`, `path` (a `pathlib.Path`),
`module`, `file_name`, `file_path`, `thread_id` and `thread_name`.

### Keys added during processing

| Key | Type | Added by |
|-----|------|----------|
| `created_datetime` | `datetime` | `created_datetime` (also created lazily by `SimpleFormatter`) |
| `message` | `str` | `format_message` or `ConsoleRenderer`, only when it is missing |
| `formatted_record` | `str` | `SimpleFormatter`, `JsonFormatter` or `ConsoleRenderer` |
| `processor_error_message` | `str` | The Core, when a processor raises |
| `processor_error_name_repr` | `str` | The Core, when a processor raises |

### Keys read and written by processors

| Processor | Reads | Writes |
|-----------|-------|--------|
| `format_message` | `msg` (a t-string ``Template`` on Python 3.14+, or a string/non-string value) and every other field (as `.format()` arguments) | `message` (if missing) |
| `SimpleFormatter` | `created`/`created_datetime`, `message`/`msg`, `exception`, any field named in `fmt` | `created_datetime` (if missing), `formatted_record` |
| `JsonFormatter` | `exception`, `message`/`msg`, `name`, `created`, `level_name`, `level`, `process_id`, `process_name`, every other serializable field, and `exclude_keys` | `formatted_record` (the level is emitted as `level_no`) |
| `ConsoleRenderer` | `created`, `level_name`, `message`/`msg`, `name`, `exception`, every non-builtin field as an extra | `message` (if missing), `formatted_record` |
| `Stream`, `FileWriter`, `AsyncBridge` | the rendered message (`formatted_record`, then `message`, then `msg`) | — |
| `WrapStandardHandler` | `name`, `level`, `line`, `function`, `file_path`/`path`, `thread_id`, `thread_name`, `process_id`, `process_name`, `created`, `exception`, the rendered message | — |
| `FingersCrossed` | `level` | — |
| `filter_None`, `FilterByName`, `AllowByName`, `FilterList` | `name` | — |
| `FilterByLevel`, `WhitelistLevel` | `name`, `level` | — |
| `print_processor_error` | `processor_error_message`, `processor_error_name_repr` | — |
| `RedactFields`, `RedactByPattern` | every key and value, recursively | masks matching values |
| `SubProcessor` | the whole record (a copy) | whatever its child processors write |

!!! note
    `get_formatted_record` picks `formatted_record` first, then `message`,
    and finally the raw `msg`. Since `formatted_record` is produced by the
    formatters, a formatter has to run before an output handler to get
    formatted output.

## Built-in Processors

### Formatters

| Formatter | Description |
|-----------|-------------|
| [`SimpleFormatter`](#simpleformatter) | Single-line format with timestamp, level and traceback |
| [`JsonFormatter`](#jsonformatter) | Serializes a record as JSON string |

!!! note
    With a custom `fmt`, any field on the record can be used as a placeholder
    (for example `{name}`, `{level_name}`, or a user-supplied field). There is
    no special `extra` field — keyword arguments are stored directly on the
    record — so an unknown placeholder such as `{extra}` raises `KeyError`.

!!! note
    `JsonFormatter` serializes a fixed set of keys (`message`, `name`,
    `created`, `level_name`, `level_no`, `process_id`, `process_name`) plus
    every other record field whose value can be serialized as JSON using the
    configured converter. Internal bookkeeping keys (`level`, `msg`,
    `message`, `exception`, `formatted_record`, `caller_info`, `exc_info`,
    processor error fields, and `path`) are skipped to avoid duplicates. Use
    `exclude_keys=[...]` to omit additional fields from the output; it can also
    suppress fixed fields. Values that fail serialization are skipped, and
    present `None` values are included. Exception payloads contain the
    exception `type` and `value`, a `traceback` boolean, and the rendered
    stack trace as `traceback_text` (`null` when no traceback is available).

### Output Handlers

| Handler | Description |
|---------|-------------|
| [`Stream`](#stream) | Writes to any file-like stream |
| [`FileWriter`](#filewriter) | Writes to a file, supports rotation watching |
| [`AsyncBridge`](#asyncbridge) | Base class for async integrations |

### Composition Handlers

| Handler | Description |
|---------|-------------|
| [`SubProcessor`](#subprocessor) | Runs a nested processor pipeline on a record copy |
| [`FingersCrossed`](#fingerscrossed) | Buffers until a threshold level triggers a flush |
| [`WrapStandardHandler`](#wrapstandardhandler) | Bridges plainlog records to stdlib handlers |

### Filters, Helpers & Utilities

| Processor | Description |
|-----------|-------------|
| `created_datetime` | Helper that fills `record["created_datetime"]` with a UTC `datetime` from `created` when missing |
| `format_message` | Helper that fills ``record["message"]`` from ``msg`` and the record's fields; on Python 3.14+ also interpolates a t-string ``Template`` |
| `print_processor_error` | Prints a record's processor error to stderr |
| `RedactFields(*fields, mask="***REDACTED***")` | Masks exact record keys (case-insensitive, recurses into nested dicts and lists) |
| `RedactByPattern(*patterns, mask="***REDACTED***")` | Masks record keys containing a substring (case-insensitive, recurses into nested dicts and lists) |
| `filter_None` | Drops records whose ``name`` is ``None`` |
| `filter_all` | Drops every record |
| `FilterByName("parent")` | Drops records whose name starts with ``parent`` |
| `AllowByName("parent")` | Keeps only records whose name starts with ``parent`` |
| `FilterByLevel(level_per_module)` | Per-module minimum levels; ``False`` blocks a module |
| `FilterList(blacklist, whitelist=None)` | Name-based deny/allow list processor |
| `WhitelistLevel(whitelist)` | Per-module level allow list |
| `ConsoleRenderer` | Developer-friendly colored line renderer |

All of these are available from ``plainlog.processors``.

!!! note
    `format_message` is a helper, not a required pipeline step: `SimpleFormatter`,
    `JsonFormatter` and `ConsoleRenderer` all render the message themselves.
    Add it explicitly only when an output processor has no formatter in front
    of it, for example `SubProcessor([format_message, Stream()])`.

    On Python 3.14+ `format_msg` and `format_message` also interpolate a
    t-string ``Template`` passed as `msg`. On older versions a non-string
    `msg` is converted with `str()`.

## Usage

### Formatter and Stream

```python
from plainlog import configure_log
from plainlog.processors import JsonFormatter, Stream

configure_log(processors=[JsonFormatter(), Stream()])
```

### FingersCrossed — Buffer Until Error

```python
from plainlog import configure_log
from plainlog.processors import FingersCrossed, SimpleFormatter, Stream

# Buffer up to 100 records, flush everything on ERROR (level 40)
handler = FingersCrossed(
    Stream(),
    action_level=40,
    buffer_size=100,
)
configure_log(processors=[SimpleFormatter(), handler])
```

### AsyncBridge Subclass

```python
import asyncio
from plainlog.processors import AsyncBridge

class MyAsyncBridge(AsyncBridge):
    async def write(self, message):
        # e.g. send to a network sink
        await asyncio.sleep(0)
        print(message)
```

### Redacting Sensitive Fields

`RedactFields` matches exact key names; `RedactByPattern` matches any key
containing a given substring. Both are case-insensitive and recurse through
nested dicts and lists, including dicts inside lists. Matching applies to leaf
values: when a matched key holds a container, the processor descends into it
and masks matching leaves instead of replacing the container. Place them early
in the pipeline, before any formatter, so formatted/serialized output never
contains the raw value. They scrub matching keys anywhere in the record — at
the top level and inside nested containers. Secrets interpolated directly into
the message string (e.g. `log.info(f"password={pw}")`) are not caught.

```python
import sys
from plainlog import configure_log, logger
from plainlog.processors import (
    ConsoleRenderer,
    RedactByPattern,
    Stream,
)

configure_log(
    processors=[
        RedactByPattern("password", "token", "secret", "api_key"),
        ConsoleRenderer(colors=False),
        Stream(sys.stdout),
    ]
)

log = logger.new()
log.info("login attempt", username="alice", password="hunter2")
# -> ... password=***REDACTED*** username=alice
```

## API Reference

### Stream

::: plainlog.processors.Stream

### SubProcessor

::: plainlog.processors.SubProcessor

### WrapStandardHandler

::: plainlog.processors.WrapStandardHandler

### FingersCrossed

::: plainlog.processors.FingersCrossed

### FileWriter

::: plainlog.processors.FileWriter

### AsyncBridge

::: plainlog.processors.AsyncBridge

### SimpleFormatter

::: plainlog.processors.SimpleFormatter

### JsonFormatter

::: plainlog.processors.JsonFormatter

### ConsoleRenderer

::: plainlog.processors.ConsoleRenderer

### FilterList

::: plainlog.processors.FilterList

### WhitelistLevel

::: plainlog.processors.WhitelistLevel

### Helper functions

::: plainlog.processors.RedactFields
::: plainlog.processors.RedactByPattern
::: plainlog.processors.filter_None
::: plainlog.processors.filter_all
::: plainlog.processors.FilterByName
::: plainlog.processors.AllowByName
::: plainlog.processors.FilterByLevel
::: plainlog.processors.created_datetime
::: plainlog.processors.format_message
::: plainlog.processors.print_processor_error
::: plainlog._utils.get_formatted_record
