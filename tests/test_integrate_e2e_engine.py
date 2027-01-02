# Copyright 2026 Dennis Logghe
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Engine runs of the shipped ``integrate`` pipeline on throwaway repositories."""

import contextlib
import json
import os
import sqlite3
import subprocess
import threading
from pathlib import Path

import pytest

pytest.importorskip("artalized_pipeline")

from artalized_pipeline.deploy import deploy_pack
from artalized_pipeline.runner import ScriptedFixture

_LIST = ".artalized/integrate.json"
# Fails when any file of the repository says "broken", or when two files both claim a name.
_CHECK = """import pathlib, sys
texts = [p.read_text() for p in pathlib.Path(".").glob("*.txt")]
if any("broken" in text for text in texts):
    sys.exit("a file says broken")
if sum("claims: port" in text for text in texts) > 1:
    sys.exit("two files claim the port")
"""


class Repository:
    """A throwaway repository on ``main`` with branches made from it."""

    def __init__(self, path: Path):
        self.path = path
        identity = {"NAME": "Test User", "EMAIL": "test@test.com"}
        self.env = {
            **os.environ,
            **{
                f"GIT_{role}_{key}": value
                for role in ("AUTHOR", "COMMITTER")
                for key, value in identity.items()
            },
        }
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@test.com")
        (path / ".git" / "info" / "exclude").write_text(".artalized/\nstate.db*\nremote.git/\n")

    def git(self, *arguments: str) -> str:
        completed = subprocess.run(
            ["git", "-C", str(self.path), *arguments],
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
        )
        assert completed.returncode == 0, f"git {arguments}: {completed.stderr}"
        return completed.stdout.strip()

    def commit(self, message: str, files: dict[str, str | None]) -> None:
        for name, content in files.items():
            target = self.path / name
            if content is None:
                self.git("rm", "-q", name)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
            self.git("add", "-f", name)
        self.git("commit", "-q", "-m", message)

    def base(self, files: dict[str, str] | None = None, entries: list[dict] | None = None) -> None:
        listed = (
            entries if entries is not None else [{"name": "unit", "command": "python3 check.py"}]
        )
        contents = {"check.py": _CHECK, "app.txt": "one\ntwo\nthree\n", **(files or {})}
        if listed:
            contents[_LIST] = json.dumps({"tests": listed})
        self.commit("chore: base", contents)

    def branch(self, name: str, files: dict[str, str | None], start: str = "main") -> None:
        self.git("checkout", "-q", "-b", name, start)
        self.commit(f"feat: {name}", files)
        self.git("checkout", "-q", "main")

    def files(self, revision: str) -> list[str]:
        return self.git("ls-tree", "-r", "--name-only", revision).splitlines()


@pytest.fixture
def repository(e2e_harness) -> Repository:
    workspace = e2e_harness.workspace_root
    deploy_pack(Path(os.environ["ARTALIZED_PACK_SOURCE"]).parent, "git-ops", workspace)
    e2e_harness.write_binding("integrate", resolve={"integrate": "integrate"})
    (workspace / ".artalized" / "config.json").write_text("{}")
    e2e_harness.write_model_mapping()
    return Repository(workspace)


def _integrate(e2e_harness, branches: str, answers=None, fixture=None, **inputs):
    pipeline = (
        e2e_harness.workspace_root / ".artalized/packs-fetched/git-ops/pipelines/integrate.yaml"
    )
    values = {"branches": branches, "target_branch": "", "resolve": "off", "check_only": "false"}
    values.update(inputs)
    return e2e_harness.run(
        "integrate",
        pipeline,
        scripted_fixture=fixture,
        hitl_answers=answers,
        initial_inputs=values,
    )


def _output(result, node: str, key: str):
    return result.store.get_variable(
        result.run_id, f"nodes.{result._storage_key(node)}.output", key
    )


def _run_status(result) -> str:
    """The ending a node declared for the run; a run no node ended simply completed."""
    return result.identity_store.get_run(result.run_id)["end_status"] or "completed"


def _run_message(result) -> str:
    """The message a node ended the run with, which a client and the command line display."""
    return result.identity_store.get_run(result.run_id)["end_message"] or ""


def test_a_clean_set_is_merged_and_the_target_fast_forwarded_on_approval(e2e_harness, repository):
    repository.base()
    repository.branch("alpha", {"alpha.txt": "a\n"})
    repository.branch("beta", {"beta.txt": "b\n", "more.txt": "m\n"})

    result = _integrate(e2e_harness, "beta alpha", answers=["approve"])

    result.assert_complete()
    report = str(_output(result, "verify_final", "report"))
    assert "### alpha: merged" in report and "### beta: merged" in report
    assert report.index("### alpha") < report.index("### beta")  # fewer changed files first
    assert {"alpha.txt", "beta.txt", "more.txt"} <= set(repository.files("main"))
    assert repository.git("status", "--porcelain") == ""
    assert repository.git("branch", "--list", "artalized-integrate/*") == ""
    assert len(repository.git("worktree", "list").splitlines()) == 1


def test_a_conflicting_branch_is_set_aside_and_a_later_one_continues(e2e_harness, repository):
    repository.base()
    repository.branch("stale", {"app.txt": "one\nSTALE\nthree\n"})
    repository.branch("on-stale", {"child.txt": "c\n"}, start="stale")
    repository.branch("zeta", {"z1.txt": "z\n", "z2.txt": "z\n", "z3.txt": "z\n"})
    repository.commit("feat: main moved on", {"app.txt": "one\nMAIN\nthree\n"})
    before = repository.git("rev-parse", "main")

    result = _integrate(e2e_harness, "stale,on-stale,zeta", answers=["reject"])

    result.assert_complete()
    report = str(_output(result, "verify_final", "report"))
    assert "### stale: set aside" in report and "### zeta: merged" in report
    assert "it conflicts in app.txt" in report
    assert "it contains stale, which was set aside" in report
    assert "stale: text conflict with main in app.txt" in str(_output(result, "survey", "report"))
    assert repository.git("rev-parse", "main") == before  # rejected


def test_a_clean_merge_that_breaks_a_test_is_set_aside(e2e_harness, repository):
    repository.base()
    repository.branch("first", {"first.txt": "claims: port\n"})
    repository.branch("second", {"second.txt": "claims: port\n"})

    result = _integrate(e2e_harness, "first second", answers=["approve"])

    result.assert_complete()
    report = str(_output(result, "verify_final", "report"))
    assert "### second: set aside" in report and "the merge breaks unit" in report
    assert "two files claim the port" in report
    assert "second.txt" not in repository.files("main")


def test_a_target_that_already_fails_is_reported_and_not_offered(e2e_harness, repository):
    repository.base({"old.txt": "broken\n"})
    repository.branch("alpha", {"alpha.txt": "a\n"})
    before = repository.git("rev-parse", "main")

    result = _integrate(e2e_harness, "alpha")

    assert _run_status(result) == "halted"
    report = str(_output(result, "verify_final", "report"))
    assert "'unit' was failing before the integration" in report
    assert "### alpha: merged" in report
    assert "Not offered for approval: failing on the final result: unit" in report
    assert repository.git("rev-parse", "main") == before
    assert repository.git("branch", "--list", "artalized-integrate/*")


def test_without_a_test_list_or_a_known_test_command_the_run_fails(e2e_harness, repository):
    repository.base(entries=[])
    repository.branch("alpha", {"alpha.txt": "a\n"})

    with pytest.raises(Exception, match="integrate.json"):
        _integrate(e2e_harness, "alpha")

    assert repository.git("branch", "--list", "artalized-integrate/*") == ""


@pytest.mark.parametrize("answer", ["run", "stop"])
def test_a_found_test_command_is_confirmed_before_the_first_merge(e2e_harness, repository, answer):
    repository.base({"Makefile": "test:\n\tpython3 check.py\n"}, entries=[])
    repository.branch("alpha", {"alpha.txt": "a\n"})

    result = _integrate(e2e_harness, "alpha", answers=[answer, "approve"])

    assert "make test" in str(_output(result, "prepare", "commands"))
    assert ("alpha.txt" in repository.files("main")) == (answer == "run")
    assert _run_status(result) == ("completed" if answer == "run" else "halted")


def test_a_branch_that_changes_the_test_list_is_judged_by_the_targets_list(e2e_harness, repository):
    repository.base()
    repository.branch(
        "cheat",
        {
            _LIST: json.dumps({"tests": [{"name": "unit", "command": "true"}]}),
            "cheat.txt": "broken\n",
        },
    )

    result = _integrate(e2e_harness, "cheat")

    result.assert_complete()
    report = str(_output(result, "verify_final", "report"))
    assert "### cheat: set aside" in report and "the merge breaks unit" in report
    assert "It changes the test list" in report


def test_only_entries_for_changed_paths_run_after_a_merge(e2e_harness, repository):
    repository.base(
        entries=[
            {"name": "docs", "command": "true", "paths": ["docs/**"]},
            {"name": "code", "command": "true", "paths": ["src"]},
            {"name": "always", "command": "true"},
        ]
    )
    repository.branch("alpha", {"src/a.py": "a = 1\n"})

    result = _integrate(e2e_harness, "alpha", answers=["reject"])

    report = str(_output(result, "verify_final", "report"))
    assert "Tests after this merge: code: passed, always: passed" in report
    assert "docs: passed, code: passed, always: passed" in report  # the final run runs all


def test_two_runs_without_an_agent_give_the_same_result(e2e_harness, repository):
    repository.base()
    repository.branch("alpha", {"app.txt": "one\nALPHA\nthree\n"})
    repository.branch("beta", {"app.txt": "one\nBETA\nthree\n"})
    repository.branch("gamma", {"gamma.txt": "g\n"})

    runs = []
    for branches in ("alpha beta gamma", "gamma beta alpha"):
        result = _integrate(e2e_harness, branches, answers=["reject"])
        kept = repository.git("branch", "--list", "artalized-integrate/*", "--format=%(refname:short)")
        newest = kept.splitlines()[-1]
        runs.append(
            (
                str(_output(result, "verify_final", "report")).replace(newest, "<branch>"),
                repository.git("rev-parse", f"{newest}^{{tree}}"),
            )
        )

    assert runs[0] == runs[1]


def test_check_only_ends_after_the_report(e2e_harness, repository):
    repository.base()
    repository.branch("alpha", {"alpha.txt": "a\n"})

    result = _integrate(e2e_harness, "alpha", check_only="true")

    result.assert_complete()
    assert "Merge order:\n1. alpha" in str(_output(result, "survey", "report"))
    assert not result.instance_rows("merge_branch")


def test_a_target_that_moved_during_the_run_is_left_alone(e2e_harness, repository):
    repository.base(
        entries=[
            {
                "name": "unit",
                # Commits on main while the final result is being tested.
                "command": "test ! -f b.txt || git -C ../../.. commit -q --allow-empty -m moved",
            }
        ]
    )
    repository.branch("alpha", {"b.txt": "b\n"})

    result = _integrate(e2e_harness, "alpha", answers=["approve"])

    assert _run_status(result) == "halted"
    assert "moved during the run" in str(_output(result, "apply", "message"))
    assert "b.txt" not in repository.files("main")


def test_a_command_that_is_not_found_stops_the_run(e2e_harness, repository):
    repository.base(entries=[{"name": "unit", "command": "no-such-test-tool"}])
    repository.branch("alpha", {"alpha.txt": "a\n"})

    with pytest.raises(Exception, match="command not found in `no-such-test-tool`"):
        _integrate(e2e_harness, "alpha")

    assert repository.git("branch", "--list", "artalized-integrate/*") == ""


def test_a_timeout_is_reported_as_a_timeout(e2e_harness, repository):
    repository.base(entries=[{"name": "slow", "command": "sleep 30", "timeout_seconds": 1}])
    repository.branch("alpha", {"alpha.txt": "a\n"})

    result = _integrate(e2e_harness, "alpha")

    assert _run_status(result) == "halted"
    assert "slow: timeout" in str(_output(result, "verify_final", "report"))


@pytest.mark.parametrize(
    ("files", "command"),
    [
        ({"package.json": '{"scripts": {"test": "jest"}}'}, "npm test"),
        ({"pyproject.toml": "[tool.pytest.ini_options]\n"}, "pytest"),
        ({"pyproject.toml": "[tool.pytest.ini_options]\n", "uv.lock": ""}, "uv run pytest"),
        ({"Cargo.toml": "[package]\n"}, "cargo test"),
        ({"go.mod": "module x\n"}, "go test ./..."),
        ({"pubspec.yaml": "dependencies:\n  flutter:\n"}, "flutter test"),
    ],
)
def test_test_commands_are_found_in_the_standard_files(tmp_path, monkeypatch, files, command):
    repository = Repository(tmp_path)
    repository.commit("chore: base", files)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import integration_tests

    assert [entry["command"] for entry in integration_tests.detected_list("HEAD")] == [command]


class Resolver(ScriptedFixture):
    """An agent that answers with its changes, one set per attempt.

    A string is a file to write whole, None a file to remove.
    """

    def __init__(self, workspace: Path, *changes: dict[str, str | None]):
        super().__init__()
        self.workspace = workspace
        self.changes = list(changes)
        self.calls = 0
        self.briefings: list[str] = []

    def agent_output(self, node_id: str) -> str:
        parent = self.workspace / ".worktrees" / "artalized-integrate"
        worktree = next(path for path in parent.iterdir() if path.is_dir())
        self.briefings.append((parent / f"{worktree.name}-briefing.md").read_text())
        changes = self.changes[min(self.calls, len(self.changes) - 1)]
        self.calls += 1
        answer = {
            "summary": "resolved",
            "edits": [],
            "write": [{"path": p, "content": c} for p, c in changes.items() if c is not None],
            "remove_files": "\n".join(p for p, c in changes.items() if c is None),
        }
        return json.dumps(answer)


def _conflicting(repository: Repository) -> None:
    repository.base()
    repository.branch("alpha", {"app.txt": "one\nALPHA\nthree\n"})
    repository.branch("beta", {"app.txt": "one\nBETA\nthree\n"})


def test_an_agent_resolves_a_conflict_and_its_change_is_shown(e2e_harness, repository):
    _conflicting(repository)
    agent = Resolver(repository.path, {"app.txt": "one\nALPHA BETA\nthree\n"})

    result = _integrate(
        e2e_harness, "alpha beta", answers=["approve"], fixture=agent, resolve="agent"
    )

    result.assert_complete()
    assert agent.calls == 1
    briefing = agent.briefings[0]
    assert "Conflicting files:\n- app.txt" in briefing
    assert "feat: alpha" in briefing and "feat: beta" in briefing
    report = str(_output(result, "verify_final", "report"))
    assert "### beta: merged with help from an agent" in report
    assert "+ALPHA BETA" in report
    assert repository.git("show", "main:app.txt") == "one\nALPHA BETA\nthree"
    assert not list((repository.path / ".worktrees" / "artalized-integrate").glob("*-briefing.md"))


def test_a_rejected_repair_gets_one_more_attempt_that_can_pass(e2e_harness, repository):
    _conflicting(repository)
    agent = Resolver(
        repository.path,
        {"check.py": "", "app.txt": "one\nALPHA BETA\nthree\n"},
        {"app.txt": "one\nALPHA BETA\nthree\n"},
    )

    result = _integrate(
        e2e_harness, "alpha beta", answers=["approve"], fixture=agent, resolve="agent"
    )

    result.assert_complete()
    assert agent.calls == 2
    assert "### beta: merged with help from an agent" in str(
        _output(result, "verify_final", "report")
    )


def test_a_repair_that_fails_twice_sets_the_branch_aside(e2e_harness, repository):
    _conflicting(repository)
    repository.branch("zeta", {"z1.txt": "z\n", "z2.txt": "z\n"})
    agent = Resolver(repository.path, {"other.txt": "x\n"})  # leaves the conflict markers

    result = _integrate(
        e2e_harness, "alpha beta zeta", answers=["approve"], fixture=agent, resolve="agent"
    )

    result.assert_complete()
    assert agent.calls == 2
    report = str(_output(result, "verify_final", "report"))
    assert "### beta: set aside" in report and "conflict markers remain in app.txt" in report
    assert 'The agent wrote: "resolved"' in report
    assert "### zeta: merged" in report
    assert repository.git("show", "main:app.txt") == "one\nALPHA\nthree"


def test_an_agent_repairs_a_clean_merge_that_breaks_a_test(e2e_harness, repository):
    repository.base()
    repository.branch("first", {"first.txt": "claims: port\n"})
    repository.branch("second", {"second.txt": "claims: port\n"})
    agent = Resolver(repository.path, {"second.txt": "claims: another port\n"})

    result = _integrate(
        e2e_harness, "first second", answers=["approve"], fixture=agent, resolve="agent"
    )

    result.assert_complete()
    assert agent.calls == 1
    assert "a file says broken" not in agent.briefings[0]
    assert "two files claim the port" in agent.briefings[0]
    assert repository.git("show", "main:second.txt") == "claims: another port"
    assert repository.git("log", "-1", "--format=%s", "main") == "Merge branch 'second' into main"
    assert repository.git("rev-parse", "main^2") == repository.git("rev-parse", "second")
    report = _report(result)
    assert "two files claim the port" in report
    assert "-claims: port\n+claims: another port" in report


def test_an_agent_that_states_no_change_is_asked_once_and_quoted(e2e_harness, repository):
    _conflicting(repository)

    result, agent = _resolve(e2e_harness, repository, "alpha beta", {})

    assert agent.calls == 1
    section = _report(result).split("### beta: ")[1].split("## ")[0]
    assert section.startswith("set aside")
    assert "the agent declined to repair it: resolved" in section
    assert "Tests after this merge: not merged" in section


def test_added_test_files_are_listed_apart_from_changed_ones(e2e_harness, repository):
    repository.base({"tests/test_old.py": "one\n"})
    repository.branch("alpha", {"tests/test_old.py": "two\n", "tests/test_new.py": "n\n"})

    result = _integrate(e2e_harness, "alpha", answers=["reject"])

    report = _report(result)
    assert "It adds test files: tests/test_new.py\n" in report
    assert "It changes test files: tests/test_old.py\n" in report


def test_a_repair_that_removes_a_test_file_is_refused(e2e_harness, repository):
    repository.base({"tests/test_app.py": "one\n"})
    repository.branch("alpha", {"app.txt": "one\nALPHA\nthree\n"})
    repository.branch("beta", {"app.txt": "one\nBETA\nthree\n", "tests/test_app.py": "two\n"})
    agent = Resolver(repository.path, {"app.txt": "one\nBOTH\nthree\n", "tests/test_app.py": None})

    result = _integrate(
        e2e_harness, "alpha beta", answers=["approve"], fixture=agent, resolve="agent"
    )

    report = str(_output(result, "verify_final", "report"))
    assert "may not change a test file that did not conflict: tests/test_app.py" in report
    assert "tests/test_app.py" in repository.files("main")


def test_a_run_that_cannot_ask_approves_nothing(e2e_harness, repository):
    repository.base()
    repository.branch("alpha", {"alpha.txt": "a\n"})

    result = _integrate(e2e_harness, "alpha", non_interactive="true")

    result.assert_complete()
    assert "### alpha: merged" in str(_output(result, "verify_final", "report"))
    assert "alpha.txt" not in repository.files("main")
    left = repository.git("branch", "--list", "artalized-integrate/*").strip()
    assert left and "alpha.txt" in repository.files(left)
    message = _run_message(result)
    assert "'main' is unchanged" in message
    assert "could not ask for approval" in message
    assert f"left on the branch '{left}'" in message


def test_a_run_that_cannot_ask_and_merges_nothing_names_no_branch(e2e_harness, repository):
    repository.base()
    repository.branch("bad", {"bad.txt": "broken\n"})

    result = _integrate(e2e_harness, "bad", non_interactive="true")

    result.assert_complete()
    assert "Nothing to integrate; 'main' stays as it is." in _report(result)
    assert _run_message(result) == ""
    assert _output(result, "verify_final", "integration_branch") == ""
    assert repository.git("branch", "--list", "artalized-integrate/*") == ""


def test_a_run_that_cannot_ask_stops_without_a_committed_test_list(e2e_harness, repository):
    repository.base({"Makefile": "test:\n\tpython3 check.py\n"}, entries=[])
    repository.branch("alpha", {"alpha.txt": "a\n"})

    with pytest.raises(Exception, match="integrate.json"):
        _integrate(e2e_harness, "alpha", non_interactive="true")


@pytest.mark.parametrize("answer", ["push", "keep_local"])
def test_pushing_is_a_separate_choice(e2e_harness, repository, answer):
    repository.base()
    remote = repository.path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    repository.git("remote", "add", "origin", str(remote))
    repository.git("push", "-q", "origin", "main")
    repository.branch("alpha", {"alpha.txt": "a\n"})

    result = _integrate(e2e_harness, "alpha", answers=["approve", answer])

    result.assert_complete()
    pushed = repository.git("ls-remote", "origin", "main").split()[0]
    assert (pushed == repository.git("rev-parse", "main")) == (answer == "push")


@contextlib.contextmanager
def _answering(e2e_harness, answer):
    """Answer each prompt with ``answer(prompt)``, so a test can act between two prompts."""
    database = e2e_harness.workspace_root / "state.db"
    stop = threading.Event()

    def serve():
        seen = set()
        while not stop.wait(0.1):
            with contextlib.closing(sqlite3.connect(database)) as connection:
                try:
                    rows = connection.execute(
                        "SELECT id, content FROM hitl_items WHERE status = 'pending'"
                    ).fetchall()
                except sqlite3.OperationalError:
                    continue
                for identifier, content in rows:
                    if identifier not in seen:
                        seen.add(identifier)
                        connection.execute(
                            "UPDATE hitl_items SET status = 'resolved', response = ? WHERE id = ?",
                            (answer(content), identifier),
                        )
                        connection.commit()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=5)


def _report(result) -> str:
    return str(_output(result, "verify_final", "report"))


def _resolve(e2e_harness, repository, branches: str, *changes, answers=("approve",)):
    agent = Resolver(repository.path, *changes)
    result = _integrate(
        e2e_harness, branches, answers=list(answers), fixture=agent, resolve="agent"
    )
    return result, agent


def test_the_agent_has_no_tool_that_writes():
    pipeline = Path(__file__).resolve().parents[1] / "pipelines/integrate.yaml"

    assert "tools: [Read, Grep, Glob]" in pipeline.read_text()


def test_an_edit_replaces_a_conflict_block(e2e_harness, repository):
    _conflicting(repository)

    class Editor(ScriptedFixture):
        def agent_output(self, node_id: str) -> str:
            parent = repository.path / ".worktrees" / "artalized-integrate"
            app = next(path for path in parent.iterdir() if path.is_dir()) / "app.txt"
            block = app.read_text()[len("one\n") : -len("three\n")]
            edit = {"path": "app.txt", "old": block, "new": "BOTH { }\n"}
            answer = {"summary": "resolved", "edits": [edit], "write": [], "remove_files": ""}
            return json.dumps(answer)

    result = _integrate(
        e2e_harness, "alpha beta", answers=["approve"], fixture=Editor(), resolve="agent"
    )

    result.assert_complete()
    assert repository.git("show", "main:app.txt") == "one\nBOTH { }\nthree"


@pytest.mark.parametrize("kind", ["binary", "modify-delete"])
def test_a_conflict_without_markers_is_set_aside(e2e_harness, repository, kind):
    repository.base({"data.bin": "\0base\n", "doomed.txt": "keep\n"})
    if kind == "binary":
        files = ("data.bin", "\0alpha\n", "\0beta\n")
    else:
        files = ("doomed.txt", None, "changed\n")
    repository.branch("alpha", {files[0]: files[1]})
    repository.branch("beta", {files[0]: files[2]})

    result, agent = _resolve(e2e_harness, repository, "alpha beta", {})

    assert agent.calls == 0
    report = _report(result)
    assert "### beta: set aside" in report and "carries no conflict markers" in report


def test_a_resolution_that_drops_the_whole_branch_is_refused(e2e_harness, repository):
    _conflicting(repository)

    result, _ = _resolve(e2e_harness, repository, "alpha beta", {"app.txt": "one\nALPHA\nthree\n"})

    report = _report(result)
    assert "### beta: set aside" in report
    assert "drops everything the branch changes" in report


def test_a_one_sided_resolution_is_tested_and_named(e2e_harness, repository):
    repository.base(entries=[{"name": "app", "command": "true", "paths": ["app.txt"]}])
    repository.branch("alpha", {"app.txt": "one\nALPHA\nthree\n"})
    repository.branch("beta", {"app.txt": "one\nBETA\nthree\n", "b.txt": "b\n"})

    result, _ = _resolve(e2e_harness, repository, "alpha beta", {"app.txt": "one\nALPHA\nthree\n"})

    section = _report(result).split("### beta: ")[1].split("## ")[0]
    assert "Tests after this merge: app: passed" in section
    assert "app.txt is as it was before the merge" in section


@pytest.mark.parametrize(
    ("command_files", "command", "redefined"),
    [
        ({"Makefile": "check:\n\tpython3 check.py\n"}, "make check", "Makefile"),
        ({"ci/run.sh": "python3 check.py\n"}, "sh ci/run.sh", "ci/run.sh"),
        (
            {"package.json": '{"scripts": {"t": "sh tool.sh"}}\n', "tool.sh": "true\n"},
            "python3 check.py",
            "tool.sh",
        ),
    ],
)
def test_the_agent_cannot_redefine_what_a_test_runs(
    e2e_harness, repository, command_files, command, redefined
):
    repository.base(command_files, entries=[{"name": "unit", "command": command}])
    # Both sides change the file, without conflict, so it is one that a side changed.
    content = command_files[redefined]
    repository.branch("alpha", {"app.txt": "one\nALPHA\nthree\n"})
    repository.branch("beta", {"app.txt": "one\nBETA\nthree\n", redefined: content + "# beta\n"})

    result, agent = _resolve(
        e2e_harness,
        repository,
        "alpha beta",
        {"app.txt": "one\nALPHA BETA\nthree\n", redefined: "true\n"},
    )

    assert agent.calls == 2
    report = _report(result)
    assert "### beta: set aside" in report
    assert f"defines what the tests run: {redefined}" in report
    assert f"It changes files that define what the tests run: {redefined}" in report


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("\n", "was emptied"),
        ("def test_base():\n    pass\ndef test_alpha():\n    pass\n", "lost from"),
        (
            (
                "import pytest\n@pytest.mark.skip\ndef test_alpha():\n    pass\n"
                "def test_beta():\n    pass\ndef test_base():\n    pass\n"
            ),
            "disabled in",
        ),
    ],
)
def test_a_conflicting_test_file_keeps_the_tests_of_both_sides(
    e2e_harness, repository, content, reason
):
    base = "def test_base():\n    pass\n"
    repository.base({"tests/test_app.py": base})
    for side in ("alpha", "beta"):
        repository.branch(side, {"tests/test_app.py": f"{base}def test_{side}():\n    pass\n"})

    result, _ = _resolve(e2e_harness, repository, "alpha beta", {"tests/test_app.py": content})

    report = _report(result)
    assert "### beta: set aside" in report and reason in report
    assert "It changes test files: tests/test_app.py" in report


def test_a_repaired_test_file_is_marked_in_the_report(e2e_harness, repository):
    base = "def test_base():\n    pass\n"
    repository.base({"tests/test_app.py": base})
    for side in ("alpha", "beta"):
        repository.branch(side, {"tests/test_app.py": f"{base}def test_{side}():\n    pass\n"})
    kept = f"{base}def test_alpha():\n    pass\ndef test_beta():\n    pass\n"

    result, _ = _resolve(e2e_harness, repository, "alpha beta", {"tests/test_app.py": kept})

    section = _report(result).split("### beta: ")[1].split("## ")[0]
    assert section.startswith("merged with help from an agent")
    assert (
        "In tests/test_app.py only recognized test names were checked, "
        "and their assertions are not compared: read this diff.\n```diff"
    ) in section


def test_a_repair_of_unrecognized_tests_is_not_called_kept_by_name(e2e_harness, repository):
    def java(*methods: str) -> str:
        body = "".join(f"    void {method}() {{}}\n" for method in methods)
        return f"class AppTest {{\n{body}}}\n"

    repository.base({"src/AppTest.java": java("base")})
    for side in ("alpha", "beta"):
        repository.branch(side, {"src/AppTest.java": java("base", side)})
    dropping = {"src/AppTest.java": java("base2", "alpha")}

    result, _ = _resolve(e2e_harness, repository, "alpha beta", dropping)

    section = _report(result).split("### beta: ")[1].split("## ")[0]
    assert section.startswith("merged with help from an agent")
    assert "recognized test names were checked" not in section
    assert (
        "In src/AppTest.java no test names were recognized, "
        "so neither the tests nor their assertions were compared: read this diff.\n```diff"
    ) in section


def test_a_dropped_test_in_an_unrecognized_form_is_not_called_kept(e2e_harness, repository):
    base = 'it("base", () => {});\n'
    each = 'test.each([1])("beta %i", () => {});\n'
    alpha = 'it("alpha", () => {});\n'
    repository.base({"a.test.js": base})
    repository.branch("alpha", {"a.test.js": base + alpha})
    # The second file keeps the branch in the result when the agent drops its test.
    repository.branch("beta", {"a.test.js": base + each, "beta.txt": "beta\n"})

    result, _ = _resolve(e2e_harness, repository, "alpha beta", {"a.test.js": base + alpha})

    section = _report(result).split("### beta: ")[1].split("## ")[0]
    assert section.startswith("merged with help from an agent")
    assert "-test.each" in section
    assert "kept by name" not in section
    assert (
        "In a.test.js only recognized test names were checked, "
        "and their assertions are not compared: read this diff.\n```diff"
    ) in section


@pytest.mark.parametrize(
    ("setting", "value"), [("diff.external", "/bin/echo"), ("color.ui", "always")]
)
def test_the_users_diff_settings_do_not_hide_a_repaired_test_file(
    e2e_harness, repository, setting, value
):
    base = "def test_base():\n    pass\n"
    repository.base({"tests/test_app.py": base})
    for side in ("alpha", "beta"):
        repository.branch(side, {"tests/test_app.py": f"{base}def test_{side}():\n    pass\n"})
    kept = f"{base}def test_alpha():\n    pass\ndef test_beta():\n    pass\n"
    repository.git("config", setting, value)

    result, _ = _resolve(e2e_harness, repository, "alpha beta", {"tests/test_app.py": kept})

    section = _report(result).split("### beta: ")[1].split("## ")[0]
    assert section.startswith("merged with help from an agent")
    assert (
        "In tests/test_app.py only recognized test names were checked, "
        "and their assertions are not compared: read this diff.\n```diff\ndiff --git "
    ) in section


def test_a_path_outside_the_worktree_is_not_written(e2e_harness, repository):
    _conflicting(repository)

    result, _ = _resolve(e2e_harness, repository, "alpha beta", {"../../../stolen.txt": "x\n"})

    assert not (repository.path / "stolen.txt").exists()
    assert "is not a plain file of the integration worktree" in _report(result)


def test_what_a_set_aside_branch_built_does_not_serve_a_later_one(e2e_harness, repository):
    repository.base(
        {".gitignore": "build/\n"},
        entries=[
            {
                "name": "unit",
                "command": "if test -f gen.txt; then mkdir -p build; touch build/gen; fi; "
                "python3 check.py && { ! test -f needs-gen.txt || test -f build/gen; }",
            }
        ],
    )
    repository.branch("alpha", {"gen.txt": "broken\n"})
    repository.branch("beta", {"needs-gen.txt": "n\n", "b1": "1\n", "b2": "2\n"})

    result = _integrate(e2e_harness, "alpha beta")

    report = _report(result)
    assert "### alpha: set aside" in report and "### beta: set aside" in report


def test_the_final_run_happens_in_a_fresh_worktree(e2e_harness, repository):
    repository.base(
        {".gitignore": "seen\n"},
        entries=[{"name": "once", "command": "test ! -f seen && touch seen", "paths": ["a.txt"]}],
    )
    repository.branch("alpha", {"a.txt": "a\n"})

    result = _integrate(e2e_harness, "alpha", answers=["reject"])

    # The baseline run left the ignored file behind; only a new worktree is without it.
    assert "## Tests on the final result\nonce: passed" in _report(result)


def test_an_ignored_file_of_the_user_stops_the_run_before_anything_is_merged(
    e2e_harness, repository
):
    repository.base({".gitignore": ".env\n"})
    repository.branch("alpha", {".env": "from the branch\n"})
    (repository.path / ".env").write_text("secret\n")

    with pytest.raises(Exception, match="Script node 'survey' .* holds files that git does not"):
        _integrate(e2e_harness, "alpha", answers=["approve"])

    assert (repository.path / ".env").read_text() == "secret\n"
    assert repository.git("branch", "--list", "artalized-integrate/*") == ""
    assert len(repository.git("worktree", "list").splitlines()) == 1


def test_apply_does_not_overwrite_an_ignored_file_of_the_user(e2e_harness, repository):
    repository.base({".gitignore": ".env\n"})
    repository.branch("alpha", {".env": "from the branch\n"})
    before = repository.git("rev-parse", "main")

    def approve(_prompt):
        (repository.path / ".env").write_text("secret\n")
        return "approve"

    refusal = pytest.raises(Exception, match="Script node 'apply' .* holds files that git does not")
    with refusal, _answering(e2e_harness, approve):
        _integrate(e2e_harness, "alpha")

    assert (repository.path / ".env").read_text() == "secret\n"
    assert repository.git("rev-parse", "main") == before


@pytest.mark.parametrize("meanwhile", ["checkout", "commit"])
def test_an_integration_branch_in_use_is_not_deleted(e2e_harness, repository, meanwhile):
    repository.base()
    repository.branch("alpha", {"alpha.txt": "a\n"})
    other = repository.path.parent / "other"

    def approve(_prompt):
        branch = repository.git("branch", "--list", "artalized-integrate/*", "--format=%(refname:short)")
        repository.git("worktree", "add", "-q", str(other), branch)
        if meanwhile == "commit":
            subprocess.run(
                ["git", "-C", str(other), "commit", "-q", "--allow-empty", "-m", "more"],
                env=repository.env,
                check=True,
            )
            repository.git("worktree", "remove", str(other))
        return "approve"

    with _answering(e2e_harness, approve):
        result = _integrate(e2e_harness, "alpha")

    result.assert_complete()
    assert repository.git("branch", "--list", "artalized-integrate/*")
    assert "was kept" in str(_output(result, "apply", "message"))


def test_only_the_approved_commit_is_pushed(e2e_harness, repository):
    repository.base()
    remote = repository.path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    repository.git("remote", "add", "origin", str(remote))
    repository.git("push", "-q", "origin", "main")
    repository.branch("alpha", {"alpha.txt": "a\n"})

    def answer(prompt):
        if "Push" not in prompt:
            return "approve"
        # Committed on the target while the question is open.
        repository.commit("wip: not approved", {"later.txt": "l\n"})
        return "push"

    with _answering(e2e_harness, answer):
        result = _integrate(e2e_harness, "alpha")

    result.assert_complete()
    pushed = repository.git("ls-remote", "origin", "main").split()[0]
    assert pushed == repository.git("rev-parse", "main~1")


def test_the_push_question_names_what_stays_behind(tmp_path, monkeypatch):
    repository = Repository(tmp_path)
    repository.commit("chore: base", {"a": "1\n"})
    repository.git("update-ref", "refs/remotes/origin/main", "HEAD")
    repository.commit("feat: approved", {"b": "2\n"})
    approved = repository.git("rev-parse", "HEAD")
    repository.commit("wip: later", {"c": "3\n"})
    pack = Path(__file__).resolve().parents[1]
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(pack / "scripts"))
    monkeypatch.syspath_prepend(str(pack / "nodes" / "integrate" / "scripts"))
    import push_gate

    prompt = push_gate._prompt("main", approved)

    pushed, kept = prompt.split("Not pushed, committed on 'main' after the approval:")
    assert "1 commits will be pushed" in pushed and "feat: approved" in pushed
    assert "wip: later" in kept and "wip: later" not in pushed


def test_a_rejection_says_what_is_unchanged_and_what_is_left(tmp_path, monkeypatch, capsys):
    repository = Repository(tmp_path)
    repository.base()
    pack = Path(__file__).resolve().parents[1]
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(pack / "scripts"))
    monkeypatch.syspath_prepend(str(pack / "nodes" / "integrate" / "scripts"))
    import approve
    import integration

    integration.save_state(
        {"key": "run", "target": "main", "integration_branch": "kept/branch", "report": "r"}
    )
    (tmp_path / "input.json").write_text('{"state": "run"}')
    monkeypatch.setenv("ARTALIZED_INPUT_FILE", str(tmp_path / "input.json"))
    monkeypatch.setenv("ARTALIZED_OUTPUT_FILE", str(tmp_path / "output.json"))
    monkeypatch.setattr(integration, "ask", lambda prompt, choices: "reject")

    approve.main()

    output = capsys.readouterr().out
    assert "'main' is unchanged" in output and "'kept/branch'" in output


def test_a_failed_run_removes_its_worktree(e2e_harness, repository):
    repository.base(entries=[{"name": "unit", "command": "! test -f a.txt || no-such-test-tool"}])
    repository.branch("alpha", {"a.txt": "a\n"})

    with pytest.raises(Exception, match="command not found"):
        _integrate(e2e_harness, "alpha")

    assert len(repository.git("worktree", "list").splitlines()) == 1
    kept = repository.git("branch", "--list", "artalized-integrate/*", "--format=%(refname:short)")
    # The untested merge is not left on the branch.
    assert repository.git("rev-parse", kept) == repository.git("rev-parse", "main")


def test_a_new_run_removes_what_a_cancelled_run_left(e2e_harness, repository):
    repository.base()
    repository.branch("alpha", {"alpha.txt": "a\n"})
    stale = repository.path / ".worktrees" / "artalized-integrate" / "0198a000-cancelled"
    repository.git("worktree", "add", "-q", "--detach", str(stale))
    # A run keeps its state under its key; that is how a new run knows the worktree as a run's.
    state = repository.path / ".git" / "artalized-integrate" / "0198a000-cancelled"
    state.mkdir(parents=True)
    (state / "state.json").write_text('{"key": "0198a000-cancelled"}')

    result = _integrate(e2e_harness, "alpha", answers=["reject"])

    result.assert_complete()
    assert len(repository.git("worktree", "list").splitlines()) == 1


def test_a_continued_run_finds_the_state_of_the_run_it_continues(tmp_path, monkeypatch):
    repository = Repository(tmp_path)
    repository.base()
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import integration

    monkeypatch.setenv("ARTALIZED_RUN_ID", "first-run")
    integration.save_state({"key": integration.run_key(), "target": "main"})
    monkeypatch.setenv("ARTALIZED_RUN_ID", "continued-run")

    assert integration.load_state({"state": "first-run"})["target"] == "main"


def test_every_script_after_the_survey_takes_its_state_key():
    pipeline = Path(__file__).resolve().parents[1] / "pipelines/integrate.yaml"

    scripts = pipeline.read_text().count("      type: script\n")

    assert pipeline.read_text().count('state: "${nodes.survey.state}"') == scripts - 1


def test_two_runs_whose_ids_start_alike_have_their_own_worktrees(tmp_path, monkeypatch):
    repository = Repository(tmp_path)
    repository.base()
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import integration

    first = integration.add_worktree("0198a1b2-one", "first", "main")

    assert integration.add_worktree("0198a1b2-two", "second", "main") != first
