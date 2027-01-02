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
"""The `integrate` node scripts that read the branches and move the target, run directly.

Each script is spawned as the engine spawns it, with its inputs in the file the engine names,
against a throwaway repository. No Artalized checkout is involved.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

PACK_ROOT = Path(__file__).resolve().parents[1]
MINE = "my own settings\n"
IN_THE_WAY = (
    "integrate: {directory} holds files that git does not track there, and the run would "
    "overwrite or delete them, because the run writes a file in the same place: {named}. Move "
    "them out of that directory, then run again. Nothing was changed"
)
_ALLOW_FILE_CLONES = ("-c", "protocol.file.allow=always")
_IDENTITY = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid")


def git(directory: Path, *arguments: str) -> str:
    """Return what one git command prints in *directory*, failing loudly."""
    completed = subprocess.run(
        ["git", "-C", str(directory), *arguments], capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0, f"git {arguments}: {completed.stderr}"
    return completed.stdout.strip()


def commit(directory: Path, message: str, files: dict[str, str]) -> None:
    for name, content in files.items():
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(content)
        git(directory, "add", "--force", name)
    git(directory, *_IDENTITY, "commit", "--quiet", "--message", message)


def branch(repository: Path, name: str, files: dict[str, str]) -> None:
    """Make *name* from `main` with one commit, and leave the checkout on `main`."""
    git(repository, "checkout", "--quiet", "-b", name, "main")
    commit(repository, f"feat: {name}", files)
    git(repository, "checkout", "--quiet", "main")


def ignore(directory: Path, pattern: str) -> None:
    exclude = Path(git(directory, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a", encoding="utf-8") as handle:
        handle.write(f"{pattern}\n")


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    """A repository on `main`, with the folders of an Artalized workspace ignored."""
    path = tmp_path / "workspace"
    path.mkdir()
    git(path, "init", "--quiet", "--initial-branch=main")
    ignore(path, ".artalized/")
    ignore(path, ".worktrees/")
    commit(path, "chore: base", {"app.txt": "one\n"})
    return path


def run_node(
    name: str, repository: Path, payload: dict[str, Any]
) -> tuple[subprocess.CompletedProcess, dict[str, Any]]:
    """Spawn one node script of `integrate` and return its result and its typed outputs."""
    scratch = repository.parent / "node"
    scratch.mkdir(exist_ok=True)
    input_file, output_file = scratch / "input.json", scratch / "output.json"
    input_file.write_text(json.dumps(payload))
    output_file.unlink(missing_ok=True)
    completed = subprocess.run(
        [sys.executable, str(PACK_ROOT / "nodes" / "integrate" / "scripts" / f"{name}.py")],
        cwd=str(repository),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "ARTALIZED_INPUT_FILE": str(input_file),
            "ARTALIZED_OUTPUT_FILE": str(output_file),
            "ARTALIZED_RUN_ID": "run-1",
        },
    )
    outputs = json.loads(output_file.read_text()) if output_file.is_file() else {}
    return completed, outputs


def survey(repository: Path, branches: str, **inputs: str) -> subprocess.CompletedProcess:
    payload = {"branches": branches, "target_branch": "", "resolve": "off", "check_only": "false"}
    completed, _ = run_node("survey", repository, {**payload, **inputs})
    return completed


def state_of(repository: Path) -> dict[str, Any]:
    return json.loads((repository / ".git" / "artalized-integrate" / "run-1" / "state.json").read_text())


def approve(repository: Path, result: str) -> subprocess.CompletedProcess:
    """Run the last step as after an approval, with the commit *result* as the tested result."""
    state = state_of(repository)
    state["integration_head"] = git(repository, "rev-parse", result)
    state["integration_branch"] = "artalized-integrate/result"
    (repository / ".git" / "artalized-integrate" / "run-1" / "state.json").write_text(json.dumps(state))
    completed, _ = run_node("apply", repository, {"state": "run-1", "decision": "approve"})
    return completed


def in_the_way_of_merging(name: str, directory: Path, named: str) -> str:
    """Return what the first step says about files in the way of merging the branch *name*."""
    refusal = IN_THE_WAY.format(directory=directory, named=named).removeprefix("integrate: ")
    return f"integrate: merging '{name}' would write over files of yours. {refusal}"


def said(completed: subprocess.CompletedProcess) -> str:
    return " ".join(completed.stderr.split())


# --- a tag with the name of a branch -----------------------------------------


def test_a_tag_named_like_a_branch_does_not_take_its_place(repository: Path) -> None:
    branch(repository, "alpha", {"alpha.txt": "alpha\n"})
    branch(repository, "beta", {"beta.txt": "beta\n"})
    git(repository, "tag", "alpha", "refs/heads/beta")

    completed = survey(repository, "alpha")

    assert completed.returncode == 0, completed.stderr
    surveyed = state_of(repository)["branches"]["alpha"]
    assert surveyed["sha"] == git(repository, "rev-parse", "refs/heads/alpha")
    assert surveyed["files"] == ["alpha.txt"]


def test_the_name_git_gives_such_a_branch_is_understood(repository: Path) -> None:
    branch(repository, "alpha", {"alpha.txt": "alpha\n"})
    git(repository, "tag", "alpha", "main")
    git(repository, "tag", "main", "refs/heads/alpha")

    completed = survey(repository, "heads/alpha alpha", target_branch="heads/main")

    assert completed.returncode == 0, completed.stderr
    state = state_of(repository)
    assert state["target"] == "main"
    assert state["target_sha"] == git(repository, "rev-parse", "refs/heads/main")
    assert state["order"] == ["alpha"]
    assert "1. alpha (" in completed.stdout


def test_a_commit_or_a_branch_of_origin_is_still_taken_by_its_name(repository: Path) -> None:
    branch(repository, "alpha", {"alpha.txt": "alpha\n"})
    git(repository, "tag", "v1", "refs/heads/alpha")
    branch(repository, "beta", {"beta.txt": "beta\n"})
    branch(repository, "gamma", {"gamma.txt": "gamma\n"})
    beta, gamma = (git(repository, "rev-parse", name) for name in ("beta", "gamma"))
    git(repository, "update-ref", "refs/remotes/origin/beta", beta)
    git(repository, "branch", "--quiet", "-D", "beta", "gamma")

    completed = survey(repository, f"v1 origin/beta {gamma}")

    assert completed.returncode == 0, completed.stderr
    surveyed = state_of(repository)["branches"]
    assert surveyed["v1"]["sha"] == git(repository, "rev-parse", "v1")
    assert surveyed["origin/beta"]["sha"] == beta
    assert surveyed[gamma]["sha"] == gamma


# --- files in the way of the fast-forward ------------------------------------


@pytest.mark.parametrize(
    ("tracked", "pattern", "mine", "named"),
    [
        ("local.cfg", "local.cfg", "local.cfg", "local.cfg"),
        ("cache/index.txt", "cache", "cache", "cache"),
        ("cache", "cache/", "cache/mine.bin", "cache/mine.bin"),
    ],
    ids=["file", "file-where-a-folder-has-to-be", "folder-where-a-file-has-to-be"],
)
@pytest.mark.parametrize("linked", [False, True], ids=["checkout", "linked-worktree"])
def test_the_first_step_stops_over_a_file_that_the_last_step_could_not_write_over(
    repository: Path, tmp_path: Path, tracked: str, pattern: str, mine: str, named: str, linked: bool
) -> None:
    branch(repository, "alpha", {tracked: "tracked\n"})
    directory = repository
    if linked:
        directory = tmp_path / "linked"
        git(repository, "checkout", "--quiet", "-b", "parking")
        git(repository, "worktree", "add", "--quiet", str(directory), "main")
    ignore(directory, pattern)
    (directory / mine).parent.mkdir(parents=True, exist_ok=True)
    (directory / mine).write_text(MINE)

    completed = survey(repository, "alpha")

    assert completed.returncode == 1, completed.stdout
    assert in_the_way_of_merging("alpha", directory, named) in said(completed)
    assert (directory / mine).read_text() == MINE
    assert not (repository / ".git" / "artalized-integrate").exists()


def test_a_report_only_run_and_a_target_that_is_open_nowhere_are_not_stopped(
    repository: Path,
) -> None:
    branch(repository, "alpha", {"local.cfg": "tracked\n"})
    ignore(repository, "local.cfg")
    (repository / "local.cfg").write_text(MINE)

    assert survey(repository, "alpha", check_only="true").returncode == 0
    git(repository, "checkout", "--quiet", "-b", "parking")
    assert survey(repository, "alpha").returncode == 0
    assert (repository / "local.cfg").read_text() == MINE


def test_ignored_files_that_no_branch_has_a_file_in_the_place_of_do_not_stop_the_run(
    repository: Path,
) -> None:
    branch(repository, "alpha", {"src/app.py": "tracked\n"})
    ignore(repository, "*.log")
    (repository / "debug.log").write_text(MINE)
    (repository / ".artalized").mkdir()
    (repository / ".artalized" / "config.json").write_text("{}")

    completed = survey(repository, "alpha")

    assert completed.returncode == 0, completed.stderr
    assert approve(repository, "refs/heads/alpha").returncode == 0
    assert git(repository, "rev-parse", "HEAD") == git(repository, "rev-parse", "refs/heads/alpha")
    assert (repository / "debug.log").read_text() == MINE


def add_submodule(repository: Path, tmp_path: Path, inner: bool) -> str:
    """Commit a submodule `libs/sub` on `main` and return the path of an own file in it."""
    sources = [tmp_path / "source", tmp_path / "inner-source"]
    for source in sources:
        source.mkdir()
        git(source, "init", "--quiet")
        commit(source, "chore: inside", {"inside.txt": "tracked\n"})
    if inner:
        git(sources[0], *_ALLOW_FILE_CLONES, "submodule", "--quiet", "add", str(sources[1]), "inner")
        git(sources[0], *_IDENTITY, "commit", "--quiet", "--message", "chore: inner")
    git(repository, *_ALLOW_FILE_CLONES, "submodule", "--quiet", "add", str(sources[0]), "libs/sub")
    git(repository, *_IDENTITY, "commit", "--quiet", "--message", "chore: add a submodule")
    git(repository, *_ALLOW_FILE_CLONES, "submodule", "--quiet", "update", "--init", "--recursive")
    return "libs/sub/inner/own.txt" if inner else "libs/sub/own.txt"


def replace_the_submodule(repository: Path, taken: str) -> None:
    """Make a branch `alpha` that has a file *taken* where `main` has the submodule."""
    git(repository, "checkout", "--quiet", "-b", "alpha")
    git(repository, "rm", "--quiet", "--cached", "libs/sub")
    git(repository, "rm", "--quiet", "--force", ".gitmodules")
    git(repository, "update-index", "--add", "--cacheinfo", f"100644,{_blob(repository)},{taken}")
    git(repository, *_IDENTITY, "commit", "--quiet", "--message", "feat: a file for the submodule")
    git(repository, "checkout", "--quiet", "--force", "main")


def _blob(repository: Path) -> str:
    return git(repository, "rev-parse", "HEAD:app.txt")


@pytest.mark.parametrize("taken", ["libs/sub", "libs"])
@pytest.mark.parametrize("inner", [False, True], ids=["submodule", "submodule-in-a-submodule"])
def test_an_own_file_in_a_submodule_that_a_file_replaces_stops_the_run_at_its_start(
    repository: Path, tmp_path: Path, taken: str, inner: bool
) -> None:
    own = add_submodule(repository, tmp_path, inner)
    replace_the_submodule(repository, taken)
    (repository / own).write_text(MINE)

    completed = survey(repository, "alpha")

    assert completed.returncode == 1, completed.stdout
    assert in_the_way_of_merging("alpha", repository, own) in said(completed)
    assert (repository / own).read_text() == MINE


@pytest.mark.parametrize("taken", ["libs/sub", "libs"])
def test_the_fast_forward_keeps_an_own_file_that_came_into_a_submodule_during_the_run(
    repository: Path, tmp_path: Path, taken: str
) -> None:
    own = add_submodule(repository, tmp_path, inner=False)
    replace_the_submodule(repository, taken)
    assert survey(repository, "alpha").returncode == 0
    (repository / own).write_text(MINE)
    before = git(repository, "rev-parse", "refs/heads/main")

    completed = approve(repository, "refs/heads/alpha")

    assert completed.returncode == 1, completed.stdout
    assert IN_THE_WAY.format(directory=repository, named=own) in said(completed)
    assert (repository / own).read_text() == MINE
    assert git(repository, "rev-parse", "refs/heads/main") == before
    assert git(repository, "status", "--porcelain", "--untracked-files=no") == ""


def test_a_clean_submodule_that_a_file_replaces_is_still_fast_forwarded(
    repository: Path, tmp_path: Path
) -> None:
    add_submodule(repository, tmp_path, inner=False)
    replace_the_submodule(repository, "libs/sub")
    assert survey(repository, "alpha").returncode == 0

    completed = approve(repository, "refs/heads/alpha")

    assert completed.returncode == 0, completed.stderr
    assert git(repository, "rev-parse", "refs/heads/main") == git(
        repository, "rev-parse", "refs/heads/alpha"
    )
    assert (repository / "libs" / "sub").read_text() == "one\n"


def stop_tracking_conf(repository: Path) -> None:
    """Stop tracking `conf` on `main`, keep the file in the checkout with the user's own content."""
    git(repository, "rm", "--quiet", "--cached", "conf")
    git(repository, *_IDENTITY, "commit", "--quiet", "--message", "chore: stop tracking conf")
    ignore(repository, "conf")
    (repository / "conf").write_text(MINE)


def test_a_file_that_the_target_stopped_tracking_is_left_alone(repository: Path) -> None:
    commit(repository, "chore: track conf", {"conf": "tracked\n"})
    branch(repository, "alpha", {"alpha.txt": "alpha\n"})
    stop_tracking_conf(repository)

    completed = survey(repository, "alpha")

    assert completed.returncode == 0, completed.stderr
    git(repository, "checkout", "--quiet", "-b", "merged", "main")
    git(repository, *_IDENTITY, "merge", "--quiet", "--no-ff", "--no-edit", "alpha")
    git(repository, "checkout", "--quiet", "main")
    assert approve(repository, "refs/heads/merged").returncode == 0
    assert git(repository, "rev-parse", "HEAD") == git(repository, "rev-parse", "merged")
    assert (repository / "conf").read_text() == MINE


def test_a_branch_that_changed_a_file_the_target_stopped_tracking_stops_the_run(
    repository: Path,
) -> None:
    commit(repository, "chore: track conf", {"conf": "tracked\n"})
    branch(repository, "other", {"other.txt": "other\n"})
    branch(repository, "alpha", {"conf": "changed\n"})
    stop_tracking_conf(repository)

    completed = survey(repository, "other alpha")

    assert completed.returncode == 1, completed.stdout
    assert in_the_way_of_merging("alpha", repository, "conf") in said(completed)
    assert (repository / "conf").read_text() == MINE


@pytest.mark.parametrize("changed", [False, True], ids=["conf-untouched", "conf-changed"])
def test_a_conflict_elsewhere_counts_only_the_files_that_the_merge_writes(
    repository: Path, changed: bool
) -> None:
    commit(repository, "chore: track conf", {"conf": "tracked\n"})
    branch(repository, "alpha", {"app.txt": "alpha\n", **({"conf": "changed\n"} if changed else {})})
    commit(repository, "feat: the same line", {"app.txt": "main\n"})
    stop_tracking_conf(repository)

    completed = survey(repository, "alpha")

    assert completed.returncode == int(changed), completed.stderr
    assert changed or state_of(repository)["branches"]["alpha"]["collisions"] == {"main": ["app.txt"]}
    assert (in_the_way_of_merging("alpha", repository, "conf") in said(completed)) is changed
    assert (repository / "conf").read_text() == MINE


# --- the folder of the run's worktrees -----------------------------------------


def _worktrees(repository: Path) -> Path:
    return repository / ".worktrees" / "artalized-integrate"


def test_a_new_run_leaves_what_no_run_made_in_the_folder_of_its_worktrees(repository: Path) -> None:
    branch(repository, "alpha", {"alpha.txt": "a\n"})
    folder = _worktrees(repository)
    (folder / "notes").mkdir(parents=True)
    (folder / "notes" / "todo.txt").write_text(MINE)
    (folder / "plan.txt").write_text(MINE)
    (folder / "notes-briefing.md").write_text(MINE)
    git(repository, "worktree", "add", "--quiet", "-b", "mine", str(folder / "mine"))
    (folder / "mine" / "wip.txt").write_text(MINE)

    completed = survey(repository, "alpha", check_only="true")

    assert completed.returncode == 0, completed.stderr
    kept = ("notes/todo.txt", "plan.txt", "notes-briefing.md", "mine/wip.txt")
    assert [(folder / name).read_text() for name in kept] == [MINE] * 4
    assert f"{folder / 'mine'} " in git(repository, "worktree", "list")
    assert git(repository, "-C", str(folder / "mine"), "branch", "--show-current") == "mine"


def test_a_new_run_removes_the_worktree_and_the_briefing_of_an_earlier_run(repository: Path) -> None:
    branch(repository, "alpha", {"alpha.txt": "a\n"})
    folder = _worktrees(repository)
    earlier = repository / ".git" / "artalized-integrate" / "run-0"
    earlier.mkdir(parents=True)
    (earlier / "state.json").write_text(json.dumps({"key": "run-0"}))
    git(repository, "worktree", "add", "--quiet", "--detach", str(folder / "run-0"))
    (folder / "run-0-briefing.md").write_text("a conflict\n")

    completed = survey(repository, "alpha", check_only="true")

    assert completed.returncode == 0, completed.stderr
    assert not (folder / "run-0").exists()
    assert not (folder / "run-0-briefing.md").exists()
    assert len(git(repository, "worktree", "list").splitlines()) == 1


# --- the push command that the last step prints ----------------------------------


def test_the_printed_push_command_works_when_a_tag_has_the_name_of_the_target(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = tmp_path / "remote.git"
    url = "https://example.invalid/shop.git"
    git(tmp_path, "init", "--quiet", "--bare", str(remote))
    git(repository, "remote", "add", "origin", url)
    # As in the sandbox, where the engine rewrites the origin to its own helper.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "url.artalized::origin.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", url)
    branch(repository, "alpha", {"alpha.txt": "a\n"})
    git(repository, "tag", "main")
    assert survey(repository, "alpha").returncode == 0

    completed = approve(repository, "refs/heads/alpha")

    assert completed.returncode == 0, completed.stderr
    printed = completed.stdout.strip().split("Push it with: ", 1)[1]
    assert printed == "git push origin refs/heads/main"
    git(repository, "remote", "set-url", "origin", str(remote))
    git(repository, *printed.split()[1:])
    assert git(remote, "rev-parse", "refs/heads/main") == git(repository, "rev-parse", "alpha")
    assert git(remote, "tag", "--list") == ""


def test_a_new_run_does_not_follow_a_link_out_of_the_folder_of_its_worktrees(
    repository: Path, tmp_path: Path
) -> None:
    branch(repository, "alpha", {"alpha.txt": "a\n"})
    folder = _worktrees(repository)
    folder.mkdir(parents=True)
    mine = tmp_path / "mine"
    git(repository, "worktree", "add", "--quiet", "-b", "mine", str(mine))
    (mine / "wip.txt").write_text(MINE)
    earlier = repository / ".git" / "artalized-integrate" / "run-0"
    earlier.mkdir(parents=True)
    (earlier / "state.json").write_text(json.dumps({"key": "run-0"}))
    (folder / "run-0").symlink_to(mine)

    completed = survey(repository, "alpha", check_only="true")

    assert completed.returncode == 0, completed.stderr
    assert (mine / "wip.txt").read_text() == MINE
    assert (folder / "run-0").is_symlink()
