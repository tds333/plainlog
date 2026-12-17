# /// script
# requires-python = ">=3.14"
# dependencies = [
#     "plainlog>=0.3.0",
# ]
#
# [tool.uv.sources]
# plainlog = { path = "../" }
# ///

import sys
from time import time

from plainlog import configure_log, logger
from plainlog.processors import Stream, format_message
from plainlog.warnings import capture_warnings

try:
    from string import templatelib  # ty:ignore[unresolved-import]
except ImportError:
    print("Python >=3.14 required to use t-strings.")
    sys.exit(1)


capture_warnings(True)

log = logger.new()


def main():
    configure_log(processors=[format_message, Stream()], level="DEBUG")

    name = "My name"
    log = logger.new()
    log.debug(t"hello {name}")


if __name__ == "__main__":
    from plainlog.warnings import capture_warnings

    capture_warnings(True)

    t1 = time()
    main()
    t2 = time()
    duration = t2 - t1
    logger.error("Duration: %f" % duration, timer=True)
