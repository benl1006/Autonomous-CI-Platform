"""Log parsing for CI job failures.

This module turns raw test/build logs into a fixed schema that later pipeline
steps can consume deterministically.

Pipeline: normalize lines -> detect language -> per-language extractor ->
signature (``error_type | failing_test | message``).

Routing
-------
1. Logs with Python markers (traceback, pytest node ids) use the original
   generic path, so Python/pytest output is unchanged.
2. Otherwise the language chosen by the token rules shared with
   ``log_response._infer_language_and_framework`` is tried first, then the
   remaining extractors in node, go, java, rust order. An extractor only
   "claims" a log when it finds that ecosystem's real failure structure, so a
   log that merely contains a token (for example ``AssertionError`` in a Java
   log) still reaches the right extractor.
3. Unclaimed logs use the generic path (``UnknownError`` when nothing matches).

Naming conventions (error_type / failing_test)
----------------------------------------------
- Python: exception class / pytest node id (``unknown`` when absent).
- Node: JS error class as printed (``TypeError``, ``Error``...); Jest/Vitest
  matcher failures are ``AssertionError``. Test is ``<file> > <describe> >
  <test>`` (Jest's ``›`` becomes ``>``); suite-level failures use the file.
- Go: ``panic`` (``fatal`` for ``fatal error:``), ``TestFailure`` for failed
  tests, ``CompileError``. Test is the function name (subtests ``Test/sub``).
- Java: deepest ``Caused by`` exception (fully qualified), ``TestFailure`` or
  ``CompileError``. Test is ``pkg.Class.method``.
- Rust: ``panic``, compiler code (``E0425``), ``CompileError`` for codeless
  compiler errors, ``TestFailure`` for failures without a panic. Test is the
  test path (``tests::test_sub``).
Compile errors and anything where no test can be identified use ``unknown``
as the test. Messages are whitespace-collapsed and capped at 200 characters.
"""

from __future__ import annotations

import re
from typing import Callable, TypedDict


class ParsedError(TypedDict):
	"""Structured representation of a failure extracted from raw logs."""

	error_type: str
	failing_test: str
	stack_trace_lines: list[str]
	error_signature: str


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
# The lookbehind keeps the search linear on long lines without changing matches.
_PYTEST_NODE_RE = re.compile(r"(?<![\w./\\-])(?P<node>[\w./\\-]+::[\w\[\]\\-]+)")
_UNITTEST_FAIL_RE = re.compile(r"^(?:FAIL|ERROR):\s+(?P<test>\S+)")
_EXCEPTION_LINE_RE = re.compile(
	r"^(?P<etype>[A-Za-z_][\w.]*(?:Error|Exception))(?::\s*(?P<msg>.*))?$"
)


def _normalize_lines(raw_log: str) -> list[str]:
	"""Normalize and clean raw log text into non-empty lines."""
	lines: list[str] = []
	for line in raw_log.splitlines():
		clean = _ANSI_ESCAPE_RE.sub("", line).strip()
		if clean:
			lines.append(clean)
	return lines


def _extract_failing_test(lines: list[str]) -> str:
	"""Extract a likely failing test identifier from pytest/unittest output."""
	for line in lines:
		pytest_match = _PYTEST_NODE_RE.search(line)
		if pytest_match:
			return pytest_match.group("node")

		unittest_match = _UNITTEST_FAIL_RE.match(line)
		if unittest_match:
			return unittest_match.group("test")

	return "unknown"


def _find_traceback_block(lines: list[str]) -> list[str]:
	"""Return traceback section if present; otherwise fallback error-like lines."""
	start_idx = -1
	for i, line in enumerate(lines):
		if line.startswith("Traceback (most recent call last):"):
			start_idx = i
			break

	if start_idx == -1:
		# Fallback: keep lines that likely carry error context.
		return [
			line
			for line in lines
			if any(
				token in line.lower()
				for token in ("error", "exception", "failed", "assert")
			)
		][:20]

	block: list[str] = []
	for line in lines[start_idx:]:
		block.append(line)
		if _EXCEPTION_LINE_RE.match(line):
			break
	return block


def _extract_error_type_and_message(lines: list[str]) -> tuple[str, str]:
	"""Extract exception class and human-readable message from log lines."""
	for line in reversed(lines):
		match = _EXCEPTION_LINE_RE.match(line)
		if match:
			error_type = match.group("etype")
			message = (match.group("msg") or "").strip()
			return error_type, message

	# Fallback for common assertion-only failures.
	for line in reversed(lines):
		if "assertionerror" in line.lower() or line.lower().startswith("assert "):
			return "AssertionError", line

	return "UnknownError", ""


def _build_signature(error_type: str, failing_test: str, message: str) -> str:
	"""Build compact signature text used by the embedding/retrieval pipeline."""
	message_part = message if message else "no message"
	return f"{error_type} | {failing_test} | {message_part}"


# ---------------------------------------------------------------------------
# Shared helpers for the language extractors
# ---------------------------------------------------------------------------

_MAX_LINE_CHARS = 1000
_MAX_STACK_LINES = 20
_MAX_MESSAGE_CHARS = 200
_CI_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z(?:\s+|$)")

Extractor = Callable[[list[str]], "ParsedError | None"]


def _prepare_lines(lines: list[str]) -> list[str]:
	"""Bound line length and drop CI timestamp prefixes for the extractors."""
	prepared: list[str] = []
	for line in lines:
		clean = _CI_TIMESTAMP_RE.sub("", line[:_MAX_LINE_CHARS], count=1)
		if clean:
			prepared.append(clean)
	return prepared


def _make_result(
	error_type: str, failing_test: str, stack: list[str], message: str
) -> ParsedError:
	message = " ".join(message.split())[:_MAX_MESSAGE_CHARS]
	return {
		"error_type": error_type,
		"failing_test": failing_test or "unknown",
		"stack_trace_lines": stack[:_MAX_STACK_LINES],
		"error_signature": _build_signature(error_type, failing_test or "unknown", message),
	}


def _join_message(*parts: str) -> str:
	return "; ".join(part for part in parts if part)


# ---------------------------------------------------------------------------
# Node: Jest / Vitest / raw Node stack traces
# ---------------------------------------------------------------------------

_JS_EXT = r"(?:[cm]?[jt]sx?|vue|svelte)"
_NODE_LOC = r"(?:node:[\w/.-]+|[^\s()]+\." + _JS_EXT + r")(?::\d+){1,2}"
_NODE_FRAME_RE = re.compile(r"^at\s+(?:.+?\s\()?" + _NODE_LOC + r"\)?$")
_NODE_ARROW_FRAME_RE = re.compile(r"^❯\s+[^\s()]+:\d+:\d+$")
_NODE_ERROR_RE = re.compile(
	r"^(?P<etype>[A-Za-z_$][\w$]*(?:Error|Exception))(?:\s*\[[\w-]+\])?:\s*(?P<msg>.*)$"
)
_NODE_MATCHER_RE = re.compile(r"^(?:Error:\s*)?(?P<matcher>expect\(.*?\)(?:\.\w+)+\(.*)$")
_NODE_BOUNDARY_RE = re.compile(
	r"^(?:●|FAIL\b|PASS\b|Test Suites:|Tests:|Test Files\b|Snapshots:|⎯{3,})"
)
_NODE_CODE_FRAME_RE = re.compile(r"^(?:>\s*)?\d+\s*\||^\|")
_NODE_VITEST_FAIL_RE = re.compile(
	r"^FAIL\s+(?:\|[^|]*\|\s+)?(?P<file>[^\s>]+\." + _JS_EXT + r")\s+>\s+(?P<name>.+)$"
)
_NODE_JEST_FAIL_RE = re.compile(
	r"^(?:FAIL|PASS)\s+(?:\S+\s+)?(?P<file>\S+\." + _JS_EXT + r")(?:\s+\([^)]*\))?$"
)
_NODE_BULLET_RE = re.compile(r"^●\s+(?P<title>.+?)\s*$")
_NODE_WEAK_RE = re.compile(
	r"^[×✕✗]\s+(?P<title>.+?)(?:\s+\(?\d+(?:\.\d+)?\s*m?s\)?)?$"
)
_NODE_TEST_FILE_RE = re.compile(
	r"([^\s()]+?\.(?:test|spec)\." + _JS_EXT + r"|[^\s()]*__tests__/[^\s():]+)"
)
_NODE_DETAIL_RE = re.compile(r"^(?:Expected|Received)\b")
_NODE_HEADER_WINDOW = 25
_NODE_FRAME_WINDOW = 80


def _is_node_frame_like(line: str) -> bool:
	return line.startswith("at ") or bool(_NODE_ARROW_FRAME_RE.match(line))


def _find_node_anchor(lines: list[str]) -> tuple[int, str, str, bool] | None:
	"""Find the first failing-test title: (index, test, kind, file_known)."""
	current_file = ""
	weak: tuple[int, str, str, bool] | None = None
	for i, line in enumerate(lines):
		head = line[0]
		if head == "F" or head == "P":
			vitest = _NODE_VITEST_FAIL_RE.match(line)
			if vitest:
				return i, f"{vitest['file']} > {vitest['name']}", "vitest", True
			jest = _NODE_JEST_FAIL_RE.match(line)
			if jest:
				current_file = jest["file"]
		elif head == "●":
			bullet = _NODE_BULLET_RE.match(line)
			if not bullet:
				continue
			title = bullet["title"]
			if title.startswith("Console"):
				continue
			if title.lower().startswith("test suite failed to run"):
				return i, current_file or "unknown", "jest", bool(current_file)
			title = title.replace(" › ", " > ")
			test = f"{current_file} > {title}" if current_file else title
			return i, test, "jest", bool(current_file)
		elif weak is None and head in "×✕✗":
			match = _NODE_WEAK_RE.match(line)
			if match:
				title = match["title"].replace(" › ", " > ")
				test = f"{current_file} > {title}" if current_file else title
				weak = (i, test, "weak", bool(current_file))
	return weak


def _find_node_header(lines: list[str], start: int) -> tuple[int, str, str] | None:
	"""First error-like line before any stack frame: (index, type, message)."""
	for i in range(start, min(len(lines), start + _NODE_HEADER_WINDOW)):
		line = lines[i]
		if _NODE_BOUNDARY_RE.match(line) or _is_node_frame_like(line):
			return None
		matcher = _NODE_MATCHER_RE.match(line)
		if matcher:
			return i, "AssertionError", matcher["matcher"]
		error = _NODE_ERROR_RE.match(line)
		if error:
			return i, error["etype"], error["msg"].strip()
	return None


def _first_plain_line(lines: list[str], start: int) -> tuple[int, str] | None:
	for i in range(start, min(len(lines), start + 6)):
		line = lines[i]
		if _NODE_BOUNDARY_RE.match(line) or _is_node_frame_like(line):
			return None
		if not _NODE_CODE_FRAME_RE.match(line):
			return i, line
	return None


def _collect_node_frames(lines: list[str], start: int) -> list[str]:
	frames: list[str] = []
	for i in range(start, min(len(lines), start + _NODE_FRAME_WINDOW)):
		line = lines[i]
		if _NODE_BOUNDARY_RE.match(line):
			break
		if _is_node_frame_like(line):
			frames.append(line)
	return frames


def _node_expected_received(lines: list[str], start: int) -> list[str]:
	details: list[str] = []
	seen: set[str] = set()
	for i in range(start, min(len(lines), start + 12)):
		line = lines[i]
		if _NODE_BOUNDARY_RE.match(line) or _is_node_frame_like(line):
			break
		kind = line[:8]
		if _NODE_DETAIL_RE.match(line) and kind not in seen:
			seen.add(kind)
			details.append(line)
	return details


def _node_test_from_frames(frames: list[str]) -> str:
	for frame in frames:
		match = _NODE_TEST_FILE_RE.search(frame[:200])
		if match:
			return match.group(1)
	return "unknown"


def _extract_node(lines: list[str]) -> ParsedError | None:
	anchor = _find_node_anchor(lines)
	if anchor:
		idx, test, kind, file_known = anchor
		header = _find_node_header(lines, idx + 1)
		if header is None and (kind == "weak" or not file_known):
			return None
		after = idx + 1
	else:
		idx = next(
			(i for i, line in enumerate(lines) if line.startswith("at ") and _NODE_FRAME_RE.match(line)),
			-1,
		)
		if idx < 0:
			return None
		header = None
		for i in range(idx - 1, max(-1, idx - 9), -1):
			matcher = _NODE_MATCHER_RE.match(lines[i])
			error = _NODE_ERROR_RE.match(lines[i])
			if matcher:
				header = (i, "AssertionError", matcher["matcher"])
			elif error:
				header = (i, error["etype"], error["msg"].strip())
			if header:
				break
		if header is None:
			return None
		test, after = "", header[0] + 1

	if header is None:
		plain = _first_plain_line(lines, after)
		if plain is None:
			return None
		header_idx, error_type, message = plain[0], "Error", plain[1]
		stack_head = [plain[1]]
	else:
		header_idx, error_type, message = header
		stack_head = [lines[header_idx]]
		if error_type == "AssertionError" and _NODE_MATCHER_RE.match(lines[header_idx]):
			details = _node_expected_received(lines, header_idx + 1)
			stack_head.extend(details)
			message = _join_message(message, *details)

	frames = _collect_node_frames(lines, header_idx + 1)
	if not anchor:
		test = _node_test_from_frames(frames)
	return _make_result(error_type, test, stack_head + frames, message)


# ---------------------------------------------------------------------------
# Go: go test
# ---------------------------------------------------------------------------

_GO_FAIL_RE = re.compile(r"^--- FAIL:\s+(?P<name>\S+)")
_GO_PKG_FAIL_RE = re.compile(
	r"^FAIL\s+\S+\s+(?:\(cached\)|\d+(?:\.\d+)?s\b|(?P<broken>\[(?:build|setup) failed\]))"
)
_GO_PANIC_RE = re.compile(
	r"^(?P<kind>panic|fatal error):\s*(?P<msg>.*?)(?:\s+\[recovered(?:, repanicked)?\])?$"
)
_GO_SOURCE_LINE_RE = re.compile(r"^[\w./-]+\.go:\d+:(?:\d+:)?\s*(?P<msg>.*)$")
_GO_COMPILE_RE = re.compile(r"^(?:vet:\s*)?[\w./-]+\.go:\d+:\d+:\s+(?P<msg>.+)$")
_GO_TEST_FUNC_RE = re.compile(r"\.(?P<name>Test\w*)(?:\.func\d+(?:\.\d+)*)?\(")
_GO_RUNNING_RE = re.compile(r"^(?P<name>Test\w*(?:/\S+)?)")
_GO_TESTIFY_ERROR_RE = re.compile(r"^Error:\s+(?P<msg>.+)$")
_GO_TESTIFY_VALUE_RE = re.compile(r"^(?P<key>expected|actual)\s*:\s*(?P<value>.+)$")
_GO_BOUNDARY_PREFIXES = ("--- ", "=== ", "FAIL", "PASS", "ok ", "ok\t", "exit status")
_GO_PANIC_NEAR_FAIL = 5


def _go_test_from_trace(lines: list[str], start: int) -> str:
	for i in range(start, min(len(lines), start + 80)):
		line = lines[i]
		if line.startswith("running tests:") and i + 1 < len(lines):
			running = _GO_RUNNING_RE.match(lines[i + 1])
			if running:
				return running["name"]
		frame = _GO_TEST_FUNC_RE.search(line)
		if frame:
			return frame["name"]
	return "unknown"


def _go_panic_result(
	lines: list[str], fails: list[tuple[int, str]], panic_idx: int
) -> ParsedError:
	match = _GO_PANIC_RE.match(lines[panic_idx])
	error_type = "panic" if match["kind"] == "panic" else "fatal"
	near = [name for idx, name in fails if panic_idx - _GO_PANIC_NEAR_FAIL <= idx < panic_idx]
	test = near[-1] if near else _go_test_from_trace(lines, panic_idx)

	stack = [lines[panic_idx]]
	for line in lines[panic_idx + 1 : panic_idx + _MAX_STACK_LINES]:
		if line.startswith(_GO_BOUNDARY_PREFIXES):
			break
		stack.append(line)
	return _make_result(error_type, test, stack, match["msg"])


def _go_failure_details(lines: list[str], top_idx: int, leaf_idx: int) -> list[str]:
	"""Output lines of one failed test; -v prints them before the `--- FAIL` chain."""
	forward: list[str] = []
	for line in lines[leaf_idx + 1 : leaf_idx + 13]:
		if line.startswith(_GO_BOUNDARY_PREFIXES) or line.startswith("panic:"):
			break
		forward.append(line)
	if any(_GO_SOURCE_LINE_RE.match(line) for line in forward):
		return forward
	backward: list[str] = []
	for line in reversed(lines[max(0, top_idx - 30) : top_idx]):
		if line.startswith(_GO_BOUNDARY_PREFIXES):
			break
		backward.append(line)
	backward.reverse()
	return backward or forward


def _go_failure_result(lines: list[str], fails: list[tuple[int, str]]) -> ParsedError:
	top_idx, name = fails[0]
	idx = top_idx
	for next_idx, next_name in fails[1:]:
		if next_name.startswith(name + "/"):
			idx, name = next_idx, next_name

	details = _go_failure_details(lines, top_idx, idx)
	message = ""
	extra: list[str] = []
	for line in details:
		source = _GO_SOURCE_LINE_RE.match(line)
		if source and not message:
			message = source["msg"].strip()
			continue
		testify = _GO_TESTIFY_ERROR_RE.match(line)
		if testify and not extra:
			extra.append(testify["msg"].rstrip(":"))
			continue
		value = _GO_TESTIFY_VALUE_RE.match(line)
		if value and extra:
			extra.append(f"{value['key']}: {value['value']}")
	message = _join_message(message, *extra)
	return _make_result("TestFailure", name, [lines[idx]] + details[:10], message)


def _go_compile_result(lines: list[str], idx: int) -> ParsedError:
	first = _GO_COMPILE_RE.match(lines[idx])
	stack = [lines[idx - 1]] if idx > 0 and lines[idx - 1].startswith("# ") else []
	for line in lines[idx : idx + _MAX_STACK_LINES]:
		if line.startswith(("# ", "FAIL", "ok ", "ok\t", "exit status")):
			break
		stack.append(line)
	return _make_result("CompileError", "unknown", stack, first["msg"] if first else "")


def _extract_go(lines: list[str]) -> ParsedError | None:
	fails: list[tuple[int, str]] = []
	panic_idx = compile_idx = -1
	pkg_failed = build_failed = pkg_header = False
	for i, line in enumerate(lines):
		head = line[0]
		if head == "-":
			match = _GO_FAIL_RE.match(line)
			if match and len(fails) < 50:
				fails.append((i, match["name"]))
		elif head in "pf":
			if panic_idx < 0 and _GO_PANIC_RE.match(line):
				panic_idx = i
		elif head == "F":
			match = _GO_PKG_FAIL_RE.match(line)
			if match:
				pkg_failed = True
				build_failed = build_failed or bool(match["broken"])
		elif head == "#":
			pkg_header = pkg_header or line.startswith("# ")
		if compile_idx < 0 and ".go:" in line and _GO_COMPILE_RE.match(line):
			compile_idx = i

	if panic_idx >= 0:
		return _go_panic_result(lines, fails, panic_idx)
	if fails:
		return _go_failure_result(lines, fails)
	if compile_idx >= 0 and (build_failed or pkg_header):
		return _go_compile_result(lines, compile_idx)
	if pkg_failed:
		return _make_result("TestFailure", "unknown", [], "")
	return None


# ---------------------------------------------------------------------------
# Java: Maven Surefire / Gradle / JUnit / raw JVM stack traces
# ---------------------------------------------------------------------------

_JAVA_PREFIX_RE = re.compile(r"^\[(?:ERROR|INFO|WARNING|WARN|DEBUG)\]\s*")
_JAVA_EXC_RE = re.compile(
	r"^(?:Exception in thread \"[^\"]*\"\s+)?(?P<caused>Caused by:\s+)?"
	r"(?P<etype>(?:[A-Za-z_$][\w$]*\.)+[A-Z][\w$]*)(?::\s*(?P<msg>.*)|\s+at\s+\S+)?$"
)
_JAVA_EXC_NAME_RE = re.compile(r"(?:Exception|Error|Failure|Throwable)$")
_JAVA_FRAME_RE = re.compile(
	r"^at\s+[\w$.<>/@-]+\((?:[\w$-]+\.(?:java|kt|scala|groovy)(?::\d+)?|Native Method|Unknown Source)\)"
)
_JAVA_FRAME_PARTS_RE = re.compile(
	r"^at\s+(?:[\w$-]+/)*(?P<cls>[\w$.]+)\.(?P<method>[\w$<>]+)\((?P<file>[\w$-]+)\.(?:java|kt|scala|groovy)"
)
_JAVA_MORE_RE = re.compile(r"^\.\.\.\s+\d+\s+(?:more|common frames omitted)")
_JAVA_TEST_FILE_RE = re.compile(r"(?:Tests?|IT|Spec|TestCase)$|^Test")
_JAVA_FAILURE_LINE_RE = re.compile(
	r"^(?P<head>(?!Tests run:)\S.*?)\s+(?:--\s+)?Time elapsed:.*<<<\s+(?:FAILURE|ERROR)!"
)
_JAVA_OLD_METHOD_RE = re.compile(r"^(?P<method>[\w$]+)\((?P<cls>[\w$.]+)\)$")
_JAVA_QUALIFIED_RE = re.compile(r"^(?P<cls>[\w$]+(?:\.[\w$]+)+)\.(?P<method>[\w$\[\]()<>, -]+)$")
_JAVA_RUNNING_RE = re.compile(r"^Running\s+(?P<cls>[\w$]+(?:\.[\w$]+)+)$")
_JAVA_IN_CLASS_RE = re.compile(r"<<<.*-\s+in\s+(?P<cls>[\w$.]+)$")
_JAVA_GRADLE_FAILED_RE = re.compile(r"^(?P<cls>[\w$.]+)\s+>\s+(?P<method>.+?)\s+FAILED$")
_JAVA_SUMMARY_HEAD_RE = re.compile(r"^(?P<section>Failures|Errors):$")
_JAVA_SUMMARY_RE = re.compile(
	r"^(?P<cls>[\w$]+(?:\.[\w$]+)*)\.(?P<method>[\w$]+):\d+(?:\s+(?P<rest>.*))?$"
)
_JAVA_TESTS_RUN_RE = re.compile(r"^Tests run:\s*\d+,\s*Failures:\s*(\d+),\s*Errors:\s*(\d+)")
_JAVA_COMPILE_RES = (
	re.compile(r"^\S+\.(?:java|kt):\[\d+,\d+\]\s+(?P<msg>.+)$"),
	re.compile(r"^\S+\.java:\d+:\s+error:\s+(?P<msg>.+)$"),
	re.compile(r"^e:\s+\S+\.kt:\d+:\d+\s+(?P<msg>.+)$"),
)
_JAVA_SYMBOL_RE = re.compile(r"^(?:symbol|location):")


def _parse_java_exception(line: str, lenient: bool = False) -> tuple[str, str, bool] | None:
	"""Return (class, message, is_cause) for exception-looking lines."""
	match = _JAVA_EXC_RE.match(line)
	if not match:
		return None
	etype = match["etype"]
	is_cause = bool(match["caused"])
	explicit = is_cause or line.startswith("Exception in thread")
	if not (lenient or explicit or _JAVA_EXC_NAME_RE.search(etype)):
		return None
	return etype, (match["msg"] or "").strip(), is_cause


def _java_test_name(head: str, current_class: str) -> str:
	old = _JAVA_OLD_METHOD_RE.match(head)
	if old:
		return f"{old['cls']}.{old['method']}"
	qualified = _JAVA_QUALIFIED_RE.match(head)
	if qualified:
		return f"{qualified['cls']}.{qualified['method']}"
	return f"{current_class}.{head}" if current_class else head


def _find_java_anchor(lines: list[str]) -> tuple[int, str] | None:
	current_class = ""
	for i, line in enumerate(lines):
		running = _JAVA_RUNNING_RE.match(line)
		if running:
			current_class = running["cls"]
			continue
		if "<<<" in line:
			in_class = _JAVA_IN_CLASS_RE.search(line)
			if in_class:
				current_class = in_class["cls"]
			failure = _JAVA_FAILURE_LINE_RE.match(line)
			if failure:
				return i, _java_test_name(failure["head"], current_class)
		elif line.endswith(" FAILED"):
			gradle = _JAVA_GRADLE_FAILED_RE.match(line)
			if gradle:
				method = re.sub(r"\(.*\)$", "", gradle["method"])
				return i, f"{gradle['cls']}.{method}"
	return None


def _find_java_summary(lines: list[str]) -> tuple[str, str, str, str] | None:
	"""Maven '[ERROR] Failures:' entries: (test, section, message, line)."""
	section = ""
	for line in lines:
		head = _JAVA_SUMMARY_HEAD_RE.match(line)
		if head:
			section = head["section"]
			continue
		if section and line.startswith("Tests run:"):
			section = ""
		elif section:
			match = _JAVA_SUMMARY_RE.match(line)
			if match and match["method"] not in ("java", "kt"):
				test = f"{match['cls']}.{match['method']}"
				return test, section, (match["rest"] or "").strip(), line
	return None


def _find_java_exception(lines: list[str], start: int, anchored: bool) -> int:
	end = min(len(lines), start + 8) if anchored else len(lines)
	for i in range(start, end):
		if not _parse_java_exception(lines[i], lenient=anchored):
			continue
		if anchored or lines[i].startswith("Exception in thread"):
			return i
		if any(
			_JAVA_FRAME_RE.match(nxt) or nxt.startswith("Caused by:")
			for nxt in lines[i + 1 : i + 6]
		):
			return i
	return -1


def _java_continuation(lines: list[str], i: int) -> tuple[list[str], int]:
	"""Multi-line messages: non-frame lines between a header and its first frame."""
	for j in range(i + 1, min(len(lines), i + 4)):
		if _JAVA_FRAME_RE.match(lines[j]):
			return lines[i + 1 : j], j
		if lines[j].startswith("Caused by:") or _JAVA_MORE_RE.match(lines[j]):
			break
	return [], i + 1


def _collect_java_chain(lines: list[str], start: int) -> list[tuple[str, str, str, list[str]]]:
	"""Walk an exception plus its `Caused by:` chain: (header, type, message, frames)."""
	chain: list[tuple[str, str, str, list[str]]] = []
	i = start
	while i < len(lines):
		line = lines[i]
		parsed = _parse_java_exception(line, lenient=not chain or line.startswith("Caused by:"))
		if parsed is None or (chain and not parsed[2]):
			break
		extra, nxt = _java_continuation(lines, i)
		frames: list[str] = []
		i = nxt
		while i < len(lines) and (_JAVA_FRAME_RE.match(lines[i]) or _JAVA_MORE_RE.match(lines[i])):
			if not _JAVA_MORE_RE.match(lines[i]):
				frames.append(lines[i])
			i += 1
		chain.append((line, parsed[0], _join_message(parsed[1], *extra), extra + frames))
		if len(chain) >= 12:
			break
	return chain


def _java_stack_lines(chain: list[tuple[str, str, str, list[str]]]) -> list[str]:
	"""Split the stack budget across the chain so the root cause stays visible."""
	if len(chain) > 8:
		chain = chain[:1] + chain[-7:]
	stack: list[str] = []
	for pos, (header, _etype, _msg, frames) in enumerate(chain):
		stack.append(header)
		later = len(chain) - pos - 1
		room = _MAX_STACK_LINES - len(stack) - later
		stack.extend(frames[: max(0, room // (later + 1))])
	return stack


def _java_test_from_frames(chain: list[tuple[str, str, str, list[str]]]) -> str:
	for _header, _etype, _msg, frames in chain:
		for frame in frames:
			match = _JAVA_FRAME_PARTS_RE.match(frame)
			if not match or match["method"].startswith(("lambda$", "access$", "<")):
				continue
			if _JAVA_TEST_FILE_RE.search(match["file"]):
				return f"{match['cls']}.{match['method']}"
	return "unknown"


def _java_compile_result(lines: list[str], idx: int, msg: str) -> ParsedError:
	stack: list[str] = []
	for line in lines[idx : idx + _MAX_STACK_LINES]:
		if line.startswith(("Failed to execute", "BUILD", "-> [Help", "To see the full")):
			break
		stack.append(line)
	extra = [line for line in lines[idx + 1 : idx + 5] if _JAVA_SYMBOL_RE.match(line)]
	return _make_result("CompileError", "unknown", stack, _join_message(msg, *extra))


def _clean_java_lines(lines: list[str]) -> list[str]:
	"""Strip Maven prefixes and join Gradle's bare `Caused by:` with the next line."""
	cleaned: list[str] = []
	skip = False
	for i, line in enumerate(lines):
		if skip:
			skip = False
			continue
		line = _JAVA_PREFIX_RE.sub("", line)
		if line == "Caused by:" and i + 1 < len(lines):
			line = f"Caused by: {lines[i + 1]}"
			skip = True
		cleaned.append(line)
	return cleaned


def _extract_java(lines: list[str]) -> ParsedError | None:
	lines = _clean_java_lines(lines)
	anchor = _find_java_anchor(lines)
	summary = _find_java_summary(lines)
	test = anchor[1] if anchor else (summary[0] if summary else "")

	exc_idx = _find_java_exception(lines, anchor[0] + 1 if anchor else 0, anchor is not None)
	if exc_idx >= 0:
		chain = _collect_java_chain(lines, exc_idx)
		if chain:
			_header, error_type, message, _frames = chain[-1]
			return _make_result(
				error_type,
				test or _java_test_from_frames(chain),
				_java_stack_lines(chain),
				message,
			)

	for i, line in enumerate(lines):
		for pattern in _JAVA_COMPILE_RES:
			match = pattern.match(line)
			if match:
				return _java_compile_result(lines, i, match["msg"])

	if summary:
		_test, section, message, line = summary
		if message.startswith("»"):
			token, _, message = message[1:].strip().partition(" ")
			error_type = f"{token}Exception" if token else "TestFailure"
		else:
			error_type = "AssertionError" if section == "Failures" else "TestFailure"
		return _make_result(error_type, test, [line], message)

	for line in lines:
		run = _JAVA_TESTS_RUN_RE.match(line)
		if run and (int(run[1]) or int(run[2])):
			return _make_result("TestFailure", test, [line], line)
	return None


# ---------------------------------------------------------------------------
# Rust: cargo test / rustc
# ---------------------------------------------------------------------------

_RUST_TEST_FAILED_RE = re.compile(r"^test\s+(?P<name>.+?)\s+\.\.\.\s+FAILED$")
_RUST_TEST_LINE_RE = re.compile(r"^test\s.*\.\.\.")
_RUST_STDOUT_RE = re.compile(r"^---- (?P<name>.+) stdout ----$")
_RUST_PANIC_RE = re.compile(r"^thread '(?P<thread>[^']*)'(?: \(\d+\))? panicked at (?P<rest>.*)$")
_RUST_OLD_PANIC_END_RE = re.compile(r"',\s*\S+:\d+:\d+$")
_RUST_OLD_PANIC_RE = re.compile(r"^'(?P<msg>.*)',\s*(?P<loc>\S+:\d+:\d+)$")
_RUST_DIAG_RE = re.compile(r"^error(?:\[(?P<code>E\d+)\])?: (?P<msg>.+)$")
_RUST_LABEL_RE = re.compile(r"^\|[\s-]*\^[\s^~-]*(?P<label>[^\s^~-].*)$")
_RUST_SHOULD_PANIC_SUFFIX_RE = re.compile(r"\s+-\s+should panic$")
_RUST_FRAME_NAME_RE = re.compile(r"^\d+:\s+(?P<name>.+)$")
_RUST_FRAME_LOC_RE = re.compile(r"^at\s+\S+$")
_RUST_NOISE_ERRORS = (
	"could not compile",
	"aborting due to",
	"test failed",
	"build failed",
	"failed to run custom build",
	"process didn't exit",
)
_RUST_STD_FRAME_PREFIXES = (
	"std::", "core::", "alloc::", "test::", "<std::", "<core::", "<alloc::",
	"rust_begin_unwind", "__rust", "_start", "__libc", "start_thread", "clone",
)
_RUST_DIAG_END_PREFIXES = ("error", "warning", "For more information", "Some errors have")
_RUST_ANONYMOUS_THREADS = ("main", "<unnamed>")
_RUST_MESSAGE_WINDOW = 6


def _rust_is_boundary(line: str) -> bool:
	return (
		line.startswith(("note:", "stack backtrace:", "failures:", "---- ", "running ", "thread '", "test result:"))
		or bool(_RUST_TEST_LINE_RE.match(line))
		or bool(_RUST_FRAME_NAME_RE.match(line))
	)


def _rust_panic_message(lines: list[str], idx: int, rest: str) -> tuple[str, list[str], int]:
	"""Return (message, raw panic/message lines, next index) for a panic line."""
	end = min(len(lines), idx + 1 + _RUST_MESSAGE_WINDOW)
	if rest.startswith("'"):
		# Pre-1.73 layout: panicked at 'message', src/lib.rs:15:9 (may span lines).
		pieces, j = [rest], idx + 1
		while not _RUST_OLD_PANIC_END_RE.search(pieces[-1]) and j < end and not _rust_is_boundary(lines[j]):
			pieces.append(lines[j])
			j += 1
		old = _RUST_OLD_PANIC_RE.match(" ".join(pieces))
		return (old["msg"] if old else " ".join(pieces).lstrip("'")), lines[idx:j], j
	j = idx + 1
	while j < end and not _rust_is_boundary(lines[j]):
		j += 1
	return _join_message(*lines[idx + 1 : j]), lines[idx:j], j


def _rust_backtrace(lines: list[str], start: int) -> list[str]:
	"""Project frames of a `stack backtrace:` block (std/core frames dropped)."""
	if start >= len(lines) or lines[start] != "stack backtrace:":
		return []
	frames: list[list[str]] = []
	for line in lines[start + 1 : start + 80]:
		name = _RUST_FRAME_NAME_RE.match(line)
		if name:
			frames.append([line, name["name"]])
		elif frames and len(frames[-1]) == 2 and _RUST_FRAME_LOC_RE.match(line):
			frames[-1].append(line)
		else:
			break
	kept: list[str] = []
	for frame in frames:
		if frame[1].startswith(_RUST_STD_FRAME_PREFIXES):
			continue
		if len(frame) == 3 and frame[2][3:].startswith("/rustc/"):
			continue
		kept.append(frame[0])
		kept.extend(frame[2:])
	return kept


def _rust_panic_result(
	lines: list[str],
	idx: int,
	stdouts: list[tuple[int, str]],
	failed: list[str],
) -> ParsedError:
	header = _RUST_PANIC_RE.match(lines[idx])
	message, panic_lines, nxt = _rust_panic_message(lines, idx, header["rest"])
	if header["thread"] not in _RUST_ANONYMOUS_THREADS:
		test = header["thread"]
	else:
		before = [name for pos, name in stdouts if pos < idx]
		test = before[-1] if before else (failed[0] if failed else "unknown")
	return _make_result("panic", test, panic_lines + _rust_backtrace(lines, nxt), message)


def _rust_failure_result(
	lines: list[str], stdouts: list[tuple[int, str]], failed: list[str]
) -> ParsedError:
	test = _RUST_SHOULD_PANIC_SUFFIX_RE.sub("", failed[0]) if failed else stdouts[0][1]
	message = ""
	stack = [f"test {failed[0]} ... FAILED"] if failed else []
	for pos, name in stdouts:
		if name == test:
			block = []
			for line in lines[pos : pos + 6]:
				if block and (line.startswith(("failures:", "---- ", "test result:"))):
					break
				block.append(line)
			stack.extend(block)
			message = block[1].removeprefix("note:").strip() if len(block) > 1 else ""
			break
	return _make_result("TestFailure", test, stack, message)


def _rust_compile_result(lines: list[str], idx: int) -> ParsedError:
	match = _RUST_DIAG_RE.match(lines[idx])
	stack = [lines[idx]]
	label = ""
	for line in lines[idx + 1 : idx + _MAX_STACK_LINES]:
		if line.startswith(_RUST_DIAG_END_PREFIXES):
			break
		stack.append(line)
		if not label:
			found = _RUST_LABEL_RE.match(line)
			label = found["label"] if found else ""
	error_type = match["code"] or "CompileError"
	return _make_result(error_type, "unknown", stack, _join_message(match["msg"], label))


def _extract_rust(lines: list[str]) -> ParsedError | None:
	panic_idx = diag_idx = -1
	failed: list[str] = []
	stdouts: list[tuple[int, str]] = []
	for i, line in enumerate(lines):
		head = line[0]
		if head == "t":
			if panic_idx < 0 and line.startswith("thread '") and _RUST_PANIC_RE.match(line):
				panic_idx = i
			elif line.startswith("test ") and len(failed) < 50:
				match = _RUST_TEST_FAILED_RE.match(line)
				if match:
					failed.append(match["name"])
		elif head == "-":
			match = _RUST_STDOUT_RE.match(line)
			if match and len(stdouts) < 50:
				stdouts.append((i, match["name"]))
		elif head == "e" and diag_idx < 0:
			match = _RUST_DIAG_RE.match(line)
			if match and not match["msg"].startswith(_RUST_NOISE_ERRORS):
				next_line = lines[i + 1] if i + 1 < len(lines) else ""
				if match["code"] or next_line.startswith("--> "):
					diag_idx = i

	if panic_idx >= 0:
		return _rust_panic_result(lines, panic_idx, stdouts, failed)
	if failed or stdouts:
		return _rust_failure_result(lines, stdouts, failed)
	if diag_idx >= 0:
		return _rust_compile_result(lines, diag_idx)
	return None


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

# Same tokens and precedence as log_response._infer_language_and_framework.
_TOKEN_RULES = (
	("python", ("traceback", "pytest", "assertionerror", "modulenotfounderror")),
	("node", ("jest", "vitest", "npm err!", "typeerror:")),
	("go", ("--- fail:", "panic:", "go test")),
	("java", ("caused by:", "exception in thread", "mvn test", "gradle")),
	("rust", ("cargo test", "panicked at", "error[e")),
)
_PYTHON_MARKERS = (
	"Traceback (most recent call last)",
	".py::",
	'.py", line ',
	"short test summary info",
)
_EXTRACTORS: dict[str, Extractor] = {
	"node": _extract_node,
	"go": _extract_go,
	"java": _extract_java,
	"rust": _extract_rust,
}
# Cheap whole-log substring gates so unrelated extractors never scan big logs.
_LANGUAGE_GATES: dict[str, tuple[str, ...]] = {
	"node": ("●", "✕", "×", "❯", ".js", ".ts", ".mjs", ".cjs", ".vue", ".svelte", "node:"),
	"go": ("--- FAIL", "panic:", "fatal error:", ".go:", "FAIL\t", "FAIL ", "[build failed]"),
	"java": ("Tests run:", "<<<", "Caused by:", "Exception in thread", ".java", ".kt", "FAILED", "Exception:"),
	"rust": ("panicked at", "... FAILED", "error[E", "--> ", "---- "),
}


def _detect_language(raw_log: str) -> str:
	lowered = raw_log.lower()
	for language, tokens in _TOKEN_RULES:
		if any(token in lowered for token in tokens):
			return language
	return "unknown"


def _parse_with_extractors(raw_log: str, lines: list[str]) -> ParsedError | None:
	"""Try the non-Python extractors; None means use the generic path."""
	if any(marker in raw_log for marker in _PYTHON_MARKERS):
		return None

	preferred = _detect_language(raw_log)
	order = [preferred] if preferred in _EXTRACTORS else []
	order.extend(language for language in _EXTRACTORS if language != preferred)

	prepared: list[str] | None = None
	for language in order:
		if not any(gate in raw_log for gate in _LANGUAGE_GATES[language]):
			continue
		if prepared is None:
			prepared = _prepare_lines(lines)
		try:
			parsed = _EXTRACTORS[language](prepared)
		except Exception:  # extractors are best-effort; the generic path is the safety net
			parsed = None
		if parsed is not None:
			return parsed
	return None


def _empty_result(message: str) -> ParsedError:
	return {
		"error_type": "UnknownError",
		"failing_test": "unknown",
		"stack_trace_lines": [],
		"error_signature": f"UnknownError | unknown | {message}",
	}


def parse_log(raw_log: str) -> ParsedError:
	"""Parse raw CI logs into structured failure metadata.

	The function is intentionally deterministic: same input gives same output.
	"""
	if isinstance(raw_log, (bytes, bytearray)):
		raw_log = bytes(raw_log).decode("utf-8", errors="replace")
	if not isinstance(raw_log, str) or not raw_log.strip():
		return _empty_result("empty log")

	lines = _normalize_lines(raw_log)
	extracted = _parse_with_extractors(raw_log, lines)
	if extracted is not None:
		return extracted

	failing_test = _extract_failing_test(lines)
	stack_trace_lines = _find_traceback_block(lines)
	error_type, message = _extract_error_type_and_message(
		stack_trace_lines if stack_trace_lines else lines
	)
	error_signature = _build_signature(error_type, failing_test, message)

	return {
		"error_type": error_type,
		"failing_test": failing_test,
		"stack_trace_lines": stack_trace_lines,
		"error_signature": error_signature,
	}


def analyze_log(raw_log: str) -> ParsedError:
	"""Alias kept for readability in service-layer call sites."""
	return parse_log(raw_log)
