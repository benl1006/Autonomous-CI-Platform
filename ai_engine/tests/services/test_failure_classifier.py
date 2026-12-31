from pathlib import Path

import pytest

from app.services.failure_classifier import is_assertion_failure

FIXTURES = Path(__file__).parent / "fixtures"

PYTEST_ASSERTION = """\
=================================== FAILURES ===================================
__________________________________ test_add ____________________________________

    def test_add():
>       assert add(1, 2) == 4
E       assert 3 == 4

tests/generated/test_pr.py:5: AssertionError
=========================== short test summary info ============================
FAILED tests/generated/test_pr.py::test_add - assert 3 == 4
"""

PYTEST_COLLECTION_ERROR = """\
_____________________ ERROR collecting tests/generated/test_pr.py ______________
ImportError while importing test module '/app/tests/generated/test_pr.py'.
E   ModuleNotFoundError: No module named 'app.missing'
=========================== short test summary info ============================
ERROR tests/generated/test_pr.py
"""


@pytest.mark.parametrize(
    "fixture",
    ["go_test_subtest_failure", "java_maven_junit5_failure", "node_jest_assertion_failure", "python_traceback"],
)
def test_assertion_failures_in_real_logs_point_at_the_code(fixture):
    assert is_assertion_failure((FIXTURES / fixture / "input.log").read_text())


@pytest.mark.parametrize(
    "fixture",
    ["go_build_failure", "go_test_panic", "rust_cargo_compile_error", "node_runtime_reference_error"],
)
def test_crashes_and_build_errors_in_real_logs_are_not_assertion_failures(fixture):
    assert not is_assertion_failure((FIXTURES / fixture / "input.log").read_text())


def test_pytest_assertion_is_an_assertion_failure():
    assert is_assertion_failure(PYTEST_ASSERTION)


@pytest.mark.parametrize(
    "log",
    [
        PYTEST_COLLECTION_ERROR,
        "no tests ran in 0.01s\nERROR: file or directory not found: tests/generated/test_pr.py",
        "",
        "exit status 1",
        # A test that cannot import never reaches its assertions, even if the log mentions one.
        PYTEST_ASSERTION + PYTEST_COLLECTION_ERROR,
    ],
    ids=["collection-error", "nothing-collected", "empty", "no-evidence", "unrunnable-beats-assertion"],
)
def test_a_test_that_could_not_run_is_not_an_assertion_failure(log):
    assert not is_assertion_failure(log)
