import random
import time
from pathlib import Path

import pytest

from app.services.log_analyzer import parse_log


FIXTURE_ROOT = Path(__file__).parent / "fixtures"
SCHEMA_KEYS = {"error_type", "failing_test", "stack_trace_lines", "error_signature"}


def _log(*lines: str) -> str:
    return "\n".join(lines) + "\n"


# Each case routes through a different path: some omit the tokens that
# log_response uses to pick a language, so the structural fallback is exercised.
LANGUAGE_CASES = [
    pytest.param(
        _log(
            "FAIL src/sum.test.js",
            "  ● sum › adds",
            "    expect(received).toBe(expected) // Object.is equality",
            "    Expected: 3",
            "    Received: 2",
            "      at Object.<anonymous> (src/sum.test.js:5:21)",
        ),
        "AssertionError",
        "src/sum.test.js > sum > adds",
        "Expected: 3; Received: 2",
        id="jest-matcher",
    ),
    pytest.param(
        _log(
            " FAIL  src/sum.test.ts > sum > adds",
            "AssertionError: expected 2 to be 3 // Object.is equality",
            " ❯ src/sum.test.ts:6:21",
        ),
        "AssertionError",
        "src/sum.test.ts > sum > adds",
        "expected 2 to be 3",
        id="vitest-fail-line",
    ),
    pytest.param(
        _log(
            "FAIL tests/a.test.js",
            "  ● Console",
            "    console.log",
            "  ● s › t",
            "    TypeError: nope",
            "      at Object.<anonymous> (tests/a.test.js:3:1)",
        ),
        "TypeError",
        "tests/a.test.js > s > t",
        "nope",
        id="jest-skips-console-block",
    ),
    pytest.param(
        _log(
            "FAIL tests/a.test.js",
            "  ● Test suite failed to run",
            "    Cannot find module '../src/a' from 'tests/a.test.js'",
        ),
        "Error",
        "tests/a.test.js",
        "Cannot find module",
        id="jest-suite-failed-to-run",
    ),
    pytest.param(
        _log(
            "AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:",
            "    at Object.<anonymous> (/app/test/a.test.js:3:8)",
        ),
        "AssertionError",
        "/app/test/a.test.js",
        "Expected values to be strictly equal",
        id="node-assertion-with-python-token",
    ),
    pytest.param(
        _log(
            "--- FAIL: TestDivide (0.00s)",
            "panic: runtime error: integer divide by zero [recovered]",
            "\tpanic: runtime error: integer divide by zero",
            "goroutine 6 [running]:",
            "example.com/calc.Divide(...)",
            "\t/app/calc.go:9",
            "exit status 2",
        ),
        "panic",
        "TestDivide",
        "runtime error: integer divide by zero",
        id="go-panic",
    ),
    pytest.param(
        _log(
            "--- FAIL: TestAdd (0.00s)",
            "    math_test.go:15: ",
            "        \tError:      \tNot equal: ",
            "        \t            \texpected: 3",
            "        \t            \tactual  : 4",
            "FAIL\tgithub.com/acme/calc\t0.004s",
        ),
        "TestFailure",
        "TestAdd",
        "Not equal; expected: 3; actual: 4",
        id="go-testify-assertion",
    ),
    pytest.param(
        _log(
            "=== RUN   TestAdd/neg",
            "    calc_test.go:21: got -6; want -5",
            "--- FAIL: TestAdd (0.00s)",
            "    --- FAIL: TestAdd/neg (0.00s)",
            "FAIL",
        ),
        "TestFailure",
        "TestAdd/neg",
        "got -6; want -5",
        id="go-verbose-subtest",
    ),
    pytest.param(
        _log(
            "panic: runtime error: invalid memory address or nil pointer dereference",
            "goroutine 7 [running]:",
            "example.com/calc.TestSvc(0xc0001a2000)",
            "\t/app/svc_test.go:11 +0x2c",
        ),
        "panic",
        "TestSvc",
        "nil pointer dereference",
        id="go-panic-test-from-trace",
    ),
    pytest.param(
        _log(
            "./main.go:5:2: undefined: foo",
            "FAIL\texample.com/app [build failed]",
        ),
        "CompileError",
        "unknown",
        "undefined: foo",
        id="go-compile-error",
    ),
    pytest.param(
        _log(
            "[ERROR] com.acme.CalcTest.testAdd -- Time elapsed: 0.01 s <<< FAILURE!",
            "org.opentest4j.AssertionFailedError: expected: <5> but was: <6>",
            "\tat com.acme.CalcTest.testAdd(CalcTest.java:15)",
        ),
        "org.opentest4j.AssertionFailedError",
        "com.acme.CalcTest.testAdd",
        "expected: <5> but was: <6>",
        id="maven-new-surefire",
    ),
    pytest.param(
        _log(
            "Running com.acme.CalcTest",
            "testAdd(com.acme.CalcTest)  Time elapsed: 0.01 sec  <<< FAILURE!",
            "java.lang.AssertionError: expected:<5> but was:<6>",
            "\tat com.acme.CalcTest.testAdd(CalcTest.java:15)",
        ),
        "java.lang.AssertionError",
        "com.acme.CalcTest.testAdd",
        "expected:<5> but was:<6>",
        id="maven-old-surefire-assertionerror-token",
    ),
    pytest.param(
        _log(
            'Exception in thread "main" java.lang.IllegalStateException: boom',
            "\tat com.acme.Main.run(Main.java:10)",
            "Caused by: java.io.IOException: disk full",
            "\tat com.acme.Disk.write(Disk.java:3)",
            "\t... 2 more",
        ),
        "java.io.IOException",
        "unknown",
        "disk full",
        id="java-deepest-cause",
    ),
    pytest.param(
        _log(
            "java.lang.NullPointerException: x",
            "\tat com.acme.Service.run(Service.java:10)",
            "\tat com.acme.ServiceTest.shouldRun(ServiceTest.java:22)",
        ),
        "java.lang.NullPointerException",
        "com.acme.ServiceTest.shouldRun",
        "x",
        id="java-test-from-frames",
    ),
    pytest.param(
        _log(
            "OrderServiceTest > placeOrder() FAILED",
            "    java.lang.IllegalArgumentException: bad id",
            "        at app//com.acme.OrderService.place(OrderService.java:9)",
        ),
        "java.lang.IllegalArgumentException",
        "OrderServiceTest.placeOrder",
        "bad id",
        id="gradle-failed-line",
    ),
    pytest.param(
        _log(
            "[ERROR] /src/main/java/com/acme/Calc.java:[12,17] cannot find symbol",
            "[ERROR]   symbol:   variable y",
        ),
        "CompileError",
        "unknown",
        "cannot find symbol; symbol: variable y",
        id="maven-compile-error",
    ),
    pytest.param(
        _log(
            "[ERROR] Failures: ",
            "[ERROR]   CalcTest.testAdd:15 expected: <5> but was: <6>",
            "[ERROR] Tests run: 1, Failures: 1, Errors: 0, Skipped: 0",
        ),
        "AssertionError",
        "CalcTest.testAdd",
        "expected: <5> but was: <6>",
        id="maven-summary-only",
    ),
    pytest.param(
        _log(
            "test tests::test_sub ... FAILED",
            "---- tests::test_sub stdout ----",
            "thread 'tests::test_sub' panicked at src/lib.rs:15:9:",
            "assertion `left == right` failed",
            "  left: 1",
            " right: 2",
            "note: run with `RUST_BACKTRACE=1` environment variable to display a backtrace",
        ),
        "panic",
        "tests::test_sub",
        "assertion `left == right` failed; left: 1; right: 2",
        id="rust-assert-eq-panic",
    ),
    pytest.param(
        _log(
            "thread 'tests::t' panicked at 'assertion failed: x == y', src/lib.rs:15:9",
            "test tests::t ... FAILED",
        ),
        "panic",
        "tests::t",
        "assertion failed: x == y",
        id="rust-old-panic-layout",
    ),
    pytest.param(
        _log(
            "thread 'main' panicked at src/main.rs:4:15:",
            "called `Option::unwrap()` on a `None` value",
            "stack backtrace:",
            "   0: rust_begin_unwind",
            "             at /rustc/abc/library/std/src/panicking.rs:645:5",
            "   1: app::run",
            "             at ./src/main.rs:4:15",
        ),
        "panic",
        "unknown",
        "Option::unwrap()",
        id="rust-main-thread-backtrace",
    ),
    pytest.param(
        _log(
            "error[E0308]: mismatched types",
            " --> src/main.rs:3:18",
            "  |",
            '3 |     let x: i32 = "a";',
            "  |            ---   ^^^ expected `i32`, found `&str`",
        ),
        "E0308",
        "unknown",
        "mismatched types; expected `i32`, found `&str`",
        id="rust-compile-error-code",
    ),
    pytest.param(
        _log(
            "test tests::it_panics - should panic ... FAILED",
            "---- tests::it_panics stdout ----",
            "note: test did not panic as expected",
        ),
        "TestFailure",
        "tests::it_panics",
        "test did not panic as expected",
        id="rust-should-panic",
    ),
]


@pytest.mark.parametrize(
    "raw_log, error_type, failing_test, message_part", LANGUAGE_CASES
)
def test_language_extraction(raw_log, error_type, failing_test, message_part):
    parsed = parse_log(raw_log)

    assert set(parsed) == SCHEMA_KEYS
    assert parsed["error_type"] == error_type
    assert parsed["failing_test"] == failing_test
    assert message_part in parsed["error_signature"]
    assert parsed["error_signature"].startswith(f"{error_type} | {failing_test} | ")
    assert parsed["stack_trace_lines"]


def test_java_stack_keeps_root_cause_when_trace_is_long():
    frames = [f"\tat com.acme.Layer{i}.call(Layer{i}.java:{i})" for i in range(30)]
    raw_log = _log(
        "Exception in thread \"main\" java.lang.RuntimeException: wrapper",
        *frames,
        "Caused by: java.lang.IllegalStateException: root cause here",
        *frames,
    )

    parsed = parse_log(raw_log)

    assert parsed["error_type"] == "java.lang.IllegalStateException"
    assert len(parsed["stack_trace_lines"]) <= 20
    assert "Caused by: java.lang.IllegalStateException: root cause here" in parsed["stack_trace_lines"]


def test_long_messages_and_stacks_are_capped():
    raw_log = _log(
        "FAIL src/a.test.js",
        "  ● big",
        "    Error: " + "x" * 5000,
        *[f"      at fn{i} (src/a.test.js:{i}:1)" for i in range(1, 60)],
    )

    parsed = parse_log(raw_log)

    assert len(parsed["stack_trace_lines"]) == 20
    assert len(parsed["error_signature"].split(" | ", 2)[2]) <= 200


def test_ci_timestamp_prefixes_are_ignored():
    plain = _log("--- FAIL: TestX (0.00s)", "    x_test.go:3: boom", "FAIL")
    stamped = "".join(
        f"2024-06-11T09:14:02.1182345Z {line}\n" for line in plain.splitlines()
    )

    assert parse_log(stamped) == parse_log(plain)


MIXED_CASES = [
    pytest.param(
        _log(
            "Traceback (most recent call last):",
            '  File "a.py", line 1, in <module>',
            "AssertionError: from python",
            "--- FAIL: TestX (0.00s)",
            "panic: from go",
        ),
        "AssertionError",
        id="python-markers-win-over-go",
    ),
    pytest.param(
        _log(
            "FAIL src/a.test.js",
            "  ● s › t",
            "    TypeError: from node",
            "      at Object.<anonymous> (src/a.test.js:3:1)",
            "--- FAIL: TestX (0.00s)",
            "panic: from go",
        ),
        "TypeError",
        id="token-precedence-prefers-node-over-go",
    ),
    pytest.param(
        _log(
            "Run pytest -q",
            "--- FAIL: TestX (0.00s)",
            "    x_test.go:3: boom",
        ),
        "TestFailure",
        id="incidental-python-token-does-not-hide-go",
    ),
]


@pytest.mark.parametrize("raw_log, error_type", MIXED_CASES)
def test_mixed_language_logs_pick_sensible_result(raw_log, error_type):
    assert parse_log(raw_log)["error_type"] == error_type


def test_python_logs_are_unaffected_by_other_language_tokens():
    raw_log = _log(
        "FAILED tests/test_math.py::test_divide - AssertionError: guard missing",
        "panic: not a go log",
        "test a::b ... FAILED",
    )

    parsed = parse_log(raw_log)

    assert parsed["failing_test"] == "tests/test_math.py::test_divide"
    assert parsed["error_type"] == "AssertionError"


def _fixture_inputs() -> list[tuple[str, str]]:
    return [
        (path.parent.name, path.read_text(encoding="utf-8"))
        for path in sorted(FIXTURE_ROOT.glob("*/input.log"))
    ]


@pytest.mark.parametrize("name, raw_log", _fixture_inputs())
def test_fixture_logs_are_deterministic_and_schema_exact(name, raw_log):
    first = parse_log(raw_log)

    assert first == parse_log(raw_log)
    assert set(first) == SCHEMA_KEYS
    assert isinstance(first["stack_trace_lines"], list)
    assert len(first["stack_trace_lines"]) <= 20


def test_truncated_fixture_logs_never_raise():
    for _name, raw_log in _fixture_inputs():
        for cut in range(0, len(raw_log), 7):
            parsed = parse_log(raw_log[:cut])
            assert set(parsed) == SCHEMA_KEYS


def _garbage_inputs() -> list[str]:
    rng = random.Random(1234)
    return [
        "",
        " \n\t\r\n",
        "\x00" * 50,
        "\x1b[31m\x1b[0m",
        "".join(chr(rng.randint(0, 0xFFFF)) for _ in range(20_000)),
        "".join(chr(rng.randint(0, 255)) for _ in range(20_000)),
        "\ud800 lone surrogate \udfff",
        "a" * 300_000,
        "● × ✕ ❯ --- FAIL: panic: Caused by: <<< FAILURE! ... FAILED error[E\n" * 500,
        "thread '' panicked at \n'\n" * 100,
        "at (:1:1)\n" * 100,
    ]


@pytest.mark.parametrize("raw_log", _garbage_inputs())
def test_garbage_input_never_raises(raw_log):
    parsed = parse_log(raw_log)

    assert set(parsed) == SCHEMA_KEYS
    assert parsed == parse_log(raw_log)


def test_large_noisy_log_with_go_panic_at_tail_stays_fast():
    noise = "ok  \texample.com/pkg\t0.01s foo.go:12 test ... ok\n" * 60_000
    raw_log = noise + _log("--- FAIL: TestTail (0.00s)", "panic: tail failure")

    start = time.perf_counter()
    parsed = parse_log(raw_log)
    elapsed = time.perf_counter() - start

    assert parsed["error_type"] == "panic"
    assert parsed["failing_test"] == "TestTail"
    assert elapsed < 3.0
