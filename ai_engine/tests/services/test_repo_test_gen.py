import json
import subprocess
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services.repo_test_gen import (
    _checkout_repository,
    _package_problem,
    generate_initial_test,
)


def test_checkout_repository_uses_requested_commit(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", str(source)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(source), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(source), "config", "user.name", "Test"], check=True)

    first_file = source / "value.txt"
    first_file.write_text("first\n")
    subprocess.run(["git", "-C", str(source), "add", "."], check=True)
    subprocess.run(["git", "-C", str(source), "commit", "-m", "first"], check=True, capture_output=True)
    first_sha = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()

    first_file.write_text("second\n")
    subprocess.run(["git", "-C", str(source), "commit", "-am", "second"], check=True, capture_output=True)

    with _checkout_repository(str(source), first_sha) as checkout:
        checked_out_sha = subprocess.check_output(
            ["git", "-C", str(checkout), "rev-parse", "HEAD"],
            text=True,
        ).strip()
        assert checked_out_sha == first_sha
        assert (checkout / "value.txt").read_text() == "first\n"


def test_checkout_repository_rejects_invalid_sha():
    with pytest.raises(RuntimeError, match="valid commit SHA"):
        with _checkout_repository("https://example.com/repo.git", "not-a-sha"):
            pass

def _make_repo(tmp_path):
    source = tmp_path / "source"
    (source / "tests").mkdir(parents=True)
    (source / "app.py").write_text("def add(a, b):\n    return a + b\n")
    (source / "tests" / "test_app.py").write_text("from app import add\n")
    subprocess.run(["git", "init", str(source)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(source), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(source), "config", "user.name", "T"], check=True)
    subprocess.run(["git", "-C", str(source), "add", "."], check=True)
    subprocess.run(["git", "-C", str(source), "commit", "-m", "init"], check=True, capture_output=True)
    sha = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    return str(source), sha


def _answer(test_name="tests/test_new.py", **overrides):
    answer = {
        "test_name": test_name,
        "test_cmd": ["pytest", test_name],
        "test_code": "def test_new():\n    assert True\n",
    }
    answer.update(overrides)
    return json.dumps(answer)


@pytest.fixture
def fake_gemini(monkeypatch):
    """Replace the Gemini client; `answers` are returned in order and prompts recorded."""
    monkeypatch.setattr(settings, "gemini_api_key", "test-key")
    state = SimpleNamespace(answers=[], prompts=[])

    class FakeClient:
        def __init__(self, api_key):
            self.models = SimpleNamespace(generate_content=self.generate_content)

        def generate_content(self, model, contents):
            state.prompts.append(contents)
            return SimpleNamespace(text=state.answers.pop(0))

    monkeypatch.setattr("app.services.repo_test_gen.genai.Client", FakeClient)
    return state


def test_generate_initial_test_accepts_fenced_json_and_reads_changed_files_first(tmp_path, fake_gemini):
    repo, sha = _make_repo(tmp_path)
    fake_gemini.answers = ["```json\n" + _answer() + "\n```"]

    package = generate_initial_test(repo, sha, {"number": 1}, priority_paths=["tests/test_app.py"])

    assert package["test_name"] == "tests/test_new.py"
    assert package["test_cmd"] == ["pytest", "tests/test_new.py"]
    prompt = fake_gemini.prompts[0]
    assert prompt.index("--- tests/test_app.py ---") < prompt.index("--- app.py ---")


def test_generate_initial_test_retries_once_with_the_rejection_reason(tmp_path, fake_gemini):
    repo, sha = _make_repo(tmp_path)
    # tests/generated/ does not exist in this repository and the orchestrator cannot create it.
    fake_gemini.answers = [_answer("tests/generated/test_x.py"), _answer("tests/test_new.py")]

    package = generate_initial_test(repo, sha, {"number": 1})

    assert package["test_name"] == "tests/test_new.py"
    assert len(fake_gemini.prompts) == 2
    assert "does not exist in the repository" in fake_gemini.prompts[1]


def test_generate_initial_test_gives_up_after_two_invalid_answers(tmp_path, fake_gemini):
    repo, sha = _make_repo(tmp_path)
    fake_gemini.answers = ["not json at all", _answer("../evil.py")]

    with pytest.raises(RuntimeError, match="invalid initial test package"):
        generate_initial_test(repo, sha, {"number": 1})

    assert len(fake_gemini.prompts) == 2


@pytest.mark.parametrize(
    "test_name",
    ["../evil.py", "/abs/test_x.py", "tests/../../x.py", ".git/hooks/x.py", "tests/notes.txt",
     "tests/test_app.py", "missing_dir/test_x.py", "tests\\test_x.py"],
)
def test_package_problem_rejects_unsafe_or_uninsertable_paths(test_name):
    result = json.loads(_answer(test_name))

    assert _package_problem(result, {"tests/test_app.py"}, {"", "tests"}) is not None


@pytest.mark.parametrize("test_name", ["tests/test_new.py", "test_root.py", "tests/new_test.go"])
def test_package_problem_accepts_new_files_in_existing_dirs_in_any_language(test_name):
    assert _package_problem(json.loads(_answer(test_name)), {"tests/test_app.py"}, {"", "tests"}) is None


def test_checkout_errors_from_the_caller_are_not_reported_as_clone_failures(tmp_path):
    repo, sha = _make_repo(tmp_path)

    with pytest.raises(OSError, match="caller bug"):
        with _checkout_repository(repo, sha):
            raise OSError("caller bug")


def test_failed_clone_reports_git_stderr(tmp_path):
    with pytest.raises(RuntimeError, match="Failed to clone the PR commit.*"):
        with _checkout_repository(str(tmp_path / "does-not-exist"), "abc1234"):
            pass
