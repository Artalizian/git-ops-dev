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

"""Full engine run of the shipped `commit` pipeline with a scripted agent."""

import json
import os
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("artalized_pipeline")

from artalized_pipeline.deploy import deploy_pack
from artalized_pipeline.node_support import NodeExecutionError
from artalized_pipeline.runner import ScriptedFixture

_PLAN = {
    "groups": [
        {"message": "feat(auth): add login", "files": ["auth.py"]},
        {"message": "docs: describe login", "files": ["guide.md"]},
    ]
}


def _git(workspace: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments], cwd=workspace, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def workspace(e2e_harness, tmp_path, monkeypatch) -> Path:
    """A new repository whose author is known only from the user's own git settings."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[user]\n\tname = Global User\n\temail = global@test.com\n")
    monkeypatch.setenv("HOME", str(home))
    for name in ("GIT_CONFIG_GLOBAL", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    path = e2e_harness.workspace_root
    _git(path, "init", "-b", "main")
    (path / ".git" / "info" / "exclude").write_text(
        ".artalized/\nstate.db*\n*.yaml\nremote.git/\n"
    )
    return path


def _first_commit(workspace: Path) -> None:
    (workspace / "readme.txt").write_text("initial\n")
    _git(workspace, "add", "readme.txt")
    _git(workspace, "commit", "-m", "chore: initial commit")


def _add_local_origin(workspace: Path) -> None:
    _git(workspace, "init", "-q", "--bare", "remote.git")
    _git(workspace, "remote", "add", "origin", str(workspace / "remote.git"))


def _commit_two_changes(e2e_harness, workspace: Path):
    (workspace / "auth.py").write_text("def login(): pass\n")
    (workspace / "guide.md").write_text("# Login\n")
    deploy_pack(Path(os.environ["ARTALIZED_PACK_SOURCE"]).parent, "git-ops", workspace)
    e2e_harness.write_binding("commit", resolve={"commit": "commit"}, profile="scripted")
    return e2e_harness.run(
        "commit",
        workspace / ".artalized/packs-fetched/git-ops/pipelines/commit.yaml",
        scripted_fixture=ScriptedFixture(agent_outputs={"agent_plan": json.dumps(_PLAN)}),
        initial_inputs={"message_wording": ""},
    )


def _subjects(workspace: Path, commits: str) -> list[str]:
    return _git(workspace, "log", "--format=%s", commits).splitlines()


_TWO_COMMITS = ["docs: describe login", "feat(auth): add login"]


def test_the_recorded_plan_becomes_one_commit_per_group(e2e_harness, workspace):
    _first_commit(workspace)
    _git(workspace, "checkout", "-b", "topic")

    result = _commit_two_changes(e2e_harness, workspace)

    result.assert_complete()
    assert _subjects(workspace, "main..topic") == _TWO_COMMITS
    assert _git(workspace, "log", "-1", "--format=%an <%ae>") == "Global User <global@test.com>"
    assert "no remote configured" in result.node_output("summarize")


def test_the_commits_of_a_branch_are_pushed(e2e_harness, workspace):
    _first_commit(workspace)
    _add_local_origin(workspace)
    _git(workspace, "checkout", "-b", "topic")

    result = _commit_two_changes(e2e_harness, workspace)

    result.assert_complete()
    pushed = _git(workspace, "ls-remote", "origin", "refs/heads/topic").split()[0]
    assert pushed == _git(workspace, "rev-parse", "topic")
    assert "pushed to upstream" in result.node_output("summarize")


def test_commits_made_off_the_main_branch_are_not_pushed(e2e_harness, workspace):
    _first_commit(workspace)
    _add_local_origin(workspace)

    result = _commit_two_changes(e2e_harness, workspace)

    result.assert_complete()
    assert _subjects(workspace, "main") == ["chore: initial commit"]
    assert _subjects(workspace, "main..HEAD") == _TWO_COMMITS
    assert _git(workspace, "ls-remote", "origin") == ""
    assert "git switch -c" in result.node_output("summarize")


def test_the_first_commits_of_a_new_repository_are_pushed(e2e_harness, workspace):
    _add_local_origin(workspace)

    result = _commit_two_changes(e2e_harness, workspace)

    result.assert_complete()
    assert _subjects(workspace, "main") == _TWO_COMMITS
    pushed = _git(workspace, "ls-remote", "origin", "refs/heads/main").split()[0]
    assert pushed == _git(workspace, "rev-parse", "main")


def test_an_https_origin_leaves_the_push_to_the_user(e2e_harness, workspace):
    _first_commit(workspace)
    _git(workspace, "remote", "add", "origin", "https://example.invalid/shop.git")
    _git(workspace, "checkout", "-b", "topic")

    result = _commit_two_changes(e2e_harness, workspace)

    result.assert_complete()
    assert _subjects(workspace, "main..topic") == _TWO_COMMITS
    assert "git push -u origin refs/heads/topic" in result.node_output("summarize")


def test_a_broken_check_fails_the_run(e2e_harness, workspace):
    """Never "no changes": the user would think that everything was committed."""
    _first_commit(workspace)
    (workspace / ".git" / "commit.state").mkdir()

    with pytest.raises(NodeExecutionError, match="check_preconditions"):
        _commit_two_changes(e2e_harness, workspace)
