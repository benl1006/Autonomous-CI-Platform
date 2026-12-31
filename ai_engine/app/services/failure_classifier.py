"""Tell a test that caught a problem from a test that could not run properly.

A generated test that runs and fails an assertion is the platform doing its job:
it points at the code under test, so regenerating the test would only risk hiding
the bug. A test that never got to its assertions (bad import, syntax error, wrong
command, build failure) says nothing about the code and is worth regenerating.

The check is deliberately conservative. Anything that is not clearly an assertion
failure keeps the old behaviour (generate another test).
"""

from __future__ import annotations

from app.services.log_analyzer import parse_log

# Parsed error types (see log_analyzer's naming conventions) that mean "the test ran
# and an assertion did not hold". Java reports fully qualified names, so only the
# last dotted segment is compared.
_ASSERTION_TYPES = frozenset(
    {"AssertionError", "AssertionFailedError", "ComparisonFailure", "TestFailure"}
)

# Signs that the test never reached its assertions. They win over an assertion-looking
# line, which can appear incidentally (for example in echoed source code).
_UNRUNNABLE_MARKERS = (
    "ModuleNotFoundError",
    "ImportError",
    "SyntaxError",
    "IndentationError",
    "error collecting",
    "no tests ran",
    "collected 0 items",
    "command not found",
    "executable file not found",
    "Cannot find module",
    "[build failed]",
    "[setup failed]",
    "cannot find symbol",
    "error[E",
)


def is_assertion_failure(failure_log: str) -> bool:
    """True when a correctly running test failed an assertion (the code is the likely culprit)."""
    if not failure_log or any(marker in failure_log for marker in _UNRUNNABLE_MARKERS):
        return False
    error_type = parse_log(failure_log)["error_type"]
    return error_type.rsplit(".", 1)[-1] in _ASSERTION_TYPES
