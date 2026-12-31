"""Pull-request comment text sent back to the orchestrator as ``summary``.

The orchestrator forwards ``summary`` unchanged as the request body of GitHub's
"create issue comment" API, so it must be the JSON object ``{"body": "<markdown>"}``
rather than plain text. Logs are redacted because the comment is visible on the PR.
"""

from __future__ import annotations

import json

from app.services.log_response import create_log_response

_MAX_PATCH_CHARS = 20_000


def github_comment(markdown: str) -> str:
    """Wrap markdown in the JSON body the orchestrator posts to GitHub."""
    return json.dumps({"body": markdown})


def tests_passed(pr_number: int) -> str:
    return github_comment(f"### Automated test generation\n\nGenerated tests passed on PR #{pr_number}.")


def workflow_closed(wfid: int, pr_number: int) -> str:
    return github_comment(f"Workflow {wfid} closed for PR #{pr_number}.")


def tests_still_failing(
    pr_number: int, rounds: int, failure_log: str, patch: str | None, assertion_failed: bool = False
) -> str:
    """Final report: what keeps failing and, if available, a suggested fix.

    ``assertion_failed`` means a test ran and failed an assertion, which points at the
    code under test, so the report stops before the round limit.
    """
    failure = create_log_response(failure_log)
    if assertion_failed:
        headline = (
            f"A generated test for PR #{pr_number} ran and failed an assertion (round {rounds}), "
            "which points at the code under test rather than the test. "
            "No further tests will be generated."
        )
    else:
        headline = (
            f"Generated tests for PR #{pr_number} were still failing after {rounds} rounds, "
            "so no further tests will be generated."
        )
    lines = [
        "### Automated test generation",
        "",
        headline,
        "",
        f"**Failing test:** `{failure['failing_test']}`",
        f"**Error:** `{failure['error_type']}`: {failure['root_cause_message'] or 'no message'}",
    ]
    if failure["stack_trace_lines"]:
        trace = "\n".join(failure["stack_trace_lines"][-8:])
        lines += ["", "<details><summary>Stack trace</summary>", "", "```", trace, "```", "", "</details>"]
    lines += ["", "#### Suggested fix (not applied)", ""]
    if patch:
        lines += ["```diff", patch[:_MAX_PATCH_CHARS].rstrip(), "```"]
    else:
        lines.append("_No patch suggestion could be generated for this failure._")
    return github_comment("\n".join(lines))
