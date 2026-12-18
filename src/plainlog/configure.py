"""Configuration and profile registry for plainlog."""

import sys
from typing import Any, Callable, Dict, Iterable, Optional, Union

from ._base import UniversalProcessorProtocol
from ._logger import logger_core

Processors = Optional[Iterable[UniversalProcessorProtocol]]
ProfileFunction = Callable[..., Processors]


def _default(**kwargs: Any) -> Processors:
    from .processors import SimpleFormatter, Stream

    stream = kwargs.get("stream", sys.stdout)
    fmt = kwargs.get("format")

    return [SimpleFormatter(fmt), Stream(stream)]


def _develop(**kwargs: Any) -> Processors:
    from .processors import (
        ConsoleRenderer,
        Stream,
        print_processor_error,
    )

    colors: bool = kwargs.get("colors", True)
    stream = kwargs.get("stream", sys.stderr)
    processors = [
        ConsoleRenderer(colors=colors),
        Stream(stream=stream),
        print_processor_error,
    ]
    return processors


def _make_fingerscrossed(
    processor: UniversalProcessorProtocol, kwargs: Dict[str, Any]
) -> Any:
    from .processors import FingersCrossed

    return FingersCrossed(
        processor,
        action_level=kwargs.get("action_level"),
        reset=kwargs.get("reset"),
        buffer_size=kwargs.get("buffer_size"),
    )


def _fingerscrossed(**kwargs: Any) -> Processors:
    from .processors import (
        ConsoleRenderer,
        Stream,
        print_processor_error,
    )

    stream = kwargs.get("stream", sys.stderr)
    fingerscrossed = _make_fingerscrossed(Stream(stream), kwargs)

    processors = [
        ConsoleRenderer(colors=True),
        fingerscrossed,
        print_processor_error,
    ]

    return processors


def _cloud(**kwargs: Any) -> Processors:
    return _json(indent=None, **kwargs)


def _json(**kwargs: Any) -> Processors:
    from .processors import JsonFormatter, Stream

    indent = kwargs.get("indent", 2)
    stream = kwargs.get("stream", sys.stderr)

    return [JsonFormatter(indent=indent), Stream(stream=stream)]


def _file(**kwargs: Any) -> Processors:
    from .processors import FileWriter, SimpleFormatter

    filename = kwargs.get("filename", "plainlog.log")
    fmt = kwargs.get("format")
    watch = True

    return [SimpleFormatter(fmt), FileWriter(filename, watch=watch)]


def _fingerscrossed_file(**kwargs: Any) -> Processors:
    from .processors import FileWriter, SimpleFormatter

    filename = kwargs.get("filename", "plainlog.log")
    fmt = kwargs.get("format")

    fingerscrossed = _make_fingerscrossed(FileWriter(filename, watch=True), kwargs)
    return [SimpleFormatter(fmt), fingerscrossed]


def _develop_no_color(**kwargs: Any) -> Processors:
    return _develop(colors=False, **kwargs)


def _empty(**kwargs: Any) -> Processors:
    return ()


def _no_init(**kwargs: Any) -> Processors:
    return None


def _std_handler(profile: ProfileFunction = _default, **kwargs: Any) -> Processors:
    from .std import set_as_root_handler

    set_as_root_handler()
    return profile(**kwargs)


def _std_handler_develop(**kwargs: Any) -> Processors:
    return _std_handler(_develop, **kwargs)


_profiles: Dict[str, ProfileFunction] = {
    "default": _default,
    "develop": _develop,
    "develop_no_color": _develop_no_color,
    "cloud": _cloud,
    "json": _json,
    "file": _file,
    "fingerscrossed": _fingerscrossed,
    "fingerscrossed_file": _fingerscrossed_file,
    "empty": _empty,
    "no_init": _no_init,
    "std_handler_default": _std_handler,
    "std_handler_develop": _std_handler_develop,
}


def add_profile(name: str, function: ProfileFunction) -> bool:
    """Register a new logging profile.

    Args:
        name: Profile name (used as key in ``_profiles``).
        function: Callable with signature ``(**kwargs)`` returning an iterable
            of processors, or ``None`` to leave the pipeline unchanged.

    Returns:
        ``True`` if the profile was added, ``False`` if *name* already exists.
    """
    if name in _profiles:
        return False
    _profiles[name] = function

    return True


def configure_log(
    *,
    processors: Optional[Iterable[UniversalProcessorProtocol]] = None,
    profile: Union[None, str, ProfileFunction] = None,
    level: Optional[Union[str, int]] = None,
    close_before_configure: bool = False,
    **kwargs: Any,
) -> None:
    """Configure the global Core and optionally apply a profile or processor list.

    Keyword-only entry point for configuring processors and level; replaces
    the removed per-logger ``configure()`` method.

    Args:
        profile: Optional profile name or callable. A registered name selects
            a profile from the registry; a callable is called with *kwargs*
            directly. The profile must return an iterable of processors, or
            ``None`` to leave the pipeline unchanged.
        processors: Explicit processors to install. When both *processors* and
            a *profile* are given, the profile's processors are appended.
        level: Minimum log level.
        close_before_configure: Close the currently registered processors
            before installing the new pipeline. Ignored when nothing is being
            installed (for example a profile that returns ``None``).
        **kwargs: Extra arguments forwarded to the profile function.

    Raises:
        ValueError: If *profile* is a string that is not a valid profile name.
    """
    profile_processors: Processors = None
    if profile is not None:
        profile_func: Optional[ProfileFunction]
        if isinstance(profile, str):
            profile_func = _profiles.get(profile)
        else:
            profile_func = profile
        if profile_func is None:
            profile_names = list(_profiles.keys())
            raise ValueError(
                f"Name {profile!r} is not a valid log profile. "
                f"Use one of {profile_names!r}"
            )
        profile_processors = profile_func(**kwargs)

    log_processors: Optional[list[UniversalProcessorProtocol]] = None
    if processors is not None:
        log_processors = [*processors]
        if profile_processors is not None:
            log_processors.extend(profile_processors)
    elif profile_processors is not None:
        log_processors = [*profile_processors]

    if close_before_configure and log_processors is not None:
        logger_core.close()
    logger_core.configure(processors=log_processors, level=level)
